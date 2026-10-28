import pytest

from crem_agent.autonomous import _tool_manifest
from crem_agent.errors import ConfigurationError, StateError
from crem_agent.schema import connect
from crem_agent.service import AgentService, _history_cursor
from crem_agent.tool_api import MUTATING_TOOLS, dispatch_tool
from crem_agent.util import canonical_json
from conftest import add_seed, issue_candidate_token
from test_critical_guarantees import _fake_path


def _setup(run_db, repo):
    add_seed(repo)
    iteration = repo.start_iteration()["iteration_id"]
    return AgentService(run_db), iteration


def _scientific_rows(run_db):
    with connect(run_db, readonly=True) as conn:
        return {name: [tuple(row) for row in conn.execute("SELECT * FROM " + name)]
                for name in ("mols", "agent_candidate_tokens", "agent_actions", "agent_generation_events")}


def _ready(repo, iteration, smiles="CCCO"):
    return issue_candidate_token(repo, parent="seed-01", source_mol_ids=["seed-01"],
                                 path=[], final_smiles=smiles, iteration=iteration)


def test_lookup_is_authoritative_read_only_and_excludes_non_ready(run_db, repo):
    service, iteration = _setup(run_db, repo)
    ready = _ready(repo, iteration)
    for status in ("REJECTED", "EXPIRED"):
        token = _ready(repo, iteration)
        with connect(run_db) as conn:
            conn.execute("UPDATE agent_candidate_tokens SET status=? WHERE token=?", (status, token))
    with connect(run_db) as conn:
        conn.execute("UPDATE agent_candidate_tokens SET requested_steps_json=? WHERE token=?",
                     ('[{"api_key":"PRIVATE_CREDENTIAL","management_token":"PRIVATE_CAPABILITY"}]', ready))
    before = _scientific_rows(run_db)
    result = dispatch_tool(service, "list_ready_candidates", {"iteration": iteration})
    assert [item["candidate_token"] for item in result["candidates"]] == [ready]
    assert set(result["candidates"][0]) == {
        "candidate_token", "candidate_smiles", "primary_parent_mol_id", "status", "created_at"}
    assert "PRIVATE_CREDENTIAL" not in canonical_json(result)
    assert "PRIVATE_CAPABILITY" not in canonical_json(result)
    assert result["next_cursor"] is None and not result["has_more"]
    assert _scientific_rows(run_db) == before
    assert "list_ready_candidates" not in MUTATING_TOOLS
    manifest = _tool_manifest(filesystem_isolated=True)
    assert "list_ready_candidates" in manifest["tools"]
    assert "read-only" in manifest["tools"]["list_ready_candidates"]["notes"]


def test_keyset_pages_survive_consumption_and_are_scoped(run_db, repo):
    service, iteration = _setup(run_db, repo)
    expected = sorted(_ready(repo, iteration) for _ in range(25))
    first = service.list_ready_candidates(iteration=iteration)
    assert [item["candidate_token"] for item in first["candidates"]] == expected[:10]
    with connect(run_db) as conn:
        conn.execute("UPDATE agent_candidate_tokens SET status='EXPIRED' WHERE token=?", (expected[0],))
    page = service.list_ready_candidates(iteration=iteration, cursor=first["next_cursor"])
    assert [item["candidate_token"] for item in page["candidates"]] == expected[10:20]
    last = service.list_ready_candidates(iteration=iteration, cursor=page["next_cursor"])
    assert [item["candidate_token"] for item in last["candidates"]] == expected[20:]
    assert not last["has_more"]
    with pytest.raises(ConfigurationError, match="does not match this iteration"):
        service.list_ready_candidates(iteration=2, cursor=first["next_cursor"])


