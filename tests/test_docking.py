import pytest
import yaml
from pathlib import Path
from types import SimpleNamespace

from crem_agent.docking import EasyDockAdapter, FakeDockingAdapter, allocate_docking_cpus, dock_pending
from crem_agent.errors import DockingBackendError, StateError
from crem_agent.schema import connect
from crem_agent.service import AgentService
from conftest import add_candidate, add_seed


@pytest.mark.parametrize("nmols,per_complex,parallel", [(2, 5, 5), (5, 4, 6), (20, 1, 21)])
def test_dynamic_cpu_allocation(nmols, per_complex, parallel):
    allocation = allocate_docking_cpus(20, nmols, "qvina")
    assert (allocation.ncpu_per_complex, allocation.dock_in_parallel) == (per_complex, parallel)


def test_gpu_uses_backend_specific_concurrency():
    assert allocate_docking_cpus(20, 5, "vina-gpu").dock_in_parallel == 2


def test_fake_docking_updates_same_rows(repo):
    add_seed(repo); repo.start_iteration(); mid = add_candidate(repo, 1, "CCCO")
    result = dock_pending(repo, 1, 8, "qvina", FakeDockingAdapter())
    assert result["successful"] == 1
    assert repo.molecule(mid)["molecule"]["docking_status"] == "SUCCESS"


def test_fake_molecule_failure_is_permanent(repo):
    add_seed(repo); repo.start_iteration(); mid = add_candidate(repo, 1, "CCCO")
    dock_pending(repo, 1, 8, "qvina", FakeDockingAdapter(failures={mid}))
    assert repo.molecule(mid)["molecule"]["docking_status"] == "FAILED"


def test_fake_infrastructure_failure_is_retryable(repo):
    add_seed(repo); repo.start_iteration(); mid = add_candidate(repo, 1, "CCCO")
    dock_pending(repo, 1, 8, "qvina", FakeDockingAdapter(transient_failures={mid}))
    assert repo.molecule(mid)["molecule"]["docking_status"] == "PENDING"


def test_success_is_never_redocked(repo):
    add_seed(repo); repo.start_iteration(); mid = add_candidate(repo, 1, "CCCO")
    dock_pending(repo, 1, 8, "qvina", FakeDockingAdapter())
    with pytest.raises(StateError):
        repo.set_docking_result(mid, {"docking_score": -9})


def test_missing_score_is_failed_in_repository_and_statistics(repo):
    add_seed(repo); repo.start_iteration(); mid = add_candidate(repo, 1, "CCCO")

    class MissingScore:
        def dock(self, db_path, mol_ids, allocation):
            yield mid, {"mol_block": "pose"}, "missing score", False

    result = dock_pending(repo, 1, 8, "qvina", MissingScore())
    assert result["successful"] == 0 and result["failed"] == 1
    assert repo.molecule(mid)["molecule"]["docking_status"] == "FAILED"


def test_real_docking_verifies_the_run_scoped_frozen_protocol(monkeypatch):
    service = object.__new__(AgentService)
    service.repo = object()
    service.metadata = {"ncpu": 4, "docking_backend": "qvina"}
    service.require_active_run = lambda: None
    verified = []
    adapter = object()
    service._verify_docking_protocol = lambda: verified.append(True)
    service._real_docking_adapter = lambda: adapter
    monkeypatch.setattr(
        "crem_agent.service.dock_pending",
        lambda repo, iteration, ncpu, backend, selected: {
            "repo": repo, "iteration": iteration, "ncpu": ncpu,
            "backend": backend, "adapter": selected,
        },
    )
    result = service.dock_pending(7)
    assert verified == [True]
    assert result == {
        "repo": service.repo, "iteration": 7, "ncpu": 4,
        "backend": "qvina", "adapter": adapter,
    }


def test_bare_easydock_executable_name_is_resolved_from_path(run_db, tmp_path, monkeypatch):
    protein = tmp_path / "protein.pdbqt"
    setup = tmp_path / "box.txt"
    protein.write_text("protein")
    setup.write_text("setup")
    config = tmp_path / "dock.yml"
    config.write_text(f"script_file: gnina\nprotein: {protein.name}\nprotein_setup: {setup.name}\n")
    executable = tmp_path / "installed-gnina"
    executable.write_text("#!/bin/sh\n")
    executable.chmod(0o500)
    monkeypatch.setattr("crem_agent.docking.shutil.which", lambda name: str(executable) if name == "gnina" else None)

    class Database:
        @staticmethod
        def select_mols_to_dock(conn, add_sql):
            return []

    class Runner:
        @staticmethod
        def docking(mols, dock_func, dock_config, ncpu):
            from easydock.dock import gnina_dock

            parsed = gnina_dock.__dict__["__parse_config"](dock_config)
            assert parsed["script_file"] == str(executable.resolve())
            assert parsed["protein"] == str(protein.resolve())
            assert parsed["protein_setup"] == str(setup.resolve())
            return iter(())

    adapter = EasyDockAdapter("gnina", config)
    monkeypatch.setattr(adapter, "_imports", lambda backend: (Database, Runner, SimpleNamespace(mol_dock=None)))
    assert list(adapter.dock(run_db, [], allocate_docking_cpus(2, 0, "gnina"))) == []


