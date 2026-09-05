import sqlite3

import pytest

from crem_agent.errors import ChemistryError, DuplicateMoleculeError, InvalidArgumentsError
from crem_agent.repository import REJECTION_REASONS
from crem_agent.schema import connect, migrate
from crem_agent.service import AgentService
from crem_agent.tool_api import dispatch_tool
from crem_agent.util import utcnow
from conftest import add_seed


def _fake_product(product):
    def apply_path(initial_smiles, steps, source_smiles):
        return [{**steps[-1], "operation": steps[-1]["operation"], "radius": 3,
                 "fragment_id": steps[-1].get("fragment_row_id", 1),
                 "fragment_smiles": "C[*:1]", "frequency": 1, "parameters": {},
                 "product_smiles": product, "enumerated_products": 1,
                 "site": {"replace_ids": None, "replace_ids_2": None}}]
    return apply_path


def _start(run_db, repo, monkeypatch, product="CCC"):
    add_seed(repo)
    repo.start_iteration()
    service = AgentService(run_db)
    monkeypatch.setattr(service.crem, "apply_path", _fake_product(product))
    return service


def _token(service, fragment):
    return service.apply_path(
        primary_parent_id="seed-01",
        steps=[{"operation": "grow", "radius": 3, "fragment_row_id": fragment}],
    )


def _counts(path):
    with connect(path, readonly=True) as conn:
        row = conn.execute(
            "SELECT duplicate_count,number_physchem_failed FROM agent_iterations WHERE iteration_id=1"
        ).fetchone()
        events = conn.execute("SELECT COUNT(*) FROM agent_rejections").fetchone()[0]
    return tuple(row), events


@pytest.mark.parametrize("reason", REJECTION_REASONS)
def test_every_supported_rejection_reason_is_accepted(run_db, repo, reason):
    add_seed(repo)
    repo.start_iteration()

    rejection_id = repo.record_rejection_event(1, reason, {})

    assert isinstance(rejection_id, int)


@pytest.mark.parametrize("reason", ["STEREOCHEMISTRY_FAILED", None, 7, True])
def test_invalid_rejection_reason_is_rejected_before_write_transaction(
    run_db, repo, reason, monkeypatch,
):
    def unexpected_connect(*_args, **_kwargs):
        raise AssertionError("invalid reason reached the database")

    monkeypatch.setattr("crem_agent.repository.connect", unexpected_connect)
    with pytest.raises(InvalidArgumentsError, match="reason must be one of DUPLICATE"):
        repo.record_rejection_event(1, reason, {})


def test_invalid_rejection_reason_returns_typed_tool_error_without_writes(run_db, repo):
    add_seed(repo)
    repo.start_iteration()

    with pytest.raises(InvalidArgumentsError, match="CREM_OPERATION_FAILED"):
        dispatch_tool(AgentService(run_db), "record_rejection", {
            "iteration": 1,
            "reason": "STEREOCHEMISTRY_FAILED",
            "details": {},
        })

    assert _counts(run_db) == ((0, 0), 0)


def test_invalid_reason_makes_rejection_batch_atomic(run_db, repo):
    add_seed(repo)
    repo.start_iteration()
    events = [
        {"iteration": 1, "reason": "OTHER", "details": {}},
        {"iteration": 1, "reason": "UNSUPPORTED", "details": {}},
    ]

    with pytest.raises(InvalidArgumentsError):
        repo.record_rejection_events(events)

    assert _counts(run_db) == ((0, 0), 0)


def test_duplicate_discovered_directly_during_submission_is_counted_once(run_db, repo, monkeypatch):
    service = _start(run_db, repo, monkeypatch)
    first = _token(service, 1)
    service.submit_for_docking(
        iteration=1, hypothesis_id=None, candidate_token=first["candidate_token"],
        rationale="first", expected_effect="test",
    )
    duplicate = _token(service, 2)

    for _ in range(2):
        with pytest.raises(DuplicateMoleculeError):
            service.submit_for_docking(
                iteration=1, hypothesis_id=None, candidate_token=duplicate["candidate_token"],
                rationale="duplicate", expected_effect="none",
            )

    assert _counts(run_db) == ((1, 0), 1)


def test_helper_then_submission_share_candidate_token_event(run_db, repo, monkeypatch):
    service = _start(run_db, repo, monkeypatch)
    first = _token(service, 1)
    service.submit_for_docking(
        iteration=1, hypothesis_id=None, candidate_token=first["candidate_token"],
        rationale="first", expected_effect="test",
    )
    duplicate = _token(service, 2)
    context = {"candidate_token": duplicate["candidate_token"], "event_key": "same-attempt"}

    dispatch_tool(service, "deduplicate_candidates", {
        "smiles": ["CCC"], "iteration": 1, "rejection_contexts": [context],
    })
    with pytest.raises(DuplicateMoleculeError):
        service.submit_for_docking(
            iteration=1, hypothesis_id=None, candidate_token=duplicate["candidate_token"],
            event_key="same-attempt", rationale="duplicate", expected_effect="none",
        )

    assert _counts(run_db) == ((1, 0), 1)


