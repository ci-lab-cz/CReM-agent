import json
from types import SimpleNamespace

import pytest

from conftest import add_seed, add_candidate, issue_candidate_token
from crem_agent.docking import FakeDockingAdapter, dock_pending
from crem_agent.errors import ConfigurationError
from crem_agent.progress import SCORE_TOLERANCE, gain_class, score_gain
from crem_agent.schema import connect
from crem_agent.tool_api import dispatch_tool, tool_mutates, validate_tool_params


@pytest.fixture
def history(repo):
    with connect(repo.path) as conn:
        conn.execute('UPDATE run_metadata SET max_dock_batch=100,max_successful_dockings=100,property_limits_json=?',
                     (json.dumps(dict(mw=2000,rtb=100,logp=100,tpsa=1000)),))
    add_seed(repo, score=-10)
    return repo


def candidate(repo, iteration, smiles, score=None, parent='seed-01'):
    path = [dict(operation='grow', radius=3, fragment_id=1, fragment_smiles='C[*:1]',
                 frequency=1, parameters={}, product_smiles=smiles)]
    token = issue_candidate_token(repo, parent=parent, source_mol_ids=[parent], path=path,
                                  final_smiles=smiles, iteration=iteration)
    mol_id = repo._insert_candidate_action(iteration=iteration, hypothesis_id=None,
        primary_parent_id=parent, source_mol_ids=[parent], final_smiles=smiles, path=path,
        rationale='fixture', expected_effect='test', deterministic_seed=2, candidate_token=token)
    if score is not None:
        repo.set_docking_result(mol_id, {'docking_score':score})
    return mol_id


def close(repo, iteration, status='COMPLETE'):
    with connect(repo.path) as conn:
        conn.execute('UPDATE agent_iterations SET status=? WHERE iteration_id=?',(status,iteration))


def test_experimental_structure_and_phase_snapshot(history, monkeypatch):
    from crem_agent import search_diagnostics

    repo = history
    add_seed(repo, mol_id='seed-02', smiles='CCN', score=-8)
    repo.start_iteration()
    parent = candidate(repo, 1, 'Cc1ccccc1', -11)
    close(repo, 1)
    repo.start_iteration()
    child = candidate(repo, 2, 'CCc1ccccc1', -12, parent)
    peer = candidate(repo, 2, 'c1ccncc1', -10)
    candidate(repo, 2, 'CCCCO')
    with connect(repo.path) as conn:
        conn.execute('UPDATE run_metadata SET config_json=?', (json.dumps({'search_strategy': {'mode': 'auto'}}),))
        conn.execute('''CREATE TABLE agent_iteration_phase_decisions
            (iteration_id INTEGER PRIMARY KEY, phase TEXT)''')
        conn.execute("INSERT INTO agent_iteration_phase_decisions VALUES (1,'EXPLORATION'), (2,'EXPLOITATION')")
        conn.execute('UPDATE agent_actions SET source_mol_ids_json=?,transformation_path_json=? WHERE final_mol_id=?',
                     (json.dumps([parent, 'seed-02']), json.dumps([
                         {'operation': 'grow'}, {'operation': 'link', 'second_source_id': 'seed-02'},
                     ]), child))
    with connect(repo.path, readonly=True) as conn:
        before = list(conn.iterdump())
    monkeypatch.setattr(search_diagnostics, 'NOVELTY_REFERENCE_LIMIT', 1)
    result = repo.search_diagnostics(window_evaluations=1, limit=5)
    chemical = result['chemical_space']
    assert chemical['phase_scope'].startswith('all recorded outcomes by producing iteration')
    assert chemical['phases']['EXPLORATION']['outcomes']['successful_scored'] == 1
    exploitation = chemical['phases']['EXPLOITATION']
    assert exploitation['outcomes']['successful_scored'] == 2
    assert exploitation['outcomes']['pending'] == 1
    assert exploitation['beating_frozen_incumbent'] == 1
    assert exploitation['mean_gain_over_frozen_incumbent'] == 0
    assert exploitation['distinct_scaffolds'] == 2
    assert exploitation['scaffolds_first_seen_in_phase'] == 1
    assert exploitation['largest_known_primary_root_share_of_evaluations'] == 1
    groups = {r['mol_id']: r for r in chemical['structural_comparisons']['groups']}
    assert set(groups) == {peer, child}
    detail = groups[child]
    assert detail['primary_parent_id'] == parent
    assert detail['recorded_secondary_source_ids'] == ['seed-02']
    assert detail['heavy_atom_count_change'] == 1
    assert detail['scaffold_changed'] is False
    assert detail['changed_atom_count'] is None
    assert 0 < detail['primary_parent_tanimoto'] < 1
    assert detail['novelty'] == {'value': 1 - detail['primary_parent_tanimoto'],
                                 'eligible_references': 3, 'selected_references': 1,
                                 'compared_references': 1, 'upper_bound': True}
    assert 'chemical_space' in result and len(json.dumps(result).encode()) < 8192
    with connect(repo.path, readonly=True) as conn:
        assert list(conn.iterdump()) == before


