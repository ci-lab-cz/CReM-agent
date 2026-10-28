import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from crem_agent.config import RunConfig
from crem_agent.crem_adapter import CReMDatabase
from crem_agent.docking import EasyDockAdapter, FakeDockingAdapter, dock_pending
from crem_agent.errors import (ChemistryError, ConfigurationError,
                               ImmutableProtocolDriftError, StateError)
from crem_agent.repository import RunRepository
from crem_agent.schema import connect, migrate
from crem_agent.service import AgentService
from crem_agent.util import canonical_json, utcnow
from conftest import add_candidate, add_seed


def _fake_path(initial_smiles, steps, source_smiles):
    product = "CCC" if len(steps) == 1 else "CCO"
    return [{**step, "operation": step["operation"], "radius": step["radius"],
             "fragment_id": step.get("fragment_row_id", 1), "fragment_smiles": "C[*:1]",
             "frequency": 1, "parameters": step.get("parameters", {}),
             "product_smiles": product, "enumerated_products": 3,
             "site": {"replace_ids": step.get("replace_ids"), "replace_ids_2": None}}
            for step in steps[-1:]]


def test_submission_requires_server_token_and_replays_crem(run_db, repo, monkeypatch):
    add_seed(repo); repo.start_iteration()
    service = AgentService(run_db)
    monkeypatch.setattr(service.crem, "apply_path", _fake_path)
    applied = service.apply_path(primary_parent_id="seed-01", steps=[
        {"operation": "grow", "radius": 3, "fragment_row_id": 1}
    ])
    with connect(run_db) as conn:
        conn.execute("UPDATE agent_candidate_tokens SET candidate_smiles='CCN' WHERE token=?",
                     (applied["candidate_token"],))
    with pytest.raises(StateError, match="assigned molecule disagree"):
        service.submit_for_docking(iteration=1, hypothesis_id=None,
                                   candidate_token=applied["candidate_token"], rationale="x",
                                   expected_effect="y")


def test_submission_unknown_token_names_issuing_tool(run_db, repo):
    add_seed(repo)
    repo.start_iteration()
    service = AgentService(run_db)

    with pytest.raises(StateError, match="returned by apply_multistep_path"):
        service.submit_for_docking(
            iteration=1,
            hypothesis_id=None,
            candidate_token="candidate-1",
            rationale="x",
            expected_effect="y",
        )


def test_service_submission_consumes_token_and_persists_replayed_path(run_db, repo, monkeypatch):
    add_seed(repo); repo.start_iteration()
    service = AgentService(run_db)
    monkeypatch.setattr(service.crem, "apply_path", _fake_path)
    applied = service.apply_path(primary_parent_id="seed-01", steps=[
        {"operation": "grow", "radius": 3, "fragment_row_id": 1}
    ])
    mol_id = service.submit_for_docking(
        iteration=1, hypothesis_id=None, candidate_token=applied["candidate_token"],
        rationale="authorized", expected_effect="test",
    )
    item = repo.molecule(mol_id)
    assert json.loads(item["action"]["transformation_path_json"]) == applied["path"]
    with connect(run_db, readonly=True) as conn:
        token = conn.execute(
            "SELECT status,final_mol_id FROM agent_candidate_tokens WHERE token=?",
            (applied["candidate_token"],),
        ).fetchone()
    assert token[0] == "SUBMITTED" and token[1] == mol_id


def test_repeated_path_before_consumption_returns_same_ready_token(run_db, repo, monkeypatch):
    add_seed(repo)
    repo.start_iteration()
    service = AgentService(run_db)
    monkeypatch.setattr(service.crem, "apply_path", _fake_path)
    arguments = {
        "primary_parent_id": "seed-01",
        "steps": [{"operation": "grow", "radius": 3, "fragment_row_id": 1}],
        "event_key": "same-path-retry",
    }

    first = service.apply_path(**arguments)
    repeated = service.apply_path(**arguments)

    assert first["status"] == repeated["status"] == "ready"
    assert first["candidate_token"] == repeated["candidate_token"]
    assert repeated["final_mol_id"] is None
    assert repeated["generation_event"]["status"] == "reused"
    with connect(run_db, readonly=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM agent_candidate_tokens").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM agent_generation_events").fetchone()[0] == 1
        counts = conn.execute(
            """SELECT number_generated_candidates,number_chemically_valid,
                      number_transformation_steps FROM agent_iterations WHERE iteration_id=1"""
        ).fetchone()
    assert tuple(counts) == (3, 3, 1)


