import hashlib
import json

import pytest

from crem_agent.cli import _rollover_context_tokens, _session_rollover_every, build_parser
from crem_agent.errors import (AgentSessionAuthenticationError, ConfigurationError,
                               SessionRolloverRequiredError, StateError)
from crem_agent.schema import connect, migrate
from crem_agent.service import AgentService
from crem_agent.tool_api import dispatch_tool, validate_tool_params
from crem_agent.util import utcnow
from conftest import add_candidate, add_seed, issue_candidate_token


SESSION_1 = "session-00000001"
SESSION_2 = "session-00000002"


@pytest.fixture(autouse=True)
def _enable_rollover_for_rollover_tests(run_db):
    """These lifecycle cases exercise an explicitly enabled rollover policy."""
    with connect(run_db) as conn:
        conn.execute("UPDATE run_metadata SET session_rollover_every=1")


def _state(**extra):
    return {
        "current_strategy": {"approach": "test focused growth"},
        "next_step_priorities": ["inspect the best new pose"],
        "important_evidence": [{"mol_id": "candidate-1", "finding": "improved score"}],
        **extra,
    }


def _register(service, session_id=SESSION_1, session_token=None):
    if service.metadata["agent_model"] is None:
        with connect(service.db_path) as conn:
            conn.execute("UPDATE run_metadata SET agent_model='test-model'")
        service.metadata["agent_model"] = "test-model"
    return service.register_provider_session(
        session_id, service.metadata["agent_provider"], service.metadata["agent_model"],
        session_token,
    )


def test_provider_session_capability_rotates_and_invalidates_retired_process(
        run_db, repo):
    token_a = "a" * 43
    token_b = "b" * 43
    iteration = repo.start_iteration()["iteration_id"]
    service = AgentService(run_db)
    _register(service, SESSION_1, token_a)

    assert service.authorize_agent_session(token_a) == SESSION_1
    with pytest.raises(AgentSessionAuthenticationError):
        service.authorize_agent_session("x" * 43)

    service.finish_iteration(
        iteration, observation="observed", conclusion="complete",
        ranking_method={}, state=_state(),
    )
    # A fresh service instance represents process/job restart: it reads the
    # persisted lifecycle state and must not revive the retired capability.
    service = AgentService(run_db)
    with pytest.raises(SessionRolloverRequiredError):
        service.authorize_agent_session(token_a)
    assert service.authorize_agent_session(
        token_a, allow_latest_retired=True
    ) == SESSION_1

    _register(service, SESSION_2, token_b)
    assert service.authorize_agent_session(token_b) == SESSION_2
    with pytest.raises(AgentSessionAuthenticationError):
        service.authorize_agent_session(token_a, allow_latest_retired=True)

    with connect(run_db, readonly=True) as conn:
        stored = dict(conn.execute(
            "SELECT session_id,session_token_sha256 FROM agent_provider_sessions"
        ))
    assert stored == {
        SESSION_1: hashlib.sha256(token_a.encode()).hexdigest(),
        SESSION_2: hashlib.sha256(token_b.encode()).hexdigest(),
    }
    assert token_a not in json.dumps(service.inspect_run_state())
    assert token_b not in json.dumps(service.inspect_run_state())


def test_claude_tool_surface_is_authoritative_for_an_active_session(run_db):
    with connect(run_db) as conn:
        conn.execute(
            "UPDATE run_metadata SET agent_provider='claude',agent_model='sonnet'"
        )
    service = AgentService(run_db)
    registered = service.register_provider_session(
        SESSION_1, "claude", "sonnet", "a" * 43, "Bash,Read,Write"
    )
    assert registered["tool_surface"] == "Bash,Read,Write"
    assert service.inspect_run_state()["active_provider_session"]["tool_surface"] == (
        "Bash,Read,Write"
    )
    assert service.list_provider_sessions()["sessions"][0]["tool_surface"] == (
        "Bash,Read,Write"
    )
    with pytest.raises(StateError, match="tool surface conflicts"):
        service.register_provider_session(
            SESSION_1, "claude", "sonnet", "b" * 43, "default"
        )


