import pytest
import yaml
from types import SimpleNamespace

from crem_agent.docking import EasyDockAdapter, FakeDockingAdapter, allocate_docking_cpus, dock_pending
from crem_agent.errors import StateError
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


def test_bare_easydock_executable_name_is_not_rewritten_as_relative_path(run_db, tmp_path, monkeypatch):
    config = tmp_path / "dock.yml"
    config.write_text("script_file: gnina\n")

    class Database:
        @staticmethod
        def select_mols_to_dock(conn, add_sql):
            return []

    class Runner:
        @staticmethod
        def docking(mols, dock_func, dock_config, ncpu):
            assert yaml.safe_load(open(dock_config))["script_file"] == "gnina"
            return iter(())

    adapter = EasyDockAdapter("gnina", config)
    monkeypatch.setattr(adapter, "_imports", lambda backend: (Database, Runner, SimpleNamespace(mol_dock=None)))
    assert list(adapter.dock(run_db, [], allocate_docking_cpus(2, 0, "gnina"))) == []