def test_same_candidate_path_in_different_iterations_gets_distinct_tokens(run_db, repo, monkeypatch):
    add_seed(repo); repo.start_iteration()
    service = AgentService(run_db)
    monkeypatch.setattr(service.crem, "apply_path", _fake_path)
    request = {
        "primary_parent_id": "seed-01",
        "steps": [{"operation": "grow", "radius": 3, "fragment_row_id": 1}],
    }
    first = service.apply_path(**request)
    with connect(run_db) as conn:
        conn.execute("UPDATE agent_iterations SET status='COMPLETE' WHERE iteration_id=1")
    repo.start_iteration()
    second = service.apply_path(**request)
    assert first["candidate_token"] != second["candidate_token"]
    with connect(run_db, readonly=True) as conn:
        assert dict(conn.execute(
            "SELECT iteration_id,COUNT(*) FROM agent_candidate_tokens GROUP BY iteration_id"
        )) == {1: 1, 2: 1}


def test_candidate_token_and_generation_event_are_atomic(run_db, repo, monkeypatch):
    add_seed(repo)
    repo.start_iteration()
    service = AgentService(run_db)
    monkeypatch.setattr(service.crem, "apply_path", _fake_path)

    def fail_event(*args, **kwargs):
        raise RuntimeError("fault after token insertion")

    monkeypatch.setattr(service, "_record_generation_event", fail_event)
    with pytest.raises(RuntimeError, match="fault after token insertion"):
        service.apply_path(
            primary_parent_id="seed-01",
            steps=[{"operation": "grow", "radius": 3, "fragment_row_id": 1}],
            event_key="atomic-path",
        )
    with connect(run_db, readonly=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM agent_candidate_tokens").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM agent_generation_events").fetchone()[0] == 0


def test_stereoisomer_sampling_failure_creates_no_token_or_budget_use(run_db, repo, monkeypatch):
    add_seed(repo); repo.start_iteration()
    service = AgentService(run_db)
    monkeypatch.setattr(service.crem, "apply_path", _fake_path)
    monkeypatch.setattr(
        service, "_sample_stereoisomer",
        lambda _smiles: (_ for _ in ()).throw(ChemistryError("sampling failed")),
    )
    with pytest.raises(ChemistryError, match="sampling failed"):
        service.apply_path(primary_parent_id="seed-01", steps=[
            {"operation": "grow", "radius": 3, "fragment_row_id": 1}
        ])
    with connect(run_db, readonly=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM agent_candidate_tokens").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM agent_generation_events").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM mols WHERE parent_id IS NOT NULL").fetchone()[0] == 0


def test_repeated_path_after_consumption_returns_existing_molecule(run_db, repo, monkeypatch):
    add_seed(repo)
    repo.start_iteration()
    service = AgentService(run_db)
    monkeypatch.setattr(service.crem, "apply_path", _fake_path)
    arguments = {
        "primary_parent_id": "seed-01",
        "steps": [{"operation": "grow", "radius": 3, "fragment_row_id": 1}],
    }
    applied = service.apply_path(**arguments)
    mol_id = service.submit_for_docking(
        iteration=1, hypothesis_id=None, candidate_token=applied["candidate_token"],
        rationale="authorized", expected_effect="test",
    )

    repeated = service.apply_path(**arguments)

    assert repeated["status"] == "submitted"
    assert repeated["candidate_token"] == applied["candidate_token"]
    assert repeated["final_mol_id"] == mol_id
    with pytest.raises(StateError, match="non-ready"):
        service.submit_for_docking(
            iteration=1, hypothesis_id=None, candidate_token=applied["candidate_token"],
            rationale="duplicate", expected_effect="none",
        )
    with connect(run_db, readonly=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM mols WHERE parent_id IS NOT NULL").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM agent_actions").fetchone()[0] == 1