def test_finish_iteration_atomically_retires_session_and_builds_handoff(run_db, repo):
    iteration = repo.start_iteration()["iteration_id"]
    service = AgentService(run_db)
    _register(service)

    result = service.finish_iteration(
        iteration, observation="observed", conclusion="complete",
        ranking_method={"method": "score"}, state=_state(),
    )

    assert result["session_rollover_required"] is True
    handoff = service.get_current_handoff()
    assert handoff["completed_iteration"] == iteration
    assert handoff["retired_session_id"] == SESSION_1
    assert handoff["handoff"]["current_strategy"] == _state()["current_strategy"]
    serialized = json.dumps(
        handoff["handoff"], sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    assert hashlib.sha256(serialized.encode()).hexdigest() == handoff["handoff_sha256"]
    assert len(serialized.encode()) <= 64 * 1024
    inspected = service.inspect_run_state()
    assert inspected["current_handoff"] == {
        "available": True,
        "completed_iteration": iteration,
        "handoff_sha256": handoff["handoff_sha256"],
    }
    assert "handoff" not in inspected["current_handoff"]
    assert "current_strategy" not in json.dumps(inspected)
    assert "test focused growth" not in json.dumps(inspected)
    with connect(run_db, readonly=True) as conn:
        session = conn.execute(
            "SELECT status,end_iteration FROM agent_provider_sessions WHERE session_id=?",
            (SESSION_1,),
        ).fetchone()
        snapshot = conn.execute(
            "SELECT COUNT(*) FROM agent_state_snapshots WHERE iteration_id=?", (iteration,)
        ).fetchone()[0]
    assert tuple(session) == ("RETIRED", iteration)
    assert snapshot == 1


def test_default_policy_keeps_the_provider_session_active(run_db, repo):
    with connect(run_db) as conn:
        conn.execute("UPDATE run_metadata SET session_rollover_every=0")
    iteration = repo.start_iteration()["iteration_id"]
    service = AgentService(run_db)
    _register(service)

    result = service.finish_iteration(
        iteration, observation="observed", conclusion="complete",
        ranking_method={}, state=_state(),
    )

    assert result["session_rollover_required"] is False
    assert service.get_current_handoff() is None
    assert service.list_provider_sessions()["sessions"][0]["status"] == "ACTIVE"


def test_rollover_failure_rolls_back_iteration_snapshot_and_session(run_db, repo, monkeypatch):
    add_seed(repo)
    iteration = repo.start_iteration()["iteration_id"]
    candidate_token = issue_candidate_token(
        repo, parent="seed-01", source_mol_ids=["seed-01"],
        path=[{"operation": "grow", "product_smiles": "CCN"}], final_smiles="CCN",
        iteration=iteration,
    )
    service = AgentService(run_db)
    _register(service)
    monkeypatch.setattr(
        service, "_build_iteration_handoff",
        lambda *_args: (_ for _ in ()).throw(StateError("handoff failed")),
    )

    with pytest.raises(StateError, match="handoff failed"):
        service.finish_iteration(
            iteration, observation="observed", conclusion="complete",
            ranking_method={}, state=_state(),
        )

    with connect(run_db, readonly=True) as conn:
        status = conn.execute(
            "SELECT status FROM agent_iterations WHERE iteration_id=?", (iteration,)
        ).fetchone()[0]
        snapshots = conn.execute("SELECT COUNT(*) FROM agent_state_snapshots").fetchone()[0]
        session = conn.execute(
            "SELECT status FROM agent_provider_sessions WHERE session_id=?", (SESSION_1,)
        ).fetchone()[0]
        candidate = conn.execute(
            "SELECT status,expired_at FROM agent_candidate_tokens WHERE token=?",
            (candidate_token,),
        ).fetchone()
    assert (status, snapshots, session) == ("STARTED", 0, "ACTIVE")
    assert tuple(candidate) == ("READY", None)


def test_rollover_is_idempotent_and_completed_state_cannot_be_rewritten(run_db, repo):
    iteration = repo.start_iteration()["iteration_id"]
    service = AgentService(run_db)
    _register(service)
    payload = dict(
        iteration=iteration, observation="observed", conclusion="complete",
        ranking_method={}, state=_state(),
    )

    first = service.finish_iteration(**payload)
    repeated = service.finish_iteration(**payload)

    assert repeated["already_finished"] is True
    assert repeated["handoff_sha256"] == first["handoff_sha256"]
    with connect(run_db, readonly=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM agent_session_rollovers").fetchone()[0] == 1
    with pytest.raises(StateError, match="cannot be rewritten"):
        service.finish_iteration(**{**payload, "conclusion": "different"})


def test_next_iteration_requires_fresh_registered_session(run_db, repo):
    add_seed(repo)
    with connect(run_db) as conn:
        conn.execute("UPDATE run_metadata SET n_seeds=1")
    iteration = repo.start_iteration()["iteration_id"]
    service = AgentService(run_db)
    _register(service)
    service.finish_iteration(
        iteration, observation="observed", conclusion="complete",
        ranking_method={}, state=_state(),
    )

    with pytest.raises(SessionRolloverRequiredError):
        service.start_iteration()
    _register(service, SESSION_2)
    assert service.start_iteration()["iteration_id"] == iteration + 1


@pytest.mark.parametrize("every,expected", [(1, True), (2, False), (5, False), (0, False)])
def test_rollover_policy_boundaries(run_db, repo, every, expected):
    with connect(run_db) as conn:
        conn.execute("UPDATE run_metadata SET session_rollover_every=?", (every,))
    iteration = repo.start_iteration()["iteration_id"]
    service = AgentService(run_db)
    _register(service)

    result = service.finish_iteration(
        iteration, observation="observed", conclusion="complete",
        ranking_method={}, state=_state(),
    )

    assert result["session_rollover_required"] is expected


def test_rollover_every_two_iterations_occurs_on_second_boundary(run_db, repo):
    with connect(run_db) as conn:
        conn.execute("UPDATE run_metadata SET session_rollover_every=2")
    service = AgentService(run_db)
    _register(service)
    first = repo.start_iteration()["iteration_id"]
    assert service.finish_iteration(
        first, observation="one", conclusion="one", ranking_method={}, state=_state()
    )["session_rollover_required"] is False
    second = repo.start_iteration()["iteration_id"]
    assert service.finish_iteration(
        second, observation="two", conclusion="two", ranking_method={}, state=_state()
    )["session_rollover_required"] is True


def test_no_rollover_when_budget_is_exhausted(run_db, repo):
    add_seed(repo)
    iteration = repo.start_iteration()["iteration_id"]
    with connect(run_db) as conn:
        conn.execute("UPDATE run_metadata SET max_successful_dockings=1")
        conn.execute(
            """INSERT INTO mols(id,smi,iteration,parent_id,docking_score,docking_status)
               VALUES ('candidate-01','CCN',?,'seed-01',-6.0,'SUCCESS')""",
            (iteration,),
        )
    service = AgentService(run_db)
    _register(service)

    result = service.finish_iteration(
        iteration, observation="observed", conclusion="complete",
        ranking_method={}, state=_state(),
    )

    assert result["session_rollover_required"] is False
    assert service.inspect_run_state()["active_provider_session"]["session_id"] == SESSION_1


def test_terminal_run_marks_active_provider_session_terminal(run_db):
    service = AgentService(run_db)
    _register(service)

    service.stop_run("NO_VALID_ACTIONS", "fixture terminal condition")

    with connect(run_db, readonly=True) as conn:
        session = conn.execute(
            "SELECT status,retirement_reason FROM agent_provider_sessions WHERE session_id=?",
            (SESSION_1,),
        ).fetchone()
        assert tuple(session) == ("TERMINAL", "RUN_TERMINAL")


def test_pending_docking_prevents_completion_and_rollover(run_db, repo):
    add_seed(repo)
    iteration = repo.start_iteration()["iteration_id"]
    add_candidate(repo, iteration, "CCN")
    service = AgentService(run_db)
    _register(service)

    with pytest.raises(StateError, match="PENDING"):
        service.finish_iteration(
            iteration, observation="observed", conclusion="complete",
            ranking_method={}, state=_state(),
        )

    with connect(run_db, readonly=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM agent_session_rollovers").fetchone()[0] == 0
        assert conn.execute(
            "SELECT status FROM agent_provider_sessions WHERE session_id=?", (SESSION_1,)
        ).fetchone()[0] == "ACTIVE"


def test_rollover_helper_requires_authoritative_snapshot(run_db, repo):
    iteration = repo.start_iteration()["iteration_id"]
    service = AgentService(run_db)
    _register(service)

    with connect(run_db) as conn:
        conn.execute("BEGIN IMMEDIATE")
        with pytest.raises(StateError, match="authoritative state snapshot"):
            service._create_rollover_if_due(conn, iteration, _state(), 0)
        conn.rollback()


def test_handoff_contains_only_top_twenty_molecules(run_db, repo):
    add_seed(repo)
    iteration = repo.start_iteration()["iteration_id"]
    with connect(run_db) as conn:
        conn.execute("UPDATE run_metadata SET max_successful_dockings=50")
        conn.executemany(
            """INSERT INTO mols(id,smi,iteration,parent_id,docking_score,docking_status)
               VALUES (?,?,?,?,?,'SUCCESS')""",
            [
                (f"candidate-{index:02d}", f"fixture-smiles-{index:02d}", iteration,
                 "seed-01", -float(index))
                for index in range(25)
            ],
        )
    service = AgentService(run_db)
    _register(service)
    service.finish_iteration(
        iteration, observation="observed", conclusion="complete",
        ranking_method={}, state=_state(),
    )

    best = service.get_current_handoff()["handoff"]["best_molecules"]
    assert len(best) == 20
    assert [row["mol_id"] for row in best[:2]] == ["candidate-24", "candidate-23"]


def test_handoff_diversity_uses_same_canonical_tie_breaker_as_top_status(run_db, repo):
    add_seed(repo)
    iteration = repo.start_iteration()["iteration_id"]
    with connect(run_db) as conn:
        conn.execute("UPDATE run_metadata SET top_n=1,min_top_scaffolds=1")
        conn.executemany(
            """INSERT INTO mols(id,smi,iteration,parent_id,docking_score,docking_status,scaffold)
               VALUES (?,?,?,?,?,'SUCCESS',?)""",
            [
                ("a-ring", "c1ccccc1", iteration, "seed-01", -7.0, "c1ccccc1"),
                ("z-ringless", "CCCC", iteration, "seed-01", -7.0, ""),
            ],
        )
    service = AgentService(run_db)
    _register(service)
    service.finish_iteration(
        iteration, observation="observed", conclusion="complete",
        ranking_method={}, state=_state(),
    )

    handoff = service.get_current_handoff()["handoff"]["diversity_status"]
    top = service.top_status()
    assert handoff["distinct_scaffolds"] == top["current_distinct_scaffolds"] == 0
    assert handoff["ringless_count"] == top["current_ringless_count"] == 1


def test_handoff_rejects_oversized_strategy_without_partial_commit(run_db, repo):
    iteration = repo.start_iteration()["iteration_id"]
    service = AgentService(run_db)
    _register(service)
    huge = {f"item-{index:02d}": "x" * 2000 for index in range(20)}

    with pytest.raises(ConfigurationError, match="exceeds 8 KiB"):
        service.finish_iteration(
            iteration, observation="observed", conclusion="complete",
            ranking_method={}, state=_state(current_strategy=huge),
        )

    with connect(run_db, readonly=True) as conn:
        assert conn.execute(
            "SELECT status FROM agent_iterations WHERE iteration_id=?", (iteration,)
        ).fetchone()[0] == "STARTED"


def test_handoff_redacts_credentials_and_host_paths(run_db, repo):
    iteration = repo.start_iteration()["iteration_id"]
    service = AgentService(run_db)
    _register(service)
    service.finish_iteration(
        iteration, observation="observed", conclusion="complete", ranking_method={},
        state=_state(current_strategy={
            "source": "/home/user/private/result.sdf",
            "api_token": "secret-value",
            "refreshToken": "refresh-secret",
            "note": "password=visible /tmp/private.txt",
            "authorization_note": "Bearer provider-secret-value",
            "cookie_note": "Cookie: session=synthetic-cookie-123456",
            "management_note": "management_token=synthetic-management-123456",
            "logical": "/workspace/inputs/protein.pdb",
        }),
    )

    serialized = json.dumps(service.get_current_handoff()["handoff"])
    with connect(run_db, readonly=True) as conn:
        snapshot = conn.execute(
            "SELECT state_json FROM agent_state_snapshots WHERE iteration_id=?", (iteration,)
        ).fetchone()[0]
    assert "/home/user" not in serialized and "/tmp/private.txt" not in serialized
    for value in ("secret-value", "password=visible", "refresh-secret",
                  "provider-secret-value", "synthetic-cookie-123456",
                  "synthetic-management-123456"):
        assert value not in serialized and value not in snapshot
    assert "/workspace/inputs/protein.pdb" in serialized


def test_isolated_finish_requires_compact_strategy_fields():
    params = {
        "iteration": 1, "observation": "x", "conclusion": "y",
        "ranking_method": {}, "state": {},
    }
    with pytest.raises(ConfigurationError, match="missing required fields"):
        validate_tool_params("finish_iteration", params, isolated=True)
    validate_tool_params(
        "finish_iteration", {**params, "state": _state()}, isolated=True
    )


def test_get_current_handoff_is_read_only_tool(run_db):
    assert dispatch_tool(AgentService(run_db), "get_current_handoff", {}) is None


def test_get_current_handoff_rejects_corrupt_persistent_payload(run_db, repo):
    iteration = repo.start_iteration()["iteration_id"]
    service = AgentService(run_db)
    _register(service)
    service.finish_iteration(
        iteration, observation="observed", conclusion="complete",
        ranking_method={}, state=_state(),
    )
    with connect(run_db) as conn:
        conn.execute("UPDATE agent_session_rollovers SET handoff_json='{}'")

    with pytest.raises(StateError, match="hash is invalid"):
        service.get_current_handoff()


def test_fresh_schema_disables_iteration_rollover_by_default(tmp_path):
    db = tmp_path / "fresh.sqlite"
    migrate(db, utcnow())
    with connect(db, readonly=True) as conn:
        column = next(row for row in conn.execute("PRAGMA table_info(run_metadata)")
                      if row["name"] == "session_rollover_every")
    assert column["dflt_value"] == "0"


def test_session_rollover_cli_defaults_and_overrides():
    parser = build_parser()
    common = [
        "isolated-run", "--run", "test", "--workspace-root", "/tmp/work",
        "--crem-db", "/tmp/v2.db", "--model", "test-model",
    ]
    for provider in ("codex", "claude", "local"):
        args = parser.parse_args([*common, "--agent", provider])
        assert _session_rollover_every(args, provider) == 0
        assert args.rollover_provider_requests == 0
        assert _rollover_context_tokens(args) == 0
    assert _session_rollover_every(parser.parse_args([*common, "--agent", "local"]), "local") == 0
    assert parser.parse_args([*common, "--session-rollover-every", "5"]).session_rollover_every == 5
    assert parser.parse_args([*common, "--no-session-rollover"]).session_rollover_every == 0
    args = parser.parse_args([
        *common, "--session-rollover-every", "2",
        "--rollover-context-size", "64000", "--rollover-provider-requests", "20",
    ])
    assert _session_rollover_every(args, "codex") == 2
    assert _rollover_context_tokens(args) == 64_000
    assert args.rollover_provider_requests == 20


@pytest.mark.parametrize("provider,model", [
    ("codex", "gpt-test"), ("claude", "sonnet"), ("local", "qwen-test"),
])
def test_provider_session_lifecycle_is_provider_independent(run_db, repo, provider, model):
    with connect(run_db) as conn:
        conn.execute(
            "UPDATE run_metadata SET agent_provider=?,agent_model=?", (provider, model)
        )
    iteration = repo.start_iteration()["iteration_id"]
    service = AgentService(run_db)
    service.register_provider_session(SESSION_1, provider, model)

    result = service.finish_iteration(
        iteration, observation="observed", conclusion="complete",
        ranking_method={}, state=_state(),
    )

    assert result["session_rollover_required"] is True
    assert service.get_current_handoff()["provider"] == provider