def test_structural_diagnostics_deal_with_missing_reference_and_conflicting_parent():
    from crem_agent.search_diagnostics import _structural_details

    row = {'id': 'm', 'parent_id': 'seed', 'primary_parent_mol_id': 'other', 'action_id': 1,
           'smi': 'CCO', 'iteration': 1, 'scaffold': '', 'source_mol_ids_json': '["seed", "other"]'}
    same_group_peer = {'id': 'peer', 'smi': 'CCN', 'iteration': 1}
    detail, = _structural_details([row], [row, same_group_peer], {'seed': {'smi': 'CC'}}, 1)
    assert detail['comparison_status'] == 'conflicting_primary_parent'
    assert detail['heavy_atom_count_change'] is None
    assert detail['primary_parent_tanimoto'] is None
    assert detail['novelty'] == {'value': None, 'eligible_references': 0, 'selected_references': 0,
                                 'compared_references': 0, 'upper_bound': None}


@pytest.mark.parametrize('direction,sign',[('minimize',-1),('maximize',1)])
def test_live_progress_frozen_baselines_and_iteration_grouped_plateau(history,direction,sign):
    repo=history
    with connect(repo.path) as conn:
        conn.execute('UPDATE run_metadata SET docking_score_direction=?',(direction,))
        conn.execute('UPDATE mols SET docking_score=?',(sign*10,))
    repo.start_iteration()
    first=candidate(repo,1,'CCCO',sign*11)
    close(repo,1,'FAILED')
    repo.start_iteration()
    candidate(repo,2,'CCCCO',sign*10.5)
    candidate(repo,2,'CCCCCO',sign*10.8)
    result=repo.search_diagnostics(window_evaluations=1)
    assert result['latest_iteration_unfinished'] is True
    assert result['window']['actual_evaluations']==2
    assert result['window']['overshoot']==1
    assert result['iteration_grouped_no_improvement']['last_incumbent_improving_iteration']==1
    assert result['iteration_grouped_no_improvement']['successful_evaluations_in_strictly_later_iterations']==2
    assert result['best_generated']['raw_docking_score']==sign*11
    assert result['recent_beating_frozen_incumbent']==0
    # A later persisted result in an earlier iteration must not rewrite iteration 2's baseline.
    with connect(repo.path) as conn:
        conn.execute('UPDATE mols SET docking_score=? WHERE id=?',(sign*12,first))
    later=repo.search_diagnostics(1)
    assert later['window_start_frozen_incumbent']==sign*11
    assert later['incumbent_gain_since_window_boundary']==1
    assert later['iteration_grouped_no_improvement']['successful_evaluations_in_strictly_later_iterations']==2


def test_failure_pending_and_not_docked_tail_is_included(history):
    repo=history
    repo.start_iteration(); candidate(repo,1,'CCCO',-11); close(repo,1)
    repo.start_iteration()
    failed=candidate(repo,2,'CCCCO'); repo.set_docking_result(failed,None,'failure')
    candidate(repo,2,'CCCCCO')
    undocked=candidate(repo,2,'CCCCCCO')
    with connect(repo.path) as conn:
        conn.execute("UPDATE mols SET docking_status='NOT_DOCKED' WHERE id=?",(undocked,))
    close(repo,2,'ABORTED')
    result=repo.search_diagnostics(1)
    assert result['window']['first_iteration']==1
    assert result['recent_outcomes']==dict(successful_scored=1,failed=1,pending=1,not_docked=1,invalid_success=0)
    assert result['snapshot_partial'] is True
    assert result['latest_iteration_unfinished'] is False