def test_easydock_protonation_filter_is_valid_sql(repo, tmp_path, monkeypatch):
    easydock_database = pytest.importorskip("easydock.database")
    mol_id = add_seed(repo, score=None)
    with connect(repo.path) as conn:
        # Avoid invoking an external protonation program; EasyDock still builds
        # and executes the filtered COUNT query that previously formed NULLAND.
        conn.execute("UPDATE mols SET smi_protonated=smi WHERE id=?", (mol_id,))
    config = tmp_path / "dock.yml"
    config.write_text("script_file: /bin/true\n")

    class Runner:
        @staticmethod
        def docking(mols, dock_func, dock_config, ncpu):
            return iter(())

    adapter = EasyDockAdapter("qvina", config, protonation="/bin/false")
    monkeypatch.setattr(
        adapter,
        "_imports",
        lambda backend: (easydock_database, Runner, SimpleNamespace(mol_dock=None)),
    )

    assert list(adapter.dock(repo.path, [mol_id], allocate_docking_cpus(2, 1, "qvina"))) == [
        (mol_id, None, "EasyDock returned no result", False)
    ]


def test_easydock_backend_error_is_safe_non_retryable_and_exact_error_is_logged(
    run_db, tmp_path, monkeypatch, caplog
):
    config = tmp_path / "dock.yml"
    config.write_text("script_file: /bin/true\n")

    class Database:
        @staticmethod
        def add_protonation(*args, **kwargs):
            raise RuntimeError("exact private backend failure /host/secret/path")

    adapter = EasyDockAdapter("qvina", config, protonation="protonator")
    monkeypatch.setattr(
        adapter,
        "_imports",
        lambda backend: (Database, SimpleNamespace(), SimpleNamespace(mol_dock=None)),
    )

    with caplog.at_level("ERROR"), pytest.raises(DockingBackendError) as captured:
        list(adapter.dock(run_db, ["seed-01"], allocate_docking_cpus(2, 1, "qvina")))

    error = captured.value
    assert str(error) == "Docking backend failed during protonation selection."
    assert error.details["stage"] == "protonation-selection"
    assert error.details["retryable"] is False
    assert len(error.details["incident_id"]) == 32
    assert "exact private backend failure /host/secret/path" not in str(error)
    assert "exact private backend failure /host/secret/path" in caplog.text
    assert f"incident_id={error.details['incident_id']}" in caplog.text


def test_server_run_owned_inputs_resolve_relative_to_archived_config(run_db, tmp_path, monkeypatch):
    model = tmp_path / "target-model.bin"
    model.write_bytes(b"model")
    config = tmp_path / "server.yml"
    config.write_text(
        "script_file: registry.example/dock@sha256:" + "a" * 64 + "\n"
        "init_server:\n"
        "  model: target-model.bin\n"
    )

    class Database:
        @staticmethod
        def select_mols_to_dock(conn, add_sql):
            return []

    class Runner:
        @staticmethod
        def docking(mols, dock_func, dock_config, ncpu):
            parsed = yaml.safe_load(Path(dock_config).read_text())
            assert parsed["init_server"]["model"] == str(model.resolve())
            return iter(())

    adapter = EasyDockAdapter("server", config)
    monkeypatch.setattr(adapter, "_imports", lambda backend: (Database, Runner, SimpleNamespace(mol_dock=None)))
    assert list(adapter.dock(run_db, [], allocate_docking_cpus(2, 0, "server"))) == []


def test_easydock_interrupt_propagates_preserves_results_and_cleans_up(repo, tmp_path, monkeypatch):
    add_seed(repo)
    repo.start_iteration()
    with connect(repo.path) as conn:
        conn.execute(
            "UPDATE run_metadata SET max_successful_dockings=10,max_dock_batch=10 WHERE id=1"
        )
    mol_ids = [
        add_candidate(repo, 1, smiles)
        for smiles in ("CCCO", "CCCCO", "CCCCCO", "CCNCC", "CCOCC")
    ]
    config = tmp_path / "dock.yml"
    config.write_text("script_file: /bin/true\n")
    temporary_configs = []

    class Database:
        @staticmethod
        def select_mols_to_dock(conn, add_sql):
            return list(mol_ids)

    class Runner:
        @staticmethod
        def docking(mols, dock_func, dock_config, ncpu):
            assert list(mols) == mol_ids
            temporary_configs.append(Path(dock_config))
            yield f"{mol_ids[0]}_0", {"docking_score": -8.0}
            yield f"{mol_ids[1]}_0", None
            raise KeyboardInterrupt("external stop")

    adapter = EasyDockAdapter("qvina", config)
    monkeypatch.setattr(
        adapter, "_imports", lambda backend: (Database, Runner, SimpleNamespace(mol_dock=None))
    )

    with pytest.raises(KeyboardInterrupt, match="external stop"):
        dock_pending(repo, 1, 8, "qvina", adapter)

    statuses = {mol_id: repo.molecule(mol_id)["molecule"]["docking_status"] for mol_id in mol_ids}
    assert statuses == {
        mol_ids[0]: "SUCCESS", mol_ids[1]: "FAILED",
        mol_ids[2]: "PENDING", mol_ids[3]: "PENDING", mol_ids[4]: "PENDING",
    }
    with connect(repo.path, readonly=True) as conn:
        counts = conn.execute(
            """SELECT number_docking_successful,number_docking_failed
               FROM agent_iterations WHERE iteration_id=1"""
        ).fetchone()
    assert tuple(counts) == (1, 1)
    assert len(temporary_configs) == 1 and not temporary_configs[0].exists()

    retried = []

    class Remaining(FakeDockingAdapter):
        def dock(self, db_path, selected_ids, allocation):
            retried.extend(selected_ids)
            yield from super().dock(db_path, selected_ids, allocation)

    result = dock_pending(repo, 1, 8, "qvina", Remaining())
    assert retried == mol_ids[2:]
    assert result["successful"] == 3 and result["failed"] == 0
    with connect(repo.path, readonly=True) as conn:
        counts = conn.execute(
            """SELECT number_docking_successful,number_docking_failed
               FROM agent_iterations WHERE iteration_id=1"""
        ).fetchone()
    assert tuple(counts) == (4, 1)