def test_consumed_token_retry_survives_docking_failure_and_restart(run_db, repo, monkeypatch):
    add_seed(repo)
    repo.start_iteration()
    service = AgentService(run_db)
    monkeypatch.setattr(service.crem, "apply_path", _fake_path)
    arguments = {
        "primary_parent_id": "seed-01",
        "steps": [{"operation": "grow", "radius": 3, "fragment_row_id": 1}],
    }
    applied = service.apply_path(**arguments)
    mol_id = service.submit_for_docking(
        iteration=1, hypothesis_id=None, candidate_token=applied["candidate_token"],
        rationale="authorized", expected_effect="test",
    )
    dock_pending(repo, 1, 8, "qvina", FakeDockingAdapter(failures={mol_id}))

    resumed = AgentService(run_db)
    monkeypatch.setattr(resumed.crem, "apply_path", _fake_path)
    repeated = resumed.apply_path(**arguments)

    assert repeated["status"] == "submitted"
    assert repeated["final_mol_id"] == mol_id
    assert repo.molecule(mol_id)["molecule"]["docking_status"] == "FAILED"
    with connect(run_db, readonly=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM mols WHERE parent_id IS NOT NULL").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM agent_actions").fetchone()[0] == 1


def test_service_assigns_one_stereoisomer_when_candidate_is_created(run_db, repo, monkeypatch):
    add_seed(repo); repo.start_iteration()
    service = AgentService(run_db)

    def chiral_path(initial_smiles, steps, source_smiles):
        return [{**steps[-1], "operation": "grow", "radius": 3, "fragment_id": 1,
                 "fragment_smiles": "C[*:1]", "frequency": 1, "parameters": {},
                 "product_smiles": "CC(F)Cl", "enumerated_products": 1,
                 "site": {"replace_ids": None, "replace_ids_2": None}}]

    monkeypatch.setattr(service.crem, "apply_path", chiral_path)
    applied = service.apply_path(primary_parent_id="seed-01", steps=[
        {"operation": "grow", "radius": 3, "fragment_row_id": 1}
    ])
    selected = applied["candidate_smiles"]
    assert "@" in selected
    assert "stereoisomers" not in applied
    mol_id = service.submit_for_docking(
        iteration=1, hypothesis_id=None, candidate_token=applied["candidate_token"],
        rationale="stereo", expected_effect="test",
    )
    assert repo.molecule(mol_id)["molecule"]["smi"] == selected


def test_reject_candidate_token_is_atomic_idempotent_and_terminal(run_db, repo, monkeypatch):
    add_seed(repo); repo.start_iteration()
    service = AgentService(run_db)
    monkeypatch.setattr(service.crem, "apply_path", _fake_path)
    applied = service.apply_path(primary_parent_id="seed-01", steps=[
        {"operation": "grow", "radius": 3, "fragment_row_id": 1}
    ])
    arguments = {
        "candidate_token": applied["candidate_token"], "reason": "NOT_SELECTED",
        "details": {"decision": "lower priority"}, "event_key": "reject-1",
    }
    first = service.reject_candidate_token(**arguments)
    repeated = service.reject_candidate_token(**arguments)
    assert first == repeated
    with pytest.raises(StateError, match="non-ready"):
        service.submit_for_docking(
            iteration=1, hypothesis_id=None, candidate_token=applied["candidate_token"],
            rationale="late", expected_effect="none",
        )
    with pytest.raises(StateError, match="non-ready"):
        service.apply_path(candidate_token=applied["candidate_token"], steps=[
            {"operation": "mutate", "radius": 3, "fragment_row_id": 2}
        ])
    with connect(run_db, readonly=True) as conn:
        token = conn.execute(
            "SELECT status,rejection_id,final_mol_id FROM agent_candidate_tokens WHERE token=?",
            (applied["candidate_token"],),
        ).fetchone()
        assert tuple(token) == ("REJECTED", first["rejection_id"], None)
        assert conn.execute("SELECT COUNT(*) FROM agent_rejections").fetchone()[0] == 1