def test_missing_baseline_makes_plateau_unavailable_and_bad_success_is_reported(history):
    repo=history
    repo.start_iteration(); mol_id=candidate(repo,1,'CCCO',-9)
    with connect(repo.path) as conn:
        conn.execute('UPDATE agent_iterations SET best_score_before=NULL')
    result=repo.search_diagnostics()
    assert result['iteration_grouped_no_improvement']['available'] is False
    assert result['iteration_grouped_no_improvement']['missing_baseline_iteration_count']==1
    assert result['iteration_grouped_no_improvement']['successful_evaluations_in_strictly_later_iterations'] is None
    assert result['recent_beating_frozen_incumbent']==0
    with connect(repo.path) as conn:
        conn.execute('UPDATE mols SET docking_score=NULL WHERE id=?',(mol_id,))
    invalid=repo.search_diagnostics()
    assert invalid['recent_outcomes']['successful_scored']==0
    assert invalid['integrity']['invalid_success_records']==1


def test_empty_short_and_failure_only_histories(repo):
    empty=repo.search_diagnostics()
    assert empty['window']['actual_evaluations']==0 and empty['best_overall'] is None
    add_seed(repo)
    repo.start_iteration(); mol_id=add_candidate(repo,1,'CCCO'); repo.set_docking_result(mol_id,None,'bad')
    result=repo.search_diagnostics()
    assert result['recent_outcomes']['failed']==1
    assert result['window']['actual_evaluations']==0
    assert result['window']['history_shorter_than_requested'] is True
    assert result['iteration_grouped_no_improvement']['no_current_generated_score_beats_best_seed'] is True


def test_scaffold_counts_use_only_evaluations_and_generation_groups(history):
    repo=history
    repo.start_iteration(); candidate(repo,1,'Cc1ccccc1',-11); close(repo,1)
    repo.start_iteration()
    candidate(repo,2,'CCc1ccccc1',-10)
    candidate(repo,2,'c1ccncc1',-9)
    candidate(repo,2,'CCCO',-8)
    candidate(repo,2,'c1ccoc1')
    result=repo.search_diagnostics(2)
    assert result['scaffold_discovery']==dict(evaluations=3, distinct_nonempty=2,
        absent_from_earlier_generation_groups=1,ringless_evaluations=1,missing_scaffold_evaluations=0)


def test_lineage_historical_best_and_direction_endpoint_attribution(history):
    repo=history
    add_seed(repo,mol_id='seed-02',smiles='CCN',score=-12)
    repo.start_iteration(); parent=candidate(repo,1,'CCCO',-13); close(repo,1)
    repo.start_iteration()
    ids=[candidate(repo,2,smi,score,parent) for smi,score in [('CCCCO',-11),('CCCCCO',-12)]]
    steps=[dict(operation='grow',radius=3,replace_ids=[0],fragment_row_id=1),
           dict(operation='link',radius=3,replace_ids=[1],second_source_id='seed-02')]
    with connect(repo.path) as conn:
        for index,mol_id in enumerate(ids):
            steps[0]['fragment_row_id']=index+100
            conn.execute('UPDATE agent_actions SET transformation_path_json=?,source_mol_ids_json=? WHERE final_mol_id=?',
                         (json.dumps(steps),json.dumps([parent,'seed-02']),mol_id))
    result=repo.search_diagnostics(1)
    root=result['primary_root_lineages']['groups'][0]
    assert root['root_id']=='seed-01'
    assert root['recent_outcomes']['successful_scored']==2
    assert root['historical_best_generated_descendant']['mol_id']==parent
    assert root['historical_descendant_gain_over_seed']==3
    direction=result['repeated_direction_outcomes']
    assert direction['total']==1
    assert direction['groups'][0]['outcomes']['successful_scored']==2
    assert direction['groups'][0]['parent_comparisons']['worsened']==2
    assert direction['groups'][0]['mean_endpoint_gain']==-1.5
    assert direction['groups'][0]['grouping']['operations']==['grow','link']


