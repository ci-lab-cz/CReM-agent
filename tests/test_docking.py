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


def test_selected_docking_allocation_is_reported_and_persisted(repo, tmp_path):
    add_seed(repo)
    repo.start_iteration()
    add_candidate(repo, 1, "CCCO")
    add_candidate(repo, 1, "CCCCO")
    config = tmp_path / "dock.yml"
    config.write_text("script_file: /bin/true\n")

    class SelectedAdapter(EasyDockAdapter):
        def dock(self, db_path, mol_ids, allocation):
            selected = allocate_docking_cpus(allocation.ncpu_total, 1, self.backend)
            self.selected_allocation = type(allocation)(
                allocation.n_molecules_to_dock, allocation.ncpu_total,
                selected.ncpu_per_complex, selected.dock_in_parallel,
            )
            for mol_id in mol_ids:
                yield mol_id, None, "not docked in allocation test", False

    result = dock_pending(repo, 1, 8, "qvina", SelectedAdapter("qvina", config))
    assert result["allocation"] == {
        "n_molecules_to_dock": 2, "ncpu_total": 8,
        "ncpu_per_complex": 5, "dock_in_parallel": 1,
    }
    with connect(repo.path, readonly=True) as conn:
        row = conn.execute(
            "SELECT n_molecules_to_dock,ncpu_per_complex,dock_in_parallel "
            "FROM agent_iterations WHERE iteration_id=1"
        ).fetchone()
    assert tuple(row) == (2, 5, 1)


def test_fake_docking_updates_same_rows(repo):
    add_seed(repo); repo.start_iteration(); mid = add_candidate(repo, 1, "CCCO")
    result = dock_pending(repo, 1, 8, "qvina", FakeDockingAdapter())
    assert result["successful"] == 1
    assert repo.molecule(mid)["molecule"]["docking_status"] == "SUCCESS"


@pytest.mark.parametrize("status", ["STARTED", "GENERATING"])
def test_empty_docking_call_does_not_advance_generation_phase(repo, status):
    add_seed(repo)
    repo.start_iteration()
    if status == "GENERATING":
        with connect(repo.path) as conn:
            conn.execute("UPDATE agent_iterations SET status='GENERATING' WHERE iteration_id=1")

    with pytest.raises(StateError, match="no pending molecules"):
        dock_pending(repo, 1, 8, "qvina", FakeDockingAdapter())

    with connect(repo.path, readonly=True) as conn:
        actual = conn.execute(
            "SELECT status,n_molecules_to_dock FROM agent_iterations WHERE iteration_id=1"
        ).fetchone()
    assert tuple(actual) == (status, None)
    assert add_candidate(repo, 1, "CCCO")


def test_empty_retry_of_docking_phase_is_idempotent(repo):
    add_seed(repo)
    repo.start_iteration()
    with connect(repo.path) as conn:
        conn.execute("UPDATE agent_iterations SET status='DOCKING' WHERE iteration_id=1")

    result = dock_pending(repo, 1, 8, "qvina", FakeDockingAdapter())

    assert result["already_complete"] is True
    assert result["successful"] == result["failed"] == result["pending_transient"] == 0
    with connect(repo.path, readonly=True) as conn:
        assert conn.execute(
            "SELECT status FROM agent_iterations WHERE iteration_id=1"
        ).fetchone()[0] == "DOCKING"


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
    service.ncpu = 4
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


def test_sif_protonation_uses_easydock_12_file_protocol(repo, tmp_path, monkeypatch):
    easydock_database = pytest.importorskip("easydock.database")
    first = add_seed(repo, mol_id="seed-01", smiles="CCO", score=None)
    second = add_seed(repo, mol_id="seed-02", smiles="CCN", score=None)
    image = tmp_path / "molgpka.sif"
    image.write_bytes(b"SIF")
    config = tmp_path / "dock.yml"
    config.write_text("script_file: /bin/true\n")
    commands = []

    def run(command, **kwargs):
        commands.append((command, kwargs))
        input_path = Path(command[command.index("-i") + 1])
        output_path = Path(command[command.index("-o") + 1])
        input_rows = input_path.read_text().splitlines()
        assert input_rows == ["CCO\tseed-01_0", "CCN\tseed-02_0"]
        output_path.write_text("CC[O-]\tseed-01_0\n")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    class Runner:
        @staticmethod
        def docking(mols, dock_func, dock_config, ncpu):
            assert len(list(mols)) == 1
            assert ncpu == 1
            assert yaml.safe_load(Path(dock_config).read_text())["ncpu"] == 9
            return iter(())

    monkeypatch.setattr(
        "crem_agent.docking.shutil.which",
        lambda name: "/usr/bin/apptainer" if name == "apptainer" else None,
    )
    monkeypatch.setattr("crem_agent.docking.subprocess.run", run)
    adapter = EasyDockAdapter("qvina", config, protonation=str(image))
    monkeypatch.setattr(
        adapter,
        "_imports",
        lambda backend: (easydock_database, Runner, SimpleNamespace(mol_dock=None)),
    )

    results = list(adapter.dock(repo.path, [first, second], allocate_docking_cpus(8, 2, "qvina")))

    command, kwargs = commands[0]
    assert command[:2] == ["/usr/bin/apptainer", "run"]
    assert command[4:] == [
        str(image.resolve()), "protonate", "-i", command[7], "-o", command[9]
    ]
    assert "--pH" not in command
    assert kwargs == {"capture_output": True, "text": True, "check": False}
    with connect(repo.path, readonly=True) as conn:
        protonated = dict(conn.execute("SELECT id,smi_protonated FROM mols ORDER BY id"))
    assert protonated == {first: "CC[O-]", second: None}
    assert results == [
        (first, None, "EasyDock returned no result", False),
        (second, None, "MolGpKa produced no protonated structure", False),
    ]


