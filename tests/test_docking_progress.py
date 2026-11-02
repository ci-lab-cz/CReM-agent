import json

import pytest

from conftest import add_seed, add_candidate
from crem_agent.docking import FakeDockingAdapter, dock_pending
from crem_agent.schema import connect


@pytest.mark.parametrize('direction,sign', [('minimize', -1), ('maximize', 1)])
def test_progress_separates_parent_gain_from_global_progress(repo, direction, sign):
    with connect(repo.path) as conn:
        conn.execute("UPDATE run_metadata SET docking_score_direction=?,max_successful_dockings=50,max_dock_batch=50", (direction,))
    add_seed(repo, smiles='CCO', score=sign * 5)
    add_seed(repo, mol_id='seed-02', smiles='CCN', score=sign * 10)
    repo.start_iteration()
    ids = [add_candidate(repo, 1, smi) for smi in ['CCCO', 'CCCCO', 'CCCCCO', 'CCCCCCO', 'CCCCCCCO']]
    for mol_id, score in zip(ids[:3], [7, 5, 4]):
        repo.set_docking_result(mol_id, {'docking_score': sign * score})
    repo.set_docking_result(ids[3], None, 'failed')
    with connect(repo.path) as conn:
        conn.execute("UPDATE agent_actions SET transformation_path_json=? WHERE final_mol_id=?",
                     (json.dumps([{'operation': 'link', 'second_source_id': 'seed-02'}]), ids[4]))
    repo.set_docking_result(ids[4], {'docking_score': sign * 8})
    progress = repo.docking_progress(1, ids)
    assert progress['counts'] == dict(improved=2, unchanged=1, worsened=1, failed=1,
                                      pending=0, not_docked=0, uncomparable=0, beat_iteration_best=0)
    first = progress['candidates'][0]
    assert first['gain_over_parent'] == 2
    assert first['beat_best_before_iteration'] is False
    assert first['gain_over_best_before_iteration'] == -3
    assert progress['best_generated_raw_docking_score'] == sign * 8
    assert progress['best_seed_raw_docking_score'] == sign * 10
    subset = repo.docking_progress(1, [ids[0]])
    assert subset['total_candidates'] == 1 and subset['counts']['improved'] == 1
    assert subset['counts']['failed'] == 0
    link = progress['candidates'][-1]
    assert link['gain_over_parent'] == 3
    assert link['gain_over_better_link_source'] == -2
    assert link['best_link_source_raw_score'] == sign * 10
    # The denominator is fixed before the iteration, even as a new incumbent appears.
    with connect(repo.path) as conn:
        conn.execute('UPDATE mols SET docking_score=? WHERE id=?', (sign * 11, ids[4]))
    updated = repo.docking_progress(1, ids)
    assert updated['counts']['beat_iteration_best'] == 1
    assert updated['candidates'][-1]['gain_over_best_before_iteration'] == 1
    assert updated['candidates'][-1]['gain_over_better_link_source'] == 1
    assert updated['iteration_best_raw_score_before'] == sign * 10


def test_docking_returns_authoritative_batch_summary_and_retry(repo):
    add_seed(repo)
    repo.start_iteration()
    mol_id = add_candidate(repo, 1, 'CCCO')
    result = dock_pending(repo, 1, 1, 'qvina', FakeDockingAdapter())
    assert result['progress'] == repo.docking_progress(1, [mol_id])
    retry = dock_pending(repo, 1, 1, 'qvina', FakeDockingAdapter())
    assert retry['progress']['scope'] == 'iteration'
    assert retry['progress']['total_candidates'] == 1


def test_seed_summary_has_no_fabricated_parent_comparisons(repo):
    add_seed(repo)
    result = repo.docking_progress(0)
    assert result['best_generated_raw_docking_score'] is None
    assert result['best_seed_raw_docking_score'] == -5
    assert result['counts']['uncomparable'] == 1
    assert result['candidates'][0]['gain_over_parent'] is None
    assert result['candidates'][0]['beat_best_before_iteration'] is None


def test_pending_and_truncation_are_derived_from_records(repo):
    with connect(repo.path) as conn:
        conn.execute('UPDATE run_metadata SET max_dock_batch=50,max_successful_dockings=50')
        conn.execute('UPDATE run_metadata SET property_limits_json=?',
                     (json.dumps(dict(mw=1000, rtb=50, logp=50, tpsa=500)),))
    add_seed(repo)
    repo.start_iteration()
    for size in range(3, 25):
        add_candidate(repo, 1, 'C' * size + 'O')
    result = repo.docking_progress(1)
    assert result['counts']['pending'] == 22
    assert result['total_candidates'] == 22
    assert len(result['candidates']) == 20
    assert result['candidates_truncated'] is True
    assert not repo.docking_progress(1, [])['candidates']
