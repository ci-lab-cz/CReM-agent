from __future__ import annotations

import json
import os
import random
import re
import hashlib
import shlex
import tempfile
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any

from rdkit import Chem

from .chemistry import (canonical_smiles, filter_reasons, mol_from_smiles, properties,
                        select_deterministic_random_stereoisomer, select_stereoisomer,
                        stereoisomers, validate_final)
from .analysis import analyze_interactions as calculate_interactions
from .config import RunConfig
from .crem_adapter import CReMDatabase
from .docking import EasyDockAdapter, FakeDockingAdapter, dock_pending
from .errors import ChemistryError, ConfigurationError, DuplicateMoleculeError, StateError
from .repository import RunRepository, optimization_score
from .schema import SCHEMA_VERSION, connect, migrate, schema_version
from .util import (acquire_initialization_lock, canonical_json,
                   dependency_provenance, dependency_versions,
                   environment_inventory, file_sha256, finalize_sqlite,
                   file_identity, fsync_directory, git_commit, relative_run_path,
                   release_initialization_lock, resolve_run_path,
                   sanitize_provenance, source_tree_sha256, stable_child_seed, utcnow)


_DOCKING_DEPENDENCIES = ("rdkit", "easydock", "meeko", "vina", "gemmi")
_RUN_DEPENDENCIES = ("crem", *_DOCKING_DEPENDENCIES, "prolif", "MDAnalysis")


def _initialization_stage(_stage: str) -> None:
    """Fault-injection seam used to verify recoverable initialization."""


def _stored_run_path(path: Path, run_root: Path | None) -> str:
    return relative_run_path(path, run_root) if run_root is not None else str(path.resolve())


def _resolve_recorded_path(db_path: Path, stored_path: str) -> Path:
    value = Path(stored_path)
    return value.resolve(strict=True) if value.is_absolute() else resolve_run_path(db_path.parent, value)


def _serializable_config(config: RunConfig, run_root: Path | None,
                         published_output: Path) -> dict:
    value = config.serializable()
    if run_root is not None:
        root = run_root.resolve(strict=True)
        candidate = published_output.parent.resolve(strict=True) / published_output.name
        try:
            value["output_db"] = candidate.relative_to(root).as_posix()
        except ValueError as exc:
            raise ConfigurationError("output database escapes run root") from exc
    else:
        value["output_db"] = str(published_output.resolve())
    for key in ("docking_config", "receptor"):
        path = getattr(config, key)
        value[key] = _stored_run_path(path, run_root) if path is not None else None
    # CReM is an EXTERNAL_PINNED dependency, never a run-relative reference.
    value["crem_db"] = str(config.crem_db.resolve())
    return value


def _tool_source_hash() -> str:
    root = Path(__file__).resolve().parents[2]
    source_root = root if (root / "src" / "crem_agent").is_dir() else Path(__file__).resolve().parent
    return source_tree_sha256(source_root)


def _docking_protocol_manifest(metadata: dict, input_rows: list[dict],
                               external_rows: list[dict], versions: dict,
                               tool_source_hash: str) -> dict:
    config = json.loads(metadata["config_json"])
    inputs = [
        {"role": row["role"], "sha256": row["sha256"]}
        for row in input_rows
        if row["role"] == "receptor" or row["role"].startswith("docking_config")
    ]
    external = [
        {
            "role": row["role"], "dependency_kind": row["dependency_kind"],
            "resolved_reference": row["resolved_reference"], "sha256": row["sha256"],
            "version": row.get("version"),
        }
        for row in external_rows
        if row["role"].startswith("docking_config") or row["role"].startswith("protonation")
    ]
    return {
        "manifest_version": 1,
        "backend": metadata["docking_backend"],
        "score_direction": metadata["docking_score_direction"],
        "ncpu": metadata["ncpu"],
        "ph": 7.4,
        "protonation": json.loads(metadata["protonation_config"] or "{}"),
        "docking_configured": bool(config.get("docking_config")),
        "inputs": sorted(inputs, key=lambda item: item["role"]),
        "external_dependencies": sorted(external, key=lambda item: item["role"]),
        "service": {
            "tool_source_sha256": tool_source_hash,
            "python": os.sys.version.split()[0],
            "dependencies": {name: versions.get(name) for name in _DOCKING_DEPENDENCIES},
        },
    }


def _crem_commit(version: str) -> str:
    match = re.search(r"\+g([0-9a-f]+)", version)
    return match.group(1) if match else "UNKNOWN"


def _tool_commit(root: Path) -> str:
    commit = git_commit(root)
    if commit != "UNKNOWN":
        return commit
    provenance = dependency_provenance(("crem-agent-tools",)).get("crem-agent-tools") or {}
    return provenance.get("vcs_info", {}).get("commit_id", "UNKNOWN")


def _resolve_score_direction(config: RunConfig) -> str:
    if config.docking_score_direction:
        return config.docking_score_direction
    backend = config.docking_backend.lower()
    if backend == "gnina":
        if config.docking_config is None:
            raise ConfigurationError("GNINA requires docking_config to derive score direction")
        try:
            import yaml
            scoring = (yaml.safe_load(config.docking_config.read_text()) or {}).get("scoring", "default")
        except Exception as exc:
            raise ConfigurationError(f"cannot read GNINA scoring mode: {exc}") from exc
        minimizing = {"ad4_scoring", "dkoes_fast", "dkoes_scoring", "dkoes_scoring_old", "vina", "vinardo"}
        return "minimize" if scoring in minimizing else "maximize"
    if backend in {"generic", "server"}:
        raise ConfigurationError(f"{backend} requires explicit docking_score_direction")
    return "minimize"


def _protonation_config(value: str | None) -> dict:
    if value is None:
        return {"program": None, "kind": "none", "sha256": None}
    builtins = {"chemaxon", "pkasolver", "molgpka", "molgpka_fix"}
    if value in builtins:
        return {"program": value, "kind": "easydock_builtin", "sha256": None}
    path = Path(value).expanduser().resolve()
    if path.suffix.lower() != ".sif":
        raise ConfigurationError(
            f"unknown protonation backend {value!r}; use an EasyDock built-in or an existing .sif container"
        )
    if not path.is_file():
        raise ConfigurationError(f"protonation container not found: {path}")
    return {"program": str(path), "kind": "apptainer_sif", "sha256": file_sha256(path)}


def _input_files(config: RunConfig, external_dependencies: list[dict] | None = None) -> list[tuple[str, Path]]:
    files: list[tuple[str, Path]] = []
    external_paths = {
        str(Path(item["resolved_reference"]).resolve())
        for item in (external_dependencies or [])
        if item.get("dependency_kind") in {"EXECUTABLE", "IMMUTABLE_FILE"}
    }
    if config.docking_config:
        dock_config = config.docking_config.resolve()
        files.append(("docking_config", dock_config))
        try:
            import yaml
            parsed = yaml.safe_load(dock_config.read_text()) or {}
        except Exception as exc:
            raise ConfigurationError(f"cannot archive docking configuration: {exc}") from exc
        for key in ("protein", "protein_setup"):
            value = parsed.get(key)
            if isinstance(value, str):
                path = Path(value)
                path = path if path.is_absolute() else dock_config.parent / path
                if path.is_file():
                    files.append((f"docking_config:{key}", path.resolve()))
                elif key in ("protein", "protein_setup"):
                    raise ConfigurationError(f"docking configuration {key} does not exist: {path}")
        script = parsed.get("script_file")
        if isinstance(script, str):
            command = shlex.split(script)
            if command:
                candidate = Path(command[0])
                candidate = candidate if candidate.is_absolute() else dock_config.parent / candidate
                if candidate.is_file() and str(candidate.resolve()) not in external_paths:
                    files.append(("docking_config:script_file", candidate.resolve()))
        recorded_paths = {str(path) for _role, path in files}

        def collect_references(value):
            if isinstance(value, dict):
                for item in value.values():
                    collect_references(item)
            elif isinstance(value, list):
                for item in value:
                    collect_references(item)
            elif isinstance(value, str):
                candidate = Path(value)
                candidate = candidate if candidate.is_absolute() else dock_config.parent / candidate
                if candidate.is_file():
                    resolved = str(candidate.resolve())
                    if resolved not in external_paths and resolved not in recorded_paths:
                        files.append((f"docking_config:reference:{len(recorded_paths)}", Path(resolved)))
                        recorded_paths.add(resolved)

        collect_references(parsed)
    if config.receptor:
        files.append(("receptor", config.receptor.resolve()))
    # Deduplicate roles that resolve to the same path while retaining every role.
    return files