def test_sif_protonation_failure_is_backend_error_and_leaves_pending(
    repo, tmp_path, monkeypatch, caplog
):
    mol_id = add_seed(repo, score=None)
    image = tmp_path / "molgpka.sif"
    image.write_bytes(b"SIF")
    config = tmp_path / "dock.yml"
    config.write_text("script_file: /bin/true\n")

    monkeypatch.setattr(
        "crem_agent.docking.shutil.which",
        lambda name: "/usr/bin/apptainer" if name == "apptainer" else None,
    )
    monkeypatch.setattr(
        "crem_agent.docking.subprocess.run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=2, stdout="", stderr="exact molgpka argument failure"
        ),
    )
    adapter = EasyDockAdapter("qvina", config, protonation=str(image))
    monkeypatch.setattr(
        adapter,
        "_imports",
        lambda backend: (SimpleNamespace(), SimpleNamespace(), SimpleNamespace(mol_dock=None)),
    )

    with caplog.at_level("ERROR"), pytest.raises(DockingBackendError) as captured:
        list(adapter.dock(repo.path, [mol_id], allocate_docking_cpus(2, 1, "qvina")))

    assert captured.value.details["stage"] == "protonation-execution"
    assert "exact molgpka argument failure" in caplog.text
    molecule = repo.molecule(mol_id)["molecule"]
    assert molecule["docking_status"] == "PENDING"
    assert molecule["smi_protonated"] is None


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


def test_resume_uses_current_cpu_allocation_for_seeds_and_candidates(run_db, repo):
    from dataclasses import replace
    from crem_agent.config import RunConfig
    from crem_agent.util import canonical_json

    metadata = repo.metadata()
    initialized = RunConfig(
        output_db=run_db, crem_db=Path(metadata["crem_db_path"]), ncpu=8, n_seeds=1,
        session_rollover_every=metadata["session_rollover_every"],
        max_successful_dockings=metadata["max_successful_dockings"],
        max_dock_batch=metadata["max_dock_batch"],
    )
    stored_config = canonical_json(initialized.serializable())
    with connect(run_db) as conn:
        conn.execute(
            "UPDATE run_metadata SET ncpu=8,n_seeds=1,config_json=?,protonation_config=?",
            (stored_config, canonical_json({"program": None, "kind": "none", "sha256": None})),
        )
    add_seed(repo, score=None)
    assert AgentService(run_db).ncpu == 8
    resumed = AgentService.resume(run_db, expected=replace(initialized, ncpu=32))
    assert resumed.ncpu == 32
    assert resumed.dock_seeds(fake=True)["allocation"]["ncpu_total"] == 32
    iteration = repo.start_iteration()["iteration_id"]
    add_candidate(repo, iteration, "CCCO")
    assert resumed.dock_pending(iteration, fake=True)["allocation"]["ncpu_total"] == 32
    with connect(run_db, readonly=True) as conn:
        row = conn.execute("SELECT ncpu,config_json FROM run_metadata").fetchone()
        assert row["ncpu"] == 8 and row["config_json"] == stored_config
        batch = conn.execute(
            "SELECT ncpu_total,ncpu_per_complex,dock_in_parallel FROM agent_iterations WHERE iteration_id=?",
            (iteration,),
        ).fetchone()
    expected_allocation = allocate_docking_cpus(32, 1, "qvina")
    assert tuple(batch) == (32, expected_allocation.ncpu_per_complex, expected_allocation.dock_in_parallel)
    assert AgentService.resume(run_db).ncpu == 8  # Direct callers retain the recorded fallback.
    assert AgentService(run_db, runtime_ncpu=4).ncpu == 4


@pytest.mark.parametrize("ncpu", [0, -1, True, 1.5, "32"])
def test_invalid_runtime_cpu_override_is_rejected_before_opening_state(tmp_path, ncpu):
    from crem_agent.errors import ConfigurationError

    missing = tmp_path / "missing.sqlite"
    with pytest.raises(ConfigurationError, match="runtime_ncpu must be a positive integer"):
        AgentService(missing, runtime_ncpu=ncpu)
    assert not missing.exists()