def test_cycles_missing_and_ambiguous_parents_are_not_guessed(history):
    repo=history
    add_seed(repo,mol_id='seed-02',smiles='CCN',score=-6)
    repo.start_iteration()
    a=candidate(repo,1,'CCCO',-9); b=candidate(repo,1,'CCCCO',-8)
    c=candidate(repo,1,'CCCCCO',-7)
    d=candidate(repo,1,'CCCCCCO',-6)
    e=candidate(repo,1,'CCCCCCCO',-5)
    with connect(repo.path) as conn:
        conn.execute('PRAGMA foreign_keys=OFF')  # Deliberately construct corrupt ancestry.
        conn.execute('UPDATE mols SET parent_id=? WHERE id=?',(b,a))
        conn.execute('UPDATE mols SET parent_id=? WHERE id=?',(a,b))
        conn.execute('UPDATE agent_actions SET primary_parent_mol_id=? WHERE final_mol_id=?',(b,a))
        conn.execute('UPDATE agent_actions SET primary_parent_mol_id=? WHERE final_mol_id=?',(a,b))
        conn.execute('UPDATE mols SET parent_id=NULL WHERE id=?',(c,))
        conn.execute("UPDATE agent_actions SET primary_parent_mol_id='seed-02' WHERE final_mol_id=?",(d,))
        conn.execute("UPDATE mols SET parent_id='missing' WHERE id=?",(e,))
        conn.execute("UPDATE agent_actions SET primary_parent_mol_id='missing' WHERE final_mol_id=?",(e,))
    result=repo.search_diagnostics()
    assert result['integrity']['ancestry_errors']=={'ambiguous_primary_parent':1,'cycle':2,'missing_parent':2}
    assert result['primary_root_lineages']['total']==0


@pytest.mark.parametrize('value,expected', [(SCORE_TOLERANCE,'unchanged'),(-SCORE_TOLERANCE,'unchanged'),
    (SCORE_TOLERANCE*1.01,'improved'),(-SCORE_TOLERANCE*1.01,'worsened'),(None,'uncomparable')])
def test_shared_tie_tolerance(value,expected):
    assert gain_class(value)==expected
    assert score_gain(-7,-5,'minimize')==2
    assert score_gain(7,5,'maximize')==2


@pytest.mark.parametrize('params',[{'window_evaluations':True},{'window_evaluations':0},
    {'window_evaluations':201},{'limit':False},{'limit':11},{'limit':0},{'limit':1.5},{'unexpected':1}])
def test_strict_read_only_tool_parameters(history,params):
    assert tool_mutates('get_search_diagnostics',{}) is False
    with pytest.raises(ConfigurationError):
        dispatch_tool(SimpleNamespace(repo=history),'get_search_diagnostics',params)


def test_bounds_determinism_and_scientific_state_invariance(history):
    repo=history; repo.start_iteration()
    for length in range(3,25):
        mol_id=candidate(repo,1,'C'*length+'O',-9)
        with connect(repo.path) as conn:
            # Large scientific grouping fields must be omitted whole, never silently truncated.
            conn.execute('UPDATE agent_actions SET source_mol_ids_json=? WHERE final_mol_id=?',
                         (json.dumps(['seed-01','long-source-'+str(length)+'x'*1000]),mol_id))
    with connect(repo.path,readonly=True) as conn:
        before='\n'.join(conn.iterdump())
    first=dispatch_tool(SimpleNamespace(repo=repo),'get_search_diagnostics',{'limit':10})
    second=repo.search_diagnostics(limit=10)
    first.pop('snapshot_timestamp'); second.pop('snapshot_timestamp')
    assert first==second
    assert len(json.dumps(first,ensure_ascii=True,separators=(',',':')).encode())<8192
    section=first['repeated_direction_outcomes']
    assert section['omitted']>0 and section['total']==section['returned']+section['omitted']
    with connect(repo.path,readonly=True) as conn:
        assert '\n'.join(conn.iterdump())==before


def test_invocation_scope_preserves_transient_pending_and_empty_retry(history):
    repo=history; repo.start_iteration()
    a=candidate(repo,1,'CCCO'); b=candidate(repo,1,'CCCCO')
    first=dock_pending(repo,1,1,'qvina',FakeDockingAdapter(transient_failures={b}))
    assert first['invocation']==dict(selected=2,newly_completed_successful=1,newly_completed_failed=0,still_pending=1)
    second=dock_pending(repo,1,1,'qvina',FakeDockingAdapter())
    assert 'progress' not in first and 'progress' not in second
    assert second['invocation']==dict(selected=1,newly_completed_successful=1,newly_completed_failed=0,still_pending=0)
    assert second['invocation']['selected']==1
    retry=dock_pending(repo,1,1,'qvina',FakeDockingAdapter())
    assert 'progress' not in retry
    assert retry['invocation']['newly_completed_successful']==0
    assert repo.search_diagnostics()['recent_outcomes']['successful_scored']==2


@pytest.mark.parametrize('status',['FAILED','ABORTED','DOCKING'])
def test_persisted_scored_outcomes_participate_in_every_iteration_status(history,status):
    history.start_iteration()
    mol_id=candidate(history,1,'CCCO',-11)
    close(history,1,status)
    result=history.search_diagnostics()
    assert result['best_generated']['mol_id']==mol_id
    assert result['window']['actual_evaluations']==1
    assert result['recent_beating_frozen_incumbent']==1
    assert result['latest_iteration_unfinished'] is (status=='DOCKING')