def _initialize_staged_run(config: RunConfig, input_seeds: Path | None,
                           external_dependencies: list[dict], run_root: Path | None,
                           published_output: Path) -> None:
    config.validate()
    score_direction = _resolve_score_direction(config)
    protonation = _protonation_config(config.protonation)
    input_files = _input_files(config, external_dependencies)
    crem_database = CReMDatabase(
        config.crem_db, config.crem_set, config.radius_min, config.radius_max,
        config.compatible_query_timeout_seconds, config.compatible_query_memory_mb,
    )
    migrate(config.output_db, utcnow())
    _initialization_stage("after_migration")
    master_seed = config.seed if config.seed is not None else random.SystemRandom().randrange(1, 2**31)
    versions = dependency_versions(_RUN_DEPENDENCIES)
    dependency_metadata = {
        "versions": versions,
        "direct_urls": dependency_provenance(_RUN_DEPENDENCIES),
    }
    receptor_hash = file_sha256(config.receptor) if config.receptor else None
    dock_hash = file_sha256(config.docking_config) if config.docking_config else None
    root = Path(__file__).resolve().parents[2]
    tool_source_hash = _tool_source_hash()
    with connect(config.output_db) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """INSERT INTO run_metadata(id,run_start,tool_git_commit,tool_source_sha256,crem_git_commit,crem_version,crem_db_path,
               crem_db_identity_json,crem_db_schema,crem_set,receptor_sha256,docking_config_sha256,docking_backend,
               docking_score_direction,
               docking_backend_version,protonation_config,agent_provider,agent_model,agent_environment_json,dependency_versions_json,
               random_seed,property_limits_json,radius_min,radius_max,n_seeds,max_successful_dockings,max_dock_batch,
               top_n,min_top_scaffolds,max_ringless_fraction,store_shortlist,ncpu,config_json)
               VALUES (1,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (utcnow(), _tool_commit(root), tool_source_hash, _crem_commit(versions["crem"] or ""), versions["crem"] or "UNKNOWN",
             str(config.crem_db.resolve()), canonical_json(file_identity(config.crem_db)),
             crem_database.info["version"], config.crem_set,
             receptor_hash, dock_hash,
             config.docking_backend, score_direction, versions.get("easydock"), canonical_json(protonation),
             config.agent_provider, config.agent_model,
             canonical_json({"python": os.sys.version.split()[0], "platform": os.sys.platform}),
             canonical_json(dependency_metadata), master_seed, canonical_json(config.limits.__dict__), config.radius_min,
             config.radius_max, config.n_seeds, config.max_successful_dockings, config.max_dock_batch, config.top_n,
             config.min_top_scaffolds, config.max_ringless_fraction, config.store_shortlist, config.ncpu,
             canonical_json(_serializable_config(config, run_root, published_output))),
        )
        _initialization_stage("after_metadata")
        conn.execute("INSERT OR REPLACE INTO setup(key,content) VALUES ('args',?)", (canonical_json({"protonation": protonation["program"]}),))
        for role, path in input_files:
            conn.execute(
                "INSERT OR REPLACE INTO run_input_files(role,original_path,sha256,content) VALUES (?,?,?,?)",
                (role, _stored_run_path(path, run_root), file_sha256(path), path.read_bytes()),
            )
            _initialization_stage(f"after_input:{role}")
        for dependency in external_dependencies:
            required = {"role", "dependency_kind", "resolved_reference", "sha256"}
            if required - set(dependency):
                raise ConfigurationError(f"external dependency is missing fields: {sorted(required - set(dependency))}")
            conn.execute(
                """INSERT INTO run_external_dependencies(role,dependency_kind,resolved_reference,sha256,
                   version,metadata_json,created_at) VALUES (?,?,?,?,?,?,?)""",
                (dependency["role"], dependency["dependency_kind"], dependency["resolved_reference"],
                 dependency["sha256"], dependency.get("version"),
                 canonical_json(dependency.get("metadata", {})), utcnow()),
            )
        metadata = dict(conn.execute("SELECT * FROM run_metadata WHERE id=1").fetchone())
        inputs = [dict(row) for row in conn.execute(
            "SELECT role,sha256 FROM run_input_files ORDER BY role"
        )]
        external = [dict(row) for row in conn.execute(
            """SELECT role,dependency_kind,resolved_reference,sha256,version
               FROM run_external_dependencies ORDER BY role"""
        )]
        manifest_json = canonical_json(
            _docking_protocol_manifest(metadata, inputs, external, versions, tool_source_hash)
        )
        conn.execute(
            """INSERT INTO run_docking_protocol(id,manifest_json,manifest_sha256,created_at)
               VALUES (1,?,?,?)""",
            (manifest_json, hashlib.sha256(manifest_json.encode()).hexdigest(), utcnow()),
        )
        _initialization_stage("after_protocol")
        conn.commit()
    service = AgentService(config.output_db)
    if input_seeds:
        service.add_user_seeds(input_seeds)
    _initialization_stage("after_seeds")


def _validate_initialized_run(db_path: Path, expected_input_seeds: int | None = None) -> None:
    with connect(db_path, readonly=True) as conn:
        if conn.execute("SELECT COUNT(*) FROM run_metadata WHERE id=1").fetchone()[0] != 1:
            raise ConfigurationError("initialized run has invalid metadata")
        if conn.execute(
            "SELECT COUNT(*) FROM schema_migrations WHERE version=?", (SCHEMA_VERSION,)
        ).fetchone()[0] != 1:
            raise ConfigurationError("initialized run has an unexpected schema version")
        protocol = conn.execute(
            "SELECT manifest_json,manifest_sha256 FROM run_docking_protocol WHERE id=1"
        ).fetchone()
        if protocol is None or hashlib.sha256(protocol[0].encode()).hexdigest() != protocol[1]:
            raise ConfigurationError("initialized run has an invalid docking protocol manifest")
        metadata = dict(conn.execute("SELECT * FROM run_metadata WHERE id=1").fetchone())
        seed_count = conn.execute("SELECT COUNT(*) FROM mols WHERE parent_id IS NULL").fetchone()[0]
        if seed_count > metadata["n_seeds"] or (expected_input_seeds is not None and seed_count != expected_input_seeds):
            raise ConfigurationError("initialized run has an inconsistent input seed count")
        checked_tables = (
            "agent_hypotheses", "agent_actions", "agent_rejections",
            "agent_candidate_shortlist", "agent_state_snapshots",
            "agent_environment_snapshots", "agent_analyses",
        )
        if any(
            conn.execute(f'PRAGMA foreign_key_check("{table}")').fetchone() is not None
            for table in checked_tables
        ):
            raise ConfigurationError("initialized run has foreign-key violations")
        inputs = [dict(row) for row in conn.execute(
            "SELECT role,original_path,sha256,content FROM run_input_files ORDER BY role"
        )]
        external = [dict(row) for row in conn.execute(
            """SELECT role,dependency_kind,resolved_reference,sha256,version
               FROM run_external_dependencies ORDER BY role"""
        )]
    expected_protocol = canonical_json(_docking_protocol_manifest(
        metadata, inputs, external, dependency_versions(_DOCKING_DEPENDENCIES),
        _tool_source_hash(),
    ))
    if expected_protocol != protocol[0]:
        raise ConfigurationError("initialized docking protocol does not match authoritative inputs")
    serialized = json.loads(metadata["config_json"])
    production_relative = not Path(serialized["output_db"]).is_absolute()
    if production_relative:
        for key in ("output_db", "docking_config", "receptor"):
            if serialized.get(key) is not None and Path(serialized[key]).is_absolute():
                raise ConfigurationError(f"production run-owned config path is absolute: {key}")
        if any(Path(item["original_path"]).is_absolute() for item in inputs):
            raise ConfigurationError("production run-owned input path is absolute")
    for item in inputs:
        path = _resolve_recorded_path(db_path, item["original_path"])
        if file_sha256(path) != item["sha256"] or hashlib.sha256(item["content"]).hexdigest() != item["sha256"]:
            raise ConfigurationError(f"initialized archived input hash differs: {item['role']}")
    for item in external:
        if item["dependency_kind"] in {"EXECUTABLE", "IMMUTABLE_FILE"}:
            path = Path(item["resolved_reference"])
            if not path.is_absolute() or not path.is_file() or file_sha256(path) != item["sha256"]:
                raise ConfigurationError(f"initialized external dependency differs: {item['role']}")
        elif item["dependency_kind"] == "OCI_IMAGE" and not item["resolved_reference"].endswith(item["sha256"]):
            raise ConfigurationError(f"initialized OCI dependency is not digest-pinned: {item['role']}")
    _initialization_stage("after_validation")


def initialize_run(config: RunConfig, input_seeds: Path | None = None,
                   external_dependencies: list[dict] | None = None,
                   *, run_root: Path | None = None) -> dict:
    """Build a complete run privately and atomically publish its SQLite database."""
    config.validate()
    target = config.output_db.expanduser().absolute()
    if target.exists() and (not target.is_file() or target.stat().st_size):
        raise ConfigurationError(f"output DB already exists; use resume_run: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    lock = target.parent / f".{target.name}.init.lock"
    lock_fd = acquire_initialization_lock(lock)
    try:
        if target.exists() and (not target.is_file() or target.stat().st_size):
            raise ConfigurationError(f"output DB already exists; use resume_run: {target}")
        return _initialize_run_locked(
            config, target, input_seeds, external_dependencies or [], run_root
        )
    finally:
        release_initialization_lock(lock, lock_fd)


def _initialize_run_locked(config: RunConfig, target: Path, input_seeds: Path | None,
                           external_dependencies: list[dict],
                           run_root: Path | None) -> dict:
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{target.name}.init-", suffix=".sqlite", dir=target.parent
    )
    os.close(fd)
    temporary = Path(temporary_name)
    temporary.unlink()
    staged = replace(config, output_db=temporary)
    published = False
    try:
        _initialize_staged_run(
            staged, input_seeds, external_dependencies, run_root, target
        )
        with connect(temporary, readonly=True) as conn:
            expected_seeds = conn.execute(
                "SELECT COUNT(*) FROM mols WHERE parent_id IS NULL"
            ).fetchone()[0]
        _validate_initialized_run(temporary, expected_seeds)
        finalize_sqlite(temporary)
        _initialization_stage("before_publish")
        os.replace(temporary, target)
        published = True
        fsync_directory(target.parent)
        _validate_initialized_run(target, expected_seeds)
        return AgentService(target).inspect_run_state()
    except Exception:
        if published:
            target.unlink(missing_ok=True)
            fsync_directory(target.parent)
        for path in (temporary, Path(str(temporary) + "-wal"), Path(str(temporary) + "-shm")):
            path.unlink(missing_ok=True)
        raise


class AgentService:
    def __init__(self, db_path: Path | str):
        self.repo = RunRepository(db_path)
        self.metadata = self.repo.metadata()
        stored_config = json.loads(self.metadata["config_json"])
        self.crem = CReMDatabase(
            self.metadata["crem_db_path"], self.metadata["crem_set"],
            self.metadata["radius_min"], self.metadata["radius_max"],
            stored_config.get("compatible_query_timeout_seconds", 360.0),
            stored_config.get("compatible_query_memory_mb", 8192),
        )

    @property
    def db_path(self) -> Path:
        return self.repo.path

    def require_active_run(self) -> None:
        self.repo.require_active_run()

    @classmethod
    def resume(cls, db_path: Path | str, expected: RunConfig | None = None) -> "AgentService":
        version = schema_version(db_path)
        if version != SCHEMA_VERSION:
            found = "unversioned" if version is None else str(version)
            raise ConfigurationError(
                f"run DB schema is {found}, expected {SCHEMA_VERSION}; "
                "ordinary resume does not perform migrations"
            )
        service = cls(db_path)
        service._verify_current_inputs()
        if expected:
            expected.validate()
            comparisons = {
                "crem_db_path": str(expected.crem_db.resolve()), "crem_set": expected.crem_set,
                "docking_backend": expected.docking_backend, "max_successful_dockings": expected.max_successful_dockings,
                "max_dock_batch": expected.max_dock_batch, "radius_min": expected.radius_min, "radius_max": expected.radius_max,
                "compatible_query_timeout_seconds": expected.compatible_query_timeout_seconds,
                "compatible_query_memory_mb": expected.compatible_query_memory_mb,
                "allow_agent_early_stop": expected.allow_agent_early_stop,
            }
            stored_config = json.loads(service.metadata["config_json"])
            mismatches = {}
            for key, expected_value in comparisons.items():
                if key == "allow_agent_early_stop":
                    actual = bool(stored_config.get(key, False))
                elif key.startswith("compatible_query_"):
                    actual = stored_config.get(key)
                else:
                    actual = service.metadata[key]
                if actual != expected_value:
                    mismatches[key] = (actual, expected_value)
            if mismatches:
                raise ConfigurationError(f"restart configuration mismatch: {mismatches}")
            if file_identity(expected.crem_db) != json.loads(service.metadata["crem_db_identity_json"]):
                raise ConfigurationError("CReM DB filesystem identity differs from the initialized run")
            if canonical_json(_protonation_config(expected.protonation)) != service.metadata["protonation_config"]:
                raise ConfigurationError("protonation program/container or container hash differs from the initialized run")
        return service

    def _verify_current_inputs(self) -> None:
        crem_path = Path(self.metadata["crem_db_path"])
        try:
            current_identity = file_identity(crem_path)
        except OSError as exc:
            raise ConfigurationError("CReM DB is missing or is not a regular file") from exc
        try:
            recorded_identity = json.loads(self.metadata["crem_db_identity_json"])
        except (TypeError, json.JSONDecodeError) as exc:
            raise ConfigurationError("stored CReM DB filesystem identity is invalid") from exc
        if current_identity != recorded_identity:
            raise ConfigurationError("CReM DB filesystem identity differs from the initialized run")
        if self.crem.info.get("version") != self.metadata["crem_db_schema"]:
            raise ConfigurationError("CReM DB schema differs from the initialized run")
        if self.crem.fragment_set != self.metadata["crem_set"]:
            raise ConfigurationError("CReM fragment set differs from the initialized run")
        with connect(self.db_path, readonly=True) as conn:
            archived = [dict(row) for row in conn.execute(
                "SELECT role,original_path,sha256 FROM run_input_files ORDER BY role"
            )]
            dependencies = [dict(row) for row in conn.execute(
                "SELECT role,dependency_kind,resolved_reference,sha256 FROM run_external_dependencies ORDER BY role"
            )]
        for item in archived:
            path = _resolve_recorded_path(self.db_path, item["original_path"])
            if not path.is_file() or file_sha256(path) != item["sha256"]:
                raise ConfigurationError(f"restart input differs from archived {item['role']}: {path}")
        for item in dependencies:
            if item["dependency_kind"] in {"EXECUTABLE", "IMMUTABLE_FILE"}:
                path = Path(item["resolved_reference"])
                if not path.is_file() or file_sha256(path) != item["sha256"]:
                    raise ConfigurationError(f"external dependency differs from initialized {item['role']}: {path}")
            elif item["dependency_kind"] == "OCI_IMAGE":
                if not item["resolved_reference"].endswith(item["sha256"]):
                    raise ConfigurationError(f"invalid pinned OCI dependency metadata for {item['role']}")
        archived_roles = {item["role"] for item in archived}
        config = json.loads(self.metadata["config_json"])
        for role, key, hash_key in (("docking_config", "docking_config", "docking_config_sha256"),
                                    ("receptor", "receptor", "receptor_sha256")):
            value = config.get(key)
            expected_hash = self.metadata.get(hash_key)
            if role not in archived_roles and value and expected_hash:
                path = Path(value).expanduser().resolve()
                if not Path(value).is_absolute():
                    path = resolve_run_path(self.db_path.parent, value)
                if not path.is_file() or file_sha256(path) != expected_hash:
                    raise ConfigurationError(f"restart {role} is missing or differs from the initialized run")
        protonation = json.loads(self.metadata["protonation_config"] or "{}")
        if protonation.get("kind") == "apptainer_sif":
            path = Path(protonation["program"])
            if not path.is_file() or file_sha256(path) != protonation.get("sha256"):
                raise ConfigurationError("protonation container is missing or changed since initialization")

    def _verify_docking_protocol(self) -> None:
        self._verify_current_inputs()
        with connect(self.db_path, readonly=True) as conn:
            protocol = conn.execute("SELECT * FROM run_docking_protocol WHERE id=1").fetchone()
            inputs = [dict(row) for row in conn.execute(
                "SELECT role,sha256 FROM run_input_files ORDER BY role"
            )]
            external = [dict(row) for row in conn.execute(
                """SELECT role,dependency_kind,resolved_reference,sha256,version
                   FROM run_external_dependencies ORDER BY role"""
            )]
            metadata = dict(conn.execute("SELECT * FROM run_metadata WHERE id=1").fetchone())
        if protocol is None:
            raise ConfigurationError(
                "run predates frozen docking protocols; reinitialize it through the trusted service administrator"
            )
        stored_json = protocol["manifest_json"]
        stored_hash = hashlib.sha256(stored_json.encode()).hexdigest()
        if stored_hash != protocol["manifest_sha256"]:
            raise ConfigurationError("stored docking protocol manifest hash is invalid")
        current = _docking_protocol_manifest(
            metadata, inputs, external, dependency_versions(_DOCKING_DEPENDENCIES),
            _tool_source_hash(),
        )
        if canonical_json(current) != stored_json:
            raise ConfigurationError("frozen docking protocol differs from run initialization")

    def inspect_run_state(self) -> dict:
        with connect(self.db_path, readonly=True) as conn:
            seeds = conn.execute("SELECT COUNT(*) FROM mols WHERE parent_id IS NULL").fetchone()[0]
            docked_seeds = conn.execute("SELECT COUNT(*) FROM mols WHERE parent_id IS NULL AND docking_status='SUCCESS'").fetchone()[0]
            iteration = conn.execute("SELECT * FROM agent_iterations ORDER BY iteration_id DESC LIMIT 1").fetchone()
            iteration_state = dict(iteration) if iteration else None
            if iteration_state is not None:
                counts = self.repo._iteration_docking_counts(conn, iteration_state["iteration_id"])
                iteration_state["number_docking_successful"] = counts["successful"]
                iteration_state["number_docking_failed"] = counts["failed"]
                rejection_counts = self.repo._rejection_counts(conn, iteration_state["iteration_id"])
                iteration_state["duplicate_count"] = rejection_counts["duplicate"]
                iteration_state["number_physchem_failed"] = rejection_counts["physchem"]
                generation_counts = self.repo._iteration_generation_counts(
                    conn, iteration_state["iteration_id"]
                )
                iteration_state["number_generated_candidates"] = generation_counts["generated"]
                iteration_state["number_chemically_valid"] = generation_counts["chemically_valid"]
                iteration_state["number_transformation_steps"] = generation_counts["transformation_steps"]
            snapshot = conn.execute("SELECT * FROM agent_state_snapshots ORDER BY iteration_id DESC LIMIT 1").fetchone()
            failures = conn.execute("SELECT COUNT(*) FROM mols WHERE docking_status='FAILED'").fetchone()[0]
            run_state = conn.execute(
                "SELECT n_seeds,final_stop_reason FROM run_metadata WHERE id=1"
            ).fetchone()
            if run_state is None:
                raise ConfigurationError("run metadata is missing")
            protocol = conn.execute(
                "SELECT manifest_sha256 FROM run_docking_protocol WHERE id=1"
            ).fetchone()
        return {
            "seeds": seeds,
            "required_seeds": int(run_state["n_seeds"]),
            "missing_seeds": max(int(run_state["n_seeds"]) - int(seeds), 0),
            "successfully_docked_seeds": docked_seeds, "budget": self.repo.budget_status(),
            "agent_provider": self.metadata["agent_provider"],
            "agent_model": self.metadata["agent_model"],
            "latest_iteration": iteration_state,
            "latest_state_snapshot": dict(snapshot) if snapshot else None,
            "known_molecules": len(self.repo.known_smiles()), "docking_failures": failures,
            "top_status": self.top_status(), "stopped": run_state["final_stop_reason"] is not None,
            "docking_protocol_sha256": protocol[0] if protocol else None,
        }

    def progress_status(self) -> dict:
        """Return a compact, read-only status for launcher progress reporting."""
        with connect(self.db_path, readonly=True) as conn:
            metadata = conn.execute(
                """SELECT max_successful_dockings,docking_score_direction,final_stop_reason,n_seeds
                   FROM run_metadata WHERE id=1"""
            ).fetchone()
            if metadata is None:
                raise ConfigurationError("run metadata is missing")
            iteration = conn.execute(
                """SELECT iteration_id,status FROM agent_iterations
                   ORDER BY iteration_id DESC LIMIT 1"""
            ).fetchone()
            generated = int(conn.execute(
                """SELECT COALESCE(SUM(returned_candidates),0)
                   FROM agent_generation_events WHERE scope='IN_RUN'"""
            ).fetchone()[0])
            molecules = conn.execute(
                """SELECT
                       SUM(CASE WHEN parent_id IS NULL THEN 1 ELSE 0 END),
                       SUM(CASE WHEN parent_id IS NULL AND docking_status='SUCCESS' THEN 1 ELSE 0 END),
                       SUM(CASE WHEN parent_id IS NOT NULL THEN 1 ELSE 0 END),
                       SUM(CASE WHEN parent_id IS NOT NULL AND docking_status='PENDING' THEN 1 ELSE 0 END),
                       SUM(CASE WHEN parent_id IS NOT NULL AND docking_status='SUCCESS'
                                     AND docking_score IS NOT NULL THEN 1 ELSE 0 END),
                       SUM(CASE WHEN parent_id IS NOT NULL AND docking_status='FAILED' THEN 1 ELSE 0 END)
                   FROM mols"""
            ).fetchone()
            score_aggregate = (
                "MAX" if metadata["docking_score_direction"] == "maximize" else "MIN"
            )
            best = conn.execute(
                f"""SELECT {score_aggregate}(docking_score) FROM mols
                    WHERE docking_status='SUCCESS' AND docking_score IS NOT NULL"""
            ).fetchone()[0]
        successful = int(molecules[4] or 0)
        maximum = int(metadata["max_successful_dockings"])
        return {
            "iteration": int(iteration["iteration_id"]) if iteration else None,
            "iteration_status": iteration["status"] if iteration else "SEEDING",
            "generated_candidates": generated,
            "submitted_molecules": int(molecules[2] or 0),
            "pending_molecules": int(molecules[3] or 0),
            "successful_generated_dockings": successful,
            "failed_generated_dockings": int(molecules[5] or 0),
            "seed_molecules": int(molecules[0] or 0),
            "required_seeds": int(metadata["n_seeds"]),
            "missing_seeds": max(int(metadata["n_seeds"]) - int(molecules[0] or 0), 0),
            "successfully_docked_seeds": int(molecules[1] or 0),
            "best_raw_docking_score": best,
            "score_direction": metadata["docking_score_direction"],
            "remaining_budget": max(maximum - successful, 0),
            "maximum_budget": maximum,
            "stopped": metadata["final_stop_reason"] is not None,
        }

    def add_user_seeds(self, path: Path) -> list[str]:
        self.require_active_run()
        candidates = []
        suffix = path.suffix.lower()
        if suffix in {".smi", ".smiles"}:
            for line_no, line in enumerate(path.read_text().splitlines(), 1):
                if line.strip() and not line.lstrip().startswith("#"):
                    candidates.append((line.split()[0], f"input line {line_no}"))
        elif suffix in {".sdf", ".mol"}:
            for i, mol in enumerate(Chem.SDMolSupplier(str(path), removeHs=False), 1):
                if mol is not None:
                    candidates.append((Chem.MolToSmiles(mol, isomericSmiles=True), f"input record {i}"))
        else:
            raise ConfigurationError("input seeds must be SMI/SMILES/SDF/MOL")
        unique = []
        seen = set()
        for smi, source in candidates:
            can, props = validate_final(select_stereoisomer(smi), self._limits())
            if can not in seen:
                seen.add(can)
                unique.append((can, props, source))
        if len(unique) > self.metadata["n_seeds"]:
            raise ConfigurationError("input contains more than 10 valid unique seeds")
        current = self._seed_count()
        if current + len(unique) > self.metadata["n_seeds"]:
            raise ConfigurationError("input seeds would exceed the fixed seed count")
        input_sha256 = file_sha256(path)
        return self.repo.insert_seed_batch([
            {
                "smiles": smi, "props": props, "provenance": "USER_INPUT",
                "rationale": f"User-provided seed from {source}",
                "metrics": {"input_sha256": input_sha256},
            }
            for smi, props, source in unique
        ], expected_existing_count=current)

    def select_crem_seeds(self, selections: list[dict]) -> list[str]:
        self.require_active_run()
        current = self._seed_count()
        remaining = self.metadata["n_seeds"] - current
        if len(selections) != remaining:
            raise ConfigurationError(f"exactly {remaining} autonomous CReM seed selections are required")
        prepared = []
        for selection in selections:
            try:
                fragment_id = int(selection["fragment_id"])
                membership_row_id = int(selection["membership_row_id"])
            except (KeyError, TypeError, ValueError) as exc:
                raise ConfigurationError(
                    "each seed selection requires integer fragment_id and membership_row_id"
                ) from exc
            fragment = self.crem.seed_fragment(fragment_id, membership_row_id)
            policy = selection.get("stereoisomer_policy")
            explicit = selection.get("stereoisomer_smiles")
            if policy not in (None, "DETERMINISTIC_RANDOM"):
                raise ConfigurationError(
                    "stereoisomer_policy must be DETERMINISTIC_RANDOM when supplied"
                )
            if policy is not None and explicit is not None:
                raise ConfigurationError(
                    "provide stereoisomer_smiles or stereoisomer_policy, not both"
                )
            stereo_record = None
            if policy == "DETERMINISTIC_RANDOM":
                stereo_seed = stable_child_seed(
                    self.metadata["random_seed"], "seed-stereoisomer", fragment_id
                )
                selected, stereo_record = select_deterministic_random_stereoisomer(
                    fragment["capped_smiles"], stereo_seed
                )
            else:
                selected = select_stereoisomer(fragment["capped_smiles"], explicit)
                if explicit is not None:
                    stereo_record = {"policy": "EXPLICIT", "selected_smiles": selected}
            smi, props = validate_final(selected, self._limits())
            metrics = dict(selection.get("metrics", {}))
            if stereo_record is not None:
                metrics["stereoisomer_selection"] = stereo_record
            prepared.append({
                "smiles": smi, "props": props, "provenance": "AGENT_CREM_SELECTION",
                "rationale": selection["rationale"], "metrics": metrics,
                "source_fragment_id": fragment_id,
                "source_fragment_smiles": fragment["core_smi"],
                "fragment_set": self.metadata["crem_set"],
            })
        return self.repo.insert_seed_batch(prepared, expected_existing_count=current)

    def start_iteration(self, observation: str | None = None) -> dict:
        self.require_active_run()
        if self._seed_count() != self.metadata["n_seeds"]:
            raise StateError("all 10 seeds must be selected once before optimization iterations")
        with connect(self.db_path, readonly=True) as conn:
            pending = conn.execute("SELECT COUNT(*) FROM mols WHERE parent_id IS NULL AND docking_status='PENDING'").fetchone()[0]
            successful = conn.execute("SELECT COUNT(*) FROM mols WHERE parent_id IS NULL AND docking_status='SUCCESS'").fetchone()[0]
        if pending:
            raise StateError("seed docking must finish before optimization iteration 1")
        if not successful:
            raise StateError("at least one seed must dock successfully before optimization")
        return self.repo.start_iteration(observation)

    def _generation_context(self, iteration: int | None, scope: str | None,
                            *, allow_posthoc: bool) -> tuple[int | None, str]:
        if scope not in (None, "IN_RUN", "POSTHOC"):
            raise ConfigurationError("generation scope must be IN_RUN or POSTHOC")
        if scope == "POSTHOC":
            if not allow_posthoc:
                raise ConfigurationError("this generation operation cannot be POSTHOC")
            if iteration is not None:
                raise ConfigurationError("POSTHOC generation cannot name an optimization iteration")
            with connect(self.db_path, readonly=True) as conn:
                if conn.execute(
                    """SELECT 1 FROM agent_iterations
                       WHERE status NOT IN ('COMPLETE','FAILED','ABORTED')"""
                ).fetchone() is not None:
                    raise StateError("POSTHOC generation is not allowed while an iteration is open")
            return None, "POSTHOC"
        with connect(self.db_path, readonly=True) as conn:
            self.repo._require_active_run(conn)
            rows = conn.execute(
                """SELECT iteration_id FROM agent_iterations
                   WHERE status NOT IN ('COMPLETE','FAILED','ABORTED') ORDER BY iteration_id"""
            ).fetchall()
            if len(rows) != 1:
                raise StateError("generation requires exactly one open iteration or explicit POSTHOC scope")
            open_iteration = int(rows[0][0])
            if iteration is not None and iteration != open_iteration:
                raise StateError(f"generation iteration {iteration} is not the open iteration {open_iteration}")
            return open_iteration, "IN_RUN"

    @staticmethod
    def _generation_identity(*, iteration: int | None, scope: str, tool: str,
                             event_key: str | None, request: dict) -> dict:
        if event_key is None:
            event_key = uuid.uuid4().hex
        if not isinstance(event_key, str) or not event_key.strip() or len(event_key) > 256:
            raise ConfigurationError("event_key must be a non-empty string of at most 256 characters")
        request_json = canonical_json(request)
        if len(request_json.encode()) > 262_144:
            raise ConfigurationError("normalized generation request exceeds 256 KiB")
        request_sha256 = hashlib.sha256(request_json.encode()).hexdigest()
        event_id = hashlib.sha256(canonical_json({
            "iteration": iteration, "scope": scope, "tool": tool, "event_key": event_key,
        }).encode()).hexdigest()
        return {
            "event_id": event_id, "event_key": event_key, "request_json": request_json,
            "request_sha256": request_sha256,
        }

    def _check_generation_event(self, identity: dict) -> bool:
        with connect(self.db_path, readonly=True) as conn:
            row = conn.execute(
                "SELECT request_sha256 FROM agent_generation_events WHERE event_id=?",
                (identity["event_id"],),
            ).fetchone()
        if row is not None and row[0] != identity["request_sha256"]:
            raise StateError("generation event_key was already used with a different request")
        return row is not None

    def _record_generation_event(
        self, conn, *, identity: dict, iteration: int | None, scope: str, tool: str,
        candidate_token: str | None, returned: int, chemically_valid: int,
        transformation_steps: int, page_offset: int | None, page_limit: int | None,
        truncated: bool | None, next_offset: int | None, result_payload: dict,
    ) -> bool:
        if scope == "IN_RUN":
            self.repo._require_active_run(conn)
            self.repo._require_open_iteration(conn, int(iteration))
        result_sha256 = hashlib.sha256(canonical_json(result_payload).encode()).hexdigest()
        existing = conn.execute(
            """SELECT request_sha256,result_sha256 FROM agent_generation_events
               WHERE event_id=?""",
            (identity["event_id"],),
        ).fetchone()
        if existing is not None:
            if existing["request_sha256"] != identity["request_sha256"]:
                raise StateError("generation event_key was already used with a different request")
            if existing["result_sha256"] != result_sha256:
                raise StateError("replayed generation event produced a different canonical result")
            inserted = False
        else:
            conn.execute(
                """INSERT INTO agent_generation_events(
                   event_id,iteration_id,scope,event_key,tool,request_sha256,request_summary_json,
                   candidate_token,returned_candidates,chemically_valid_candidates,
                   transformation_steps,page_offset,page_limit,truncated,next_offset,result_sha256,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (identity["event_id"], iteration, scope, identity["event_key"], tool,
                 identity["request_sha256"], identity["request_json"], candidate_token,
                 returned, chemically_valid, transformation_steps, page_offset, page_limit,
                 None if truncated is None else int(truncated), next_offset, result_sha256, utcnow()),
            )
            inserted = True
        if iteration is not None:
            self.repo._reconcile_iteration_generation_counts(conn, iteration)
        return inserted

    @staticmethod
    def _generation_metadata(identity: dict, iteration: int | None, scope: str,
                             inserted: bool) -> dict:
        return {
            "event_id": identity["event_id"], "event_key": identity["event_key"],
            "iteration": iteration, "scope": scope,
            "status": "recorded" if inserted else "reused",
        }

    def apply_crem_operation(self, *, iteration: int | None = None, scope: str | None = None,
                             event_key: str | None = None, **parameters) -> dict:
        iteration, scope = self._generation_context(iteration, scope, allow_posthoc=True)
        identity = self._generation_identity(
            iteration=iteration, scope=scope, tool="apply_crem_operation",
            event_key=event_key, request=parameters,
        )
        self._check_generation_event(identity)
        result = self.crem.apply(**parameters)
        with connect(self.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            inserted = self._record_generation_event(
                conn, identity=identity, iteration=iteration, scope=scope,
                tool="apply_crem_operation", candidate_token=None,
                returned=result["returned"], chemically_valid=result["returned"],
                transformation_steps=0, page_offset=result["offset"], page_limit=result["limit"],
                truncated=result["truncated"], next_offset=result["next_offset"],
                result_payload=result,
            )
        return {**result, "generation_event": self._generation_metadata(
            identity, iteration, scope, inserted)}

    def apply_path(self, steps: list[dict], primary_parent_id: str | None = None,
                   source_mol_ids: list[str] | None = None, candidate_token: str | None = None,
                   iteration: int | None = None, event_key: str | None = None) -> dict:
        iteration, scope = self._generation_context(iteration, None, allow_posthoc=False)
        request = {
            "steps": steps, "primary_parent_id": primary_parent_id,
            "source_mol_ids": source_mol_ids, "candidate_token": candidate_token,
        }
        identity = self._generation_identity(
            iteration=iteration, scope=scope, tool="apply_multistep_path",
            event_key=event_key, request=request,
        )
        self._check_generation_event(identity)
        maximum = json.loads(self.metadata["config_json"]).get("max_path_steps")
        if not steps:
            raise ConfigurationError("a CReM path must contain at least one step")
        prior_steps: list[dict] = []
        if candidate_token:
            with connect(self.db_path, readonly=True) as conn:
                token_row = conn.execute(
                    "SELECT * FROM agent_candidate_tokens WHERE token=? AND consumed_at IS NULL", (candidate_token,)
                ).fetchone()
            if token_row is None:
                raise StateError("unknown or already-consumed candidate token")
            token_row = dict(token_row)
            if primary_parent_id is not None and primary_parent_id != token_row["primary_parent_mol_id"]:
                raise StateError("candidate token primary parent mismatch")
            primary_parent_id = token_row["primary_parent_mol_id"]
            prior_steps = json.loads(token_row["requested_steps_json"])
            initial_smiles = token_row["final_transient_smiles"]
            inherited_sources = json.loads(token_row["source_mol_ids_json"])
        else:
            if primary_parent_id is None:
                raise ConfigurationError("primary_parent_id is required when no candidate_token is supplied")
            initial_smiles = None
            inherited_sources = []
        complete_steps = prior_steps + steps
        if maximum is not None and len(complete_steps) > maximum:
            raise ConfigurationError(f"path has {len(complete_steps)} steps; configured safety limit is {maximum}")
        parent = self.repo.molecule(primary_parent_id)["molecule"]
        if parent["docking_status"] != "SUCCESS":
            raise StateError("primary parent must be successfully docked")
        source_ids = list(dict.fromkeys(inherited_sources + (source_mol_ids or [primary_parent_id])))
        if primary_parent_id not in source_ids:
            source_ids.insert(0, primary_parent_id)
        for index, step in enumerate(complete_steps, 1):
            if step.get("operation") == "link":
                if step.get("second_smiles") is not None:
                    raise ConfigurationError("persistable link paths must use second_source_id, not agent-supplied second_smiles")
                if step.get("second_source_id") not in source_ids:
                    raise ConfigurationError(f"link step {index} must name a persisted source in source_mol_ids")
        source_smis = {x: self.repo.molecule(x)["molecule"]["smi"] for x in source_ids}
        extension = self.crem.apply_path(initial_smiles or parent["smi"], steps, source_smis)
        final_smi = canonical_smiles(extension[-1]["product_smiles"])
        props = properties(final_smi)
        reasons = filter_reasons(props, self._limits())
        # Store agent requests, not enriched products, then replay from the original parent on submission.
        complete_path = self.crem.apply_path(parent["smi"], complete_steps, source_smis)
        if canonical_smiles(complete_path[-1]["product_smiles"]) != final_smi:
            raise StateError("candidate extension does not replay to the same molecule from its primary parent")
        token_payload = canonical_json({"parent": primary_parent_id, "sources": source_ids,
                                        "steps": complete_steps, "path": complete_path})
        token = hashlib.sha256(token_payload.encode()).hexdigest()
        token_values = (
            primary_parent_id,
            canonical_json(source_ids),
            canonical_json(complete_steps),
            canonical_json(complete_path),
            final_smi,
        )
        returned = sum(x.get("enumerated_products", 0) for x in extension)
        result_payload = {
            "candidate_token": token, "final_smiles": final_smi, "properties": props.to_dict(),
            "filter_reasons": reasons, "eligible_for_docking": not reasons, "path": complete_path,
            "stereoisomers": stereoisomers(final_smi), "source_mol_ids": source_ids,
            "executed_transformation_steps": len(steps), "enumerated_products": returned,
        }
        with connect(self.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            self.repo._require_active_run(conn)
            conn.execute(
                """INSERT INTO agent_candidate_tokens(token,primary_parent_mol_id,source_mol_ids_json,
                   requested_steps_json,replayed_path_json,final_transient_smiles,created_at)
                   VALUES (?,?,?,?,?,?,?) ON CONFLICT(token) DO NOTHING""",
                (token, *token_values, utcnow()),
            )
            token_row = conn.execute(
                """SELECT primary_parent_mol_id,source_mol_ids_json,requested_steps_json,
                          replayed_path_json,final_transient_smiles,consumed_at,final_mol_id
                   FROM agent_candidate_tokens WHERE token=?""",
                (token,),
            ).fetchone()
            if token_row is None or tuple(token_row[:5]) != token_values:
                raise StateError("candidate token conflicts with different persisted provenance")
            consumed_at = token_row["consumed_at"]
            final_mol_id = token_row["final_mol_id"]
            if consumed_at is not None and final_mol_id is None:
                raise StateError("consumed candidate token has no final molecule")
            inserted = self._record_generation_event(
                conn, identity=identity, iteration=iteration, scope=scope,
                tool="apply_multistep_path", candidate_token=token,
                returned=returned, chemically_valid=returned,
                transformation_steps=len(steps), page_offset=None, page_limit=None,
                truncated=None, next_offset=None, result_payload=result_payload,
            )
        return {
            "status": "already_consumed" if consumed_at is not None else "ready",
            "final_mol_id": final_mol_id, **result_payload,
            "generation_event": self._generation_metadata(identity, iteration, scope, inserted),
        }

    def submit_for_docking(self, *, iteration: int, hypothesis_id: int | None, candidate_token: str,
                           rationale: str, expected_effect: str,
                           stereoisomer_smiles: str | None = None,
                           event_key: str | None = None) -> str:
        self.require_active_run()
        with connect(self.db_path, readonly=True) as conn:
            row = conn.execute("SELECT * FROM agent_candidate_tokens WHERE token=? AND consumed_at IS NULL",
                               (candidate_token,)).fetchone()
        if row is None:
            raise StateError("unknown or already-consumed candidate token")
        row = dict(row)
        primary_parent_id = row["primary_parent_mol_id"]
        source_mol_ids = json.loads(row["source_mol_ids_json"])
        steps = json.loads(row["requested_steps_json"])
        parent = self.repo.molecule(primary_parent_id)["molecule"]
        source_smis = {x: self.repo.molecule(x)["molecule"]["smi"] for x in source_mol_ids}
        path = self.crem.apply_path(parent["smi"], steps, source_smis)
        replayed = canonical_smiles(path[-1]["product_smiles"])
        if replayed != row["final_transient_smiles"]:
            raise StateError("candidate token failed deterministic CReM provenance replay")
        selected = select_stereoisomer(replayed, stereoisomer_smiles)
        try:
            smi, _ = validate_final(selected, self._limits())
        except ChemistryError:
            can = canonical_smiles(selected)
            reasons = filter_reasons(properties(can), self._limits())
            if not reasons:
                raise
            self.repo.record_rejection_event(
                iteration, "PHYSICOCHEM_FILTER",
                {"candidate_token": candidate_token, "filter_reasons": reasons},
                can, hypothesis_id, candidate_token, event_key, path,
            )
            raise
        seed = stable_child_seed(self.metadata["random_seed"], iteration, smi, len(path))
        try:
            return self.repo._insert_candidate_action(
                iteration=iteration, hypothesis_id=hypothesis_id, primary_parent_id=primary_parent_id,
                source_mol_ids=source_mol_ids, final_smiles=smi, path=path,
                rationale=rationale, expected_effect=expected_effect, deterministic_seed=seed,
                candidate_token=candidate_token,
            )
        except DuplicateMoleculeError:
            self.repo.record_rejection_event(
                iteration, "DUPLICATE", {"candidate_token": candidate_token},
                smi, hypothesis_id, candidate_token, event_key, path,
            )
            raise

    def dock_seeds(self, fake: bool = False, failures: set[str] | None = None) -> dict:
        self.require_active_run()
        if self._seed_count() != self.metadata["n_seeds"]:
            raise StateError("all seeds must be selected before initial docking")
        if not fake:
            self._verify_docking_protocol()
        adapter = FakeDockingAdapter(failures=failures) if fake else self._real_docking_adapter()
        return dock_pending(self.repo, 0, self.metadata["ncpu"], self.metadata["docking_backend"], adapter)

    def dock_pending(self, iteration: int, fake: bool = False, failures: set[str] | None = None) -> dict:
        self.require_active_run()
        if fake:
            adapter = FakeDockingAdapter(failures=failures)
        else:
            self._verify_docking_protocol()
            adapter = self._real_docking_adapter()
        return dock_pending(self.repo, iteration, self.metadata["ncpu"], self.metadata["docking_backend"], adapter)

    def _real_docking_adapter(self) -> EasyDockAdapter:
        with connect(self.db_path, readonly=True) as conn:
            row = conn.execute("SELECT original_path FROM run_input_files WHERE role='docking_config'").fetchone()
        if row is None:
            raise ConfigurationError("real docking requires an archived docking_config")
        protonation = json.loads(self.metadata["protonation_config"])["program"]
        return EasyDockAdapter(
            self.metadata["docking_backend"], _resolve_recorded_path(self.db_path, row[0]), protonation
        )

    def record_shortlist(self, iteration: int, candidates: list[dict]) -> int:
        self.require_active_run()
        maximum = self.metadata["store_shortlist"]
        if maximum == 0:
            return 0
        with connect(self.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            self.repo._require_active_run(conn)
            self.repo._require_open_iteration(conn, iteration)
            for item in candidates:
                smi = canonical_smiles(item["candidate_smiles"])
                conn.execute(
                    """INSERT INTO agent_candidate_shortlist(iteration_id,source_mol_ids_json,candidate_smiles,
                       proposed_path_json,metrics_json,agent_rank,reason,selected) VALUES (?,?,?,?,?,?,?,?)
                       ON CONFLICT(iteration_id,candidate_smiles) DO UPDATE SET metrics_json=excluded.metrics_json,
                       agent_rank=excluded.agent_rank,reason=excluded.reason,selected=excluded.selected""",
                    (iteration, canonical_json(item.get("source_mol_ids", [])), smi, canonical_json(item.get("path", [])),
                     canonical_json(item.get("metrics", {})), item.get("rank"), item["reason"], int(item.get("selected", False))),
                )
            stored = conn.execute(
                "SELECT COUNT(*) FROM agent_candidate_shortlist WHERE iteration_id=?", (iteration,)
            ).fetchone()[0]
            if stored > maximum:
                raise ConfigurationError(f"shortlist exceeds configured maximum {maximum}")
            conn.execute("UPDATE agent_iterations SET number_shortlisted=? WHERE iteration_id=?", (stored, iteration))
        return stored

    @staticmethod
    def _validate_environment_payload(packages: list[dict], provenance: dict) -> tuple[str, str]:
        if not isinstance(packages, list) or len(packages) > 5000 or not isinstance(provenance, dict):
            raise ConfigurationError("environment packages/provenance must be bounded structured JSON")
        for package in packages:
            if (not isinstance(package, dict) or not isinstance(package.get("name"), str)
                    or not package["name"].strip() or len(package["name"]) > 128
                    or not isinstance(package.get("version"), (str, type(None)))):
                raise ConfigurationError("each environment package requires a name and optional string version")
        try:
            packages_json = json.dumps(
                sanitize_provenance(packages), sort_keys=True, separators=(",", ":"), allow_nan=False
            )
            provenance_json = json.dumps(
                sanitize_provenance(provenance), sort_keys=True, separators=(",", ":"), allow_nan=False
            )
        except (TypeError, ValueError) as exc:
            raise ConfigurationError(f"environment snapshot contains invalid JSON: {exc}") from exc
        if len(packages_json.encode()) + len(provenance_json.encode()) > 2_000_000:
            raise ConfigurationError("environment snapshot exceeds the 2,000,000-byte limit")
        return packages_json, provenance_json

    def record_service_environment_snapshot(self, rationale: str, iteration: int | None = None) -> dict:
        self.require_active_run()
        if not rationale.strip():
            raise ConfigurationError("a service-environment snapshot rationale is required")
        packages = environment_inventory()
        packages_json, provenance_json = self._validate_environment_payload(
            packages, {"captured_by": "crem-agent-svc", "authoritative_scope": "deterministic_service"}
        )
        with connect(self.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            self.repo._require_active_run(conn)
            cur = conn.execute(
                """INSERT INTO agent_environment_snapshots(iteration_id,rationale,packages_json,
                   environment_kind,provenance_json,created_at) VALUES (?,?,?,'SERVICE',?,?)""",
                (iteration, rationale, packages_json, provenance_json, utcnow()),
            )
            snapshot_id = int(cur.lastrowid)
        return {"environment_snapshot_id": snapshot_id, "environment_kind": "SERVICE",
                "package_count": len(packages), "rationale": rationale}

    def record_environment_snapshot(self, rationale: str, iteration: int | None = None) -> dict:
        """Compatibility alias; this always records the deterministic service environment."""
        result = self.record_service_environment_snapshot(rationale, iteration)
        return {**result, "compatibility_alias": "record_service_environment_snapshot"}

    def record_analysis_environment(self, *, rationale: str, packages: list[dict],
                                    provenance: dict, iteration: int | None = None) -> dict:
        self.require_active_run()
        if not rationale.strip():
            raise ConfigurationError("an analysis-environment snapshot rationale is required")
        packages_json, provenance_json = self._validate_environment_payload(packages, provenance)
        with connect(self.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            self.repo._require_active_run(conn)
            cur = conn.execute(
                """INSERT INTO agent_environment_snapshots(iteration_id,rationale,packages_json,
                   environment_kind,provenance_json,created_at) VALUES (?,?,?,'ANALYSIS',?,?)""",
                (iteration, rationale, packages_json, provenance_json, utcnow()),
            )
            snapshot_id = int(cur.lastrowid)
        return {"environment_snapshot_id": snapshot_id, "environment_kind": "ANALYSIS",
                "package_count": len(packages), "rationale": rationale}

    def record_imported_artifact(self, *, artifact_id: str, logical_name: str,
                                 artifact_type: str, sha256: str, size_bytes: int,
                                 relative_path: str, metadata: dict) -> dict:
        """Record a file already copied into service-owned storage by the boundary layer."""
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", logical_name):
            raise ConfigurationError("logical_name must be a simple 1..128 character name")
        if not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", artifact_type):
            raise ConfigurationError("artifact_type must be an uppercase identifier")
        if not re.fullmatch(r"[0-9a-f]{64}", sha256) or size_bytes < 0:
            raise ConfigurationError("invalid artifact hash or size")
        if not relative_path.startswith("artifacts/") or ".." in Path(relative_path).parts:
            raise ConfigurationError("artifact path is outside service-owned artifact storage")
        with connect(self.db_path) as conn:
            conn.execute(
                """INSERT INTO agent_artifacts(artifact_id,logical_name,artifact_type,sha256,size_bytes,
                   relative_path,metadata_json,created_at) VALUES (?,?,?,?,?,?,?,?)""",
                (artifact_id, logical_name, artifact_type, sha256, size_bytes, relative_path,
                 canonical_json(metadata), utcnow()),
            )
        return {"artifact_id": artifact_id, "logical_name": logical_name,
                "artifact_type": artifact_type, "sha256": sha256, "size_bytes": size_bytes}

    def record_custom_analysis(self, *, analysis_type: str, parameters: dict,
                               result: dict | list, provenance: dict,
                               mol_id: str | None = None, iteration: int | None = None,
                               artifact_ids: list[str] | None = None) -> dict:
        """Persist agent-generated evidence without interpreting it as canonical truth."""
        if not re.fullmatch(r"[A-Z][A-Z0-9_]{1,63}", analysis_type):
            raise ConfigurationError("analysis_type must be an uppercase identifier of 2..64 characters")
        if not isinstance(parameters, dict) or not isinstance(result, (dict, list)) or not isinstance(provenance, dict):
            raise ConfigurationError("parameters, result, and provenance must be structured JSON values")
        artifacts = artifact_ids or []
        if not isinstance(artifacts, list) or len(artifacts) > 100 or any(not isinstance(x, str) for x in artifacts):
            raise ConfigurationError("artifact_ids must be a list of at most 100 identifiers")
        try:
            for value in (parameters, result, provenance, artifacts):
                json.dumps(value, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ConfigurationError(f"custom analysis contains invalid JSON: {exc}") from exc
        sanitized_provenance = sanitize_provenance(provenance)
        encoded = [canonical_json(parameters), canonical_json(result),
                   canonical_json(sanitized_provenance), canonical_json(artifacts)]
        if sum(len(value.encode("utf-8")) for value in encoded) > 1_000_000:
            raise ConfigurationError("custom-analysis JSON exceeds the 1,000,000-byte limit")
        packages = sanitized_provenance.get("packages", [])
        if not isinstance(packages, list) or len(packages) > 500:
            raise ConfigurationError("provenance packages must be a list of at most 500 entries")
        for package in packages:
            if (not isinstance(package, dict) or not isinstance(package.get("name"), str)
                    or not package["name"].strip() or len(package["name"]) > 128
                    or (package.get("version") is not None
                        and (not isinstance(package["version"], str) or len(package["version"]) > 256))):
                raise ConfigurationError("each provenance package requires a bounded name and optional string version")
        for field in ("script_sha256", "artifact_sha256"):
            value = sanitized_provenance.get(field)
            if value is not None and (not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None):
                raise ConfigurationError(f"{field} must be a lowercase SHA-256 digest")
        with connect(self.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            stopped = conn.execute("SELECT final_stop_reason FROM run_metadata WHERE id=1").fetchone()[0]
            analysis_scope = "POSTHOC" if stopped is not None else "IN_RUN"
            if mol_id is not None and conn.execute("SELECT 1 FROM mols WHERE id=?", (mol_id,)).fetchone() is None:
                raise StateError(f"unknown molecule: {mol_id}")
            if iteration is not None and conn.execute(
                "SELECT 1 FROM agent_iterations WHERE iteration_id=?", (iteration,)
            ).fetchone() is None:
                raise StateError(f"unknown iteration: {iteration}")
            for artifact_id in artifacts:
                if conn.execute("SELECT 1 FROM agent_artifacts WHERE artifact_id=?", (artifact_id,)).fetchone() is None:
                    raise StateError(f"unknown imported artifact: {artifact_id}")
            cur = conn.execute(
                """INSERT INTO agent_analyses(iteration_id,mol_id,analysis_type,parameters_json,result_json,
                   provenance_json,artifact_ids_json,evidence_class,analysis_scope,created_at)
                   VALUES (?,?,?,?,?,?,?,'AGENT_GENERATED',?,?)""",
                (iteration, mol_id, analysis_type, *encoded, analysis_scope, utcnow()),
            )
        return {"analysis_id": int(cur.lastrowid), "analysis_type": analysis_type,
                "evidence_class": "AGENT_GENERATED", "analysis_scope": analysis_scope,
                "artifact_ids": artifacts}

    def analyze_interactions(self, mol_id: str, receptor: Path, interactions="all", iteration: int | None = None) -> dict:
        result = calculate_interactions(self.repo, mol_id, receptor, interactions)
        with connect(self.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            stopped = conn.execute("SELECT final_stop_reason FROM run_metadata WHERE id=1").fetchone()[0]
            analysis_scope = "POSTHOC" if stopped is not None else "IN_RUN"
            cur = conn.execute(
                """INSERT INTO agent_analyses(iteration_id,mol_id,analysis_type,parameters_json,result_json,
                   analysis_scope,created_at) VALUES (?,?,'PROLIF',?,?,?,?)""",
                (iteration, mol_id, canonical_json({"receptor": str(receptor), "interactions": interactions}),
                 canonical_json(result), analysis_scope, utcnow()),
            )
            result["analysis_id"] = int(cur.lastrowid)
            result["analysis_scope"] = analysis_scope
        return result

    def finish_iteration(self, iteration: int, *, observation: str, conclusion: str, ranking_method: dict | None, state: dict) -> dict:
        self.require_active_run()
        if self.repo.pending(iteration):
            raise StateError("cannot finish an iteration while docking rows are PENDING")
        top = self.top_status()
        with connect(self.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            self.repo._require_active_run(conn)
            self.repo._require_open_iteration(conn, iteration)
            self.repo._reconcile_iteration_docking_counts(conn, iteration)
            self.repo._reconcile_iteration_rejection_counts(conn, iteration)
            self.repo._reconcile_iteration_generation_counts(conn, iteration)
            before = conn.execute("SELECT success_count_before FROM agent_iterations WHERE iteration_id=?", (iteration,)).fetchone()
            if before is None:
                raise StateError(f"unknown iteration: {iteration}")
            after = self.repo.generated_success_count(conn)
            best = self.repo._best_optimization_score(conn, self.metadata["docking_score_direction"])
            conn.execute(
                """UPDATE agent_iterations SET status='COMPLETE',end_time=?,success_count_after=?,remaining_budget=?,
                   best_score_after=?,top_scaffold_count=?,top_ringless_fraction=?,observation_summary=?,
                   iteration_conclusion=?,ranking_method_json=? WHERE iteration_id=?""",
                (utcnow(), after, max(self.metadata["max_successful_dockings"] - after, 0), best,
                 top["distinct_scaffolds"], top["ringless_fraction"], observation, conclusion,
                 canonical_json(ranking_method) if ranking_method is not None else None, iteration),
            )
            conn.execute(
                "INSERT INTO agent_state_snapshots(iteration_id,state_json,created_at) VALUES (?,?,?)",
                (iteration, canonical_json(state), utcnow()),
            )
            conn.commit()
        return self.inspect_run_state()

    def top_status(self) -> dict:
        top_n = self.metadata["top_n"]
        rows = self.repo.best_molecules(top_n, generated_only=True)
        evaluable = len(rows) >= top_n
        selected = rows[:top_n]
        distinct = len({r["scaffold"] for r in selected if r["scaffold"]})
        ringless = sum(not r["scaffold"] for r in selected)
        current_n = len(selected)
        current_fraction = ringless / current_n if current_n else 0.0
        scaffold_ok = evaluable and distinct >= self.metadata["min_top_scaffolds"]
        ringless_ok = evaluable and current_fraction <= self.metadata["max_ringless_fraction"]
        return {
            "requested_top_n": top_n, "available": len(rows), "current_n": current_n, "evaluable": evaluable,
            "current_distinct_scaffolds": distinct, "current_ringless_count": ringless,
            "current_ringless_fraction": current_fraction,
            # Backward-compatible names now expose progress instead of hiding it until top_n.
            "distinct_scaffolds": distinct, "ringless_count": ringless, "ringless_fraction": current_fraction,
            "scaffold_requirement_satisfied": scaffold_ok,
            "ringless_requirement_satisfied": ringless_ok,
            "overall_satisfied": scaffold_ok and ringless_ok,
            "ringless_scaffold_policy": "ringless molecules count as zero distinct Murcko scaffolds",
        }

    def stop_run(self, reason: str, detail: str | None = None) -> dict:
        if reason not in {"BUDGET_EXHAUSTED", "NO_VALID_ACTIONS", "AGENT_STOP", "ERROR"}:
            raise ConfigurationError("invalid stop reason")
        with connect(self.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT final_stop_reason,final_diversity_json,max_successful_dockings,config_json "
                "FROM run_metadata WHERE id=1"
            ).fetchone()
            successful = self.repo.generated_success_count(conn)
            remaining = max(existing["max_successful_dockings"] - successful, 0)
            if remaining == 0:
                reason = "BUDGET_EXHAUSTED"
            if existing[0] is not None:
                stored = json.loads(existing[1] or "{}")
                if existing[0] != reason or stored.get("detail") != detail:
                    raise StateError(
                        f"run is already stopped with reason {existing[0]}; terminal history cannot be rewritten"
                    )
                conn.rollback()
                summary = self.summary()
                return {**summary, "stop_reason": reason, "detail": detail, "already_stopped": True}
            if reason == "BUDGET_EXHAUSTED" and remaining != 0:
                raise StateError("BUDGET_EXHAUSTED is invalid while successful-docking budget remains")
            allow_early_stop = bool(
                json.loads(existing["config_json"]).get("allow_agent_early_stop", False)
            )
            if reason == "AGENT_STOP" and remaining != 0 and not allow_early_stop:
                raise StateError(
                    "AGENT_STOP is disabled while the successful-docking target remains; "
                    "continue the run or use NO_VALID_ACTIONS/ERROR when applicable"
                )
            summary = self.summary()
            now = utcnow()
            for row in conn.execute(
                """SELECT iteration_id FROM agent_iterations
                   WHERE status NOT IN ('COMPLETE','FAILED','ABORTED')"""
            ):
                self.repo._reconcile_iteration_docking_counts(conn, row[0])
                self.repo._reconcile_iteration_rejection_counts(conn, row[0])
            conn.execute(
                """UPDATE agent_iterations SET status='ABORTED',end_time=?,
                   iteration_conclusion=? WHERE status NOT IN ('COMPLETE','FAILED','ABORTED')""",
                (now, f"Run stopped: {reason}" + (f" — {detail}" if detail else "")),
            )
            conn.execute(
                """UPDATE run_metadata SET run_end=?,final_stop_reason=?,final_success_count=?,final_best_score=?,
                   final_diversity_json=? WHERE id=1""",
                (now, reason, summary["successfully_docked_generated_molecules"], summary["best_optimization_score"],
                 canonical_json({**summary["top_status"], "detail": detail})),
            )
            conn.commit()
        self.metadata = self.repo.metadata()
        return {**self.summary(), "stop_reason": reason, "detail": detail}

    def summary(self) -> dict:
        top = self.top_status()
        best = self.repo.best_molecules(1, generated_only=True)
        with connect(self.db_path, readonly=True) as conn:
            seed_count = conn.execute("SELECT COUNT(*) FROM mols WHERE parent_id IS NULL").fetchone()[0]
            seed_success = conn.execute("SELECT COUNT(*) FROM mols WHERE parent_id IS NULL AND docking_status='SUCCESS'").fetchone()[0]
            submitted = conn.execute("SELECT COUNT(*) FROM mols WHERE parent_id IS NOT NULL").fetchone()[0]
            failed = conn.execute("SELECT COUNT(*) FROM mols WHERE parent_id IS NOT NULL AND docking_status='FAILED'").fetchone()[0]
            success = self.repo.generated_success_count(conn)
            iterations = conn.execute("SELECT COUNT(*) FROM agent_iterations WHERE status='COMPLETE'").fetchone()[0]
            aborted = conn.execute("SELECT COUNT(*) FROM agent_iterations WHERE status='ABORTED'").fetchone()[0]
        return {
            "seed_molecules": seed_count, "successfully_docked_seeds": seed_success,
            "generated_molecules_submitted": submitted, "generated_docking_failures": failed,
            "successfully_docked_generated_molecules": success,
            "best_raw_docking_score": best[0]["docking_score"] if best else None,
            "best_optimization_score": best[0]["optimization_score"] if best else None,
            "top_status": top, "total_iterations": iterations, "aborted_iterations": aborted,
        }

    def _limits(self):
        from .config import PropertyLimits
        return PropertyLimits(**json.loads(self.metadata["property_limits_json"]))

    def _seed_count(self) -> int:
        with connect(self.db_path, readonly=True) as conn:
            return int(conn.execute("SELECT COUNT(*) FROM agent_seed_selection").fetchone()[0])
