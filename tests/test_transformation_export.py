import gzip
import json
import sqlite3
from collections import Counter

import pytest

from conftest import add_seed, issue_candidate_token
from crem_agent.cli import main
from crem_agent.errors import ConfigurationError
from crem_agent.schema import connect
from crem_agent.transformation_export import export_transformations, transformation_records


@pytest.fixture
def history(repo):
    with connect(repo.path) as conn:
        conn.execute('UPDATE run_metadata SET max_dock_batch=100,max_successful_dockings=100')
    add_seed(repo,score=-10)
    add_seed(repo,mol_id='seed-02',smiles='CCN',score=-12)
    return repo


def candidate(repo, iteration, smiles, parent='seed-01', path=None, sources=None, score=None):
    path = path if path is not None else [dict(operation='grow',radius=3,parameters={'min_atoms':1},
        replace_ids=[0],product_smiles=smiles)]
    if path:
        path[-1]['product_smiles']=smiles
    sources = sources or [parent]
    token=issue_candidate_token(repo,parent=parent,source_mol_ids=sources,path=path,
                                final_smiles=smiles,iteration=iteration)
    mol_id=repo._insert_candidate_action(iteration=iteration,hypothesis_id=None,
        primary_parent_id=parent,source_mol_ids=sources,final_smiles=smiles,path=path,
        rationale='fixture',expected_effect='test',deterministic_seed=2,candidate_token=token)
    if score is not None:
        repo.set_docking_result(mol_id,{'docking_score':score})
    return mol_id


def by_id(document):
    return {r['identity']['mol_id']:r for r in document['molecules']}


def test_experimental_export_keeps_phase_decisions_and_producing_iteration(history):
    history.start_iteration()
    child = candidate(history, 1, 'CCCO', score=-11)
    ordinary = transformation_records(history.path, 'replica')
    assert 'search_phase' not in by_id(ordinary)[child]
    assert 'search_phase_decisions' not in ordinary
    strategy = {'mode': 'scheduled', 'exploration_fraction': .5, 'transformation_potential': True}
    with connect(history.path) as conn:
        conn.execute('UPDATE run_metadata SET config_json=?', (json.dumps({'search_strategy': strategy}),))
        conn.execute('''CREATE TABLE agent_iteration_phase_decisions
            (iteration_id INTEGER PRIMARY KEY, phase TEXT, previous_phase TEXT, reason TEXT, evidence_json TEXT)''')
        conn.execute('INSERT INTO agent_iteration_phase_decisions VALUES (?,?,?,?,?)',
                     (1, 'EXPLORATION', None, 'seed diversity', '[{"query_id":"q1"}]'))
    document = transformation_records(history.path, 'replica')
    assert document['run_metadata']['search_strategy'] == strategy
    assert by_id(document)[child]['search_phase'] == 'EXPLORATION'
    assert by_id(document)['seed-01']['search_phase'] is None
    decision, = document['search_phase_decisions']
    assert decision['success_count_before'] == 0
    assert decision['remaining_budget'] == 100
    assert decision['evidence'] == [{'query_id': 'q1'}]


def test_multistep_link_lineages_and_export_only_analysis(history,tmp_path):
    repo=history; repo.start_iteration()
    path=[dict(operation='grow',radius=3,parameters={'min_atoms':1},replace_ids=[0]),
          dict(operation='mutate',radius=4,parameters={'replace_cycles':True}),
          dict(operation='link',radius=3,parameters={},second_source_id='seed-02')]
    first=candidate(repo,1,'CCCO',path=path,sources=['seed-01','seed-02'],score=-11)
    with connect(repo.path) as conn:
        conn.execute("UPDATE agent_iterations SET status='COMPLETE'")
    repo.start_iteration()
    second=candidate(repo,2,'CCCCO',parent=first,score=-13)
    with connect(repo.path,readonly=True) as conn:
        before='\n'.join(conn.iterdump())
        stored_path=conn.execute('SELECT transformation_path_json FROM agent_actions WHERE final_mol_id=?',(first,)).fetchone()[0]
    output=tmp_path/'transforms.json.gz'
    export_transformations(repo.path,output,'replica-1')
    document=json.loads(gzip.decompress(output.read_bytes()))
    rows=by_id(document)
    assert document['format_version']==1 and document['molecule_count']==4
    assert rows[first]['transformation_path_json']==stored_path
    assert json.loads(stored_path)==path
    assert (rows[first]['action_path_length'],rows[first]['lineage_depth'],rows[first]['cumulative_transformation_steps'])==(3,1,3)
    assert (rows[second]['action_path_length'],rows[second]['lineage_depth'],rows[second]['cumulative_transformation_steps'])==(1,2,4)
    assert rows[first]['primary_root']['identity']==dict(run_id='replica-1',mol_id='seed-01',stereo_id=0)
    assert rows[first]['root_origin']['seed_selection']['provenance']=='USER_INPUT'
    assert rows[first]['root_origin']['initial_vs_later_seed']=='unknown'
    assert [s['docking_score'] for s in rows[first]['sources']]==[-10,-12]
    assert rows[second]['primary_parent']['docking_score']==-11
    # These summaries require only the exported artifact, with explicit exclusions.
    generated=[r for r in rows.values() if r['iteration']>0]
    operations=Counter(step['operation'] for r in generated if r['path_status']=='complete'
                       for step in json.loads(r['transformation_path_json']))
    assert operations==dict(grow=2,mutate=1,link=1)
    assert [r['action_path_length'] for r in generated]==[3,1]
    roots=Counter(r['primary_root']['identity']['mol_id'] for r in generated if r['lineage_status']=='complete')
    assert roots=={'seed-01':2}  # A link endpoint belongs to one primary lineage.
    with connect(repo.path,readonly=True) as conn:
        assert '\n'.join(conn.iterdump())==before