@pytest.mark.parametrize("params", [
    {"iteration": True}, {"iteration": 0}, {"iteration": "1"},
    {"iteration": 1, "limit": True}, {"iteration": 1, "limit": 0},
    {"iteration": 1, "limit": 21}, {"iteration": 1, "limit": -1},
    {"iteration": 1, "cursor": "invalid"}, {"iteration": 1, "cursor": []},
    {"iteration": 1, "cursor": _history_cursor("ready-candidates", {"iteration": 1, "after": ""})},
    {"iteration": 1, "cursor": _history_cursor("ready-candidates", {"iteration": True, "after": "a" * 64})},
])
def test_invalid_lookup_params_are_rejected(run_db, repo, params):
    service, _ = _setup(run_db, repo)
    with pytest.raises(ConfigurationError):
        dispatch_tool(service, "list_ready_candidates", params)


def test_closed_and_unknown_iterations_are_not_exposed(run_db, repo):
    service, iteration = _setup(run_db, repo)
    _ready(repo, iteration)
    with pytest.raises(StateError):
        service.list_ready_candidates(iteration=99)
    with connect(run_db) as conn:
        conn.execute("UPDATE agent_iterations SET status='COMPLETE' WHERE iteration_id=?", (iteration,))
    with pytest.raises(StateError):
        service.list_ready_candidates(iteration=iteration)


def test_byte_cap_pages_without_truncating_candidate_identifiers(run_db, repo):
    service, iteration = _setup(run_db, repo)
    expected = sorted(_ready(repo, iteration, "C" * 9000) for _ in range(3))
    cursor = None
    found = []
    while True:
        page = service.list_ready_candidates(iteration=iteration, cursor=cursor)
        assert len(canonical_json(page).encode()) <= 16 * 1024
        assert len(page["candidates"]) == 1
        found.extend(item["candidate_token"] for item in page["candidates"])
        if not page["has_more"]:
            break
        cursor = page["next_cursor"]
    assert found == expected
    with connect(run_db) as conn:
        conn.execute("UPDATE agent_candidate_tokens SET candidate_smiles=?", ("C" * 20_000,))
    with pytest.raises(ConfigurationError, match="response ceiling"):
        service.list_ready_candidates(iteration=iteration)



def test_restarted_service_recovers_original_token_without_regeneration(run_db, repo, monkeypatch):
    service, iteration = _setup(run_db, repo)
    monkeypatch.setattr(service.crem, "apply_path", _fake_path)
    applied = service.apply_path(primary_parent_id="seed-01", steps=[{
        "operation": "grow", "radius": 3, "fragment_row_id": 1,
    }])
    before = _scientific_rows(run_db)
    successor = AgentService(run_db)
    monkeypatch.setattr(successor.crem, "apply_path", lambda *_a, **_k: pytest.fail("lookup replayed chemistry"))
    page = dispatch_tool(successor, "list_ready_candidates", {"iteration": iteration})
    assert page["candidates"][0]["candidate_token"] == applied["candidate_token"]
    assert _scientific_rows(run_db) == before
    # Submission still performs the existing authoritative validation replay.
    monkeypatch.setattr(successor.crem, "apply_path", _fake_path)
    mol_id = successor.submit_for_docking(
        iteration=iteration, hypothesis_id=None, candidate_token=applied["candidate_token"],
        rationale="recover existing candidate", expected_effect="test",
    )
    assert repo.molecule(mol_id)["molecule"]["smi"] == applied["candidate_smiles"]
    assert successor.list_ready_candidates(iteration=iteration)["candidates"] == []
    with pytest.raises(StateError, match="non-ready"):
        successor.submit_for_docking(iteration=iteration, hypothesis_id=None,
                                     candidate_token=applied["candidate_token"],
                                     rationale="duplicate", expected_effect="test")


def test_lookup_rejects_closed_iteration_and_stopped_run(run_db, repo):
    service, iteration = _setup(run_db, repo)
    with connect(run_db) as conn:
        conn.execute("UPDATE agent_iterations SET status='COMPLETE'")
    with pytest.raises(StateError):
        service.list_ready_candidates(iteration=iteration)
    with connect(run_db) as conn:
        conn.execute("UPDATE run_metadata SET final_stop_reason='ERROR'")
    with pytest.raises(StateError):
        service.list_ready_candidates(iteration=iteration)
