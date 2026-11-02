"""Offline, read-only export of recorded transformation and primary-lineage evidence."""
import gzip
import json
import math
import os
from pathlib import Path
import sqlite3
import tempfile

from .errors import ConfigurationError
from .util import utcnow


FORMAT_VERSION = 2


def _json_field(text, kind):
    if text is None:
        return None, 'unavailable'
    try:
        value = json.loads(text)
    except (ValueError, TypeError):
        return None, 'invalid_json'
    return (value, 'complete') if isinstance(value, kind) else (None, 'invalid_shape')


def _score(row):
    value = row['docking_score']
    valid = isinstance(value, (float, int)) and math.isfinite(value)
    return {'docking_score': value if valid else None,
            'docking_status': row['docking_status'],
            'score_validity': 'finite' if valid else 'missing' if value is None else 'nonfinite',
            'invalid_score_value': repr(value) if value is not None and not valid else None}


def transformation_records(db, run_id):
    """Return all molecule rows from one snapshot; never migrate or resume a run."""
    if not isinstance(run_id, str) or not run_id.strip():
        raise ConfigurationError('export run_id must be a nonempty string')
    uri = Path(db).expanduser().resolve().as_uri() + '?mode=ro'
    with sqlite3.connect(uri, uri=True) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA query_only=ON')
        conn.execute('BEGIN')
        # Establish the snapshot before recording its observation time.
        metadata_row = conn.execute('''SELECT run_start,run_end,docking_score_direction,
            tool_git_commit,crem_git_commit,crem_version,crem_set,random_seed
            FROM run_metadata WHERE id=1''').fetchone()
        if metadata_row is None:
            raise ConfigurationError('transformation export requires initialized run metadata')
        metadata = dict(metadata_row)
        observed_at = utcnow()
        schema_version = conn.execute('PRAGMA user_version').fetchone()[0]
        molecules = [dict(r) for r in conn.execute('''SELECT id,stereo_id,smi,iteration,
            parent_id,docking_score,docking_status FROM mols ORDER BY iteration,id,stereo_id''')]
        actions = [dict(r) for r in conn.execute('''SELECT action_id,iteration_id,
            final_mol_id,primary_parent_mol_id,source_mol_ids_json,transformation_path_json
            FROM agent_actions ORDER BY action_id''')]
        seeds = {r['mol_id']: dict(r) for r in conn.execute('''SELECT mol_id,selection_rank,
            provenance,source_fragment_id,fragment_set,source_fragment_smiles,created_at
            FROM agent_seed_selection ORDER BY selection_rank''')}
        introductions = ({r['mol_id']: dict(r) for r in conn.execute('SELECT * FROM agent_seed_introductions')}
                         if conn.execute("SELECT 1 FROM sqlite_master WHERE name='agent_seed_introductions' AND type='table'").fetchone() else {})
        initial_selection = (conn.execute('SELECT finalized_at,initial_count FROM run_seed_state WHERE id=1').fetchone()
                             if conn.execute("SELECT 1 FROM sqlite_master WHERE name='run_seed_state' AND type='table'").fetchone() else None)
        seed_attempts = ([dict(r) for r in conn.execute('SELECT * FROM agent_seed_evaluation_attempts ORDER BY attempt_id')]
                         if conn.execute("SELECT 1 FROM sqlite_master WHERE name='agent_seed_evaluation_attempts' AND type='table'").fetchone() else [])

    by_id, by_child = {}, {}
    for index, row in enumerate(molecules):
        by_id.setdefault(row['id'], []).append(index)
    for action in actions:
        by_child.setdefault(action['final_mol_id'], []).append(action)

    def identity(index):
        row = molecules[index]
        return {'run_id': run_id, 'mol_id': row['id'], 'stereo_id': row['stereo_id']}

    def reference(mol_id):
        matches = by_id.get(mol_id, [])
        result = {'recorded_mol_id': mol_id,
                  'resolution': 'complete' if len(matches) == 1 else 'missing' if not matches else 'ambiguous',
                  'identity': identity(matches[0]) if len(matches) == 1 else None}
        result.update(_score(molecules[matches[0]]) if len(matches) == 1 else
                      {'docking_score': None, 'docking_status': None,
                       'score_validity': 'unavailable', 'invalid_score_value': None})
        return result

    records = []
    parents = []
    for index, row in enumerate(molecules):
        matching = by_child.get(row['id'], [])
        action_status = ('ambiguous_molecule' if len(by_id[row['id']]) != 1 else
                         'ambiguous_action' if len(matching) > 1 else
                         'complete' if matching else 'unavailable')
        action = matching[0] if action_status == 'complete' else None
        path, path_status = _json_field(action['transformation_path_json'] if action else None, list)
        if path_status == 'complete' and any(not isinstance(step, dict) or
                not isinstance(step.get('operation'), str) for step in path):
            path_status = 'invalid_shape'
        declared, source_status = _json_field(action['source_mol_ids_json'] if action else None, list)
        if source_status == 'complete' and any(not isinstance(s, str) for s in declared):
            source_status = 'invalid_shape'
        parent = action['primary_parent_mol_id'] if action else row['parent_id']
        errors = []
        if action_status.startswith('ambiguous'):
            errors.append(action_status)
        if action and parent != row['parent_id']:
            errors.append('conflicting_primary_parent')
        source_ids = list(declared) if source_status == 'complete' else []
        if parent is not None:
            source_ids.append(parent)
        if path_status == 'complete':
            for step in path:
                source = step.get('second_source_id')
                if isinstance(source, str):
                    source_ids.append(source)
                elif step['operation'] == 'link':
                    errors.append('link_source_reference_unavailable')
        source_records = [reference(source) for source in sorted(set(source_ids))]
        if any(s['resolution'] != 'complete' for s in source_records):
            errors.append('unresolved_source')
        if source_status != 'complete' and action:
            errors.append('source_list_' + source_status)
        record = {'identity': identity(index), 'smi': row['smi'], 'iteration': row['iteration'],
                  'origin': 'introduced_seed' if row['id'] in introductions else
                            'initial_seed' if row['iteration'] == 0 and row['id'] in seeds and initial_selection else
                            'seed' if row['iteration'] == 0 and row['id'] in seeds else
                            'generated' if row['parent_id'] is not None else 'unknown',
                  'seed_introduction': introductions.get(row['id']),
                  'parent_id': row['parent_id'], **_score(row),
                  'action_id': action['action_id'] if action else None,
                  'action_status': action_status,
                  'associated_action_ids': [a['action_id'] for a in matching],
                  'primary_parent_id': parent,
                  'primary_parent': reference(parent) if parent is not None else None,
                  'transformation_path_json': action['transformation_path_json'] if action else None,
                  'path_status': path_status,
                  'action_path_length': len(path) if path_status == 'complete' else None,
                  'source_mol_ids_json': action['source_mol_ids_json'] if action else None,
                  'sources': source_records,
                  'sources_complete': source_status == 'complete' and path_status == 'complete' and not any(
                      e in errors for e in ('unresolved_source', 'link_source_reference_unavailable')),
                  'provenance_errors': sorted(set(errors))}
        records.append(record)
        parents.append(parent)

    # Memoized iterative ancestry traversal avoids recursion limits and per-row SQL.
    ancestry = {}
    def lineage(index):
        chain, visiting = [], set()
        current = index
        while current not in ancestry:
            record, row = records[current], molecules[current]
            if current in visiting:
                result = (None, None, None, 'cycle')
                break
            visiting.add(current)
            chain.append(current)
            if any(e in record['provenance_errors'] for e in
                   ('ambiguous_molecule', 'ambiguous_action', 'conflicting_primary_parent')):
                result = (None, None, None, 'ambiguous_ancestry')
                break
            parent = parents[current]
            if parent is None:
                if (row['iteration'] == 0 or row['id'] in introductions) and record['action_status'] == 'unavailable':
                    ancestry[current] = (current, 0, 0, 'complete')
                    chain.pop()
                    result = ancestry[current]
                else:
                    result = (None, None, None, 'missing_parent')
                break
            matches = by_id.get(parent, [])
            if len(matches) != 1:
                result = (None, None, None, 'missing_parent' if not matches else 'ambiguous_parent')
                break
            current = matches[0]
        else:
            result = ancestry[current]
        for member in reversed(chain):
            root, depth, steps, status = result
            if status == 'complete':
                length = records[member]['action_path_length']
                result = (root, depth + 1, steps + length if steps is not None and length is not None else None, status)
            ancestry[member] = result
        return ancestry[index]

    for index, record in enumerate(records):
        root, depth, steps, status = lineage(index)
        root_row = molecules[root] if root is not None else None
        seed = seeds.get(root_row['id']) if root_row else None
        record.update(primary_root=reference(root_row['id']) if root_row else None,
                      root_origin={'seed_selection': seed,
                                   'initial_vs_later_seed': 'introduced' if root_row['id'] in introductions else
                                        'initial' if initial_selection and seed and root_row['iteration'] == 0
                                        and seed['selection_rank'] <= initial_selection['initial_count'] else 'unknown',
                                   'seed_introduction': introductions.get(root_row['id'])} if root_row else None,
                      root_origin_status='complete_recorded_provenance' if seed else 'unavailable',
                      lineage_status=status, lineage_depth=depth,
                      cumulative_transformation_steps=steps,
                      cumulative_steps_status='complete' if steps is not None else 'unavailable')

    return {'format': 'crem-agent-transformations', 'format_version': FORMAT_VERSION,
            'run_id': run_id, 'run_id_source': 'operator_supplied',
            'snapshot_observed_at': observed_at, 'database_schema_version': schema_version,
            'run_metadata': metadata,
            'initial_seed_selection': dict(initial_selection) if initial_selection else None,
            'seed_evaluation_attempts': seed_attempts,
            'score_semantics': 'recorded at export snapshot, not necessarily at action start',
            'molecule_count': len(records), 'molecules': records}


def export_transformations(db, output, run_id):
    """Publish one self-contained artifact, refusing to overwrite existing files."""
    destination = Path(output).expanduser().absolute()
    source = Path(db).expanduser().resolve()
    if destination.resolve() == source:
        raise ConfigurationError('export output must differ from the source database')
    document = transformation_records(source, run_id)
    descriptor, temporary = tempfile.mkstemp(prefix='.transformations-', dir=destination.parent)
    try:
        with os.fdopen(descriptor, 'wb') as raw:
            payload = (json.dumps(document, ensure_ascii=True, allow_nan=False,
                                  separators=(',', ':')) + '\n').encode('utf-8')
            raw.write(gzip.compress(payload, mtime=0) if destination.suffix == '.gz' else payload)
            raw.flush()
            os.fsync(raw.fileno())
        # Exclusive publication also refuses dangling symlinks and concurrent writers.
        os.link(temporary, destination)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return {'output': str(destination), 'format_version': FORMAT_VERSION,
            'molecule_count': document['molecule_count']}
