"""Persistent optional-seeding policy and introduction transactions."""
import json

from .chemistry import canonical_smiles
from .errors import ConfigurationError, DuplicateMoleculeError, StateError
from .util import canonical_json, utcnow


def seed_status(conn):
    if not conn.in_transaction:
        conn.execute('BEGIN')
    metadata = conn.execute('SELECT n_seeds,config_json FROM run_metadata WHERE id=1').fetchone()
    config = json.loads(metadata['config_json'])
    allowance = config.get('seed_allowance')
    enabled = allowance is not None
    counts = conn.execute('''SELECT COUNT(*), SUM(CASE WHEN iteration=0 THEN 1 ELSE 0 END)
        FROM mols WHERE parent_id IS NULL''').fetchone()
    total, initial = int(counts[0]), int(counts[1] or 0)
    finalized = conn.execute('SELECT finalized_at,initial_count FROM run_seed_state WHERE id=1').fetchone()
    pending = [dict(r) for r in conn.execute('''SELECT e.event_key,e.mol_id,e.iteration_id
        FROM agent_seed_introductions e JOIN mols m ON m.id=e.mol_id
        WHERE m.docking_status='PENDING' ORDER BY e.created_at,e.event_key LIMIT 10''')]
    outcomes = dict(conn.execute('''SELECT m.docking_status,COUNT(*) FROM agent_seed_introductions e
        JOIN mols m ON m.id=e.mol_id GROUP BY m.docking_status''').fetchall())
    introduced = sum(outcomes.values())
    attempts = conn.execute('SELECT COUNT(*) FROM agent_seed_evaluation_attempts').fetchone()[0]
    recent = [dict(r) for r in conn.execute('''SELECT e.event_key,e.mol_id,e.iteration_id,
        m.docking_status,m.docking_score FROM agent_seed_introductions e JOIN mols m ON m.id=e.mol_id
        ORDER BY e.created_at DESC,e.event_key LIMIT 10''')]
    return {'reseeding_enabled': enabled, 'initial_seeds': initial, 'introduced_seeds': introduced,
            'unknown_seed_origins': max(total-initial-introduced,0),
            'lifetime_seeds': total, 'seed_allowance': allowance if enabled else metadata['n_seeds'],
            'remaining_seed_allowance': max((allowance if enabled else metadata['n_seeds'])-total, 0),
            'recommended_initial_seeds': config.get('initial_seed_target', 5) if enabled else metadata['n_seeds'],
            'initial_selection_finalized': finalized is not None if enabled else initial == metadata['n_seeds'],
            'initial_selection_finalized_at': finalized['finalized_at'] if finalized else None,
            'pending_seed_introductions': pending, 'introduced_seed_outcomes': outcomes,
            'recent_seed_introductions': recent,
            'pending_seed_introductions_omitted': max(outcomes.get('PENDING',0)-len(pending),0),
            'recent_seed_introductions_omitted': max(introduced-len(recent),0),
            'introduced_seed_backend_invocations': attempts,
            'required_seeds': None if enabled else metadata['n_seeds'],
            'missing_seeds': (0 if finalized else max(1-initial, 0)) if enabled else max(metadata['n_seeds']-initial,0)}


def reconcile_seed_attempts(conn, mol_id=None):
    """Close interrupted bookkeeping only when a terminal outcome is authoritative."""
    sql = '''UPDATE agent_seed_evaluation_attempts SET ended_at=?,
        outcome=(SELECT docking_status FROM mols WHERE mols.id=agent_seed_evaluation_attempts.mol_id)
        WHERE ended_at IS NULL AND mol_id IN
        (SELECT id FROM mols WHERE docking_status IN ('SUCCESS','FAILED','NOT_DOCKED'))'''
    params = [utcnow()]
    if mol_id is not None:
        sql += ' AND mol_id=?'
        params.append(mol_id)
    conn.execute(sql, params)


