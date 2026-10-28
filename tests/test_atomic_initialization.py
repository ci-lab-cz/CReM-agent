import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from crem_agent.boundary import RunStore
from crem_agent.config import RunConfig
from crem_agent.errors import ConfigurationError, StateError
from crem_agent.service import initialize_run
from crem_agent.util import (acquire_initialization_lock,
                             release_initialization_lock, resolve_run_path)


def _fake_crem_database(*_args, **_kwargs):
    return SimpleNamespace(info={"version": 2})


def _inputs(tmp_path):
    crem = tmp_path / "crem.db"
    crem.write_bytes(b"test-only")
    receptor = tmp_path / "receptor.pdbqt"
    receptor.write_text("RECEPTOR")
    seeds = tmp_path / "seeds.smi"
    seeds.write_text("CCO first\nCCN second\n")
    return crem, receptor, seeds


@pytest.mark.parametrize("stage", [
    "after_migration", "after_metadata", "after_input:receptor",
    "after_protocol", "after_seeds", "after_validation", "before_publish",
])
def test_local_initialization_fault_is_clean_and_retryable(tmp_path, monkeypatch, stage):
    case = tmp_path / stage.replace(":", "-")
    case.mkdir()
    crem, receptor, seeds = _inputs(case)
    output = case / "run.db"
    config = RunConfig(output_db=output, crem_db=crem, receptor=receptor)
    monkeypatch.setattr("crem_agent.service.CReMDatabase", _fake_crem_database)

    def fail(current):
        if current == stage:
            raise RuntimeError(f"injected {stage}")

    monkeypatch.setattr("crem_agent.service._initialization_stage", fail)
    with pytest.raises(RuntimeError, match="injected"):
        initialize_run(config, seeds)
    assert not output.exists()
    assert not list(case.glob(f".{output.name}.init-*"))

    monkeypatch.setattr("crem_agent.service._initialization_stage", lambda _stage: None)
    result = initialize_run(config, seeds)
    assert output.is_file()
    assert result["seeds"] == 2


@pytest.mark.parametrize("seed_ordinal", [1, 2])
def test_local_seed_failure_cleans_partially_initialized_database(tmp_path, monkeypatch, seed_ordinal):
    crem, receptor, seeds = _inputs(tmp_path)
    output = tmp_path / "run.db"
    config = RunConfig(output_db=output, crem_db=crem, receptor=receptor)
    monkeypatch.setattr("crem_agent.service.CReMDatabase", _fake_crem_database)

    def fail_after_insert(rank):
        if rank == seed_ordinal:
            raise RuntimeError("injected seed failure")

    monkeypatch.setattr("crem_agent.repository._seed_batch_insert_stage", fail_after_insert)
    with pytest.raises(RuntimeError, match="seed failure"):
        initialize_run(config, seeds)
    assert not output.exists()
    assert not list(tmp_path.glob(f".{output.name}.init-*"))

    monkeypatch.setattr("crem_agent.repository._seed_batch_insert_stage", lambda _rank: None)
    assert initialize_run(config, seeds)["seeds"] == 2


def test_initialization_reports_non_fatal_diversity_feasibility_warning(tmp_path, monkeypatch):
    crem, receptor, seeds = _inputs(tmp_path)
    output = tmp_path / "run.db"
    config = RunConfig(
        output_db=output, crem_db=crem, receptor=receptor,
        max_successful_dockings=70, top_n=100, min_top_scaffolds=50,
    )
    monkeypatch.setattr("crem_agent.service.CReMDatabase", _fake_crem_database)

    result = initialize_run(config, seeds)

    assert result["top_status"]["top_n_feasible"] is False
    assert result["top_status"]["min_top_scaffolds_feasible"] is True
    assert [warning["code"] for warning in result["top_status"]["feasibility_warnings"]] == [
        "TOP_N_EXCEEDS_DOCKING_BUDGET",
    ]