def test_missing_paths_and_empty_paths_have_distinct_meanings(history):
    repo=history; repo.start_iteration()
    missing=candidate(repo,1,'CCCO',score=-11)
    empty=candidate(repo,1,'CCCCO',score=-9)
    with connect(repo.path) as conn:
        conn.execute('DELETE FROM agent_actions WHERE final_mol_id=?',(missing,))
        conn.execute("UPDATE agent_actions SET transformation_path_json='[]' WHERE final_mol_id=?",(empty,))
    rows=by_id(transformation_records(repo.path,'run'))
    assert rows[missing]['path_status']=='unavailable'
    assert rows[missing]['action_path_length'] is None
    assert rows[missing]['lineage_depth']==1
    assert rows[missing]['cumulative_transformation_steps'] is None
    assert rows[empty]['path_status']=='complete'
    assert rows[empty]['transformation_path_json']=='[]'
    assert rows[empty]['action_path_length']==0
    assert rows[empty]['cumulative_transformation_steps']==0
    with connect(repo.path) as conn:
        conn.execute("UPDATE agent_iterations SET status='COMPLETE'")
    repo.start_iteration()
    child=candidate(repo,2,'CCCCCO',parent=missing)
    descendant=by_id(transformation_records(repo.path,'run'))[child]
    assert descendant['lineage_depth']==2
    assert descendant['cumulative_transformation_steps'] is None


def test_all_statuses_invalid_and_missing_source_scores_are_preserved(history):
    repo=history; repo.start_iteration()
    ids=[candidate(repo,1,'C'*length+'O') for length in range(3,7)]
    with connect(repo.path) as conn:
        conn.execute("UPDATE mols SET docking_status='SUCCESS',docking_score=NULL WHERE id='seed-02'")
        for mol_id,status,score in zip(ids,['PENDING','FAILED','NOT_DOCKED','SUCCESS'],[None,None,None,float('inf')]):
            conn.execute('UPDATE mols SET docking_status=?,docking_score=? WHERE id=?',(status,score,mol_id))
        conn.execute('UPDATE agent_actions SET source_mol_ids_json=? WHERE final_mol_id=?',
                     (json.dumps(['seed-01','seed-02']),ids[0]))
    doc=transformation_records(repo.path,'run'); rows=by_id(doc)
    assert [rows[mid]['docking_status'] for mid in ids]==['PENDING','FAILED','NOT_DOCKED','SUCCESS']
    assert rows[ids[-1]]['docking_score'] is None
    assert rows[ids[-1]]['score_validity']=='nonfinite'
    assert rows[ids[0]]['sources'][1]['docking_status']=='SUCCESS'
    assert rows[ids[0]]['sources'][1]['docking_score'] is None
    json.dumps(doc,allow_nan=False)


@pytest.mark.parametrize('problem',['missing_parent','cycle','conflicting_primary_parent','ambiguous_parent'])
def test_broken_ancestry_never_invents_root_or_totals(history,problem):
    repo=history; repo.start_iteration()
    mol_id=candidate(repo,1,'CCCO',score=-11)
    with sqlite3.connect(repo.path) as conn:
        if problem=='ambiguous_parent':
            conn.execute('DROP INDEX idx_mols_id_unique')
            conn.execute("INSERT INTO mols(id,stereo_id,smi,iteration,docking_status) VALUES ('seed-01',1,'CCC',0,'PENDING')")
        else:
            parent={'missing_parent':'absent','cycle':mol_id,'conflicting_primary_parent':'seed-02'}[problem]
            conn.execute('UPDATE agent_actions SET primary_parent_mol_id=? WHERE final_mol_id=?',(parent,mol_id))
            if problem!='conflicting_primary_parent':
                conn.execute('UPDATE mols SET parent_id=? WHERE id=?',(parent,mol_id))
    row=by_id(transformation_records(repo.path,'run'))[mol_id]
    assert row['lineage_status']!='complete'
    assert row['primary_root'] is None
    assert row['lineage_depth'] is None
    assert row['cumulative_transformation_steps'] is None
    if problem=='ambiguous_parent':
        assert row['primary_parent']['resolution']=='ambiguous'


