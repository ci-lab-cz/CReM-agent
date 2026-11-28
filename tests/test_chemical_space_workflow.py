"""Scripted strategy workflow. Real CReM, typed dispatch, test docking backend."""

import gzip
import json
import shutil
import sqlite3
import subprocess
import sys
from itertools import count

import pytest

from crem_agent.boundary import RunStore
from crem_agent.config import RunConfig
from crem_agent.docking import FakeDockingAdapter
from crem_agent.errors import AgentSessionAuthenticationError, SessionRolloverRequiredError
from crem_agent.schema import connect
from crem_agent.server import AgentRPCServer
from crem_agent.service import AgentService, initialize_run
from crem_agent.transformation_export import export_transformations

from test_transformation_potential import potential_db  # noqa: F401


@pytest.mark.parametrize("mode,potential", [
    ("original", False), ("original", True), ("auto", False), ("auto", True), ("scheduled", True),
])
def test_scripted_strategy_workflow(tmp_path, potential_db, monkeypatch, mode, potential):
    # CCO is a verified seed member. Four unique growth rows attach to its O.
    with sqlite3.connect(potential_db) as conn:
        conn.execute("INSERT INTO frags_h VALUES(4,'CCO'),(5,'CCC'),(6,'CCCC')")
        conn.execute("""INSERT INTO frags VALUES
            (4,'CCO[*:1]',4,46,0,0,20,1),(5,'CCC[*:1]',5,44,1,0,0,1),
            (6,'CCCC[*:1]',6,58,1,1,0,1)""")
        conn.execute("""INSERT INTO radius3(rowid,env_id,core_smi_id,core_num_atoms,dist2,test_set,other_set)
            VALUES(41,5,4,3,0,20,0),(42,2,5,3,0,20,0),(43,2,6,4,0,20,0)""")

    run_id = "strategy-run"
    store = RunStore(tmp_path / "runs", tmp_path / "exports")
    run_dir = store.create_run_layout(run_id)
    db = run_dir / "run.sqlite"
    strategy = {"mode": mode, "transformation_potential": potential}
    if mode == "scheduled":
        strategy["exploration_fraction"] = 0.25
    config = RunConfig(output_db=db, crem_db=potential_db, crem_set="test_set",
                       radius_min=3, radius_max=4, n_seeds=1, max_successful_dockings=4,
                       max_dock_batch=2, session_rollover_every=1, agent_model="scripted",
                       search_strategy=strategy)
    initialize_run(config)
    monkeypatch.setattr(AgentService, "_verify_docking_protocol", lambda self: None)
    evaluated = []

    class CountingDocking(FakeDockingAdapter):
        def dock(self, db_path, mol_ids, allocation):
            evaluated.extend(mol_ids)
            return super().dock(db_path, mol_ids, allocation)

    monkeypatch.setattr(AgentService, "_real_docking_adapter", lambda self: CountingDocking())
    manager = "manager-capability-" + "m" * 32
    sequence = count(1)
    queries = {}

    def reopen():
        return AgentRPCServer(tmp_path / "agent.sock", store, management_token=manager,
                              bound_run_id=run_id, service_factory=lambda path: AgentService.resume(path, config))

    server = reopen()

    def call(tool, token=None, *, management=False, **params):
        request = {"run_id": run_id, "tool": tool, "params": params}
        if token is not None:
            request["session_token"] = token
        if management:
            request["management_token"] = manager
        return server.dispatch(request)

    def register():
        n = next(sequence)
        session = f"scripted-session-{n:04d}"
        token = f"capability-{n:04d}-" + "t" * 32
        call("register_provider_session", management=True, session_id=session,
             provider="codex", model="scripted", session_token=token)
        return session, token

    def potential_query(active, iteration=None, phase=None, *, before_seed=False, latest=None):
        session, token = active
        identity = {"smiles": "CCO"} if before_seed else {"molecule_id": "seed-01"}
        before = db.read_bytes()
        result = call("get_transformation_potential", token, operation="grow", radius=3, **identity)
        assert db.read_bytes() == before
        assert result["complete"] and result["occurrence_count"] > 0
        queries[result["query_id"]] = (session, iteration, phase, identity.get("molecule_id"), latest)
        return result["query_id"]

    session, token = register()
    if potential:
        with pytest.raises(AgentSessionAuthenticationError):
            call("get_transformation_potential", operation="grow", radius=3, smiles="CCO")
        with pytest.raises(AgentSessionAuthenticationError):
            call("get_transformation_potential", "wrong-" + "x" * 32,
                 operation="grow", radius=3, smiles="CCO")
        query_id = potential_query((session, token), before_seed=True)
    else:
        from crem_agent.errors import ConfigurationError

        with pytest.raises(ConfigurationError, match="disabled"):
            call("get_transformation_potential", token, operation="grow", radius=3, smiles="CCO")
        query_id = None
    assert call("select_crem_seeds", token, selections=[{
        "fragment_id": 4, "membership_row_id": 41, "rationale": "Fixture target hypothesis",
        "metrics": {"potential_query_id": query_id},
    }]) == ["seed-01"]
    assert call("dock_seeds", token)["successful"] == 1
    assert call("get_budget_status")["remaining"] == 4

    phases = ["EXPLORATION", "EXPLOITATION",
              "EXPLORATION" if mode == "auto" else "EXPLOITATION"]
    state = {"current_strategy": {}, "next_step_priorities": ["continue the fixture"]}
    docked = []
    grow_rows = iter([2, 3, 42, 43])
    for iteration, batch_size in enumerate([2, 1, 1], 1):
        phase = phases[iteration - 1] if mode != "original" else None
        decision = {"reason": "Scripted phase decision", "evidence": []}
        if mode == "auto":
            decision["phase"] = phase
        started = call("start_iteration", token, **({"phase_decision": decision} if phase else {}))
        assert started["iteration_id"] == iteration
        if phase:
            assert started["phase_decision"]["phase"] == phase
        ready = [
            call("apply_multistep_path", token, primary_parent_id="seed-01", iteration=iteration,
                 event_key=f"path-{iteration}-{index}", steps=[{
                   "operation": "grow", "radius": 3, "replace_ids": [2],
                   "fragment_row_id": next(grow_rows), "parameters": {"max_atoms": 4},
                 }])["candidate_token"]
            for index in range(batch_size)
        ]
        if iteration < 3:
            # Exercise live checkpoint/recovery in both producing phases.
            call("record_open_iteration_checkpoint", token, iteration=iteration,
                 trigger="CONTEXT_THRESHOLD", state=state)
            call("retire_provider_session", management=True, session_id=session, reason="CONTEXT_THRESHOLD")
            if potential:
                with pytest.raises(SessionRolloverRequiredError):
                    call("get_transformation_potential", token, operation="grow", radius=3, molecule_id="seed-01")
            if phase:
                reopened = json.loads(subprocess.check_output([
                    sys.executable, "-m", "crem_agent.cli", "call", "--db", str(db),
                    "--local-dev", "inspect_run_state", "--json", "{}",
                ]))
                assert reopened["result"]["search_phase"]["active_phase"] == phase
            server = reopen()
            session, token = register()
            handoff = call("get_current_handoff")
            if phase:
                assert handoff["handoff"]["phase_decision"]["phase"] == phase
            assert {x["candidate_token"] for x in call("list_ready_candidates", iteration=iteration)["candidates"]} == set(ready)
        if potential:
            potential_query((session, token), iteration, phase, latest=iteration)
        for index, candidate in enumerate(ready):
            docked.append(call("submit_for_docking", token, iteration=iteration,
                               hypothesis_id=None, candidate_token=candidate,
                               rationale="Fixture test", expected_effect="test docking",
                               event_key=f"submit-{iteration}-{index}")["mol_id"])
        assert call("dock_pending", token, iteration=iteration)["successful"] == batch_size
        # Reconstruct the RPC service after results persist. A repeated docking request is empty.
        server = reopen()
        assert call("dock_pending", token, iteration=iteration)["successful"] == 0
        call("finish_iteration", token, iteration=iteration, observation="fixture",
             conclusion="done", ranking_method=None, state=state)
        if iteration < 3:
            server = reopen()
            session, token = register()
            if phase:
                assert call("get_current_handoff")["handoff"]["phase_decision"]["phase"] == phase
            if potential:
                potential_query((session, token), latest=iteration)

    assert evaluated == ["seed-01", *docked]
    assert call("get_budget_status")["remaining"] == 0
    final = call("inspect_run_state")
    diagnostics = call("get_search_diagnostics")
    if mode == "original":
        assert "chemical_space" not in diagnostics
    else:
        assert diagnostics["chemical_space"]["structural_comparisons"]["groups"]
        allocations = final["search_phase"]["realized_successful_dockings"]
        assert allocations == ({"EXPLORATION": 3, "EXPLOITATION": 1} if mode == "auto"
                               else {"EXPLORATION": 2, "EXPLOITATION": 2})
    if mode == "scheduled":
        assert final["search_phase"]["boundary_crossing_iteration_id"] == 1
        assert final["search_phase"]["exploration_overshoot"] == 1
    call("stop_run", token, reason="BUDGET_EXHAUSTED")
    collection = tmp_path / "collection"
    collection.mkdir()
    exported = collection / "transformations.json.gz"
    export_transformations(db, exported, run_id)
    export = json.loads(gzip.decompress(exported.read_bytes()))
    assert len(export["molecules"]) == 5
    if mode != "original":
        assert [row["phase"] for row in export["search_phase_decisions"]] == phases
    journal = db.with_name(db.name + ".transformation-potential.jsonl")
    if potential:
        collected = collection / journal.name
        shutil.copy2(journal, collected)
        records = [json.loads(line) for line in collected.read_text().splitlines()]
        starts = {row["query_id"]: row for row in records if row["event"] == "started"}
        ends = {row["query_id"]: row for row in records if row["event"] == "finished"}
        assert len(records) == 2 * len(queries) and starts.keys() == ends.keys() == queries.keys()
        for query_id, expected in queries.items():
            assert tuple(starts[query_id][key] for key in (
                "session_id", "iteration_id", "phase", "molecule_id", "latest_iteration_id")) == expected
            assert ends[query_id]["status"] == "complete"
    else:
        assert not journal.exists()
    with connect(db, readonly=True) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
