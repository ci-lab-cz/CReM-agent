from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from crem_agent.errors import ConfigurationError
from crem_agent.schema import connect
from crem_agent.service import AgentService
from conftest import add_seed


def _candidate(smiles, reason):
    return {"candidate_smiles": smiles, "reason": reason}


def _start_iteration(repo):
    add_seed(repo)
    return repo.start_iteration()["iteration_id"]


def _counts(path, iteration):
    with connect(path, readonly=True) as conn:
        stored = conn.execute(
            "SELECT COUNT(*) FROM agent_candidate_shortlist WHERE iteration_id=?", (iteration,)
        ).fetchone()[0]
        reported = conn.execute(
            "SELECT number_shortlisted FROM agent_iterations WHERE iteration_id=?", (iteration,)
        ).fetchone()[0]
    return stored, reported


def test_shortlist_calls_incrementally_upsert_and_reconcile_count(run_db, repo):
    iteration = _start_iteration(repo)
    service = AgentService(run_db)

    assert service.record_shortlist(iteration, [
        _candidate("CCC", "first A"), _candidate("CCN", "first B"), _candidate("CCCl", "first C"),
    ]) == 3
    assert service.record_shortlist(iteration, [
        _candidate("CCN", "updated B"), _candidate("CCBr", "new D"),
    ]) == 4
    assert service.record_shortlist(iteration, [_candidate("CCN", "updated again")]) == 4
    assert service.record_shortlist(iteration, []) == 4
    assert _counts(run_db, iteration) == (4, 4)
    with connect(run_db, readonly=True) as conn:
        reason = conn.execute(
            "SELECT reason FROM agent_candidate_shortlist WHERE iteration_id=? AND candidate_smiles='CCN'",
            (iteration,),
        ).fetchone()[0]
    assert reason == "updated again"


def test_shortlist_limit_uses_total_unique_rows_and_rolls_back_call(run_db, repo):
    iteration = _start_iteration(repo)
    with connect(run_db) as conn:
        conn.execute("UPDATE run_metadata SET store_shortlist=2 WHERE id=1")
    service = AgentService(run_db)
    assert service.record_shortlist(iteration, [_candidate("CCC", "original")]) == 1

    with pytest.raises(ConfigurationError, match="configured maximum 2"):
        service.record_shortlist(iteration, [
            _candidate("CCC", "must roll back"),
            _candidate("CCN", "new B"),
            _candidate("CCCl", "new C"),
        ])

    assert _counts(run_db, iteration) == (1, 1)
    with connect(run_db, readonly=True) as conn:
        reason = conn.execute("SELECT reason FROM agent_candidate_shortlist").fetchone()[0]
    assert reason == "original"


def test_shortlist_retry_after_restart_uses_persisted_total(run_db, repo):
    iteration = _start_iteration(repo)
    assert AgentService(run_db).record_shortlist(iteration, [_candidate("CCC", "before restart")]) == 1
    assert AgentService(run_db).record_shortlist(
        iteration, [_candidate("CCN", "after restart")]
    ) == 2
    assert _counts(run_db, iteration) == (2, 2)


def test_concurrent_shortlist_updates_cannot_exceed_total_limit(run_db, repo):
    iteration = _start_iteration(repo)
    with connect(run_db) as conn:
        conn.execute("UPDATE run_metadata SET store_shortlist=2 WHERE id=1")
    first = AgentService(run_db)
    second = AgentService(run_db)
    assert first.record_shortlist(iteration, [_candidate("CCC", "existing")]) == 1
    barrier = Barrier(2)

    def update(service, smiles):
        barrier.wait()
        try:
            return service.record_shortlist(iteration, [_candidate(smiles, "concurrent")])
        except ConfigurationError:
            return "limit"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(update, (first, second), ("CCN", "CCCl")))

    assert sorted(results, key=str) == [2, "limit"]
    assert _counts(run_db, iteration) == (2, 2)