def finalize_initial_seeds(repo):
    from .schema import connect
    with connect(repo.path) as conn:
        conn.execute('BEGIN IMMEDIATE')
        repo._require_active_run(conn)
        status = seed_status(conn)
        if not status['reseeding_enabled']:
            raise StateError('optional reseeding is disabled')
        if status['initial_selection_finalized']:
            return status
        if not status['initial_seeds']:
            raise StateError('select at least one initial seed before finalizing')
        if conn.execute('SELECT 1 FROM agent_iterations').fetchone():
            raise StateError('initial seed selection cannot be finalized after optimization starts')
        conn.execute('INSERT INTO run_seed_state VALUES (1,?,?)', (utcnow(),status['initial_seeds']))
        return seed_status(conn)


def existing_introduction(conn, event_key, request):
    row = conn.execute('SELECT * FROM agent_seed_introductions WHERE event_key=?',(event_key,)).fetchone()
    if row is not None and row['request_json'] != request:
        raise ConfigurationError('seed event_key was already used with different content')
    return introduction_result(conn, row) if row else None


def introduction_result(conn, row):
    mol = conn.execute('SELECT docking_status,docking_score FROM mols WHERE id=?',(row['mol_id'],)).fetchone()
    return {'event_key':row['event_key'], 'mol_id':row['mol_id'], 'iteration':row['iteration_id'],
            'introduced_at':row['created_at'], 'docking_status':mol['docking_status'],
            'docking_score':mol['docking_score']}


def insert_introduction(repo, iteration, event_key, request, seed):
    from .schema import connect
    with connect(repo.path) as conn:
        conn.execute('BEGIN IMMEDIATE')
        existing = existing_introduction(conn,event_key,request)
        if existing:
            return existing
        repo._require_active_run(conn)
        status = seed_status(conn)
        if not status['reseeding_enabled'] or not status['initial_selection_finalized']:
            raise StateError('reseeding requires enabled policy and finalized initial selection')
        if repo._require_open_iteration(conn,iteration) != 'STARTED':
            raise StateError('introduce a seed only in STARTED, before candidate submission or docking')
        if conn.execute('SELECT 1 FROM mols WHERE iteration=?',(iteration,)).fetchone():
            raise StateError('introduce a seed before any molecules are submitted in this iteration')
        if not status['remaining_seed_allowance']:
            raise StateError('lifetime seed allowance exhausted')
        metadata = conn.execute('SELECT max_successful_dockings,max_dock_batch FROM run_metadata WHERE id=1').fetchone()
        if repo.generated_success_count(conn) >= metadata['max_successful_dockings']:
            raise StateError('generated output budget is already exhausted')
        smi = canonical_smiles(seed['smiles'])
        if conn.execute('SELECT 1 FROM mols WHERE smi=?',(smi,)).fetchone():
            raise DuplicateMoleculeError(smi)
        rank = status['lifetime_seeds']+1
        mol_id = f'seed-{rank:02d}'
        now = utcnow()
        props = seed['props']
        conn.execute('''INSERT INTO mols(id,stereo_id,smi_input,smi,iteration,parent_id,parent_original_id,
            mw,rtb,logp,tpsa,qed,scaffold,fcsp3_bm,docking_status,time)
            VALUES (?,0,?,?,?,NULL,?,?,?,?,?,?,?,?,'PENDING',?)''',
            (mol_id,smi,smi,iteration,mol_id,props.mw,props.rtb,props.logp,props.tpsa,
             props.qed,props.scaffold,props.fcsp3_bm,now))
        conn.execute('''INSERT INTO agent_seed_selection(selection_rank,mol_id,provenance,
            source_fragment_id,fragment_set,source_fragment_smiles,selection_rationale,metrics_json,created_at)
            VALUES (?,?,'AGENT_CREM_SELECTION',?,?,?,?,?,?)''',
            (rank,mol_id,seed['source_fragment_id'],seed['fragment_set'],seed['source_fragment_smiles'],
             seed['rationale'],canonical_json(seed['metrics']),now))
        source = {key: seed[key] for key in ('source_fragment_id','fragment_set','source_fragment_smiles','metrics')}
        conn.execute('INSERT INTO agent_seed_introductions VALUES (?,?,?,?,?,?,?)',
            (event_key,request,mol_id,iteration,seed['rationale'],canonical_json(source),now))
        return existing_introduction(conn,event_key,request)
