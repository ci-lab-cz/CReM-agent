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


def test_docking_omits_progress_and_preserves_invocation_accounting(repo, monkeypatch):
    add_seed(repo)
    repo.start_iteration()
    mol_id = add_candidate(repo, 1, 'CCCO')
    monkeypatch.setattr(repo, 'docking_progress', lambda *args: pytest.fail('automatic progress was computed'))
    result = dock_pending(repo, 1, 1, 'qvina', FakeDockingAdapter())
    assert 'progress' not in result
    assert result['invocation'] == dict(selected=1, newly_completed_successful=1, newly_completed_failed=0, still_pending=0)
    retry = dock_pending(repo, 1, 1, 'qvina', FakeDockingAdapter())
    assert 'progress' not in retry
    assert retry['invocation'] == dict(selected=0, newly_completed_successful=0, newly_completed_failed=0, still_pending=0)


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


def test_seed_docking_and_completed_seed_retry_omit_progress(repo, monkeypatch):
    from crem_agent.service import AgentService
    with connect(repo.path) as conn:
        conn.execute('UPDATE run_metadata SET n_seeds=1')
    add_seed(repo, score=None)
    service = AgentService(repo.path)
    monkeypatch.setattr(service.repo, 'docking_progress', lambda *args: pytest.fail('automatic progress was computed'))
    result = service.dock_seeds(fake=True)
    assert 'progress' not in result and result['invocation']['newly_completed_successful'] == 1
    retry = service.dock_seeds(fake=True)
    assert 'progress' not in retry and retry['already_complete']
    assert retry['invocation']['selected'] == 0


def test_manifest_does_not_advertise_automatic_progress():
    from crem_agent.autonomous import _tool_manifest
    note = _tool_manifest()['tools']['dock_pending']['notes']
    assert 'progress separates' not in note
    assert 'DockingBackendError' in note and 'incident ID' in note


def test_invocation_accounting_keeps_failures_and_pending_retries_separate(repo, monkeypatch):
    with connect(repo.path) as conn:
        conn.execute('UPDATE run_metadata SET max_dock_batch=3')
    add_seed(repo)
    repo.start_iteration()
    ids = [add_candidate(repo, 1, smi) for smi in ('CCCO', 'CCCCO', 'CCCCCO')]
    monkeypatch.setattr(repo, 'docking_progress', lambda *args: pytest.fail('automatic progress was computed'))
    first = dock_pending(repo, 1, 1, 'qvina', FakeDockingAdapter(
        failures={ids[1]}, transient_failures={ids[2]}))
    assert 'progress' not in first
    assert first['invocation'] == dict(selected=3, newly_completed_successful=1,
                                      newly_completed_failed=1, still_pending=1)
    retry = dock_pending(repo, 1, 1, 'qvina', FakeDockingAdapter())
    assert 'progress' not in retry
    assert retry['invocation'] == dict(selected=1, newly_completed_successful=1,
                                      newly_completed_failed=0, still_pending=0)
    assert repo.generated_success_count() == 2
