import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from crem_agent.schema import connect
from crem_agent.service import AgentService, _resolve_score_direction, initialize_run
from crem_agent.config import RunConfig
from crem_agent.errors import ConfigurationError
from crem_agent.repository import RunRepository
from crem_agent.util import canonical_json, dependency_provenance, file_identity, file_sha256


def test_prolif_is_installed_from_requested_master_commit():
    source = dependency_provenance(("prolif",))["prolif"]
    assert source["vcs_info"]["requested_revision"] == "master"
    assert len(source["vcs_info"]["commit_id"]) == 40


def test_gnina_default_cnn_direction_is_maximize(tmp_path):
    config = tmp_path / "gnina.yml"
    config.write_text("scoring: default\n")
    run = RunConfig(output_db=tmp_path / "x.db", crem_db=__import__('pathlib').Path(__file__).parents[1] / "v2.db",
                    docking_backend="gnina", docking_config=config)
    assert _resolve_score_direction(run) == "maximize"


def test_gnina_vina_affinity_direction_is_minimize(tmp_path):
    config = tmp_path / "gnina.yml"
    config.write_text("scoring: vina\n")
    run = RunConfig(output_db=tmp_path / "x.db", crem_db=__import__('pathlib').Path(__file__).parents[1] / "v2.db",
                    docking_backend="gnina", docking_config=config)
    assert _resolve_score_direction(run) == "minimize"


def test_initialization_persists_external_dependency_records(tmp_path, monkeypatch):
    crem_db = tmp_path / "crem.db"
    crem_db.write_bytes(b"test-only")
    output = tmp_path / "run.db"
    executable = tmp_path / "gnina"
    executable.write_text("#!/bin/sh\nexit 0\n")
    executable.chmod(0o500)
    dependency = {
        "role": "docking_config:script_file",
        "dependency_kind": "EXECUTABLE",
        "resolved_reference": str(executable),
        "sha256": file_sha256(executable),
        "version": "gnina 1.3",
        "metadata": {"owner_uid": 0},
    }

    class InitializedService:
        def __init__(self, _path):
            pass

        def inspect_run_state(self):
            return {"initialized": True}

    monkeypatch.setattr(
        "crem_agent.service.CReMDatabase",
        lambda *_args, **_kwargs: SimpleNamespace(info={"version": 2}),
    )
    monkeypatch.setattr("crem_agent.service.AgentService", InitializedService)
    real_file_sha256 = file_sha256

    def reject_crem_hash(path):
        if Path(path) == crem_db:
            raise AssertionError("the CReM DB must not be SHA-256 hashed")
        return real_file_sha256(path)

    monkeypatch.setattr("crem_agent.service.file_sha256", reject_crem_hash)
    initialize_run(RunConfig(output_db=output, crem_db=crem_db), external_dependencies=[dependency])
    with connect(output, readonly=True) as conn:
        row = conn.execute("SELECT * FROM run_external_dependencies").fetchone()
        protocol = conn.execute("SELECT * FROM run_docking_protocol WHERE id=1").fetchone()
        metadata = conn.execute("SELECT * FROM run_metadata WHERE id=1").fetchone()
        metadata_columns = {item[1] for item in conn.execute("PRAGMA table_info(run_metadata)")}
    assert row["role"] == dependency["role"]
    assert row["resolved_reference"] == dependency["resolved_reference"]
    assert row["sha256"] == dependency["sha256"]
    assert len(protocol["manifest_sha256"]) == 64
    assert metadata["crem_db_identity_json"] == canonical_json(file_identity(crem_db))
    assert "crem_db_sha256" not in metadata_columns


def test_docking_protocol_is_run_scoped_and_frozen(tmp_path, monkeypatch):
    crem_db = tmp_path / "crem.db"
    crem_db.write_bytes(b"test-only")

    class InitializedService:
        def __init__(self, path):
            self.path = path

        def inspect_run_state(self):
            with connect(self.path, readonly=True) as conn:
                digest = conn.execute(
                    "SELECT manifest_sha256 FROM run_docking_protocol WHERE id=1"
                ).fetchone()[0]
            return {"docking_protocol_sha256": digest}

    monkeypatch.setattr(
        "crem_agent.service.CReMDatabase",
        lambda *_args, **_kwargs: SimpleNamespace(info={"version": 2}),
    )
    monkeypatch.setattr("crem_agent.service.AgentService", InitializedService)
    first = initialize_run(RunConfig(
        output_db=tmp_path / "first.db", crem_db=crem_db,
        docking_backend="qvina", docking_score_direction="minimize",
    ))
    second = initialize_run(RunConfig(
        output_db=tmp_path / "second.db", crem_db=crem_db,
        docking_backend="gnina", docking_score_direction="maximize",
    ))
    assert first["docking_protocol_sha256"] != second["docking_protocol_sha256"]

    with connect(tmp_path / "first.db") as conn:
        stored = conn.execute(
            "SELECT manifest_json,manifest_sha256 FROM run_docking_protocol WHERE id=1"
        ).fetchone()
        conn.execute("UPDATE run_metadata SET docking_backend='gnina' WHERE id=1")
    assert stored["manifest_sha256"] == hashlib.sha256(
        stored["manifest_json"].encode()
    ).hexdigest()

    # Reconstruct only the verification-capable service state; CReM is irrelevant here.
    service = object.__new__(AgentService)
    service.repo = RunRepository(tmp_path / "first.db")
    service.metadata = service.repo.metadata()
    service.crem = SimpleNamespace(
        info={"version": service.metadata["crem_db_schema"]},
        fragment_set=service.metadata["crem_set"],
    )
    with pytest.raises(ConfigurationError, match="frozen docking protocol differs"):
        service._verify_docking_protocol()


def test_migrated_legacy_run_without_protocol_fails_closed(run_db):
    service = object.__new__(AgentService)
    service.repo = RunRepository(run_db)
    service.metadata = service.repo.metadata()
    service._verify_current_inputs = lambda: None
    with pytest.raises(ConfigurationError, match="predates frozen docking protocols"):
        service._verify_docking_protocol()


def test_live_docking_does_not_rehash_the_editable_source_tree(tmp_path, monkeypatch):
    """A running server uses its startup-verified implementation, not live files."""
    run_db = tmp_path / "run.db"
    initialize_run(RunConfig(
        output_db=run_db,
        crem_db=Path(__file__).parents[1] / "v2.db",
    ))
    service = AgentService(run_db)
    monkeypatch.setattr("crem_agent.service._tool_source_hash", lambda: "0" * 64)
    service._verify_docking_protocol()