def test_same_smiles_distinct_explicit_attempts_and_hypothesis_paths_count_separately(run_db, repo):
    add_seed(repo)
    repo.start_iteration()
    first_hypothesis = repo.record_hypothesis(1, "first", "effect", {})
    second_hypothesis = repo.record_hypothesis(1, "second", "effect", {})

    first = repo.record_rejection_event(1, "DUPLICATE", {}, "CCC", event_key="attempt-a")
    assert repo.record_rejection_event(1, "DUPLICATE", {}, "CCC", event_key="attempt-a") == first
    repo.record_rejection_event(1, "DUPLICATE", {}, "CCC", event_key="attempt-b")
    repo.record_rejection_event(
        1, "DUPLICATE", {}, "CCN", first_hypothesis, path=[{"fragment_id": 1}],
    )
    repo.record_rejection_event(
        1, "DUPLICATE", {}, "CCN", second_hypothesis, path=[{"fragment_id": 2}],
    )

    assert _counts(run_db) == ((4, 0), 4)


def test_direct_final_physchem_failure_is_idempotent_across_restart(run_db, repo, monkeypatch):
    service = _start(run_db, repo, monkeypatch, product="C" * 40)
    candidate = _token(service, 1)

    with pytest.raises(ChemistryError, match="physicochemical"):
        service.submit_for_docking(
            iteration=1, hypothesis_id=None, candidate_token=candidate["candidate_token"],
            rationale="too large", expected_effect="none",
        )
    resumed = AgentService(run_db)
    monkeypatch.setattr(resumed.crem, "apply_path", _fake_product("C" * 40))
    with pytest.raises(ChemistryError, match="physicochemical"):
        resumed.submit_for_docking(
            iteration=1, hypothesis_id=None, candidate_token=candidate["candidate_token"],
            rationale="retry", expected_effect="none",
        )

    assert _counts(run_db) == ((0, 1), 1)


def test_filter_helper_records_physchem_events_idempotently(run_db, repo, monkeypatch):
    service = _start(run_db, repo, monkeypatch, product="C" * 40)
    candidate = _token(service, 1)
    params = {
        "smiles": ["C" * 40], "iteration": 1,
        "rejection_contexts": [{"candidate_token": candidate["candidate_token"]}],
    }

    first = dispatch_tool(service, "filter_candidates", params)
    repeated = dispatch_tool(service, "filter_candidates", params)

    assert not first[0]["accepted"] and repeated == first
    assert _counts(run_db) == ((0, 1), 1)


def test_migration_backfills_legacy_events_and_reconciles_counters(run_db, repo):
    add_seed(repo)
    repo.start_iteration()
    with connect(run_db) as conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """CREATE TABLE legacy_rejections (
               rejection_id INTEGER PRIMARY KEY AUTOINCREMENT,
               iteration_id INTEGER NOT NULL REFERENCES agent_iterations(iteration_id),
               hypothesis_id INTEGER REFERENCES agent_hypotheses(hypothesis_id),
               candidate_smiles TEXT, reason TEXT NOT NULL, details_json TEXT NOT NULL,
               created_at TEXT NOT NULL)"""
        )
        conn.execute(
            """INSERT INTO legacy_rejections(iteration_id,candidate_smiles,reason,details_json,created_at)
               VALUES (1,'CCC','DUPLICATE','{}','old'),
                      (1,'CCCC','PHYSICOCHEM_FILTER','{}','old')"""
        )
        conn.execute("DROP TABLE agent_rejections")
        conn.execute("ALTER TABLE legacy_rejections RENAME TO agent_rejections")
        conn.execute("UPDATE agent_iterations SET duplicate_count=0,number_physchem_failed=0")
        conn.execute("DELETE FROM schema_migrations WHERE version=11")
        conn.commit()

    migrate(run_db, utcnow())

    with connect(run_db, readonly=True) as conn:
        rows = conn.execute(
            "SELECT event_id,event_context_json FROM agent_rejections ORDER BY rejection_id"
        ).fetchall()
        counts = conn.execute(
            "SELECT duplicate_count,number_physchem_failed FROM agent_iterations WHERE iteration_id=1"
        ).fetchone()
    assert len({row["event_id"] for row in rows}) == 2
    assert all("legacy_rejection_id" in row["event_context_json"] for row in rows)
    assert tuple(counts) == (1, 1)
    with connect(run_db) as conn, pytest.raises(sqlite3.IntegrityError, match="event_id is required"):
        conn.execute(
            """INSERT INTO agent_rejections(iteration_id,candidate_smiles,reason,details_json,created_at)
               VALUES (1,'CCN','DUPLICATE','{}','new')"""
        )