def test_rejected_candidate_token_rejects_conflicting_retry(run_db, repo, monkeypatch):
    add_seed(repo); repo.start_iteration()
    service = AgentService(run_db)
    monkeypatch.setattr(service.crem, "apply_path", _fake_path)
    token = service.apply_path(primary_parent_id="seed-01", steps=[
        {"operation": "grow", "radius": 3, "fragment_row_id": 1}
    ])["candidate_token"]
    service.reject_candidate_token(
        candidate_token=token, reason="NOT_SELECTED", details={"why": "first"}, event_key="r1"
    )
    with pytest.raises(StateError, match="different details"):
        service.reject_candidate_token(
            candidate_token=token, reason="NOT_SELECTED", details={"why": "changed"}, event_key="r1"
        )


def test_token_rejection_does_not_collide_with_generic_rejection(run_db, repo, monkeypatch):
    add_seed(repo); repo.start_iteration()
    service = AgentService(run_db)
    monkeypatch.setattr(service.crem, "apply_path", _fake_path)
    token = service.apply_path(primary_parent_id="seed-01", steps=[
        {"operation": "grow", "radius": 3, "fragment_row_id": 1}
    ])["candidate_token"]
    repo.record_rejection_event(
        1, "NOT_SELECTED", {"kind": "advisory"}, candidate_token=token
    )
    rejected = service.reject_candidate_token(
        candidate_token=token, reason="NOT_SELECTED", details={"kind": "terminal"}
    )
    with connect(run_db, readonly=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM agent_rejections").fetchone()[0] == 2
        assert conn.execute(
            "SELECT rejection_id FROM agent_candidate_tokens WHERE token=?", (token,)
        ).fetchone()[0] == rejected["rejection_id"]


def test_service_allows_filtered_transient_and_later_token_extension(run_db, repo, monkeypatch):
    add_seed(repo)
    repo.start_iteration()
    service = AgentService(run_db)

    def paths(initial_smiles, steps, source_smiles):
        product = "C" * 40 if len(steps) == 1 and initial_smiles == "CCO" else "CCN"
        return [{**steps[-1], "operation": steps[-1]["operation"], "radius": 3,
                 "fragment_id": 1, "fragment_smiles": "C[*:1]", "frequency": 1,
                 "parameters": {}, "product_smiles": product, "enumerated_products": 2,
                 "site": {"replace_ids": None, "replace_ids_2": None}}]

    monkeypatch.setattr(service.crem, "apply_path", paths)
    first = service.apply_path(primary_parent_id="seed-01", steps=[
        {"operation": "grow", "radius": 3, "fragment_row_id": 1}
    ], event_key="transient-step")
    assert not first["eligible_for_docking"] and "MW" in first["filter_reasons"]
    second = service.apply_path(candidate_token=first["candidate_token"], steps=[
        {"operation": "mutate", "radius": 3, "fragment_row_id": 2}
    ], event_key="final-step")
    assert second["eligible_for_docking"] and second["candidate_smiles"] == "CCN"
    assert second["executed_transformation_steps"] == 1
    with connect(run_db, readonly=True) as conn:
        counts = conn.execute(
            """SELECT number_generated_candidates,number_chemically_valid,
                      number_transformation_steps FROM agent_iterations WHERE iteration_id=1"""
        ).fetchone()
    assert tuple(counts) == (4, 4, 2)


def test_pre_agent_migration_backfills_scored_rows_success(tmp_path):
    path = tmp_path / "old.db"
    with connect(path) as conn:
        conn.execute("""CREATE TABLE mols(
            id TEXT PRIMARY KEY, stereo_id INTEGER DEFAULT 0, smi_input TEXT, smi TEXT UNIQUE,
            smi_protonated TEXT, source_mol_block_input TEXT, source_mol_block TEXT,
            source_mol_block_protonated TEXT, docking_score REAL, raw_block TEXT,
            mol_block TEXT, dock_time REAL, time TEXT)""")
        conn.execute("INSERT INTO mols(id,smi,docking_score) VALUES ('docked','CCO',-7.0),('new','CCN',NULL)")
    migrate(path, utcnow())
    with connect(path, readonly=True) as conn:
        statuses = dict(conn.execute("SELECT id,docking_status FROM mols"))
    assert statuses == {"docked": "SUCCESS", "new": "PENDING"}


def test_migration_preserves_existing_failed_status(tmp_path):
    path = tmp_path / "agent.db"
    migrate(path, utcnow())
    with connect(path) as conn:
        conn.execute("INSERT INTO mols(id,smi,docking_score,docking_status) VALUES ('x','CCO',-7,'FAILED')")
    migrate(path, utcnow())
    with connect(path, readonly=True) as conn:
        assert conn.execute("SELECT docking_status FROM mols WHERE id='x'").fetchone()[0] == "FAILED"


def test_streamed_results_survive_later_interruption(repo, monkeypatch):
    add_seed(repo); repo.start_iteration()
    first = add_candidate(repo, 1, "CCCO")
    second = add_candidate(repo, 1, "CCCCO")

    class InterruptingAdapter:
        def dock(self, db_path, mol_ids, allocation):
            yield mol_ids[0], {"docking_score": -8.0}, None, False
            raise RuntimeError("worker pool died")

    with pytest.raises(RuntimeError, match="worker pool"):
        dock_pending(repo, 1, 8, "qvina", InterruptingAdapter())
    assert repo.molecule(first)["molecule"]["docking_status"] == "SUCCESS"
    assert repo.molecule(first)["molecule"]["pose_available"] == 0
    assert repo.molecule(second)["molecule"]["docking_status"] == "PENDING"
    with connect(repo.path, readonly=True) as conn:
        counts = conn.execute(
            """SELECT number_docking_successful,number_docking_failed
               FROM agent_iterations WHERE iteration_id=1"""
        ).fetchone()
    assert tuple(counts) == (1, 0)

    # Resume and inspection derive authoritative counts without modifying the
    # cached iteration row. The next docking mutation reconciles the cache.
    with connect(repo.path) as conn:
        conn.execute(
            """UPDATE agent_iterations SET number_docking_successful=77,
               number_docking_failed=77 WHERE iteration_id=1"""
        )
    monkeypatch.setattr(AgentService, "_verify_current_inputs", lambda self: None)
    resumed = AgentService.resume(repo.path)
    inspected = resumed.inspect_run_state()["latest_iteration"]
    assert (inspected["number_docking_successful"], inspected["number_docking_failed"]) == (1, 0)
    with connect(repo.path, readonly=True) as conn:
        counts = conn.execute(
            """SELECT number_docking_successful,number_docking_failed
               FROM agent_iterations WHERE iteration_id=1"""
        ).fetchone()
    assert tuple(counts) == (77, 77)

    class SecondInterruption:
        def dock(self, db_path, mol_ids, allocation):
            yield mol_ids[0], None, "molecule failed", False
            raise RuntimeError("worker pool died again")

    with pytest.raises(RuntimeError, match="died again"):
        dock_pending(repo, 1, 8, "qvina", SecondInterruption())
    with connect(repo.path, readonly=True) as conn:
        counts = conn.execute(
            """SELECT number_docking_successful,number_docking_failed
               FROM agent_iterations WHERE iteration_id=1"""
        ).fetchone()
    assert tuple(counts) == (1, 1)
    assert repo.molecule(second)["molecule"]["docking_status"] == "FAILED"

    # A no-pending retry is a no-op and cannot add the terminal rows again.
    dock_pending(repo, 1, 8, "qvina", FakeDockingAdapter())
    with connect(repo.path) as conn:
        conn.execute(
            """UPDATE agent_iterations SET number_docking_successful=99,
               number_docking_failed=99 WHERE iteration_id=1"""
        )
    service = AgentService(repo.path)
    inspected = service.inspect_run_state()["latest_iteration"]
    assert (inspected["number_docking_successful"], inspected["number_docking_failed"]) == (1, 1)
    service.finish_iteration(1, observation="recovered", conclusion="complete",
                             ranking_method=None, state={"phase": "done"})
    with connect(repo.path, readonly=True) as conn:
        counts = conn.execute(
            """SELECT number_docking_successful,number_docking_failed
               FROM agent_iterations WHERE iteration_id=1"""
        ).fetchone()
    assert tuple(counts) == (1, 1)


def test_min_freq_is_agent_controlled_without_duplicate_keyword(monkeypatch):
    db = object.__new__(CReMDatabase)
    db.fixed_parameters = {}
    db.path = Path("/tmp/unused.db")
    db.fragment_set = "chosen"
    captured = {}

    def grow(mol, **kwargs):
        captured.update(kwargs)
        return iter(())

    monkeypatch.setattr("crem_agent.crem_adapter.crem.grow_mol", grow)
    list(db._generate(operation="grow", smiles="CC", radius=3, second_smiles=None,
                      replace_ids=None, replace_ids_2=None, parameters={"min_freq": 7},
                      filter_func=lambda *args: []))
    assert captured["min_freq"] == 7
    assert captured["seed"] == 0xF00D


def test_iteration_one_requires_finished_successful_seed_docking(run_db, repo):
    # Match the configured fixed count without invoking the real seed selector.
    for i, smi in enumerate(("CCO", "CCN", "CCC", "CCCl", "CCBr", "CCF", "COC", "CNC", "CCS", "CCP"), 1):
        add_seed(repo, f"seed-{i:02d}", smi, score=None)
    service = AgentService(run_db)
    with pytest.raises(StateError, match="seed docking must finish"):
        service.start_iteration()
    for i in range(1, 11):
        repo.set_docking_result(f"seed-{i:02d}", None, "failed")
    with pytest.raises(StateError, match="at least one seed"):
        service.start_iteration()


def test_seed_selection_validates_exact_radius3_membership(run_db, monkeypatch):
    service = AgentService(run_db)
    smiles = ["C", "CC", "CCC", "CO", "CN", "CCl", "CBr", "CF", "CS", "N"]

    def seed_fragment(fragment_id, membership_row_id):
        assert membership_row_id == fragment_id
        return {"capped_smiles": smiles[fragment_id - 1], "core_smi": "[*:1]C"}

    monkeypatch.setattr(service.crem, "seed_fragment", seed_fragment)
    selected = service.select_crem_seeds([
        {"fragment_id": i, "membership_row_id": i, "rationale": "radius-3 member"}
        for i in range(1, 11)
    ])
    assert len(selected) == 10


def test_seed_selection_requires_radius3_membership_row_id(run_db):
    service = AgentService(run_db)
    selections = [
        {"fragment_id": i, "membership_row_id": i, "rationale": "radius-3 member"}
        for i in range(1, 11)
    ]
    selections[0].pop("membership_row_id")
    with pytest.raises(ConfigurationError, match="fragment_id.*membership_row_id.*rationale"):
        service.select_crem_seeds(selections)


@pytest.mark.parametrize("invalid_rationale", [None, 7, "   "])
def test_seed_selection_validates_rationale_before_crem_lookup(
        run_db, monkeypatch, invalid_rationale):
    service = AgentService(run_db)
    selections = [
        {"fragment_id": i, "membership_row_id": i, "rationale": "valid rationale"}
        for i in range(1, 11)
    ]
    selections[0]["rationale"] = invalid_rationale
    monkeypatch.setattr(
        service.crem, "seed_fragment",
        lambda *_args: pytest.fail("invalid selection reached CReM lookup"),
    )

    with pytest.raises(ConfigurationError, match="fragment_id.*membership_row_id.*rationale"):
        service.select_crem_seeds(selections)
    with connect(run_db, readonly=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM mols").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM agent_seed_selection").fetchone()[0] == 0


def test_seed_selection_is_atomic_when_late_validation_fails(run_db, monkeypatch):
    service = AgentService(run_db)
    smiles = ["C", "CC", "CCC", "CO", "CN", "CCl", "CBr", "not-smiles", "CS", "N"]

    def seed_fragment(fragment_id, membership_row_id):
        return {"capped_smiles": smiles[fragment_id - 1], "core_smi": "[*:1]C"}

    monkeypatch.setattr(service.crem, "seed_fragment", seed_fragment)
    with pytest.raises(ChemistryError):
        service.select_crem_seeds([
            {"fragment_id": i, "membership_row_id": i, "rationale": "atomic batch"}
            for i in range(1, 11)
        ])
    with connect(run_db, readonly=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM mols").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM agent_seed_selection").fetchone()[0] == 0


def test_seed_selection_rolls_back_when_late_insert_fails(run_db, monkeypatch):
    service = AgentService(run_db)
    smiles = ["C", "CC", "CCC", "CO", "CN", "CCl", "CBr", "CF", "CS", "N"]
    monkeypatch.setattr(service.crem, "seed_fragment", lambda fragment_id, membership_row_id: {
        "capped_smiles": smiles[fragment_id - 1], "core_smi": "[*:1]C",
    })

    def fail_on_eighth_seed(rank):
        if rank == 8:
            raise RuntimeError("injected batch failure")

    monkeypatch.setattr("crem_agent.repository._seed_batch_insert_stage", fail_on_eighth_seed)
    with pytest.raises(RuntimeError, match="batch failure"):
        service.select_crem_seeds([
            {"fragment_id": i, "membership_row_id": i, "rationale": "atomic insert"}
            for i in range(1, 11)
        ])
    with connect(run_db, readonly=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM mols").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM agent_seed_selection").fetchone()[0] == 0


def test_seed_selection_automatically_assigns_stereo(run_db, monkeypatch):
    service = AgentService(run_db)
    smiles = ["CC(F)Cl", "C", "CC", "CCC", "CO", "CN", "CCl", "CBr", "CS", "N"]

    def seed_fragment(fragment_id, membership_row_id):
        return {"capped_smiles": smiles[fragment_id - 1], "core_smi": "[*:1]C"}

    monkeypatch.setattr(service.crem, "seed_fragment", seed_fragment)
    selections = [{"fragment_id": 1, "membership_row_id": 1, "rationale": "sample stereo"}]
    selections.extend({"fragment_id": i, "membership_row_id": i, "rationale": "achiral"}
                      for i in range(2, 11))
    assert len(service.select_crem_seeds(selections)) == 10
    with connect(run_db, readonly=True) as conn:
        row = conn.execute(
            "SELECT m.smi,s.metrics_json FROM mols m JOIN agent_seed_selection s ON s.mol_id=m.id "
            "WHERE m.id='seed-01'"
        ).fetchone()
    assert "@" in row["smi"]
    assert "stereoisomer_selection" not in json.loads(row["metrics_json"])


def test_seed_selection_rejects_removed_stereo_controls(run_db, monkeypatch):
    service = AgentService(run_db)
    monkeypatch.setattr(service.crem, "seed_fragment", lambda fragment_id, membership_row_id: {
        "capped_smiles": "CC(F)Cl", "core_smi": "[*:1]C",
    })
    selections = [{"fragment_id": i, "membership_row_id": i, "rationale": "conflict"}
                  for i in range(1, 11)]
    selections[0].update({
        "stereoisomer_policy": "DETERMINISTIC_RANDOM",
        "stereoisomer_smiles": "C[C@H](F)Cl",
    })
    with pytest.raises(ConfigurationError, match="assigned automatically"):
        service.select_crem_seeds(selections)
    with connect(run_db, readonly=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM mols").fetchone()[0] == 0


def test_user_seed_with_unassigned_stereo_is_automatically_sampled(run_db, tmp_path):
    seed_file = tmp_path / "seed.smi"
    seed_file.write_text("CC(F)Cl\n")
    mol_ids = AgentService(run_db).add_user_seeds(seed_file)
    assert len(mol_ids) == 1
    with connect(run_db, readonly=True) as conn:
        assert "@" in conn.execute("SELECT smi FROM mols WHERE id=?", (mol_ids[0],)).fetchone()[0]


def test_completed_iteration_rejects_new_logs(run_db, repo):
    add_seed(repo); repo.start_iteration()
    with connect(run_db) as conn:
        conn.execute("UPDATE agent_iterations SET status='COMPLETE' WHERE iteration_id=1")
    with pytest.raises(StateError):
        repo.record_hypothesis(1, "late", "none", {})
    with pytest.raises(StateError):
        AgentService(run_db).record_shortlist(1, [{"candidate_smiles": "CCC", "reason": "late"}])


def test_hypothesis_must_belong_to_candidate_iteration(run_db, repo):
    add_seed(repo); repo.start_iteration()
    hypothesis_id = repo.record_hypothesis(1, "first", "effect", {})
    with connect(run_db) as conn:
        conn.execute("UPDATE agent_iterations SET status='COMPLETE' WHERE iteration_id=1")
    repo.start_iteration()
    with pytest.raises(StateError, match="does not belong"):
        add_candidate(repo, 2, "CCCO", hypothesis_id=hypothesis_id)


def test_config_rejects_impossible_scaffold_requirement(tmp_path):
    db = tmp_path / "crem.db"
    db.touch()
    with pytest.raises(ConfigurationError, match="cannot exceed"):
        RunConfig(output_db=tmp_path / "run.db", crem_db=db, top_n=10,
                  min_top_scaffolds=11).validate()


def test_resume_always_verifies_current_crem_identity(run_db, monkeypatch):
    monkeypatch.setattr("crem_agent.service.file_identity", lambda path: {"st_size": -1})
    with pytest.raises(ConfigurationError, match="CReM DB filesystem identity"):
        AgentService.resume(run_db)


@pytest.mark.parametrize("with_expected", (False, True))
def test_resume_accepts_only_crem_db_device_number_change(run_db, monkeypatch, with_expected):
    with connect(run_db, readonly=True) as conn:
        stored_json = conn.execute(
            "SELECT crem_db_identity_json FROM run_metadata WHERE id=1"
        ).fetchone()[0]
    expected = None
    if with_expected:
        metadata = RunRepository(run_db).metadata()
        expected = RunConfig(
            output_db=run_db, crem_db=Path(metadata["crem_db_path"]),
            max_successful_dockings=metadata["max_successful_dockings"],
            max_dock_batch=metadata["max_dock_batch"],
            session_rollover_every=metadata["session_rollover_every"],
        )
        with connect(run_db) as conn:
            conn.execute(
                "UPDATE run_metadata SET config_json=?, protonation_config=? WHERE id=1",
                (canonical_json(expected.serializable()), canonical_json(
                    {"program": None, "kind": "none", "sha256": None})),
            )
    recorded = json.loads(stored_json)
    assert set(recorded) == {"st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns"}
    monkeypatch.setattr("crem_agent.service.file_identity",
                        lambda _path: {**recorded, "st_dev": recorded["st_dev"] + 1})

    AgentService.resume(run_db, expected=expected)

    with connect(run_db, readonly=True) as conn:
        assert conn.execute(
            "SELECT crem_db_identity_json FROM run_metadata WHERE id=1"
        ).fetchone()[0] == stored_json


@pytest.mark.parametrize("field", ("st_ino", "st_size", "st_mtime_ns", "st_ctime_ns"))
def test_resume_rejects_other_crem_db_identity_changes(run_db, monkeypatch, field):
    with connect(run_db, readonly=True) as conn:
        recorded = json.loads(conn.execute(
            "SELECT crem_db_identity_json FROM run_metadata WHERE id=1"
        ).fetchone()[0])
    monkeypatch.setattr("crem_agent.service.file_identity",
                        lambda _path: {**recorded, "st_dev": recorded["st_dev"] + 1,
                                       field: recorded[field] + 1})

    with pytest.raises(ImmutableProtocolDriftError, match="CReM DB filesystem identity"):
        AgentService.resume(run_db)


def test_resume_does_not_hash_the_crem_database(run_db, monkeypatch):
    def unexpected_hash(_path):
        raise AssertionError("resume must not SHA-256 the CReM database")

    monkeypatch.setattr("crem_agent.service.file_sha256", unexpected_hash)
    AgentService.resume(run_db)


def test_resume_verifies_archived_docking_inputs(run_db, tmp_path, monkeypatch):
    config = tmp_path / "dock.yml"
    config.write_text("changed")
    with connect(run_db) as conn:
        conn.execute(
            "INSERT INTO run_input_files(role,original_path,sha256,content) VALUES ('docking_config',?,'original',X'00')",
            (str(config),),
        )

    def hashes(path):
        return "fixture" if Path(path).name == "v2.db" else "changed"

    monkeypatch.setattr("crem_agent.service.file_sha256", hashes)
    with pytest.raises(ConfigurationError, match="archived docking_config"):
        AgentService.resume(run_db)