@pytest.mark.parametrize("stage", [
    "after_layout", "after_receptor", "archive:docking:protein",
    "archive:docking:script_file", "after_docking_config",
    "after_seed_archive", "after_database", "after_boundary_metadata",
    "before_directory_publish",
])
def test_production_directory_publication_is_atomic(tmp_path, monkeypatch, stage):
    case = tmp_path / stage
    case.mkdir()
    case.chmod(0o700)
    crem, receptor, seeds = _inputs(case)
    crem.chmod(0o440)
    protein = case / "protein.pdbqt"
    protein.write_text("PROTEIN")
    docking = case / "dock.yml"
    executable = case / "dock.sh"
    executable.write_text("#!/bin/sh\nexit 0\n")
    executable.chmod(0o500)
    docking.write_text(f"protein: {protein}\nscript_file: {executable.name}\n")
    store = RunStore(case / "runs", administrator_input_uids={os.getuid()})
    config = RunConfig(output_db=case / "ignored.db", crem_db=crem,
                       receptor=receptor, docking_config=docking)
    monkeypatch.setattr("crem_agent.service.CReMDatabase", _fake_crem_database)

    def fail(current):
        if current == stage:
            raise RuntimeError(f"injected {stage}")

    monkeypatch.setattr("crem_agent.boundary._boundary_initialization_stage", fail)
    with pytest.raises(RuntimeError, match="injected"):
        store.initialize("target-a", config, seeds)
    assert not (store.root / "target-a").exists()
    assert not list(store.root.glob(".init-target-a-*"))
    assert not (store.root / ".init-target-a.lock").exists()

    monkeypatch.setattr("crem_agent.boundary._boundary_initialization_stage", lambda _stage: None)
    result = store.initialize("target-a", config, seeds)
    assert result["run_id"] == "target-a"
    assert store.db_path("target-a").is_file()
    assert b".init-" not in store.db_path("target-a").read_bytes()


def test_run_owned_path_resolution_rejects_escape_and_symlink(tmp_path):
    root = tmp_path / "run"
    root.mkdir()
    (root / "inputs").mkdir()
    target = root / "inputs" / "receptor"
    target.write_text("x")
    assert resolve_run_path(root, "inputs/receptor") == target
    with pytest.raises(ConfigurationError, match="relative"):
        resolve_run_path(root, "../outside")
    with pytest.raises(ConfigurationError, match="relative"):
        resolve_run_path(root, target)
    outside = tmp_path / "outside"
    outside.write_text("x")
    (root / "inputs" / "escape").symlink_to(outside)
    with pytest.raises(ConfigurationError, match="escapes"):
        resolve_run_path(root, "inputs/escape")
    (root / "nested").symlink_to(root / "inputs", target_is_directory=True)
    assert resolve_run_path(root, "nested/receptor") == target
    with pytest.raises(ConfigurationError, match="escapes"):
        resolve_run_path(root, "nested/escape")


def test_active_initialization_lock_blocks_and_stale_lock_is_reused(tmp_path, monkeypatch):
    crem, _receptor, _seeds = _inputs(tmp_path)
    crem.chmod(0o440)
    store = RunStore(tmp_path / "runs", administrator_input_uids={os.getuid()})
    config = RunConfig(output_db=tmp_path / "ignored.db", crem_db=crem)
    monkeypatch.setattr("crem_agent.service.CReMDatabase", _fake_crem_database)
    lock = store.root / ".init-target.lock"
    lock_fd = acquire_initialization_lock(lock)
    try:
        with pytest.raises(StateError, match="already active"):
            store.initialize("target", config)
    finally:
        release_initialization_lock(lock, lock_fd)
    # The unlocked file models a lock left by a crashed initializer.
    stale = store.root / ".init-target-abandoned"
    stale.mkdir()
    (stale / "partial").write_text("incomplete")
    assert store.initialize("target", config)["run_id"] == "target"
    assert not stale.exists()