def test_invalid_path_source_references_and_unknown_origin(history):
    repo=history; repo.start_iteration()
    mol_id=candidate(repo,1,'CCCO')
    with connect(repo.path) as conn:
        conn.execute('UPDATE agent_actions SET transformation_path_json=?,source_mol_ids_json=?',
                     ('{broken',json.dumps(['seed-01','absent'])))
        conn.execute("DELETE FROM agent_seed_selection WHERE mol_id='seed-01'")
    row=by_id(transformation_records(repo.path,'run'))[mol_id]
    assert row['path_status']=='invalid_json' and row['transformation_path_json']=='{broken'
    assert row['sources_complete'] is False
    assert row['sources'][0]['resolution']=='missing'
    assert row['root_origin_status']=='unavailable'
    assert row['lineage_depth']==1 and row['cumulative_transformation_steps'] is None


def test_cli_readonly_missing_db_and_exclusive_publication(history,tmp_path,capsys):
    output=tmp_path/'output.json'
    assert main(['export-transformations','--db',str(history.path),'--run-id','r','--output',str(output)])==0
    assert json.loads(capsys.readouterr().out)['result']['molecule_count']==2
    contents=output.read_bytes()
    with pytest.raises(FileExistsError):
        export_transformations(history.path,output,'r')
    assert output.read_bytes()==contents
    with pytest.raises(ConfigurationError):
        export_transformations(history.path,history.path,'r')
    missing=tmp_path/'missing.db'
    with pytest.raises(sqlite3.OperationalError):
        transformation_records(missing,'r')
    assert not missing.exists()


def test_uri_paths_and_snapshot_score_semantics(history,tmp_path):
    target=tmp_path/'db ?#%.sqlite'
    with sqlite3.connect(history.path) as source, sqlite3.connect(target) as destination:
        source.backup(destination)
    assert transformation_records(target,'r')['molecule_count']==2
    history.start_iteration(); mol_id=candidate(history,1,'CCCO')
    with connect(history.path) as conn:
        conn.execute("UPDATE mols SET docking_score=-20 WHERE id='seed-01'")
    record=by_id(transformation_records(history.path,'r'))[mol_id]
    assert record['primary_parent']['docking_score']==-20


def test_concurrent_writer_cannot_mix_export_snapshots(history,monkeypatch):
    import crem_agent.transformation_export as exporter
    import threading
    from contextlib import closing
    history.start_iteration(); mol_id=candidate(history,1,'CCCO')
    original=sqlite3.connect
    started, pending = [], threading.Event()
    errors=[]
    def write():
        try:
            with closing(original(history.path,timeout=5)) as writer:
                with writer:
                    writer.execute("UPDATE mols SET docking_score=-20 WHERE id='seed-01'")
                    pending.set()  # rollback journaling defers commit until the reader exits
        except Exception as exc:
            errors.append(exc)
            pending.set()
    def connect_with_writer(*args,**kwargs):
        conn=original(*args,**kwargs)
        def after_molecule_read(sql):
            if 'FROM agent_actions' in sql and not started:
                thread=threading.Thread(target=write)
                started.append(thread)
                thread.start()
                assert pending.wait(5)
        conn.set_trace_callback(after_molecule_read)
        return conn
    monkeypatch.setattr(exporter.sqlite3,'connect',connect_with_writer)
    record=by_id(exporter.transformation_records(history.path,'r'))[mol_id]
    assert started and record['primary_parent']['docking_score']==-10
    started[0].join(5)
    assert not started[0].is_alive() and not errors
    with closing(original(history.path)) as conn:
        assert conn.execute("SELECT docking_score FROM mols WHERE id='seed-01'").fetchone()[0]==-20


@pytest.mark.parametrize('path_text',['{broken','null','[null]'])
def test_invalid_paths_cannot_claim_complete_sources(history,path_text):
    history.start_iteration(); mol_id=candidate(history,1,'CCCO')
    with connect(history.path) as conn:
        conn.execute('UPDATE agent_actions SET transformation_path_json=? WHERE final_mol_id=?',
                     (path_text,mol_id))
    record=by_id(transformation_records(history.path,'r'))[mol_id]
    assert record['sources'][0]['resolution']=='complete'
    assert record['sources_complete'] is False
    assert record['transformation_path_json']==path_text


def test_uninitialized_database_returns_structured_error(repo,tmp_path,capsys):
    with connect(repo.path) as conn:
        conn.execute('DELETE FROM run_metadata')
    output=tmp_path/'export.json'
    assert main(['export-transformations','--db',str(repo.path),'--run-id','r','--output',str(output)])==2
    assert 'initialized run metadata' in json.loads(capsys.readouterr().out)['message']
    assert not output.exists()