@pytest.mark.parametrize('direction,sign',[('minimize',-1),('maximize',1)])
def test_feedback_and_diagnostic_share_tie_classification(history,direction,sign):
    with connect(history.path) as conn:
        conn.execute('UPDATE run_metadata SET docking_score_direction=?',(direction,))
        conn.execute("UPDATE mols SET docking_score=0 WHERE id='seed-01'")
    history.start_iteration()
    mol_id=candidate(history,1,'CCCO',sign*SCORE_TOLERANCE)
    assert history.docking_progress(1)['counts']['unchanged']==1
    assert history.search_diagnostics()['recent_parent_comparisons']['unchanged']==1
    assert history.search_diagnostics()['recent_beating_frozen_incumbent']==0
    with connect(history.path) as conn:
        conn.execute('UPDATE mols SET docking_score=? WHERE id=?',(sign*SCORE_TOLERANCE*1.01,mol_id))
    assert history.docking_progress(1)['counts']['improved']==1
    assert history.search_diagnostics()['recent_beating_frozen_incumbent']==1


def test_tool_manifest_and_bounds_validation():
    from crem_agent.autonomous import _tool_manifest
    manifest=_tool_manifest()
    assert 'get_search_diagnostics' in manifest['tools']
    for params in ({'limit':0},{'window_evaluations':201},{'window_evaluations':True}):
        with pytest.raises(ConfigurationError):
            validate_tool_params('get_search_diagnostics',params)


def test_missing_baseline_after_known_improvement_reports_incomplete_plateau(history):
    history.start_iteration(); candidate(history,1,'CCCO',-11); close(history,1)
    history.start_iteration(); candidate(history,2,'CCCCO',-10)
    with connect(history.path) as conn:
        conn.execute('UPDATE agent_iterations SET best_score_before=NULL WHERE iteration_id=2')
    plateau=history.search_diagnostics()['iteration_grouped_no_improvement']
    assert plateau['last_incumbent_improving_iteration']==1
    assert plateau['missing_baseline_iteration_count']==1
    assert plateau['available'] is False
    assert plateau['successful_evaluations_in_strictly_later_iterations'] is None


def test_scaffolds_exclude_seeds_unscored_and_nonfinite_successes(history):
    add_seed(history,mol_id='seed-02',smiles='c1ccncc1',score=-12)
    history.start_iteration()
    candidate(history,1,'Cc1ccccc1',-9)
    for smiles,score,status in [('c1ccoc1',float('inf'),'SUCCESS'),
                                ('c1ccsc1',None,'SUCCESS'),
                                ('C1CCCCC1',None,'FAILED'),
                                ('C1CCCC1',None,'NOT_DOCKED'),
                                ('C1CCC1',None,'PENDING')]:
        mol_id=candidate(history,1,smiles)
        with connect(history.path) as conn:
            conn.execute('UPDATE mols SET docking_status=?,docking_score=? WHERE id=?',
                         (status,score,mol_id))
    assert history.search_diagnostics()['scaffold_discovery']==dict(
        evaluations=1,distinct_nonempty=1,absent_from_earlier_generation_groups=1,
        ringless_evaluations=0,missing_scaffold_evaluations=0)


def test_detail_limits_and_example_ids_are_deterministic(history):
    add_seed(history,mol_id='seed-02',smiles='CCN',score=-10)
    add_seed(history,mol_id='seed-03',smiles='CCCN',score=-10)
    history.start_iteration()
    for length in range(3,8):
        candidate(history,1,'C'*length+'O',-9)
    candidate(history,1,'CCCCN',-9,parent='seed-02')
    candidate(history,1,'CCCCCN',-9,parent='seed-03')
    result=history.search_diagnostics(limit=2)
    for name in ('primary_root_lineages','repeated_direction_outcomes'):
        section=result[name]
        assert (section['total'],section['returned'],section['omitted'])==(3,2,1)
    groups=result['repeated_direction_outcomes']['groups']
    assert groups[0]['example_action_ids']==[1,2,3]
    assert all(len(group['example_action_ids'])<=3 for group in groups)
    assert [g['root_id'] for g in result['primary_root_lineages']['groups']]==['seed-01','seed-02']
    again=history.search_diagnostics(limit=2)
    result.pop('snapshot_timestamp'); again.pop('snapshot_timestamp')
    assert again==result
