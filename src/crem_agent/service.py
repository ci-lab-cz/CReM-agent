from __future__ import annotations

import base64
import gzip
import hmac
import io
import json
import logging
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
                        sample_stereoisomer, validate_final)
from .analysis import (analyze_interactions as calculate_interactions,
                       compact_interaction_result)
from .config import RunConfig
from .crem_adapter import CReMDatabase
from .docking import EasyDockAdapter, FakeDockingAdapter, dock_pending
from .errors import (AgentSessionAuthenticationError, ChemistryError,
                     ConfigurationError, DuplicateMoleculeError,
                     HardContextRefusalError,
                     ImmutableProtocolDriftError, SessionRolloverRequiredError,
                     StateError)
from .provider_usage import summarize_provider_events
from .repository import RunRepository, optimization_score
from .schema import SCHEMA_VERSION, connect, migrate, schema_version
from .util import (acquire_initialization_lock, canonical_json,
                   dependency_provenance, dependency_versions,
                   environment_inventory, file_sha256, finalize_sqlite,
                   file_identity, fsync_directory, git_commit, relative_run_path,
                   release_initialization_lock, resolve_run_path,
                   redact_secret_text, redact_secret_value, sanitize_provenance,
                   sanitize_provider_event,
                   source_tree_sha256,
                   stable_child_seed, utcnow)


LOGGER = logging.getLogger(__name__)

_DOCKING_DEPENDENCIES = ("rdkit", "easydock", "meeko", "vina", "gemmi")
_RUN_DEPENDENCIES = ("crem", *_DOCKING_DEPENDENCIES, "prolif", "MDAnalysis")
_HANDOFF_SCHEMA_VERSION = 1
_STEREOISOMER_POLICY = "SINGLE_DETERMINISTIC_RANDOM"
_STEREOISOMER_SEED_VERSION = 1
_HANDOFF_MAX_BYTES = 64 * 1024
_HANDOFF_TEXT_LIMIT = 512
_HANDOFF_STATE_SECTION_MAX_BYTES = 8 * 1024
_HISTORY_EVENT_MAX_BYTES = 20 * 1024 * 1024
# Leave room for the RPC success envelope and any response-path rewriting.
_HISTORY_RESPONSE_MAX_BYTES = 60 * 1024
_HISTORY_PAGE_CONTENT_MAX_BYTES = 28 * 1024
_HISTORY_SEARCH_SCAN_EVENTS = 2000
_HISTORY_SEARCH_SCAN_BYTES = 32 * 1024 * 1024
_PROLIF_ARTIFACT_MAX_BYTES = 64 * 1024 * 1024
_PROLIF_COMPRESSED_MAX_BYTES = 16 * 1024 * 1024
_PROLIF_METADATA_MAX_BYTES = 64 * 1024
_INTERACTION_DETAIL_MAX_BYTES = 32 * 1024
_INTERACTION_DETAIL_DEFAULT_LIMIT = 25
_INTERACTION_DETAIL_MAX_LIMIT = 100
_PROVIDER_SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{7,255}\Z")
_PROVIDER_EVENT_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{7,255}\Z")
_HANDOFF_HOST_PATH = re.compile(r"(?<![A-Za-z0-9])/(?!workspace(?:/|\b))[^\s\"'<>]+")
_HANDOFF_SENSITIVE_KEY = re.compile(
    r"(?i)(?:^|[_-])(?:access|auth|authorization|cookie|credential|key|pass|password|private|"
    r"secret|token|jwt)(?:$|[_-])"
)

_TOP_N_BUDGET_WARNING = "TOP_N_EXCEEDS_DOCKING_BUDGET"
_MIN_SCAFFOLDS_BUDGET_WARNING = "MIN_TOP_SCAFFOLDS_EXCEEDS_DOCKING_BUDGET"
_CREM_DB_IDENTITY_FIELDS = frozenset({
    "st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns",
})


def _crem_db_identity_matches(current: dict[str, int], recorded: Any) -> bool:
    """Ignore only the mount-specific device number of an external CReM DB."""
    return (isinstance(recorded, dict)
            and current.keys() == recorded.keys() == _CREM_DB_IDENTITY_FIELDS
            and all(current[key] == recorded[key]
                    for key in _CREM_DB_IDENTITY_FIELDS - {"st_dev"}))


def _handoff_text(value: str) -> str:
    sanitized = redact_secret_text(value)
    sanitized = _HANDOFF_HOST_PATH.sub("[REDACTED_PATH]", sanitized)
    return sanitized[:_HANDOFF_TEXT_LIMIT]


def _bounded_handoff_value(value: Any, depth: int = 0) -> Any:
    if depth >= 5:
        return "[MAX_DEPTH]"
    if isinstance(value, dict):
        return {
            _handoff_text(str(key))[:128]: (
                "REDACTED" if _is_sensitive_handoff_key(str(key))
                else _bounded_handoff_value(item, depth + 1)
            )
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))[:20]
        }
    if isinstance(value, (list, tuple)):
        return [_bounded_handoff_value(item, depth + 1) for item in value[:20]]
    if isinstance(value, str):
        return _handoff_text(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return _handoff_text(str(value))


def _is_sensitive_handoff_key(key: str) -> bool:
    if _HANDOFF_SENSITIVE_KEY.search(key):
        return True
    collapsed = re.sub(r"[^a-z0-9]", "", key.lower())
    return any(marker in collapsed for marker in (
        "accesstoken", "apikey", "authorization", "bearertoken", "clientsecret",
        "credential", "cookie", "jwt", "managementtoken", "mutationcapability",
        "password", "passwd", "privatekey", "provideraccesstoken",
        "providerrefreshtoken", "refreshtoken", "runnermanagementcapability",
        "secret",
    ))


def _bounded_state_section(value: Any, name: str) -> Any:
    bounded = _bounded_handoff_value(value)
    if len(canonical_json(bounded).encode()) > _HANDOFF_STATE_SECTION_MAX_BYTES:
        raise ConfigurationError(f"agent state section {name!r} exceeds 8 KiB after bounding")
    return bounded


def validate_checkpoint_state(state: Any) -> None:
    """Validate conversation-only checkpoint sections before persisting a handoff."""
    if not isinstance(state, dict):
        raise ConfigurationError("checkpoint state must be a JSON object")
    missing = {"current_strategy", "next_step_priorities"} - state.keys()
    if missing:
        raise ConfigurationError(
            f"checkpoint state is missing required fields: {sorted(missing)}"
        )
    expected_types = {
        "current_strategy": (dict, "an object"),
        "next_step_priorities": (list, "a list"),
        "important_evidence": (list, "a list"),
        "in_flight": (dict, "an object"),
    }
    for name, (expected, description) in expected_types.items():
        if name in state and not isinstance(state[name], expected):
            raise ConfigurationError(
                f"checkpoint state field {name!r} must be {description}"
            )


def _history_cursor(kind: str, position: Any) -> str:
    raw = canonical_json({"kind": kind, "position": position}).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_history_cursor(cursor: str | None, kind: str, default: Any) -> Any:
    if cursor is None:
        return default
    if not isinstance(cursor, str) or not cursor or len(cursor) > 1024:
        raise ConfigurationError("history cursor is invalid")
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        value = json.loads(base64.b64decode(padded, altchars=b"-_", validate=True))
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        raise ConfigurationError("history cursor is invalid") from exc
    if not isinstance(value, dict) or value.get("kind") != kind or "position" not in value:
        raise ConfigurationError("history cursor does not match this operation")
    return value["position"]


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant: {value}")


def _indexed_prolif_atoms(records: list, key: str, *, ligand: bool) -> dict[int, dict]:
    indexed: dict[int, dict] = {}
    for record in records:
        atom_id = record.get(key) if isinstance(record, dict) else None
        crem_atom_id = record.get("crem_atom_id") if ligand and isinstance(record, dict) else None
        if (
            not isinstance(record, dict)
            or isinstance(atom_id, bool) or not isinstance(atom_id, int) or atom_id < 0
            or atom_id in indexed
            or not isinstance(record.get("element"), str) or not record["element"]
            or (ligand and crem_atom_id is not None and (
                isinstance(crem_atom_id, bool)
                or not isinstance(crem_atom_id, int) or crem_atom_id < 0
            ))
        ):
            raise StateError("ProLIF detail artifact contains an invalid atom table")
        indexed[atom_id] = record
    return indexed


def _validate_prolif_occurrence(
    occurrence: Any, ligand_atoms: dict[int, dict], protein_atoms: dict[int, dict],
) -> None:
    ligand_ids = occurrence.get("ligand_pose_atom_ids") if isinstance(occurrence, dict) else None
    protein_ids = occurrence.get("protein_atom_ids") if isinstance(occurrence, dict) else None
    crem_ids = occurrence.get("crem_atom_ids") if isinstance(occurrence, dict) else None
    if (
        not isinstance(occurrence, dict)
        or not isinstance(occurrence.get("protein_residue"), str)
        or not isinstance(occurrence.get("ligand_residue"), str)
        or not isinstance(occurrence.get("interaction"), str)
        or not isinstance(occurrence.get("metadata"), dict)
        or not isinstance(ligand_ids, list)
        or not isinstance(protein_ids, list)
        or any(isinstance(value, bool) or not isinstance(value, int) or value < 0
               for value in [*ligand_ids, *protein_ids])
        or any(value not in ligand_atoms for value in ligand_ids)
        or any(value not in protein_atoms for value in protein_ids)
        or (crem_ids is not None and (
            not isinstance(crem_ids, list)
            or len(crem_ids) != len(ligand_ids)
            or any(value is not None and (
                isinstance(value, bool) or not isinstance(value, int) or value < 0
            ) for value in crem_ids)
            or crem_ids != [ligand_atoms[value].get("crem_atom_id") for value in ligand_ids]
        ))
    ):
        raise StateError("ProLIF detail artifact contains an invalid occurrence")


def _validate_prolif_payload(payload: dict) -> None:
    mapping = payload.get("crem_atom_mapping")
    mapping_records = mapping.get("atoms") if isinstance(mapping, dict) else None
    if (
        not isinstance(mapping, dict)
        or not isinstance(mapping.get("status"), str)
        or not isinstance(mapping_records, list)
        or not isinstance(payload.get("relevant_ligand_atoms"), list)
        or not isinstance(payload.get("relevant_protein_atoms"), list)
        or not isinstance(payload.get("occurrences"), list)
    ):
        raise StateError("ProLIF detail artifact contains invalid mapped evidence")
    mapped_atoms = _indexed_prolif_atoms(mapping_records, "pose_atom_id", ligand=True)
    if any(record.get("crem_atom_id") is None for record in mapped_atoms.values()):
        raise StateError("ProLIF detail artifact contains an invalid CReM atom mapping")
    ligand_atoms = _indexed_prolif_atoms(
        payload["relevant_ligand_atoms"], "pose_atom_id", ligand=True,
    )
    for pose_atom_id, record in ligand_atoms.items():
        crem_atom_id = record.get("crem_atom_id")
        mapped = mapped_atoms.get(pose_atom_id)
        if crem_atom_id is not None and (
            mapped is None or mapped.get("crem_atom_id") != crem_atom_id
        ):
            raise StateError(
                "ProLIF ligand atom table disagrees with its CReM mapping"
            )
    protein_atoms = _indexed_prolif_atoms(
        payload["relevant_protein_atoms"], "protein_atom_id", ligand=False,
    )
    for occurrence in payload["occurrences"]:
        _validate_prolif_occurrence(occurrence, ligand_atoms, protein_atoms)


def _history_wire_size(value: Any) -> int:
    return len(json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False,
    ).encode())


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
        fixed_parameters=config.crem_parameters,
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
               docking_backend_version,protonation_config,agent_provider,agent_model,agent_provider_config_json,
               agent_environment_json,dependency_versions_json,
               random_seed,property_limits_json,radius_min,radius_max,n_seeds,max_successful_dockings,max_dock_batch,
               top_n,min_top_scaffolds,max_ringless_fraction,store_shortlist,ncpu,session_rollover_every,config_json)
               VALUES (1,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (utcnow(), _tool_commit(root), tool_source_hash, _crem_commit(versions["crem"] or ""), versions["crem"] or "UNKNOWN",
             str(config.crem_db.resolve()), canonical_json(file_identity(config.crem_db)),
             crem_database.info["version"], config.crem_set,
             receptor_hash, dock_hash,
             config.docking_backend, score_direction, versions.get("easydock"), canonical_json(protonation),
             config.agent_provider, config.agent_model, canonical_json(config.agent_provider_config),
             canonical_json({"python": os.sys.version.split()[0], "platform": os.sys.platform}),
             canonical_json(dependency_metadata), master_seed, canonical_json(config.limits.__dict__), config.radius_min,
             config.radius_max, config.n_seeds, config.max_successful_dockings, config.max_dock_batch, config.top_n,
             config.min_top_scaffolds, config.max_ringless_fraction, config.store_shortlist, config.ncpu,
             config.session_rollover_every,
             canonical_json({
                 **_serializable_config(config, run_root, published_output),
                 "stereoisomer_assignment": {
                     "policy": _STEREOISOMER_POLICY,
                     "seed_derivation_version": _STEREOISOMER_SEED_VERSION,
                 },
             })),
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
            "agent_provider_sessions", "agent_session_rollovers",
            "agent_provider_history_events", "agent_provider_history_retrievals",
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
    def __init__(self, db_path: Path | str, *, runtime_ncpu: int | None = None):
        if runtime_ncpu is not None and (
            isinstance(runtime_ncpu, bool) or not isinstance(runtime_ncpu, int) or runtime_ncpu <= 0
        ):
            raise ConfigurationError("runtime_ncpu must be a positive integer")
        self.repo = RunRepository(db_path)
        self.metadata = self.repo.metadata()
        self.ncpu = self.metadata["ncpu"] if runtime_ncpu is None else runtime_ncpu
        stored_config = json.loads(self.metadata["config_json"])
        self.crem = CReMDatabase(
            self.metadata["crem_db_path"], self.metadata["crem_set"],
            self.metadata["radius_min"], self.metadata["radius_max"],
            stored_config.get("compatible_query_timeout_seconds", 360.0),
            stored_config.get("compatible_query_memory_mb", 8192),
            fixed_parameters=stored_config.get("crem_parameters", {}),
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
        service = cls(db_path, runtime_ncpu=expected.ncpu if expected is not None else None)
        service._verify_current_inputs()
        if expected:
            expected.validate()
            comparisons = {
                "crem_db_path": str(expected.crem_db.resolve()), "crem_set": expected.crem_set,
                "docking_backend": expected.docking_backend, "max_successful_dockings": expected.max_successful_dockings,
                "max_dock_batch": expected.max_dock_batch, "radius_min": expected.radius_min, "radius_max": expected.radius_max,
                "compatible_query_timeout_seconds": expected.compatible_query_timeout_seconds,
                "compatible_query_memory_mb": expected.compatible_query_memory_mb,
                "session_rollover_every": expected.session_rollover_every,
                "rollover_context_tokens": expected.rollover_context_tokens,
                "agent_provider_config": expected.agent_provider_config,
                "crem_parameters": expected.crem_parameters,
            }
            stored_config = json.loads(service.metadata["config_json"])
            mismatches = {}
            for key, expected_value in comparisons.items():
                if key == "crem_parameters":
                    actual = stored_config.get(key, {})
                elif key.startswith("compatible_query_"):
                    actual = stored_config.get(key)
                elif key == "session_rollover_every":
                    actual = service.metadata[key]
                elif key == "rollover_context_tokens":
                    # Runs created before this diagnostic field was persisted inherit
                    # the explicit resume value instead of becoming unresumable.
                    actual = stored_config.get(key, expected_value)
                elif key == "agent_provider_config":
                    actual = json.loads(service.metadata["agent_provider_config_json"])
                    if expected.agent_provider == "local":
                        actual.pop("structured_output_preflight", None)
                else:
                    actual = service.metadata[key]
                if actual != expected_value:
                    mismatches[key] = (actual, expected_value)
            if mismatches:
                raise ConfigurationError(f"restart configuration mismatch: {mismatches}")
            if not _crem_db_identity_matches(
                file_identity(expected.crem_db),
                json.loads(service.metadata["crem_db_identity_json"]),
            ):
                raise ConfigurationError("CReM DB filesystem identity differs from the initialized run")
            if canonical_json(_protonation_config(expected.protonation)) != service.metadata["protonation_config"]:
                raise ConfigurationError("protonation program/container or container hash differs from the initialized run")
        return service

    @staticmethod
    def _protocol_drift(message: str, *, component: str) -> ImmutableProtocolDriftError:
        """Report frozen-input drift as terminal, and log the detail service-side only."""
        incident_id = uuid.uuid4().hex
        LOGGER.error(
            "immutable protocol drift incident_id=%s component=%s: %s",
            incident_id, component, message,
        )
        return ImmutableProtocolDriftError(
            f"{message} (incident {incident_id}). This frozen run input changed outside "
            "the agent's control; it cannot be retried or repaired from the agent side.",
            component=component, incident_id=incident_id,
        )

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
        if not _crem_db_identity_matches(current_identity, recorded_identity):
            raise self._protocol_drift(
                "CReM DB filesystem identity differs from the initialized run",
                component="crem_db")
        if self.crem.info.get("version") != self.metadata["crem_db_schema"]:
            raise self._protocol_drift("CReM DB schema differs from the initialized run",
                                       component="crem_db")
        if self.crem.fragment_set != self.metadata["crem_set"]:
            raise self._protocol_drift("CReM fragment set differs from the initialized run",
                                       component="crem_set")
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
                raise self._protocol_drift(
                    f"archived {item['role']} differs from the initialized run",
                    component=f"input:{item['role']}")
        for item in dependencies:
            if item["dependency_kind"] in {"EXECUTABLE", "IMMUTABLE_FILE"}:
                path = Path(item["resolved_reference"])
                if not path.is_file() or file_sha256(path) != item["sha256"]:
                    raise self._protocol_drift(
                        f"external dependency differs from the initialized run: {item['role']}",
                        component=f"dependency:{item['role']}")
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
                raise self._protocol_drift(
                    "protonation container is missing or changed since initialization",
                    component="protonation")

    def _verify_docking_protocol(self) -> None:
        """Verify mutable docking inputs against the frozen protocol.

        The RPC server validates its cached service-source fingerprint when it
        starts serving a run.  Do not re-read the editable source tree here:
        the running Python process has already loaded its implementation, and
        unrelated checkout edits must not invalidate a live docking batch.
        """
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
            raise self._protocol_drift("stored docking protocol manifest hash is invalid",
                                       component="docking_protocol")
        try:
            stored_manifest = json.loads(stored_json)
            source_hash = stored_manifest["service"]["tool_source_sha256"]
        except (KeyError, TypeError, json.JSONDecodeError) as exc:
            raise ConfigurationError("stored docking protocol manifest is invalid") from exc
        if not isinstance(source_hash, str) or not source_hash:
            raise ConfigurationError("stored docking protocol source fingerprint is invalid")
        current = _docking_protocol_manifest(
            metadata, inputs, external, dependency_versions(_DOCKING_DEPENDENCIES),
            source_hash,
        )
        if canonical_json(current) != stored_json:
            raise self._protocol_drift("frozen docking protocol differs from run initialization",
                                       component="docking_protocol")

    def register_provider_session(self, session_id: str, provider: str, model: str,
                                  session_token: str | None = None,
                                  tool_surface: str | None = None,
                                  provider_metadata: dict | None = None) -> dict:
        """Persist the provider session before it can perform authoritative work."""
        if not isinstance(session_id, str) or _PROVIDER_SESSION_ID.fullmatch(session_id) is None:
            raise ConfigurationError("provider session ID is invalid")
        if (provider, model) != (self.metadata["agent_provider"], self.metadata["agent_model"]):
            raise ConfigurationError("provider session does not match immutable run metadata")
        if provider == "claude" and tool_surface is None:
            # Compatibility for direct callers predating explicit surface pinning.
            tool_surface = "default"
        if provider == "claude":
            if (not isinstance(tool_surface, str) or not tool_surface
                    or len(tool_surface) > 1024):
                raise ConfigurationError("Claude provider session tool surface is invalid")
        elif tool_surface is not None:
            raise ConfigurationError("tool_surface is only valid for Claude provider sessions")
        if provider_metadata is None:
            provider_metadata = {}
        if not isinstance(provider_metadata, dict):
            raise ConfigurationError("provider_metadata must be an object")
        provider_metadata_json = canonical_json(provider_metadata)
        if len(provider_metadata_json.encode()) > 16 * 1024:
            raise ConfigurationError("provider_metadata exceeds 16 KiB")
        if session_token is not None and (
            not isinstance(session_token, str) or len(session_token) < 32
        ):
            raise ConfigurationError("provider session capability is invalid")
        token_sha256 = (
            hashlib.sha256(session_token.encode()).hexdigest()
            if session_token is not None else None
        )
        with connect(self.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            self.repo._require_active_run(conn)
            existing = conn.execute(
                "SELECT * FROM agent_provider_sessions WHERE session_id=?", (session_id,)
            ).fetchone()
            if existing is not None:
                if existing["provider"] != provider or existing["model"] != model:
                    raise StateError("provider session identity conflicts with persistent history")
                if existing["tool_surface"] != tool_surface:
                    raise StateError("provider session tool surface conflicts with persistent history")
                if existing["provider_metadata_json"] != provider_metadata_json:
                    raise StateError("provider session metadata conflicts with persistent history")
                if existing["status"] != "ACTIVE":
                    raise SessionRolloverRequiredError("provider session is already retired")
                if token_sha256 is not None:
                    conn.execute(
                        "UPDATE agent_provider_sessions SET session_token_sha256=? WHERE session_id=?",
                        (token_sha256, session_id),
                    )
                    conn.commit()
                    existing = conn.execute(
                        "SELECT * FROM agent_provider_sessions WHERE session_id=?", (session_id,)
                    ).fetchone()
                else:
                    conn.rollback()
                return {**dict(existing), "already_registered": True}
            active = conn.execute(
                "SELECT session_id FROM agent_provider_sessions WHERE status='ACTIVE'"
            ).fetchone()
            if active is not None:
                raise StateError(f"another provider session is already active: {active[0]}")
            rollover = conn.execute(
                "SELECT * FROM agent_session_rollovers ORDER BY completed_iteration DESC LIMIT 1"
            ).fetchone()
            # A mid-iteration checkpoint deliberately hands over an open iteration, so the
            # completed-iteration preconditions below do not apply to it.
            checkpoint = conn.execute(
                """SELECT c.* FROM agent_session_checkpoints c
                   JOIN agent_provider_sessions s ON s.session_id=c.session_id
                   WHERE s.status='RETIRED'
                     AND c.iteration_id IN (SELECT iteration_id FROM agent_iterations
                                            WHERE status NOT IN ('COMPLETE','FAILED','ABORTED'))
                   ORDER BY c.checkpoint_id DESC LIMIT 1"""
            ).fetchone()
            checkpointed = checkpoint is not None
            if checkpointed and (
                    hashlib.sha256(checkpoint["checkpoint_json"].encode()).hexdigest()
                    != checkpoint["checkpoint_sha256"]):
                raise StateError("cannot register a provider session with an invalid checkpoint")
            if rollover is not None and not checkpointed:
                if conn.execute(
                    "SELECT 1 FROM agent_iterations WHERE status NOT IN ('COMPLETE','FAILED','ABORTED')"
                ).fetchone() is not None:
                    raise StateError("cannot register a rollover session while an iteration is open")
                if conn.execute(
                    "SELECT 1 FROM mols WHERE docking_status='PENDING'"
                ).fetchone() is not None:
                    raise StateError("cannot register a rollover session while docking is pending")
                serialized = rollover["handoff_json"]
                if hashlib.sha256(serialized.encode()).hexdigest() != rollover["handoff_sha256"]:
                    raise StateError("cannot register a provider session with an invalid handoff")
            latest = conn.execute(
                "SELECT COALESCE(MAX(iteration_id),0) FROM agent_iterations"
            ).fetchone()[0]
            start_iteration = int(latest) if conn.execute(
                "SELECT 1 FROM agent_iterations WHERE iteration_id=? AND status NOT IN ('COMPLETE','FAILED','ABORTED')",
                (latest,),
            ).fetchone() else int(latest) + 1
            now = utcnow()
            conn.execute(
                """INSERT INTO agent_provider_sessions(
                   session_id,provider,model,tool_surface,provider_metadata_json,session_token_sha256,status,
                   started_at,start_iteration)
                   VALUES (?,?,?,?,?,?,'ACTIVE',?,?)""",
                (session_id, provider, model, tool_surface, provider_metadata_json,
                 token_sha256, now, start_iteration),
            )
            retired = conn.execute(
                """SELECT session_id,retirement_reason,provider_metadata_json
                   FROM agent_provider_sessions WHERE status='RETIRED'
                   ORDER BY retired_at DESC,rowid DESC LIMIT 1"""
            ).fetchone()
            if retired is not None and retired["retirement_reason"] in {
                    "OUTPUT_LENGTH_EXCEEDED", "HARD_CONTEXT_REFUSAL"}:
                retired_metadata = json.loads(retired["provider_metadata_json"])
                recovery = retired_metadata.get(
                    "hard_context_recovery" if retired["retirement_reason"] == "HARD_CONTEXT_REFUSAL"
                    else "output_length_recovery"
                )
                if isinstance(recovery, dict) and recovery.get("successor_session_id") is None:
                    recovery.update({"successor_session_id": session_id, "status": "RECOVERED"})
                    conn.execute(
                        "UPDATE agent_provider_sessions SET provider_metadata_json=? WHERE session_id=?",
                        (canonical_json(retired_metadata), retired["session_id"]),
                    )
            conn.commit()
        return {
            "session_id": session_id, "provider": provider, "model": model,
            "tool_surface": tool_surface, "provider_metadata": provider_metadata,
            "status": "ACTIVE", "started_at": now, "start_iteration": start_iteration,
            "already_registered": False,
        }

    def authorize_agent_session(self, session_token: str | None, *,
                                allow_latest_retired: bool = False,
                                allow_checkpointed: bool = False) -> str:
        """Authorize one scientific mutation against the active provider generation."""
        if not isinstance(session_token, str) or len(session_token) < 32:
            raise AgentSessionAuthenticationError("agent session authentication is required")
        digest = hashlib.sha256(session_token.encode()).hexdigest()
        with connect(self.db_path, readonly=True) as conn:
            active = conn.execute(
                "SELECT session_id,session_token_sha256 FROM agent_provider_sessions WHERE status='ACTIVE'"
            ).fetchone()
            if active is not None:
                if (active["session_token_sha256"] is not None
                        and hmac.compare_digest(active["session_token_sha256"], digest)):
                    if not allow_checkpointed and conn.execute(
                        """SELECT 1 FROM agent_session_checkpoints c
                           JOIN agent_iterations i ON i.iteration_id=c.iteration_id
                           WHERE c.session_id=?
                             AND i.status NOT IN ('COMPLETE','FAILED','ABORTED')
                           LIMIT 1""",
                        (active["session_id"],),
                    ).fetchone() is not None:
                        raise SessionRolloverRequiredError(
                            "the active session has checkpointed and may no longer mutate"
                        )
                    return active["session_id"]
                raise AgentSessionAuthenticationError("agent session authentication is invalid")
            if allow_latest_retired:
                retired = conn.execute(
                    """SELECT session_id,session_token_sha256 FROM agent_provider_sessions
                       WHERE status='RETIRED'
                       ORDER BY retired_at DESC, rowid DESC LIMIT 1"""
                ).fetchone()
                if (retired is not None and retired["session_token_sha256"] is not None
                        and hmac.compare_digest(retired["session_token_sha256"], digest)):
                    return retired["session_id"]
            if conn.execute(
                "SELECT 1 FROM agent_provider_sessions WHERE status='RETIRED' LIMIT 1"
            ).fetchone() is not None:
                raise SessionRolloverRequiredError("a fresh provider session must be registered")
        raise AgentSessionAuthenticationError("agent session authentication is invalid")

    @staticmethod
    def _handoff_json_value(value: str | None, fallback: Any) -> Any:
        if value is None:
            return fallback
        try:
            return json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return fallback

    def _build_iteration_handoff(self, conn, iteration: int, state: dict, after: int) -> str:
        metadata = dict(conn.execute("SELECT * FROM run_metadata WHERE id=1").fetchone())
        direction = "ASC" if metadata["docking_score_direction"] == "minimize" else "DESC"
        best = [dict(row) for row in conn.execute(
            f"""SELECT id AS mol_id,smi AS canonical_smiles,docking_score,iteration,parent_id,
                       scaffold,mw,rtb,logp,tpsa,qed,fcsp3_bm
                FROM mols
                WHERE parent_id IS NOT NULL AND docking_status='SUCCESS'
                  AND docking_score IS NOT NULL
                ORDER BY docking_score {direction},smi ASC LIMIT 20"""
        )]
        active_hypotheses = [dict(row) for row in conn.execute(
            """SELECT hypothesis_id,iteration_id,hypothesis,expected_effect,references_json,status
               FROM agent_hypotheses WHERE status='ACTIVE'
               ORDER BY hypothesis_id DESC LIMIT 20"""
        )]
        for hypothesis in active_hypotheses:
            hypothesis["references"] = self._handoff_json_value(
                hypothesis.pop("references_json"), []
            )
        concluded = [dict(row) for row in conn.execute(
            """SELECT hypothesis_id,iteration_id,hypothesis,expected_effect,status,conclusion
               FROM agent_hypotheses
               WHERE status!='ACTIVE' OR conclusion IS NOT NULL
               ORDER BY hypothesis_id DESC LIMIT 10"""
        )]
        conclusions = [dict(row) for row in conn.execute(
            """SELECT iteration_id,observation_summary,iteration_conclusion,best_score_after,
                      success_count_after,top_scaffold_count,top_ringless_fraction
               FROM agent_iterations
               WHERE status='COMPLETE' AND iteration_conclusion IS NOT NULL
               ORDER BY iteration_id DESC LIMIT 5"""
        )]
        analyses = [dict(row) for row in conn.execute(
            """SELECT analysis_id,iteration_id,mol_id,analysis_type,evidence_class,
                      analysis_scope,artifact_ids_json,created_at
               FROM agent_analyses ORDER BY analysis_id DESC LIMIT 10"""
        )]
        for analysis in analyses:
            analysis["artifact_ids"] = self._handoff_json_value(
                analysis.pop("artifact_ids_json"), []
            )
        top_n = int(metadata["top_n"])
        top_scaffolds = [row[0] for row in conn.execute(
            f"""SELECT scaffold FROM mols
                WHERE parent_id IS NOT NULL AND docking_status='SUCCESS'
                  AND docking_score IS NOT NULL
                ORDER BY docking_score {direction},smi ASC LIMIT ?""",
            (top_n,),
        )]
        current_n = len(top_scaffolds)
        ringless = sum(not scaffold for scaffold in top_scaffolds)
        diversity = {
            "requested_top_n": top_n,
            "current_n": current_n,
            "distinct_scaffolds": len({item for item in top_scaffolds if item}),
            "ringless_count": ringless,
            "ringless_fraction": ringless / current_n if current_n else 0.0,
        }
        current_strategy = state.get("current_strategy", state)
        handoff = {
            "schema_version": _HANDOFF_SCHEMA_VERSION,
            "completed_iteration": iteration,
            "current_strategy": _bounded_state_section(current_strategy, "current_strategy"),
            "next_step_priorities": _bounded_state_section(
                state.get("next_step_priorities", []), "next_step_priorities"
            ),
            "important_evidence": _bounded_state_section(
                state.get("important_evidence", []), "important_evidence"
            ),
            "best_molecules": best,
            "active_hypotheses": active_hypotheses,
            "recent_hypothesis_conclusions": concluded,
            "recent_iteration_conclusions": conclusions,
            "recent_analysis_references": analyses,
            "diversity_status": diversity,
            "budget": {
                "successful_generated_dockings": after,
                "maximum": int(metadata["max_successful_dockings"]),
                "remaining": max(int(metadata["max_successful_dockings"]) - after, 0),
                "allowed_batch": min(
                    int(metadata["max_dock_batch"]),
                    max(int(metadata["max_successful_dockings"]) - after, 0),
                ),
            },
        }
        serialized = canonical_json(_bounded_handoff_value(handoff))
        if len(serialized.encode()) > _HANDOFF_MAX_BYTES:
            raise StateError("deterministic iteration handoff exceeds the 64 KiB ceiling")
        return serialized

    def _build_open_iteration_checkpoint(self, conn, iteration: int, state: dict) -> str:
        """Describe an in-flight iteration well enough for a fresh session to continue.

        Everything reconstructible from SQLite is rebuilt here; only strategy, priorities
        and the in-flight intent come from the retiring session, which is the one place
        that knowledge exists.
        """
        metadata = dict(conn.execute("SELECT * FROM run_metadata WHERE id=1").fetchone())
        row = conn.execute(
            "SELECT * FROM agent_iterations WHERE iteration_id=?", (iteration,)
        ).fetchone()
        if row is None:
            raise StateError(f"unknown iteration: {iteration}")
        hypotheses = [dict(item) for item in conn.execute(
            """SELECT hypothesis_id,hypothesis,expected_effect,status,conclusion
               FROM agent_hypotheses WHERE iteration_id=? ORDER BY hypothesis_id""",
            (iteration,),
        )]
        molecules = [dict(item) for item in conn.execute(
            """SELECT id AS mol_id,smi AS canonical_smiles,docking_status,docking_score,
                      parent_id
               FROM mols WHERE iteration=? AND parent_id IS NOT NULL ORDER BY id""",
            (iteration,),
        )]
        tokens = [dict(item) for item in conn.execute(
            """SELECT token,status,candidate_smiles,primary_parent_mol_id,final_mol_id
               FROM agent_candidate_tokens WHERE iteration_id=? ORDER BY created_at""",
            (iteration,),
        )]
        shortlist = [dict(item) for item in conn.execute(
            """SELECT candidate_smiles,agent_rank,reason,selected
               FROM agent_candidate_shortlist WHERE iteration_id=?
               ORDER BY COALESCE(agent_rank, 1000000),candidate_smiles LIMIT 50""",
            (iteration,),
        )]
        after = self.repo.generated_success_count(conn)
        checkpoint = {
            "schema_version": _HANDOFF_SCHEMA_VERSION,
            "kind": "OPEN_ITERATION_CHECKPOINT",
            "open_iteration": {
                "iteration_id": iteration, "status": row["status"],
                "number_selected": row["number_selected"],
                "observation_summary": row["observation_summary"],
            },
            "current_strategy": _bounded_state_section(
                state.get("current_strategy", {}), "current_strategy"),
            "next_step_priorities": _bounded_state_section(
                state.get("next_step_priorities", []), "next_step_priorities"),
            "important_evidence": _bounded_state_section(
                state.get("important_evidence", []), "important_evidence"),
            "in_flight": _bounded_state_section(state.get("in_flight", {}), "in_flight"),
            "hypotheses": hypotheses,
            "iteration_molecules": molecules,
            "candidate_tokens": tokens,
            "shortlist": shortlist,
            "diversity_status": self._top_status(conn),
            "budget": {
                "successful_generated_dockings": after,
                "maximum": int(metadata["max_successful_dockings"]),
                "remaining": max(int(metadata["max_successful_dockings"]) - after, 0),
            },
        }
        if "recovery" in state:
            checkpoint["recovery"] = _bounded_state_section(
                state["recovery"], "recovery",
            )
        serialized = canonical_json(_bounded_handoff_value(checkpoint))
        if len(serialized.encode()) > _HANDOFF_MAX_BYTES:
            raise StateError("open-iteration checkpoint exceeds the 64 KiB ceiling")
        return serialized

    def record_open_iteration_checkpoint(self, *, iteration: int, trigger: str, state: dict,
                                         observed_context_tokens: int | None = None,
                                         provider_requests: int | None = None) -> dict:
        """Persist a bounded continuation for the currently open iteration.

        The retiring session keeps its mutation authority here; only after this succeeds
        may the runner retire it, so a failed checkpoint can never strand an iteration.
        """
        self.require_active_run()
        if trigger not in {"CONTEXT_THRESHOLD", "TURN_THRESHOLD"}:
            raise ConfigurationError("trigger must be CONTEXT_THRESHOLD or TURN_THRESHOLD")
        validate_checkpoint_state(state)
        for name, value in (("observed_context_tokens", observed_context_tokens),
                            ("provider_requests", provider_requests)):
            if value is not None and (isinstance(value, bool)
                                      or not isinstance(value, int) or value < 0):
                raise ConfigurationError(f"{name} must be a non-negative integer or null")
        with connect(self.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            self.repo._require_active_run(conn)
            self.repo._require_open_iteration(conn, iteration)
            active = conn.execute(
                "SELECT session_id FROM agent_provider_sessions WHERE status='ACTIVE'"
            ).fetchone()
            if active is None:
                raise StateError("an open-iteration checkpoint requires an active provider session")
            serialized = self._build_open_iteration_checkpoint(conn, iteration, state)
            digest = hashlib.sha256(serialized.encode()).hexdigest()
            # Append-only: a retried checkpoint must be distinguishable from a failed
            # one, and the superseded attempt stays visible for later analysis.
            cursor = conn.execute(
                """INSERT INTO agent_session_checkpoints(
                   iteration_id,session_id,trigger,observed_context_tokens,provider_requests,
                   checkpoint_json,checkpoint_sha256,created_at) VALUES (?,?,?,?,?,?,?,?)""",
                (iteration, active[0], trigger, observed_context_tokens, provider_requests,
                 serialized, digest, utcnow()),
            )
            checkpoint_id = int(cursor.lastrowid)
            conn.commit()
        return {"checkpoint_id": checkpoint_id, "iteration": iteration,
                "session_id": active[0], "checkpoint_sha256": digest,
                "bytes": len(serialized.encode())}

    def _hard_capacity_recovery_checkpoint(
        self, conn, iteration: int, capacity_evidence: dict, *, mode: str = "HARD_CONTEXT_CAPACITY",
    ) -> tuple[str, str]:
        """Rebuild an auditable continuation when the failed provider cannot checkpoint."""
        previous = conn.execute(
            """SELECT checkpoint_id,checkpoint_json,checkpoint_sha256
               FROM agent_session_checkpoints WHERE iteration_id=?
               ORDER BY checkpoint_id DESC LIMIT 1""",
            (iteration,),
        ).fetchone()
        previous_state: dict = {}
        source_checkpoint_id = None
        if previous is not None:
            if (hashlib.sha256(previous["checkpoint_json"].encode()).hexdigest()
                    != previous["checkpoint_sha256"]):
                raise StateError("cannot recover hard-cap rollover from an invalid checkpoint")
            try:
                parsed = json.loads(previous["checkpoint_json"])
            except (TypeError, json.JSONDecodeError) as exc:
                raise StateError(
                    "cannot recover hard-cap rollover from an invalid checkpoint"
                ) from exc
            if not isinstance(parsed, dict):
                raise StateError("cannot recover hard-cap rollover from an invalid checkpoint")
            previous_state = parsed
            source_checkpoint_id = int(previous["checkpoint_id"])
        previous_strategy = previous_state.get("current_strategy", {})
        previous_priorities = previous_state.get("next_step_priorities", [])
        previous_evidence = previous_state.get("important_evidence", [])
        recovery_state = {
            "current_strategy": previous_strategy if isinstance(previous_strategy, dict) else {},
            "next_step_priorities": (
                previous_priorities if isinstance(previous_priorities, list) else []
            ),
            "important_evidence": (
                previous_evidence if isinstance(previous_evidence, list) else []
            ),
            "in_flight": {},
            "recovery": {
                "mode": mode,
                "conversation_state_complete": False,
                "source_checkpoint_id": source_checkpoint_id,
                ("capacity_evidence" if mode in {"HARD_CONTEXT_CAPACITY", "HARD_CONTEXT_REFUSAL"}
                 else "output_length_evidence"): capacity_evidence,
                "instruction": "reconstruct current work from authoritative run state",
            },
        }
        validate_checkpoint_state(recovery_state)
        serialized = self._build_open_iteration_checkpoint(conn, iteration, recovery_state)
        return serialized, hashlib.sha256(serialized.encode()).hexdigest()

    def _hard_context_progress_fingerprint(self, conn, iteration: int | None) -> str:
        """Hash scientific rows, not provider/checkpoint activity or read-only calls.

        Stream compact rows so this rare recovery check does not copy poses or
        depend on a bounded handoff's truncation. Iteration changes reset the guard.
        """
        digest = hashlib.sha256()
        queries = (
            ("SELECT * FROM agent_iterations ORDER BY iteration_id DESC LIMIT 1", ()),
            ("SELECT id,smi,docking_status,docking_score FROM mols "
             "WHERE iteration IS ? OR parent_id IS NULL ORDER BY id", (iteration,)),
            ("SELECT * FROM agent_candidate_tokens WHERE iteration_id IS ? ORDER BY token", (iteration,)),
            ("SELECT * FROM agent_candidate_shortlist WHERE iteration_id IS ? ORDER BY candidate_smiles", (iteration,)),
            ("SELECT * FROM agent_hypotheses WHERE iteration_id IS ? ORDER BY hypothesis_id", (iteration,)),
        )
        for query, params in queries:
            digest.update(query.encode())
            for row in conn.execute(query, params):
                digest.update(canonical_json(dict(row)).encode())
        return digest.hexdigest()

    def retire_provider_session(
        self, session_id: str, *, reason: str,
        observed_context_tokens: int | None = None,
        projected_context_tokens: int | None = None,
        threshold_tokens: int | None = None,
        provider_requests: int | None = None,
        max_output_length_recoveries_per_iteration: int = 2,
    ) -> dict:
        """Retire after a persisted or explicitly synthesized continuation."""
        if reason not in {
            "CONTEXT_THRESHOLD", "TURN_THRESHOLD", "HARD_CONTEXT_CAPACITY", "OUTPUT_LENGTH_EXCEEDED",
            "HARD_CONTEXT_REFUSAL",
        }:
            raise ConfigurationError(
                "retirement reason must be CONTEXT_THRESHOLD, TURN_THRESHOLD, "
                "HARD_CONTEXT_CAPACITY, HARD_CONTEXT_REFUSAL, or OUTPUT_LENGTH_EXCEEDED"
            )
        if (isinstance(max_output_length_recoveries_per_iteration, bool)
                or not isinstance(max_output_length_recoveries_per_iteration, int)
                or max_output_length_recoveries_per_iteration < 0):
            raise ConfigurationError("max_output_length_recoveries_per_iteration must be non-negative")
        capacity_values = {
            "observed_context_tokens": observed_context_tokens,
            "projected_context_tokens": projected_context_tokens,
            "threshold_tokens": threshold_tokens,
            "provider_requests": provider_requests,
        }
        supplied_capacity = any(value is not None for value in capacity_values.values())
        if reason in {"HARD_CONTEXT_CAPACITY", "HARD_CONTEXT_REFUSAL"}:
            for name, value in capacity_values.items():
                if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                    raise ConfigurationError(
                        f"{name} must be a non-negative integer for hard-cap retirement"
                    )
            if threshold_tokens == 0:
                raise ConfigurationError("threshold_tokens must be positive for hard-cap retirement")
            if observed_context_tokens > projected_context_tokens:
                raise ConfigurationError(
                    "observed_context_tokens cannot exceed projected_context_tokens"
                )
            if projected_context_tokens <= threshold_tokens:
                raise ConfigurationError(
                    "projected_context_tokens must exceed threshold_tokens for hard-cap retirement"
                )
        elif supplied_capacity:
            raise ConfigurationError(
                "hard-capacity telemetry is only valid for hard-context retirement"
            )
        with connect(self.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            self.repo._require_active_run(conn)
            active = conn.execute(
                "SELECT * FROM agent_provider_sessions WHERE status='ACTIVE'"
            ).fetchone()
            if active is None or active["session_id"] != session_id:
                raise StateError("only the active provider session can be retired")
            iteration = conn.execute(
                """SELECT iteration_id FROM agent_iterations
                   WHERE status NOT IN ('COMPLETE','FAILED','ABORTED')
                   ORDER BY iteration_id DESC LIMIT 1"""
            ).fetchone()
            recovery_attempt = None
            progress_fingerprint = None
            if reason == "HARD_CONTEXT_REFUSAL":
                if active["provider"] != "local":
                    raise ConfigurationError("hard-context refusal recovery requires a local provider")
                progress_fingerprint = self._hard_context_progress_fingerprint(
                    conn, int(iteration[0]) if iteration else None,
                )
                previous = conn.execute(
                    """SELECT provider_metadata_json FROM agent_provider_sessions
                       WHERE retirement_reason='HARD_CONTEXT_REFUSAL'
                       ORDER BY rowid DESC LIMIT 1"""
                ).fetchone()
                previous_recovery = (
                    json.loads(previous[0]).get("hard_context_recovery", {}) if previous else {}
                )
                if previous_recovery.get("progress_fingerprint") == progress_fingerprint:
                    raise HardContextRefusalError(
                        f"HARD_CONTEXT_REFUSAL: iteration={iteration[0] if iteration else 'none'}, "
                        f"attempted_recoveries=1, cap=1, provider={active['provider']}, "
                        f"model={active['model']}, hard_input_limit={threshold_tokens}, "
                        f"projected_context_tokens={projected_context_tokens}",
                        details={**capacity_values, "attempted_recoveries": 1, "cap": 1},
                    )
            if reason == "OUTPUT_LENGTH_EXCEEDED":
                count = conn.execute(
                    """SELECT COUNT(*) FROM agent_provider_sessions
                       WHERE retirement_reason='OUTPUT_LENGTH_EXCEEDED' AND end_iteration IS ?""",
                    (iteration[0] if iteration else None,),
                ).fetchone()[0]
                if count >= max_output_length_recoveries_per_iteration:
                    raise StateError(
                        f"OUTPUT_LENGTH_EXCEEDED: iteration={iteration[0] if iteration else 'none'}, "
                        f"attempted_recoveries={count}, cap={max_output_length_recoveries_per_iteration}, "
                        f"provider={active['provider']}, model={active['model']}"
                    )
                recovery_attempt = int(count) + 1
            checkpoint = (
                conn.execute(
                    """SELECT * FROM agent_session_checkpoints
                       WHERE session_id=? AND iteration_id=?
                       ORDER BY checkpoint_id DESC LIMIT 1""",
                    (session_id, iteration[0]),
                ).fetchone()
                if iteration is not None else None
            )
            if reason == "HARD_CONTEXT_CAPACITY" and iteration is None:
                raise StateError("hard-cap retirement requires an open iteration")
            if reason == "HARD_CONTEXT_CAPACITY" and checkpoint is not None:
                raise StateError(
                    "hard-cap retirement is unnecessary when the current session has a checkpoint"
                )
            if iteration is not None and checkpoint is None:
                if reason not in {"HARD_CONTEXT_CAPACITY", "HARD_CONTEXT_REFUSAL", "OUTPUT_LENGTH_EXCEEDED"}:
                    raise StateError(
                        "refusing to retire a session that has not checkpointed its open iteration"
                    )
                # The provider cannot be asked for a checkpoint once even the bounded
                # checkpoint request exceeds the hard input cap. Preserve the newest
                # previously persisted policy sections when possible, rebuild every
                # authoritative section from SQLite, and mark the loss of any newer
                # conversation-only state explicitly. Output-length exhaustion uses
                # the same audited recovery rather than querying the failed session again.
                serialized, digest = self._hard_capacity_recovery_checkpoint(
                    conn, int(iteration[0]),
                    capacity_values if reason in {"HARD_CONTEXT_CAPACITY", "HARD_CONTEXT_REFUSAL"} else {
                        "attempt": recovery_attempt,
                        "cap": max_output_length_recoveries_per_iteration,
                    }, mode=reason,
                )
                cursor = conn.execute(
                    """INSERT INTO agent_session_checkpoints(
                       iteration_id,session_id,trigger,observed_context_tokens,
                       provider_requests,checkpoint_json,checkpoint_sha256,created_at)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    (iteration[0], session_id,
                     "CONTEXT_THRESHOLD" if reason in {"HARD_CONTEXT_CAPACITY", "HARD_CONTEXT_REFUSAL"} else "TURN_THRESHOLD",
                     observed_context_tokens, provider_requests,
                     serialized, digest, utcnow()),
                )
                checkpoint = conn.execute(
                    "SELECT * FROM agent_session_checkpoints WHERE checkpoint_id=?",
                    (cursor.lastrowid,),
                ).fetchone()
            if reason in {"OUTPUT_LENGTH_EXCEEDED", "HARD_CONTEXT_REFUSAL"} and checkpoint is not None:
                if hashlib.sha256(checkpoint["checkpoint_json"].encode()).hexdigest() != checkpoint["checkpoint_sha256"]:
                    failure = ("output-length exhaustion" if reason == "OUTPUT_LENGTH_EXCEEDED"
                               else "hard-context refusal")
                    raise StateError(f"cannot recover {failure} from an invalid checkpoint")
            now = utcnow()
            if reason == "OUTPUT_LENGTH_EXCEEDED":
                provider_metadata = json.loads(active["provider_metadata_json"])
                provider_metadata["output_length_recovery"] = {
                    "attempt": recovery_attempt, "cap": max_output_length_recoveries_per_iteration,
                    "iteration_id": int(iteration[0]) if iteration else None,
                    "checkpoint_id": int(checkpoint["checkpoint_id"]) if checkpoint else None,
                    "recovered_at": now, "status": "AWAITING_SUCCESSOR", "successor_session_id": None,
                }
                conn.execute(
                    "UPDATE agent_provider_sessions SET provider_metadata_json=? WHERE session_id=?",
                    (canonical_json(provider_metadata), session_id),
                )
            if reason == "HARD_CONTEXT_REFUSAL":
                provider_metadata = json.loads(active["provider_metadata_json"])
                provider_metadata["hard_context_recovery"] = {
                    "attempt": 1, "cap": 1, "progress_fingerprint": progress_fingerprint,
                    "iteration_id": int(iteration[0]) if iteration else None,
                    "checkpoint_id": int(checkpoint["checkpoint_id"]) if checkpoint else None,
                    "capacity_evidence": capacity_values,
                    "recovered_at": now, "status": "AWAITING_SUCCESSOR", "successor_session_id": None,
                }
                conn.execute(
                    "UPDATE agent_provider_sessions SET provider_metadata_json=? WHERE session_id=?",
                    (canonical_json(provider_metadata), session_id),
                )
            conn.execute(
                """UPDATE agent_provider_sessions
                   SET status='RETIRED',retired_at=?,retirement_reason=?,end_iteration=?
                   WHERE session_id=? AND status='ACTIVE'""",
                (now, reason, iteration[0] if iteration else None, session_id),
            )
            conn.commit()
        return {"session_id": session_id, "status": "RETIRED", "retired_at": now,
                "retirement_reason": reason,
                "open_iteration": int(iteration[0]) if iteration else None}

    def _create_rollover_if_due(self, conn, iteration: int, state: dict, after: int) -> dict | None:
        metadata = dict(conn.execute("SELECT * FROM run_metadata WHERE id=1").fetchone())
        every = int(metadata["session_rollover_every"])
        if every == 0 or iteration % every != 0 or after >= int(metadata["max_successful_dockings"]):
            return None
        existing = conn.execute(
            "SELECT * FROM agent_session_rollovers WHERE completed_iteration=?", (iteration,)
        ).fetchone()
        if existing is not None:
            return dict(existing)
        if conn.execute(
            "SELECT 1 FROM agent_state_snapshots WHERE iteration_id=?", (iteration,)
        ).fetchone() is None:
            raise StateError("provider-session rollover requires an authoritative state snapshot")
        active = conn.execute(
            "SELECT * FROM agent_provider_sessions WHERE status='ACTIVE'"
        ).fetchone()
        # Direct-library development calls have no registered provider session and
        # retain their historical behavior.
        if active is None:
            return None
        handoff_json = self._build_iteration_handoff(conn, iteration, state, after)
        digest = hashlib.sha256(handoff_json.encode()).hexdigest()
        now = utcnow()
        cursor = conn.execute(
            """INSERT INTO agent_session_rollovers(
               completed_iteration,provider,model,retired_session_id,
               handoff_json,handoff_sha256,created_at)
               VALUES (?,?,?,?,?,?,?)""",
            (iteration, active["provider"], active["model"], active["session_id"],
             handoff_json, digest, now),
        )
        conn.execute(
            """UPDATE agent_provider_sessions
               SET status='RETIRED',retired_at=?,retirement_reason='COMPLETED_ITERATION',
                   end_iteration=? WHERE session_id=? AND status='ACTIVE'""",
            (now, iteration, active["session_id"]),
        )
        return dict(conn.execute(
            "SELECT * FROM agent_session_rollovers WHERE rollover_id=?", (cursor.lastrowid,)
        ).fetchone())

    @staticmethod
    def _current_handoff_record(conn):
        """Select one current handoff while retaining the latest rollover record."""
        if not conn.in_transaction:
            conn.execute("BEGIN")
        rollover = conn.execute(
            "SELECT * FROM agent_session_rollovers ORDER BY completed_iteration DESC LIMIT 1"
        ).fetchone()
        checkpoint = conn.execute(
            """SELECT c.* FROM agent_session_checkpoints c
               JOIN agent_iterations i ON i.iteration_id=c.iteration_id
               WHERE i.status NOT IN ('COMPLETE','FAILED','ABORTED')
               ORDER BY c.checkpoint_id DESC LIMIT 1"""
        ).fetchone()
        if checkpoint is not None and (
            rollover is None or checkpoint["created_at"] >= rollover["created_at"]
        ):
            return rollover, "OPEN_ITERATION_CHECKPOINT", checkpoint
        if rollover is not None:
            return rollover, "ITERATION_HANDOFF", rollover
        return rollover, None, None

    def get_current_handoff(self) -> dict | None:
        """Return the most recent authoritative handoff, of either rollover kind.

        A completed-iteration rollover and a mid-iteration checkpoint are both bounded,
        hash-verified continuations, so a resumed session reads exactly one tool.
        """
        with connect(self.db_path, readonly=True) as conn:
            _rollover, kind, record = self._current_handoff_record(conn)
        if record is None:
            return None
        result = dict(record)
        if kind == "OPEN_ITERATION_CHECKPOINT":
            serialized = result.pop("checkpoint_json")
            digest = result["checkpoint_sha256"]
            open_iteration = int(record["iteration_id"])
        else:
            serialized = result.pop("handoff_json")
            digest = result["handoff_sha256"]
            open_iteration = None
        if hashlib.sha256(serialized.encode()).hexdigest() != digest:
            raise StateError("authoritative iteration handoff hash is invalid")
        return {
            **result, "kind": kind, "open_iteration": open_iteration,
            "handoff_sha256": digest, "handoff": json.loads(serialized),
        }

    def _history_directory(self) -> Path:
        directory = self.db_path.parent / "provider-history"
        directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
        if directory.is_symlink() or not directory.is_dir() or info.st_mode & 0o077:
            raise StateError("provider history directory is not private service storage")
        return directory

    @staticmethod
    def _history_archive_name(session_id: str) -> str:
        return hashlib.sha256(session_id.encode()).hexdigest() + ".jsonl.gz"

    def archive_provider_event(
        self, session_id: str, event: Any, recorded_at: str, event_key: str,
        provider_invocation_id: str, provider_turn_index: int | None = None,
    ) -> dict:
        """Append one sanitized provider event as an independently readable gzip member."""
        if not isinstance(session_id, str) or _PROVIDER_SESSION_ID.fullmatch(session_id) is None:
            raise ConfigurationError("provider session ID is invalid")
        if not isinstance(event_key, str) or _PROVIDER_EVENT_KEY.fullmatch(event_key) is None:
            raise ConfigurationError("provider event key is invalid")
        if (not isinstance(provider_invocation_id, str)
                or _PROVIDER_EVENT_KEY.fullmatch(provider_invocation_id) is None):
            raise ConfigurationError("provider invocation ID is invalid")
        if (provider_turn_index is not None
                and (isinstance(provider_turn_index, bool)
                     or not isinstance(provider_turn_index, int)
                     or provider_turn_index <= 0)):
            raise ConfigurationError("provider turn index must be a positive integer")
        if not isinstance(recorded_at, str) or not recorded_at or len(recorded_at) > 64:
            raise ConfigurationError("provider history timestamp is invalid")
        safe_event = sanitize_provider_event(event)
        try:
            json.dumps(safe_event, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ConfigurationError("provider history event is not valid JSON") from exc
        payload = (canonical_json({"recorded_at": recorded_at, "event": safe_event}) + "\n").encode()
        if len(payload) > _HISTORY_EVENT_MAX_BYTES:
            raise ConfigurationError("sanitized provider history event exceeds 20 MiB")
        compressed = gzip.compress(payload, compresslevel=6, mtime=0)
        archive_name = self._history_archive_name(session_id)
        archive = self._history_directory() / archive_name
        archive_existed = archive.exists()
        with connect(self.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            session = conn.execute(
                "SELECT 1 FROM agent_provider_sessions WHERE session_id=?", (session_id,)
            ).fetchone()
            if session is None:
                raise StateError("provider history requires a registered provider session")
            existing = conn.execute(
                """SELECT sequence,payload_sha256,provider_invocation_id,provider_turn_index
                   FROM agent_provider_history_events WHERE session_id=? AND event_key=?""",
                (session_id, event_key),
            ).fetchone()
            payload_sha256 = hashlib.sha256(payload).hexdigest()
            if existing is not None:
                if (existing["payload_sha256"] != payload_sha256
                        or existing["provider_invocation_id"] != provider_invocation_id
                        or existing["provider_turn_index"] != provider_turn_index):
                    raise StateError(
                        "provider event key conflicts with different archived content"
                    )
                return {
                    "session_id": session_id, "sequence": int(existing["sequence"]),
                    "archived": True, "reused": True,
                }
            sequence = int(conn.execute(
                """SELECT COALESCE(MAX(sequence),0)+1
                   FROM agent_provider_history_events WHERE session_id=?""",
                (session_id,),
            ).fetchone()[0])
            iteration = conn.execute(
                "SELECT iteration_id FROM agent_iterations ORDER BY iteration_id DESC LIMIT 1"
            ).fetchone()
            flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            descriptor = os.open(archive, flags, 0o600)
            try:
                os.fchmod(descriptor, 0o600)
                offset = os.lseek(descriptor, 0, os.SEEK_END)
                view = memoryview(compressed)
                while view:
                    written = os.write(descriptor, view)
                    if written <= 0:
                        raise OSError("provider history archive append made no progress")
                    view = view[written:]
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            if not archive_existed:
                fsync_directory(archive.parent)
            conn.execute(
                """INSERT INTO agent_provider_history_events(
                   session_id,sequence,event_key,provider_invocation_id,provider_turn_index,
                   archive_name,archive_offset,compressed_size,
                   uncompressed_size,payload_sha256,event_type,iteration_id,recorded_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (session_id, sequence, event_key, provider_invocation_id,
                 provider_turn_index, archive_name, offset, len(compressed), len(payload),
                 payload_sha256,
                 (str(safe_event.get("type"))[:128]
                  if isinstance(safe_event, dict) and safe_event.get("type") is not None else None),
                 iteration[0] if iteration else None, recorded_at),
            )
            conn.commit()
        return {
            "session_id": session_id, "sequence": sequence,
            "archived": True, "reused": False,
        }

    def _read_history_payload(self, row) -> dict:
        archive_name = row["archive_name"]
        if archive_name != self._history_archive_name(row["session_id"]):
            raise StateError("provider history archive identity is invalid")
        archive = self._history_directory() / archive_name
        flags = os.O_RDONLY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        descriptor = os.open(archive, flags)
        try:
            os.lseek(descriptor, int(row["archive_offset"]), os.SEEK_SET)
            remaining = int(row["compressed_size"])
            chunks = bytearray()
            while remaining:
                chunk = os.read(descriptor, remaining)
                if not chunk:
                    raise StateError("provider history archive is truncated")
                chunks.extend(chunk)
                remaining -= len(chunk)
        finally:
            os.close(descriptor)
        try:
            payload = gzip.decompress(bytes(chunks))
        except (gzip.BadGzipFile, EOFError, OSError) as exc:
            raise StateError("provider history archive member is corrupt") from exc
        if (len(payload) != int(row["uncompressed_size"])
                or hashlib.sha256(payload).hexdigest() != row["payload_sha256"]):
            raise StateError("provider history archive member failed integrity validation")
        try:
            value = json.loads(payload)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise StateError("provider history archive member is not valid JSON") from exc
        if not isinstance(value, dict) or "event" not in value:
            raise StateError("provider history archive member has an invalid structure")
        return value

    def _record_history_retrieval(self, tool: str, requested_session_id: str | None,
                                  request: dict, response: dict) -> None:
        safe_request = canonical_json(sanitize_provider_event(request))
        returned_bytes = _history_wire_size(response)
        with connect(self.db_path) as conn:
            active = conn.execute(
                "SELECT session_id FROM agent_provider_sessions WHERE status='ACTIVE'"
            ).fetchone()
            conn.execute(
                """INSERT INTO agent_provider_history_retrievals(
                   requesting_session_id,requested_session_id,tool,request_json,
                   result_count,returned_bytes,created_at) VALUES (?,?,?,?,?,?,?)""",
                (active[0] if active else None, requested_session_id, tool, safe_request,
                 len(response.get("sessions", response.get("matches", response.get("records", [])))),
                 returned_bytes, utcnow()),
            )

    def provider_usage(self) -> dict | None:
        """Reconstruct complete usage from the integrity-checked authoritative archive."""
        with connect(self.db_path, readonly=True) as conn:
            rows = list(conn.execute(
                "SELECT * FROM agent_provider_history_events ORDER BY history_event_id"
            ))

        def archived_events():
            for row in rows:
                payload = self._read_history_payload(row)
                yield {
                    "provider_session_id": row["session_id"],
                    "provider_event_key": row["event_key"],
                    "provider_invocation_id": row["provider_invocation_id"],
                    "provider_turn_index": row["provider_turn_index"],
                    "event": payload["event"],
                }

        return summarize_provider_events(archived_events(), self.metadata["agent_provider"])

    def get_local_session_replay(self, session_id: str) -> dict:
        """Return bounded active local-provider events to the outside runner only."""
        if not isinstance(session_id, str) or _PROVIDER_SESSION_ID.fullmatch(session_id) is None:
            raise ConfigurationError("provider session ID is invalid")
        with connect(self.db_path, readonly=True) as conn:
            session = conn.execute(
                "SELECT provider,status FROM agent_provider_sessions WHERE session_id=?",
                (session_id,),
            ).fetchone()
            if session is None or session["provider"] != "local" or session["status"] != "ACTIVE":
                raise StateError("local replay requires the active local provider session")
            rows = list(conn.execute(
                "SELECT * FROM agent_provider_history_events WHERE session_id=? ORDER BY sequence",
                (session_id,),
            ))
        events = []
        size = 0
        for row in rows:
            event = self._read_history_payload(row)["event"]
            encoded = canonical_json(event).encode()
            size += len(encoded)
            if size > 4 * 1024 * 1024:
                raise StateError("active local provider replay exceeds 4 MiB")
            events.append(event)
        return {"session_id": session_id, "events": events, "bytes": size}

    @staticmethod
    def _history_limit(value: int, *, maximum: int) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
            raise ConfigurationError(f"history limit must be an integer from 1 to {maximum}")
        return value

    def list_provider_sessions(self, limit: int = 20, cursor: str | None = None) -> dict:
        limit = self._history_limit(limit, maximum=50)
        position = _decode_history_cursor(cursor, "provider-sessions", None)
        args: list[Any] = []
        where = ""
        if position is not None:
            if (not isinstance(position, list) or len(position) != 2
                    or not all(isinstance(item, str) for item in position)):
                raise ConfigurationError("history cursor is invalid")
            where = "WHERE s.started_at>? OR (s.started_at=? AND s.session_id>?)"
            args.extend((position[0], position[0], position[1]))
        args.append(limit + 1)
        with connect(self.db_path, readonly=True) as conn:
            rows = [dict(row) for row in conn.execute(
                f"""SELECT s.session_id,s.provider,s.model,s.tool_surface,s.status,
                           s.started_at,s.retired_at,
                           s.retirement_reason,s.start_iteration,s.end_iteration,
                           COUNT(h.history_event_id) AS archived_events,
                           COALESCE(SUM(h.uncompressed_size),0) AS uncompressed_bytes,
                           COALESCE(SUM(h.compressed_size),0) AS compressed_bytes
                    FROM agent_provider_sessions s
                    LEFT JOIN agent_provider_history_events h ON h.session_id=s.session_id
                    {where}
                    GROUP BY s.session_id
                    ORDER BY s.started_at,s.session_id LIMIT ?""",
                args,
            )]
        selected = rows[:limit]
        response = {
            "sessions": selected,
            "has_more": len(rows) > limit,
            "next_cursor": (
                _history_cursor("provider-sessions", [selected[-1]["started_at"], selected[-1]["session_id"]])
                if len(rows) > limit and selected else None
            ),
        }
        if _history_wire_size(response) > _HISTORY_RESPONSE_MAX_BYTES:
            raise StateError("bounded provider-session listing exceeded 64 KiB")
        self._record_history_retrieval("list_provider_sessions", None, {
            "limit": limit, "cursor": cursor,
        }, response)
        return response

    @staticmethod
    def _history_excerpt(text: str, query: str | None) -> str:
        start = 0
        if query:
            found = text.casefold().find(query.casefold())
            start = max(found - 160, 0) if found >= 0 else 0
        return text[start:start + 256]

    def search_session_history(self, query: str, *, session_id: str | None = None,
                               iteration: int | None = None, tool: str | None = None,
                               mol_id: str | None = None, hypothesis_id: int | None = None,
                               limit: int = 20, cursor: str | None = None) -> dict:
        if not isinstance(query, str) or not query.strip() or len(query) > 256:
            raise ConfigurationError("history search query must contain 1 to 256 characters")
        limit = self._history_limit(limit, maximum=20)
        if session_id is not None and (
            not isinstance(session_id, str) or _PROVIDER_SESSION_ID.fullmatch(session_id) is None
        ):
            raise ConfigurationError("provider session ID is invalid")
        if iteration is not None and (
            isinstance(iteration, bool) or not isinstance(iteration, int) or iteration < 1
        ):
            raise ConfigurationError("history iteration filter must be a positive integer")
        for name, value in (("tool", tool), ("mol_id", mol_id)):
            if value is not None and (not isinstance(value, str) or not value or len(value) > 256):
                raise ConfigurationError(f"history {name} filter is invalid")
        if hypothesis_id is not None and (
            isinstance(hypothesis_id, bool) or not isinstance(hypothesis_id, int)
            or hypothesis_id < 1
        ):
            raise ConfigurationError("history hypothesis_id filter must be a positive integer")
        after = _decode_history_cursor(cursor, "provider-history-search", 0)
        if isinstance(after, bool) or not isinstance(after, int) or after < 0:
            raise ConfigurationError("history cursor is invalid")
        clauses = ["history_event_id>?"]
        args: list[Any] = [after]
        if session_id is not None:
            clauses.append("session_id=?")
            args.append(session_id)
        if iteration is not None:
            clauses.append("iteration_id=?")
            args.append(iteration)
        args.append(_HISTORY_SEARCH_SCAN_EVENTS + 1)
        with connect(self.db_path, readonly=True) as conn:
            rows = list(conn.execute(
                f"""SELECT * FROM agent_provider_history_events
                    WHERE {' AND '.join(clauses)} ORDER BY history_event_id LIMIT ?""",
                args,
            ))
        matches = []
        last_scanned = after
        scanned_events = 0
        scanned_bytes = 0
        stopped_early = False
        needles = [item.casefold() for item in (query, tool, mol_id) if item is not None]
        if hypothesis_id is not None:
            needles.append(str(hypothesis_id))
        candidates = rows[:_HISTORY_SEARCH_SCAN_EVENTS]
        for index, row in enumerate(candidates):
            row_bytes = int(row["uncompressed_size"])
            if scanned_events and scanned_bytes + row_bytes > _HISTORY_SEARCH_SCAN_BYTES:
                stopped_early = True
                break
            last_scanned = int(row["history_event_id"])
            scanned_events += 1
            scanned_bytes += row_bytes
            payload = self._read_history_payload(row)
            text = canonical_json(payload)
            folded = text.casefold()
            if all(needle in folded for needle in needles):
                matches.append({
                    "session_id": row["session_id"], "sequence": int(row["sequence"]),
                    "iteration": row["iteration_id"], "event_type": row["event_type"],
                    "excerpt": self._history_excerpt(text, query),
                })
                if len(matches) >= limit:
                    stopped_early = index + 1 < len(candidates) or len(rows) > len(candidates)
                    break
        has_more = stopped_early or len(rows) > len(candidates)
        response = {
            "matches": matches,
            "scanned_events": scanned_events,
            "scanned_bytes": scanned_bytes,
            "has_more": has_more,
            "next_cursor": (
                _history_cursor("provider-history-search", last_scanned)
                if has_more else None
            ),
        }
        if _history_wire_size(response) > _HISTORY_RESPONSE_MAX_BYTES:
            raise StateError("bounded provider-history search response exceeded 64 KiB")
        request = {
            "query": query, "session_id": session_id, "iteration": iteration,
            "tool": tool, "mol_id": mol_id, "hypothesis_id": hypothesis_id,
            "limit": limit, "cursor": cursor,
        }
        self._record_history_retrieval(
            "search_session_history", session_id, request, response
        )
        return response

    def get_session_history_page(self, session_id: str, *, cursor: str | None = None,
                                 limit: int = 20, max_bytes: int = 24576) -> dict:
        if not isinstance(session_id, str) or _PROVIDER_SESSION_ID.fullmatch(session_id) is None:
            raise ConfigurationError("provider session ID is invalid")
        limit = self._history_limit(limit, maximum=20)
        if (isinstance(max_bytes, bool) or not isinstance(max_bytes, int)
                or not 1024 <= max_bytes <= _HISTORY_PAGE_CONTENT_MAX_BYTES):
            raise ConfigurationError("history max_bytes must be an integer from 1024 to 28672")
        position = _decode_history_cursor(
            cursor, "provider-history-page", {"sequence": 1, "byte_offset": 0}
        )
        if (not isinstance(position, dict)
                or set(position) != {"sequence", "byte_offset"}
                or isinstance(position["sequence"], bool)
                or not isinstance(position["sequence"], int)
                or position["sequence"] < 1
                or isinstance(position["byte_offset"], bool)
                or not isinstance(position["byte_offset"], int)
                or position["byte_offset"] < 0):
            raise ConfigurationError("history cursor is invalid")
        with connect(self.db_path, readonly=True) as conn:
            if conn.execute(
                "SELECT 1 FROM agent_provider_sessions WHERE session_id=?", (session_id,)
            ).fetchone() is None:
                raise StateError("unknown provider session")
            rows = list(conn.execute(
                """SELECT * FROM agent_provider_history_events
                   WHERE session_id=? AND sequence>=? ORDER BY sequence LIMIT ?""",
                (session_id, position["sequence"], limit + 1),
            ))
        records = []
        content_bytes = 0
        next_sequence = position["sequence"]
        next_offset = position["byte_offset"]
        partial = False
        for row in rows[:limit]:
            payload = (canonical_json(self._read_history_payload(row)) + "\n").encode()
            offset = next_offset if int(row["sequence"]) == next_sequence else 0
            if offset > len(payload):
                raise ConfigurationError("history cursor byte offset is invalid")
            try:
                payload[:offset].decode()
            except UnicodeDecodeError as exc:
                raise ConfigurationError("history cursor is not on a UTF-8 boundary") from exc
            if offset == len(payload):
                next_sequence = int(row["sequence"]) + 1
                next_offset = 0
                continue
            available = max_bytes - content_bytes
            if available <= 0:
                break
            end = min(offset + available, len(payload))
            while end > offset:
                try:
                    fragment = payload[offset:end].decode()
                    break
                except UnicodeDecodeError:
                    end -= 1
            else:
                break
            complete = end == len(payload)
            records.append({
                "sequence": int(row["sequence"]), "iteration": row["iteration_id"],
                "event_type": row["event_type"], "byte_offset": offset,
                "content": fragment, "complete": complete,
            })
            content_bytes += end - offset
            if complete:
                next_sequence = int(row["sequence"]) + 1
                next_offset = 0
            else:
                next_sequence = int(row["sequence"])
                next_offset = end
                partial = True
                break
        with connect(self.db_path, readonly=True) as conn:
            more_rows = conn.execute(
                """SELECT 1 FROM agent_provider_history_events
                   WHERE session_id=? AND sequence>=? LIMIT 1""",
                (session_id, next_sequence),
            ).fetchone() is not None
        has_more = partial or more_rows
        response = {
            "session_id": session_id, "records": records,
            "content_bytes": content_bytes, "has_more": has_more,
            "next_cursor": (
                _history_cursor("provider-history-page", {
                    "sequence": next_sequence, "byte_offset": next_offset,
                }) if has_more else None
            ),
        }
        while _history_wire_size(response) > _HISTORY_RESPONSE_MAX_BYTES and records:
            last = records[-1]
            original = last["content"]
            low, high = 0, len(original)
            while low < high:
                middle = (low + high + 1) // 2
                last["content"] = original[:middle]
                last["complete"] = False
                response["content_bytes"] = sum(
                    len(record["content"].encode()) for record in records
                )
                response["has_more"] = True
                response["next_cursor"] = _history_cursor("provider-history-page", {
                    "sequence": last["sequence"],
                    "byte_offset": last["byte_offset"] + len(last["content"].encode()),
                })
                if _history_wire_size(response) <= _HISTORY_RESPONSE_MAX_BYTES:
                    low = middle
                else:
                    high = middle - 1
            if low:
                last["content"] = original[:low]
                last["complete"] = False
                response["content_bytes"] = sum(
                    len(record["content"].encode()) for record in records
                )
                response["has_more"] = True
                response["next_cursor"] = _history_cursor("provider-history-page", {
                    "sequence": last["sequence"],
                    "byte_offset": last["byte_offset"] + len(last["content"].encode()),
                })
                break
            removed = records.pop()
            response["content_bytes"] = sum(
                len(record["content"].encode()) for record in records
            )
            response["has_more"] = True
            response["next_cursor"] = _history_cursor("provider-history-page", {
                "sequence": removed["sequence"], "byte_offset": removed["byte_offset"],
            })
        if _history_wire_size(response) > _HISTORY_RESPONSE_MAX_BYTES:
            raise StateError("bounded provider history response exceeded 64 KiB")
        self._record_history_retrieval("get_session_history_page", session_id, {
            "session_id": session_id, "cursor": cursor, "limit": limit, "max_bytes": max_bytes,
        }, response)
        return response

    def inspect_run_state(self) -> dict:
        with connect(self.db_path, readonly=True) as conn:
            conn.execute("BEGIN")
            seeds = conn.execute("SELECT COUNT(*) FROM mols WHERE parent_id IS NULL").fetchone()[0]
            docked_seeds = conn.execute("SELECT COUNT(*) FROM mols WHERE parent_id IS NULL AND docking_status='SUCCESS'").fetchone()[0]
            iteration = conn.execute(
                """SELECT iteration_id,status,start_time,end_time,success_count_before,success_count_after,
                          remaining_budget,best_score_before,best_score_after,number_transformation_steps,
                          number_generated_candidates,number_chemically_valid,number_physchem_failed,
                          duplicate_count,number_shortlisted,number_selected,number_docking_successful,
                          number_docking_failed,top_scaffold_count,top_ringless_fraction,n_molecules_to_dock,
                          ncpu_total,ncpu_per_complex,dock_in_parallel
                   FROM agent_iterations ORDER BY iteration_id DESC LIMIT 1"""
            ).fetchone()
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
            snapshot = conn.execute(
                """SELECT snapshot_id,iteration_id,state_json,created_at
                   FROM agent_state_snapshots ORDER BY iteration_id DESC LIMIT 1"""
            ).fetchone()
            failures = conn.execute("SELECT COUNT(*) FROM mols WHERE docking_status='FAILED'").fetchone()[0]
            run_state = conn.execute(
                "SELECT n_seeds,final_stop_reason,docking_score_direction FROM run_metadata WHERE id=1"
            ).fetchone()
            if run_state is None:
                raise ConfigurationError("run metadata is missing")
            protocol = conn.execute(
                "SELECT manifest_sha256 FROM run_docking_protocol WHERE id=1"
            ).fetchone()
            active_session = conn.execute(
                """SELECT session_id,provider,model,tool_surface,status,started_at,start_iteration
                   FROM agent_provider_sessions WHERE status='ACTIVE'"""
            ).fetchone()
            rollover, handoff_kind, handoff = self._current_handoff_record(conn)
            last_retired = conn.execute(
                """SELECT session_id,retired_at,retirement_reason,end_iteration
                   FROM agent_provider_sessions WHERE status='RETIRED'
                   ORDER BY retired_at DESC, rowid DESC LIMIT 1"""
            ).fetchone()
            generation_metrics = self._generation_metrics(conn)
            candidate_metrics = conn.execute(
                """SELECT
                       COUNT(*),
                       SUM(CASE WHEN docking_status='PENDING' THEN 1 ELSE 0 END),
                       SUM(CASE WHEN docking_status='SUCCESS' AND docking_score IS NOT NULL THEN 1 ELSE 0 END),
                       SUM(CASE WHEN docking_status='FAILED' THEN 1 ELSE 0 END),
                       SUM(CASE WHEN docking_status='NOT_DOCKED' THEN 1 ELSE 0 END)
                   FROM mols WHERE parent_id IS NOT NULL"""
            ).fetchone()
            generation_metrics.update({
                "unique_candidates_submitted": int(candidate_metrics[0] or 0),
                "pending_candidate_dockings": int(candidate_metrics[1] or 0),
                "successful_candidate_dockings": int(candidate_metrics[2] or 0),
                "failed_candidate_dockings": int(candidate_metrics[3] or 0),
                "not_docked_candidates": int(candidate_metrics[4] or 0),
            })
            best_raw_score = self.repo._best_raw_docking_score(
                conn, run_state["docking_score_direction"]
            )
            snapshot_summary = {
                "available": snapshot is not None,
                "snapshot_id": int(snapshot["snapshot_id"]) if snapshot else None,
                "iteration_id": int(snapshot["iteration_id"]) if snapshot else None,
                "created_at": snapshot["created_at"] if snapshot else None,
                "state_sha256": (hashlib.sha256(snapshot["state_json"].encode()).hexdigest()
                                 if snapshot else None),
            }
            handoff_summary = {
                "available": handoff is not None,
                "completed_iteration": (
                    int(handoff["completed_iteration"])
                    if handoff_kind == "ITERATION_HANDOFF" else None
                ),
                "handoff_sha256": (
                    handoff["checkpoint_sha256"]
                    if handoff_kind == "OPEN_ITERATION_CHECKPOINT"
                    else handoff["handoff_sha256"] if handoff is not None else None
                ),
            }
            rollover_summary = (
                {
                    key: rollover[key]
                    for key in (
                        "rollover_id", "completed_iteration", "provider", "model",
                        "retired_session_id", "handoff_sha256", "created_at",
                    )
                }
                if rollover is not None else None
            )
        return {
            "seeds": seeds,
            "crem_constraints": {
                "selected_set": self.metadata["crem_set"],
                "allowed_radii": list(range(self.metadata["radius_min"], self.metadata["radius_max"] + 1)),
                "seed_radius": self.metadata["radius_min"],
                "fixed_parameters": json.loads(self.metadata["config_json"]).get("crem_parameters", {}),
            },
            "required_seeds": int(run_state["n_seeds"]),
            "missing_seeds": max(int(run_state["n_seeds"]) - int(seeds), 0),
            "successfully_docked_seeds": docked_seeds, "budget": self.repo.budget_status(),
            "agent_provider": self.metadata["agent_provider"],
            "agent_model": self.metadata["agent_model"],
            "latest_iteration": iteration_state,
            "generation_metrics": generation_metrics,
            "latest_state_snapshot": snapshot_summary,
            "current_handoff": handoff_summary,
            "known_molecules": len(self.repo.known_smiles()), "docking_failures": failures,
            "top_status": self.top_status(), "stopped": run_state["final_stop_reason"] is not None,
            "run_status": "STOPPED" if run_state["final_stop_reason"] is not None else "ACTIVE",
            "stop_reason": run_state["final_stop_reason"],
            "best_raw_docking_score": best_raw_score,
            "score_direction": run_state["docking_score_direction"],
            "docking_protocol_sha256": protocol[0] if protocol else None,
            "active_provider_session": dict(active_session) if active_session else None,
            "current_session_rollover": rollover_summary,
            "last_retired_session": dict(last_retired) if last_retired else None,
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
            generation_metrics = self._generation_metrics(conn)
            molecules = conn.execute(
                """SELECT
                       SUM(CASE WHEN parent_id IS NULL THEN 1 ELSE 0 END),
                       SUM(CASE WHEN parent_id IS NULL AND docking_status='SUCCESS' THEN 1 ELSE 0 END),
                       SUM(CASE WHEN parent_id IS NOT NULL THEN 1 ELSE 0 END),
                       SUM(CASE WHEN parent_id IS NOT NULL AND docking_status='PENDING' THEN 1 ELSE 0 END),
                       SUM(CASE WHEN parent_id IS NOT NULL AND docking_status='SUCCESS'
                                     AND docking_score IS NOT NULL THEN 1 ELSE 0 END),
                       SUM(CASE WHEN parent_id IS NOT NULL AND docking_status='FAILED' THEN 1 ELSE 0 END),
                       SUM(CASE WHEN parent_id IS NOT NULL AND docking_status='NOT_DOCKED' THEN 1 ELSE 0 END)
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
            **generation_metrics,
            "unique_candidates_submitted": int(molecules[2] or 0),
            "pending_candidate_dockings": int(molecules[3] or 0),
            "successful_candidate_dockings": successful,
            "failed_candidate_dockings": int(molecules[5] or 0),
            "not_docked_candidates": int(molecules[6] or 0),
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

    @staticmethod
    def _generation_metrics(conn) -> dict[str, int]:
        row = conn.execute(
            """SELECT
                   COUNT(*),
                   COALESCE(SUM(returned_candidates),0),
                   COALESCE(SUM(CASE WHEN tool='apply_crem_operation'
                                     THEN returned_candidates ELSE 0 END),0),
                   COALESCE(SUM(CASE WHEN tool='apply_multistep_path'
                                     THEN returned_candidates ELSE 0 END),0),
                   COUNT(DISTINCT candidate_token),
                   (SELECT COUNT(*) FROM agent_candidate_tokens WHERE status='EXPIRED')
               FROM agent_generation_events WHERE scope='IN_RUN'"""
        ).fetchone()
        return {
            "generation_requests_recorded": int(row[0]),
            "crem_products_returned": int(row[1]),
            "exploratory_products_returned": int(row[2]),
            "path_step_products_returned": int(row[3]),
            "candidate_tokens_created": int(row[4]),
            "candidate_tokens_expired": int(row[5]),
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
            can, props = validate_final(self._sample_stereoisomer(smi), self._limits())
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
                fragment_id = selection["fragment_id"]
                membership_row_id = selection["membership_row_id"]
                rationale = selection["rationale"]
                if (
                    isinstance(fragment_id, bool) or not isinstance(fragment_id, int)
                    or isinstance(membership_row_id, bool) or not isinstance(membership_row_id, int)
                    or not isinstance(rationale, str) or not rationale.strip()
                ):
                    raise ValueError
            except (KeyError, TypeError, ValueError) as exc:
                raise ConfigurationError(
                    "each seed selection requires integer fragment_id, integer membership_row_id, "
                    "and a non-empty string rationale"
                ) from exc
            fragment = self.crem.seed_fragment(fragment_id, membership_row_id)
            unknown = {"stereoisomer_policy", "stereoisomer_smiles"} & set(selection)
            if unknown:
                raise ConfigurationError(
                    "seed stereochemistry is assigned automatically; remove "
                    f"{sorted(unknown)}"
                )
            selected = self._sample_stereoisomer(fragment["capped_smiles"])
            smi, props = validate_final(selected, self._limits())
            metrics = dict(selection.get("metrics", {}))
            prepared.append({
                "smiles": smi, "props": props, "provenance": "AGENT_CREM_SELECTION",
                "rationale": rationale.strip(), "metrics": metrics,
                "source_fragment_id": fragment_id,
                "source_fragment_smiles": fragment["core_smi"],
                "fragment_set": self.metadata["crem_set"],
            })
        return self.repo.insert_seed_batch(prepared, expected_existing_count=current)

    def _sample_stereoisomer(self, smiles: str) -> str:
        partial = canonical_smiles(smiles)
        seed = stable_child_seed(
            self.metadata["random_seed"], "stereoisomer",
            _STEREOISOMER_SEED_VERSION, partial,
        )
        return sample_stereoisomer(partial, seed)

    def _replay_candidate_path(
        self, initial_smiles: str, steps: list[dict], expected_path: list[dict],
        source_smis: dict[str, str],
    ) -> list[dict]:
        if len(steps) != len(expected_path):
            raise StateError("candidate token step/path length mismatch")
        current = canonical_smiles(initial_smiles)
        seen = {current}
        replayed = []
        for index, (step, expected) in enumerate(zip(steps, expected_path), 1):
            actual = self.crem.apply_path(current, [step], source_smis)[0]
            actual_raw = canonical_smiles(actual.get("crem_product_smiles", actual["product_smiles"]))
            expected_raw = canonical_smiles(
                expected.get("crem_product_smiles", expected["product_smiles"])
            )
            if actual_raw != expected_raw:
                raise StateError(
                    f"candidate token failed deterministic CReM provenance replay at step {index}"
                )
            expected_product = canonical_smiles(expected["product_smiles"])
            is_endpoint = index == len(expected_path)
            if ((is_endpoint or expected_product != expected_raw)
                    and self._sample_stereoisomer(actual_raw) != expected_product):
                raise StateError(
                    f"candidate token failed deterministic stereoisomer replay at step {index}"
                )
            actual["crem_product_smiles"] = actual_raw
            actual["product_smiles"] = expected_product
            if expected_product in seen:
                raise ChemistryError(f"transient path cycle detected at step {index}")
            seen.add(expected_product)
            replayed.append(actual)
            current = expected_product
        return replayed

    def start_iteration(self, observation: str | None = None) -> dict:
        self.require_active_run()
        with connect(self.db_path, readonly=True) as conn:
            rollover = conn.execute(
                """SELECT completed_iteration FROM agent_session_rollovers
                   ORDER BY completed_iteration DESC LIMIT 1"""
            ).fetchone()
            active = conn.execute(
                """SELECT start_iteration FROM agent_provider_sessions
                   WHERE status='ACTIVE'"""
            ).fetchone()
        if rollover is not None and (
            active is None or int(active["start_iteration"]) <= int(rollover["completed_iteration"])
        ):
            raise SessionRolloverRequiredError(
                "a fresh provider session must be registered before starting the next iteration"
            )
        if self._seed_count() != self.metadata["n_seeds"]:
            raise StateError(
                f"all {self.metadata['n_seeds']} seeds must be selected once before optimization "
                "iterations; inspect_run_state for missing_seeds, then use select_crem_seeds "
                "with returned query_seed_fragments IDs"
            )
        with connect(self.db_path, readonly=True) as conn:
            pending = conn.execute("SELECT COUNT(*) FROM mols WHERE parent_id IS NULL AND docking_status='PENDING'").fetchone()[0]
            successful = conn.execute("SELECT COUNT(*) FROM mols WHERE parent_id IS NULL AND docking_status='SUCCESS'").fetchone()[0]
        if pending:
            raise StateError(
                "seed docking must finish before optimization iteration 1; call dock_seeds "
                "to resume pending seed docking, then inspect_run_state"
            )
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
                    "SELECT * FROM agent_candidate_tokens WHERE token=? AND status='READY'", (candidate_token,)
                ).fetchone()
            if token_row is None:
                raise StateError("unknown or non-ready candidate token")
            token_row = dict(token_row)
            if int(token_row["iteration_id"]) != iteration:
                raise StateError("candidate token does not belong to the open iteration")
            if primary_parent_id is not None and primary_parent_id != token_row["primary_parent_mol_id"]:
                raise StateError("candidate token primary parent mismatch")
            primary_parent_id = token_row["primary_parent_mol_id"]
            prior_steps = json.loads(token_row["requested_steps_json"])
            prior_path = json.loads(token_row["replayed_path_json"])
            initial_smiles = token_row["candidate_smiles"]
            inherited_sources = json.loads(token_row["source_mol_ids_json"])
        else:
            if primary_parent_id is None:
                raise ConfigurationError("primary_parent_id is required when no candidate_token is supplied")
            initial_smiles = None
            prior_path = []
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
        raw_final = canonical_smiles(extension[-1]["product_smiles"])
        final_smi = self._sample_stereoisomer(raw_final)
        extension[-1]["crem_product_smiles"] = raw_final
        extension[-1]["product_smiles"] = final_smi
        props = properties(final_smi)
        reasons = filter_reasons(props, self._limits())
        complete_path = prior_path + extension
        complete_path = self._replay_candidate_path(
            parent["smi"], complete_steps, complete_path, source_smis
        )
        token_payload = canonical_json({"iteration": iteration, "parent": primary_parent_id, "sources": source_ids,
                                        "steps": complete_steps, "path": complete_path})
        token = hashlib.sha256(token_payload.encode()).hexdigest()
        token_values = (
            iteration,
            primary_parent_id,
            canonical_json(source_ids),
            canonical_json(complete_steps),
            canonical_json(complete_path),
            final_smi,
        )
        returned = sum(x.get("enumerated_products", 0) for x in extension)
        result_payload = {
            "candidate_token": token, "candidate_smiles": final_smi, "properties": props.to_dict(),
            "filter_reasons": reasons, "eligible_for_docking": not reasons, "path": complete_path,
            "source_mol_ids": source_ids,
            "executed_transformation_steps": len(steps), "enumerated_products": returned,
        }
        with connect(self.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            self.repo._require_active_run(conn)
            conn.execute(
                """INSERT INTO agent_candidate_tokens(token,iteration_id,primary_parent_mol_id,source_mol_ids_json,
                   requested_steps_json,replayed_path_json,candidate_smiles,created_at)
                   VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(token) DO NOTHING""",
                (token, *token_values, utcnow()),
            )
            token_row = conn.execute(
                """SELECT iteration_id,primary_parent_mol_id,source_mol_ids_json,requested_steps_json,
                          replayed_path_json,candidate_smiles,status,final_mol_id
                   FROM agent_candidate_tokens WHERE token=?""",
                (token,),
            ).fetchone()
            if token_row is None or tuple(token_row[:6]) != token_values:
                raise StateError("candidate token conflicts with different persisted provenance")
            token_status = token_row["status"]
            final_mol_id = token_row["final_mol_id"]
            if token_status == "SUBMITTED" and final_mol_id is None:
                raise StateError("submitted candidate token has no final molecule")
            inserted = self._record_generation_event(
                conn, identity=identity, iteration=iteration, scope=scope,
                tool="apply_multistep_path", candidate_token=token,
                returned=returned, chemically_valid=returned,
                transformation_steps=len(steps), page_offset=None, page_limit=None,
                truncated=None, next_offset=None, result_payload=result_payload,
            )
        return {
            "status": token_status.lower(),
            "final_mol_id": final_mol_id, **result_payload,
            "generation_event": self._generation_metadata(identity, iteration, scope, inserted),
        }

    def list_ready_candidates(self, *, iteration: int, limit: int = 10,
                              cursor: str | None = None) -> dict:
        """Recover existing candidate proofs, without replaying chemistry or history."""
        if isinstance(iteration, bool) or not isinstance(iteration, int) or iteration < 1:
            raise ConfigurationError("iteration must be a positive integer")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 20:
            raise ConfigurationError("ready-candidate limit must be an integer from 1 to 20")
        position = _decode_history_cursor(cursor, "ready-candidates", {"iteration": iteration, "after": ""})
        if (not isinstance(position, dict) or isinstance(position.get("iteration"), bool)
                or not isinstance(position.get("iteration"), int)
                or position.get("iteration") != iteration
                or not isinstance(position.get("after"), str)
                or (cursor is not None and re.fullmatch(r"[0-9a-f]{64}", position["after"]) is None)):
            raise ConfigurationError("ready-candidate cursor does not match this iteration")
        with connect(self.db_path, readonly=True) as conn:
            conn.execute("BEGIN")
            self.repo._require_active_run(conn)
            self.repo._require_open_iteration(conn, iteration)
            rows = conn.execute(
                """SELECT token AS candidate_token,candidate_smiles,primary_parent_mol_id,
                          status,created_at FROM agent_candidate_tokens
                   WHERE iteration_id=? AND status='READY' AND token>?
                   ORDER BY token LIMIT ?""", (iteration, position["after"], limit + 1),
            ).fetchall()
        candidates = []
        for row in rows[:limit]:
            item = dict(row)
            next_cursor = _history_cursor("ready-candidates", {
                "iteration": iteration, "after": item["candidate_token"],
            })
            projected = {"iteration": iteration, "candidates": [*candidates, item],
                         "has_more": True, "next_cursor": next_cursor}
            if len(canonical_json(projected).encode()) > 16 * 1024:
                if not candidates:
                    raise ConfigurationError("a READY candidate exceeds the 16 KiB response ceiling")
                break
            candidates.append(item)
        has_more = len(rows) > len(candidates)
        return {
            "iteration": iteration, "candidates": candidates, "has_more": has_more,
            "next_cursor": _history_cursor("ready-candidates", {
                "iteration": iteration, "after": candidates[-1]["candidate_token"],
            }) if has_more else None,
        }

    def submit_for_docking(self, *, iteration: int, hypothesis_id: int | None, candidate_token: str,
                           rationale: str, expected_effect: str,
                           event_key: str | None = None) -> str:
        self.require_active_run()
        with connect(self.db_path, readonly=True) as conn:
            row = conn.execute("SELECT * FROM agent_candidate_tokens WHERE token=? AND status='READY'",
                               (candidate_token,)).fetchone()
        if row is None:
            raise StateError(
                "unknown or non-ready candidate token; use the exact READY candidate_token "
                "returned by apply_multistep_path"
            )
        row = dict(row)
        if int(row["iteration_id"]) != iteration:
            raise StateError("candidate token iteration mismatch")
        primary_parent_id = row["primary_parent_mol_id"]
        source_mol_ids = json.loads(row["source_mol_ids_json"])
        steps = json.loads(row["requested_steps_json"])
        parent = self.repo.molecule(primary_parent_id)["molecule"]
        source_smis = {x: self.repo.molecule(x)["molecule"]["smi"] for x in source_mol_ids}
        stored_path = json.loads(row["replayed_path_json"])
        path = self._replay_candidate_path(parent["smi"], steps, stored_path, source_smis)
        selected = canonical_smiles(row["candidate_smiles"])
        if path[-1]["product_smiles"] != selected:
            raise StateError("candidate token path and assigned molecule disagree")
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

    def reject_candidate_token(
        self, *, candidate_token: str, reason: str, details: dict,
        hypothesis_id: int | None = None, event_key: str | None = None,
    ) -> dict:
        return self.repo.reject_candidate_token(
            candidate_token=candidate_token, reason=reason, details=details,
            hypothesis_id=hypothesis_id, event_key=event_key,
        )

    def dock_seeds(self, fake: bool = False, failures: set[str] | None = None) -> dict:
        self.require_active_run()
        if self._seed_count() != self.metadata["n_seeds"]:
            raise StateError("all seeds must be selected before initial docking")
        if not fake:
            self._verify_docking_protocol()
        adapter = FakeDockingAdapter(failures=failures) if fake else self._real_docking_adapter()
        return dock_pending(self.repo, 0, self.ncpu, self.metadata["docking_backend"], adapter)

    def dock_pending(self, iteration: int, fake: bool = False, failures: set[str] | None = None) -> dict:
        self.require_active_run()
        if fake:
            adapter = FakeDockingAdapter(failures=failures)
        else:
            self._verify_docking_protocol()
            adapter = self._real_docking_adapter()
        return dock_pending(self.repo, iteration, self.ncpu, self.metadata["docking_backend"], adapter)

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
        with connect(self.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            self.repo._require_active_run(conn)
            self.repo._require_open_iteration(conn, iteration)
            if maximum == 0:
                conn.rollback()
                return 0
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

    def analyze_interactions(
        self, mol_id: str, receptor: Path, interactions="all",
        iteration: int | None = None, receptor_logical_name: str | None = None,
    ) -> dict:
        if iteration is not None:
            with connect(self.db_path, readonly=True) as conn:
                if conn.execute(
                    "SELECT 1 FROM agent_iterations WHERE iteration_id=?", (iteration,)
                ).fetchone() is None:
                    raise StateError(
                        f"unknown iteration: {iteration}; iteration must refer to an existing "
                        "optimization iteration. For seed analysis before iteration 1, omit "
                        "iteration or use null; otherwise inspect_run_state for the existing ID"
                    )
        molecule = self.repo.molecule(mol_id)["molecule"]
        logical_receptor = receptor_logical_name or "configured_receptor"
        try:
            normalized_interactions = json.loads(canonical_json(interactions))
        except (TypeError, ValueError) as exc:
            raise ConfigurationError("interactions must be a JSON-compatible ProLIF selection") from exc

        def text_sha256(value: str | None) -> str | None:
            return None if value is None else hashlib.sha256(value.encode()).hexdigest()

        cache_descriptor = {
            "schema_version": 1,
            "mol_id": mol_id,
            "mol_block_sha256": text_sha256(molecule["mol_block"]),
            "raw_block_sha256": text_sha256(molecule["raw_block"]),
            "receptor_logical_name": logical_receptor,
            "receptor_sha256": file_sha256(receptor),
            "interactions": normalized_interactions,
            "runtime_versions": dependency_versions(("prolif", "rdkit")),
            "runtime_provenance": dependency_provenance(("prolif", "rdkit")),
            "tool_source_sha256": self.metadata.get("tool_source_sha256"),
        }
        cache_descriptor_bytes = canonical_json(cache_descriptor).encode()
        if len(cache_descriptor_bytes) > _PROLIF_METADATA_MAX_BYTES:
            raise StateError("ProLIF analysis input metadata exceeds the 64 KiB limit")
        cache_key = hashlib.sha256(cache_descriptor_bytes).hexdigest()
        cached = self._cached_interaction_analysis(mol_id, cache_key)
        if cached is not None:
            return {**cached, "cache_hit": True}

        calculated = calculate_interactions(
            self.repo, mol_id, receptor, normalized_interactions,
        )
        if calculated.get("mol_id") != mol_id:
            raise StateError("ProLIF calculation returned the wrong molecule identity")
        if file_sha256(receptor) != cache_descriptor["receptor_sha256"]:
            raise StateError("analysis receptor changed during ProLIF calculation")
        summary, archive = compact_interaction_result(calculated)
        archive.update({
            "pose_hashes": {
                "mol_block_sha256": cache_descriptor["mol_block_sha256"],
                "raw_block_sha256": cache_descriptor["raw_block_sha256"],
            },
            "receptor": {
                "logical_name": logical_receptor,
                "sha256": cache_descriptor["receptor_sha256"],
            },
            "runtime": {
                "versions": cache_descriptor["runtime_versions"],
                "provenance": cache_descriptor["runtime_provenance"],
                "tool_source_sha256": cache_descriptor["tool_source_sha256"],
            },
        })
        artifact_id = uuid.uuid4().hex
        artifact_path = None
        temporary_path = None
        try:
            with connect(self.db_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                stopped = conn.execute(
                    "SELECT final_stop_reason FROM run_metadata WHERE id=1"
                ).fetchone()[0]
                analysis_scope = "POSTHOC" if stopped is not None else "IN_RUN"
                if iteration is not None and conn.execute(
                    "SELECT 1 FROM agent_iterations WHERE iteration_id=?", (iteration,)
                ).fetchone() is None:
                    raise StateError(f"unknown iteration: {iteration}")
                cur = conn.execute(
                    """INSERT INTO agent_analyses(
                           iteration_id,mol_id,analysis_type,parameters_json,result_json,
                           provenance_json,artifact_ids_json,analysis_scope,created_at
                       ) VALUES (?,?,'PROLIF',?,?,?,?,?,?)""",
                    (
                        iteration, mol_id, canonical_json({
                            "receptor": logical_receptor,
                            "receptor_sha256": cache_descriptor["receptor_sha256"],
                            "interactions": normalized_interactions,
                            "cache_key": cache_key,
                            "cache_descriptor": cache_descriptor,
                        }), "{}",
                        canonical_json(calculated["prolif_provenance"]),
                        "[]", analysis_scope, utcnow(),
                    ),
                )
                analysis_id = int(cur.lastrowid)
                archive["analysis_id"] = analysis_id
                _validate_prolif_payload(archive)
                try:
                    archive_bytes = json.dumps(
                        archive, sort_keys=True, separators=(",", ":"),
                        ensure_ascii=False, allow_nan=False,
                    ).encode("utf-8")
                except (TypeError, ValueError) as exc:
                    raise StateError("ProLIF interaction archive is not valid finite JSON") from exc
                if len(archive_bytes) > _PROLIF_ARTIFACT_MAX_BYTES:
                    raise StateError("ProLIF interaction archive exceeds the 64 MiB safety limit")
                compressed = gzip.compress(archive_bytes, compresslevel=6, mtime=0)
                if len(compressed) > _PROLIF_COMPRESSED_MAX_BYTES:
                    raise StateError("compressed ProLIF interaction archive exceeds the 16 MiB limit")
                relative_path = (
                    Path("artifacts") / "analyses" / "prolif" / f"{analysis_id}.json.gz"
                )
                artifact_path = self.db_path.parent / relative_path
                artifact_path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                temporary_path = artifact_path.parent / f".{analysis_id}.{uuid.uuid4().hex}.tmp"
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
                if hasattr(os, "O_NOFOLLOW"):
                    flags |= os.O_NOFOLLOW
                fd = os.open(temporary_path, flags, 0o600)
                with os.fdopen(fd, "wb") as stream:
                    stream.write(compressed)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary_path, artifact_path)
                temporary_path = None
                fsync_directory(artifact_path.parent)

                artifact_sha256 = hashlib.sha256(compressed).hexdigest()
                content_sha256 = hashlib.sha256(archive_bytes).hexdigest()
                artifact = {
                    "artifact_id": artifact_id,
                    "sha256": artifact_sha256,
                    "content_sha256": content_sha256,
                    "size_bytes": len(compressed),
                    "uncompressed_size_bytes": len(archive_bytes),
                    "format": "application/json+gzip",
                }
                summary.update({
                    "detail_available": True,
                    "detail_retrieval": {
                        "tool": "get_interaction_details",
                        "parameters": {"analysis_id": analysis_id},
                        "views": [
                            "residues", "occurrences", "ligand_atoms", "protein_atoms",
                        ],
                    },
                    "artifact": artifact,
                })
                conn.execute(
                    """INSERT INTO agent_artifacts(
                           artifact_id,logical_name,artifact_type,sha256,size_bytes,
                           relative_path,metadata_json,created_at
                       ) VALUES (?,?,?,?,?,?,?,?)""",
                    (
                        artifact_id, f"prolif-{analysis_id}.json.gz",
                        "PROLIF_INTERACTIONS", artifact_sha256, len(compressed),
                        relative_path.as_posix(), canonical_json({
                            "analysis_id": analysis_id,
                            "content_sha256": content_sha256,
                            "uncompressed_size_bytes": len(archive_bytes),
                            "format": "application/json+gzip",
                            "schema_version": 2,
                        }), utcnow(),
                    ),
                )
                conn.execute(
                    """UPDATE agent_analyses
                       SET result_json=?,artifact_ids_json=? WHERE analysis_id=?""",
                    (canonical_json(summary), canonical_json([artifact_id]), analysis_id),
                )
        except Exception:
            for path in (temporary_path, artifact_path):
                if path is not None:
                    path.unlink(missing_ok=True)
            raise
        return {
            **summary,
            "analysis_id": analysis_id,
            "analysis_scope": analysis_scope,
            "cache_hit": False,
        }

    def _cached_interaction_analysis(self, mol_id: str, cache_key: str) -> dict | None:
        with connect(self.db_path, readonly=True) as conn:
            rows = conn.execute(
                """SELECT analysis_id,result_json,parameters_json,analysis_scope
                   FROM agent_analyses
                   WHERE mol_id=? AND analysis_type='PROLIF'
                   ORDER BY analysis_id""",
                (mol_id,),
            ).fetchall()
        for row in rows:
            try:
                parameters = json.loads(row["parameters_json"])
            except (TypeError, json.JSONDecodeError) as exc:
                raise StateError("stored ProLIF analysis contains invalid JSON") from exc
            if not isinstance(parameters, dict) or parameters.get("cache_key") != cache_key:
                continue
            try:
                summary = json.loads(row["result_json"])
            except (TypeError, json.JSONDecodeError) as exc:
                raise StateError("stored ProLIF analysis contains invalid JSON") from exc
            if not isinstance(summary, dict):
                raise StateError("stored ProLIF analysis summary is invalid")
            # Validate the retained detail before declaring a cache hit. Missing or
            # corrupt evidence must not be hidden by silently recalculating it.
            self._interaction_archive(int(row["analysis_id"]))
            return {
                **summary,
                "analysis_id": int(row["analysis_id"]),
                "analysis_scope": row["analysis_scope"],
            }
        return None

    def _interaction_archive(self, analysis_id: int) -> dict:
        if isinstance(analysis_id, bool) or not isinstance(analysis_id, int) or analysis_id < 1:
            raise ConfigurationError("analysis_id must be a positive integer")
        with connect(self.db_path, readonly=True) as conn:
            analysis = conn.execute(
                """SELECT a.mol_id,a.artifact_ids_json,m.smi
                   FROM agent_analyses AS a JOIN mols AS m ON m.id=a.mol_id
                   WHERE a.analysis_id=? AND a.analysis_type='PROLIF'""",
                (analysis_id,),
            ).fetchone()
            if analysis is None:
                raise StateError("unknown ProLIF analysis")
            try:
                artifact_ids = json.loads(analysis["artifact_ids_json"])
            except (TypeError, json.JSONDecodeError) as exc:
                raise StateError("ProLIF analysis artifact reference is invalid") from exc
            if not isinstance(artifact_ids, list) or len(artifact_ids) != 1:
                raise StateError("ProLIF analysis has no unique detail artifact")
            artifact = conn.execute(
                """SELECT * FROM agent_artifacts
                   WHERE artifact_id=? AND artifact_type='PROLIF_INTERACTIONS'""",
                (artifact_ids[0],),
            ).fetchone()
        if artifact is None:
            raise StateError("ProLIF detail artifact is unavailable")
        relative = Path(artifact["relative_path"])
        expected_relative = (
            Path("artifacts") / "analyses" / "prolif" / f"{analysis_id}.json.gz"
        )
        if relative != expected_relative:
            raise StateError("ProLIF detail artifact path is invalid")
        try:
            path = resolve_run_path(self.db_path.parent, relative)
        except FileNotFoundError as exc:
            raise StateError("ProLIF detail artifact cannot be read") from exc
        stored_size = artifact["size_bytes"]
        if (
            isinstance(stored_size, bool) or not isinstance(stored_size, int)
            or not 0 <= stored_size <= _PROLIF_COMPRESSED_MAX_BYTES
        ):
            raise StateError("ProLIF detail artifact has an invalid stored size")
        try:
            with path.open("rb") as stream:
                compressed = stream.read(_PROLIF_COMPRESSED_MAX_BYTES + 1)
        except OSError as exc:
            raise StateError("ProLIF detail artifact cannot be read") from exc
        if len(compressed) != stored_size or hashlib.sha256(compressed).hexdigest() != artifact["sha256"]:
            raise StateError("ProLIF detail artifact differs from its authoritative record")
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(compressed), mode="rb") as stream:
                content = stream.read(_PROLIF_ARTIFACT_MAX_BYTES + 1)
        except (OSError, EOFError) as exc:
            raise StateError("ProLIF detail artifact is not valid gzip data") from exc
        if len(content) > _PROLIF_ARTIFACT_MAX_BYTES:
            raise StateError("ProLIF detail artifact exceeds the decompression safety limit")
        try:
            payload = json.loads(
                content, parse_constant=_reject_json_constant,
            )
            metadata = json.loads(artifact["metadata_json"])
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
            raise StateError("ProLIF detail artifact contains invalid JSON") from exc
        if (
            not isinstance(payload, dict)
            or set(payload) != {
                "analysis_id", "schema_version", "mol_id", "smiles", "pose_hashes",
                "prolif_version", "prolif_provenance", "crem_atom_mapping",
                "mapping_sha256", "relevant_ligand_atoms", "relevant_protein_atoms",
                "receptor", "runtime", "occurrences",
            }
            or payload["schema_version"] != 2
            or payload["analysis_id"] != analysis_id
            or payload["mol_id"] != analysis["mol_id"]
            or payload["smiles"] != analysis["smi"]
            or payload["mapping_sha256"] != hashlib.sha256(
                canonical_json(payload["crem_atom_mapping"]).encode()
            ).hexdigest()
            or not isinstance(payload["occurrences"], list)
            or not isinstance(payload["relevant_ligand_atoms"], list)
            or not isinstance(payload["relevant_protein_atoms"], list)
            or not isinstance(metadata, dict)
            or metadata.get("analysis_id") != analysis_id
            or metadata.get("schema_version") != 2
            or metadata.get("format") != "application/json+gzip"
            or metadata.get("content_sha256") != hashlib.sha256(content).hexdigest()
            or metadata.get("uncompressed_size_bytes") != len(content)
        ):
            raise StateError("ProLIF detail artifact failed integrity validation")
        _validate_prolif_payload(payload)
        return payload

    def get_interaction_details(
        self, analysis_id: int, *, view: str = "residues",
        protein_residue: str | None = None, interaction: str | None = None,
        cursor: str | None = None, limit: int = _INTERACTION_DETAIL_DEFAULT_LIMIT,
    ) -> dict:
        if view not in {"residues", "occurrences", "ligand_atoms", "protein_atoms"}:
            raise ConfigurationError(
                "view must be residues, occurrences, ligand_atoms, or protein_atoms"
            )
        for name, value in (("protein_residue", protein_residue), ("interaction", interaction)):
            if value is not None and (
                not isinstance(value, str) or not value or len(value) > 128
            ):
                raise ConfigurationError(f"{name} must contain 1 to 128 characters")
        if view in {"ligand_atoms", "protein_atoms"} and (
            protein_residue is not None or interaction is not None
        ):
            raise ConfigurationError("residue and interaction filters apply only to interaction views")
        if (
            isinstance(limit, bool) or not isinstance(limit, int)
            or not 1 <= limit <= _INTERACTION_DETAIL_MAX_LIMIT
        ):
            raise ConfigurationError(
                f"limit must be an integer from 1 to {_INTERACTION_DETAIL_MAX_LIMIT}"
            )
        binding = {
            "analysis_id": analysis_id,
            "view": view,
            "protein_residue": protein_residue,
            "interaction": interaction,
        }
        position = _decode_history_cursor(
            cursor, "prolif-interaction-details", {**binding, "offset": 0}
        )
        if (
            not isinstance(position, dict)
            or position != {**binding, "offset": position.get("offset")}
            or isinstance(position.get("offset"), bool)
            or not isinstance(position.get("offset"), int)
            or position["offset"] < 0
        ):
            raise ConfigurationError("interaction-detail cursor does not match this request")
        payload = self._interaction_archive(analysis_id)
        occurrences = [
            item for item in payload["occurrences"]
            if (protein_residue is None or item.get("protein_residue") == protein_residue)
            and (interaction is None or item.get("interaction") == interaction)
        ]
        if view == "ligand_atoms":
            records = payload["relevant_ligand_atoms"]
        elif view == "protein_atoms":
            records = payload["relevant_protein_atoms"]
        elif view == "residues":
            grouped: dict[str, dict] = {}
            for item in occurrences:
                residue = item.get("protein_residue")
                kind = item.get("interaction")
                if not isinstance(residue, str) or not isinstance(kind, str):
                    raise StateError("ProLIF detail artifact contains an invalid occurrence")
                record = grouped.setdefault(
                    residue,
                    {"protein_residue": residue, "occurrence_count": 0, "counts_by_interaction": {}},
                )
                record["occurrence_count"] += 1
                counts = record["counts_by_interaction"]
                counts[kind] = counts.get(kind, 0) + 1
            records = [
                {**grouped[key], "counts_by_interaction": dict(sorted(
                    grouped[key]["counts_by_interaction"].items()
                ))}
                for key in sorted(grouped)
            ]
        else:
            records = occurrences
        offset = position["offset"]
        response = {
            "analysis_id": analysis_id,
            "mol_id": payload["mol_id"],
            "view": view,
            "filters": {
                "protein_residue": protein_residue,
                "interaction": interaction,
            },
            "total_records": len(records),
            "offset": offset,
            "returned": 0,
            "has_more": False,
            "next_cursor": None,
            "records": [],
        }
        for record in records[offset:offset + limit]:
            candidate = {
                **response,
                "records": [*response["records"], record],
                "returned": len(response["records"]) + 1,
            }
            if len(canonical_json(candidate).encode("utf-8")) > _INTERACTION_DETAIL_MAX_BYTES - 1024:
                break
            response = candidate
        if records[offset:offset + limit] and not response["records"]:
            raise StateError("one ProLIF detail record exceeds the bounded response size")
        next_offset = offset + len(response["records"])
        response["has_more"] = next_offset < len(records)
        if response["has_more"]:
            response["next_cursor"] = _history_cursor(
                "prolif-interaction-details", {**binding, "offset": next_offset}
            )
        if len(canonical_json(response).encode("utf-8")) > _INTERACTION_DETAIL_MAX_BYTES:
            raise StateError("bounded ProLIF detail response exceeded 32 KiB")
        return response

    def finish_iteration(self, iteration: int, *, observation: str, conclusion: str, ranking_method: dict | None, state: dict) -> dict:
        self.require_active_run()
        if not isinstance(state, dict):
            raise ConfigurationError("finish_iteration.state must be a JSON object")
        if ranking_method is not None and not isinstance(ranking_method, dict):
            raise ConfigurationError("finish_iteration.ranking_method must be a JSON object or null")
        observation = redact_secret_text(observation)
        conclusion = redact_secret_text(conclusion)
        state = redact_secret_value(state)
        ranking_method = redact_secret_value(ranking_method)
        state_json = canonical_json(state)
        ranking_json = canonical_json(ranking_method) if ranking_method is not None else None
        rollover = None
        with connect(self.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            self.repo._require_active_run(conn)
            existing_iteration = conn.execute(
                "SELECT * FROM agent_iterations WHERE iteration_id=?", (iteration,)
            ).fetchone()
            if existing_iteration is None:
                raise StateError(f"unknown iteration: {iteration}")
            if existing_iteration["status"] == "COMPLETE":
                snapshot = conn.execute(
                    "SELECT state_json FROM agent_state_snapshots WHERE iteration_id=?", (iteration,)
                ).fetchone()
                unchanged = (
                    existing_iteration["observation_summary"] == observation
                    and existing_iteration["iteration_conclusion"] == conclusion
                    and existing_iteration["ranking_method_json"] == ranking_json
                    and snapshot is not None and snapshot["state_json"] == state_json
                )
                if not unchanged:
                    raise StateError("completed iteration cannot be rewritten with different final state")
                rollover = conn.execute(
                    "SELECT * FROM agent_session_rollovers WHERE completed_iteration=?", (iteration,)
                ).fetchone()
                conn.rollback()
                result = self.inspect_run_state()
                return {
                    **result,
                    "session_rollover_required": rollover is not None,
                    "completed_iteration": iteration,
                    "handoff_sha256": rollover["handoff_sha256"] if rollover else None,
                    "already_finished": True,
                }
            self.repo._require_open_iteration(conn, iteration)
            if conn.execute(
                "SELECT 1 FROM mols WHERE iteration=? AND docking_status='PENDING' LIMIT 1",
                (iteration,),
            ).fetchone() is not None:
                raise StateError("cannot finish an iteration while docking rows are PENDING")
            top = self._top_status(conn)
            self.repo._reconcile_iteration_docking_counts(conn, iteration)
            self.repo._reconcile_iteration_rejection_counts(conn, iteration)
            self.repo._reconcile_iteration_generation_counts(conn, iteration)
            before = conn.execute("SELECT success_count_before FROM agent_iterations WHERE iteration_id=?", (iteration,)).fetchone()
            if before is None:
                raise StateError(f"unknown iteration: {iteration}")
            after = self.repo.generated_success_count(conn)
            best = self.repo._best_raw_docking_score(conn, self.metadata["docking_score_direction"])
            finished_at = utcnow()
            conn.execute(
                """UPDATE agent_candidate_tokens SET status='EXPIRED',expired_at=?
                   WHERE iteration_id=? AND status='READY'""",
                (finished_at, iteration),
            )
            conn.execute(
                """UPDATE agent_iterations SET status='COMPLETE',end_time=?,success_count_after=?,remaining_budget=?,
                   best_score_after=?,top_scaffold_count=?,top_ringless_fraction=?,observation_summary=?,
                   iteration_conclusion=?,ranking_method_json=? WHERE iteration_id=?""",
                (finished_at, after, max(self.metadata["max_successful_dockings"] - after, 0), best,
                 top["distinct_scaffolds"], top["ringless_fraction"], observation, conclusion,
                 ranking_json, iteration),
            )
            conn.execute(
                "INSERT INTO agent_state_snapshots(iteration_id,state_json,created_at) VALUES (?,?,?)",
                (iteration, state_json, utcnow()),
            )
            rollover = self._create_rollover_if_due(conn, iteration, state, after)
            conn.commit()
        result = self.inspect_run_state()
        return {
            **result,
            "session_rollover_required": rollover is not None,
            "completed_iteration": iteration,
            "handoff_sha256": rollover["handoff_sha256"] if rollover else None,
            "already_finished": False,
        }

    def _top_status(self, conn) -> dict:
        top_n = self.metadata["top_n"]
        maximum_possible_n = self.metadata["max_successful_dockings"]
        feasibility_warnings = []
        if top_n > maximum_possible_n:
            feasibility_warnings.append({
                "code": _TOP_N_BUDGET_WARNING,
                "top_n": top_n,
                "max_successful_dockings": maximum_possible_n,
            })
        if self.metadata["min_top_scaffolds"] > maximum_possible_n:
            feasibility_warnings.append({
                "code": _MIN_SCAFFOLDS_BUDGET_WARNING,
                "min_top_scaffolds": self.metadata["min_top_scaffolds"],
                "max_successful_dockings": maximum_possible_n,
            })
        direction = "ASC" if self.metadata["docking_score_direction"] == "minimize" else "DESC"
        rows = list(conn.execute(
            f"""SELECT scaffold FROM mols
                WHERE parent_id IS NOT NULL AND docking_status='SUCCESS'
                  AND docking_score IS NOT NULL
                ORDER BY docking_score {direction},smi ASC LIMIT ?""",
            (top_n,),
        ))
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
            "maximum_possible_n": maximum_possible_n,
            "top_n_feasible": top_n <= maximum_possible_n,
            "min_top_scaffolds_feasible": self.metadata["min_top_scaffolds"] <= maximum_possible_n,
            "feasibility_warnings": feasibility_warnings,
            "current_distinct_scaffolds": distinct, "current_ringless_count": ringless,
            "current_ringless_fraction": current_fraction,
            # Backward-compatible names now expose progress instead of hiding it until top_n.
            "distinct_scaffolds": distinct, "ringless_count": ringless, "ringless_fraction": current_fraction,
            "scaffold_requirement_satisfied": scaffold_ok,
            "ringless_requirement_satisfied": ringless_ok,
            "overall_satisfied": scaffold_ok and ringless_ok,
            "ringless_scaffold_policy": "ringless molecules count as zero distinct Murcko scaffolds",
        }

    def top_status(self) -> dict:
        with connect(self.db_path, readonly=True) as conn:
            return self._top_status(conn)

    def stop_run(self, reason: str, detail: str | None = None) -> dict:
        if reason not in {"BUDGET_EXHAUSTED", "NO_VALID_ACTIONS", "ERROR"}:
            raise ConfigurationError("reason must be BUDGET_EXHAUSTED, NO_VALID_ACTIONS, or ERROR")
        with connect(self.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT final_stop_reason,final_diversity_json,max_successful_dockings "
                "FROM run_metadata WHERE id=1"
            ).fetchone()
            successful = self.repo.generated_success_count(conn)
            remaining = max(existing["max_successful_dockings"] - successful, 0)
            if existing[0] is not None:
                stored = json.loads(existing[1] or "{}")
                if existing[0] != reason or stored.get("detail") != detail:
                    raise StateError(
                        f"run is already stopped with reason {existing[0]}; terminal history cannot be rewritten"
                    )
                conn.rollback()
                summary = self.summary()
                return {**summary, "stop_reason": reason, "detail": detail,
                        "budget_exhausted": bool(stored.get("budget_exhausted", remaining == 0)),
                        "already_stopped": True}
            if reason == "BUDGET_EXHAUSTED" and remaining != 0:
                raise StateError("BUDGET_EXHAUSTED is invalid while successful-docking budget remains")
            # An exhausted budget is the ordinary terminal outcome, but it must never
            # mask an unrecoverable failure: ERROR keeps its own reason and incident
            # detail, and budget exhaustion is recorded separately as run state.
            if remaining == 0 and reason not in {"BUDGET_EXHAUSTED", "ERROR"}:
                raise StateError(
                    "the successful-docking budget is exhausted; stop with BUDGET_EXHAUSTED, "
                    f"or ERROR for an unrecoverable failure, not {reason}"
                )
            summary = self.summary()
            now = utcnow()
            for row in conn.execute(
                """SELECT iteration_id FROM agent_iterations
                   WHERE status NOT IN ('COMPLETE','FAILED','ABORTED')"""
            ):
                self.repo._reconcile_iteration_docking_counts(conn, row[0])
                self.repo._reconcile_iteration_rejection_counts(conn, row[0])
            # Molecules that never reached the backend are not docking failures.
            # They terminate as NOT_DOCKED so that failure counts, budget accounting
            # and the final record keep their scientific meaning.
            conn.execute(
                """UPDATE mols SET docking_status='NOT_DOCKED', docking_error=?
                   WHERE docking_status='PENDING'""",
                (f"run stopped ({reason}) before this molecule was docked",),
            )
            conn.execute(
                """UPDATE agent_actions SET docking_outcome='NOT_DOCKED'
                   WHERE docking_outcome IS NULL AND final_mol_id IN
                   (SELECT id FROM mols WHERE docking_status='NOT_DOCKED')"""
            )
            conn.execute(
                """UPDATE agent_candidate_tokens SET status='EXPIRED', expired_at=?
                   WHERE status='READY'""",
                (now,),
            )
            conn.execute(
                """UPDATE agent_iterations SET status='ABORTED',end_time=?,
                   iteration_conclusion=? WHERE status NOT IN ('COMPLETE','FAILED','ABORTED')""",
                (now, f"Run stopped: {reason}" + (f" — {detail}" if detail else "")),
            )
            conn.execute(
                """UPDATE run_metadata SET run_end=?,final_stop_reason=?,final_success_count=?,final_best_score=?,
                   final_diversity_json=? WHERE id=1""",
                (now, reason, summary["successfully_docked_generated_molecules"], summary["best_raw_docking_score"],
                 canonical_json({**summary["top_status"], "detail": detail,
                                 "budget_exhausted": remaining == 0,
                                 "remaining_budget": remaining})),
            )
            conn.execute(
                """UPDATE agent_provider_sessions
                   SET status='TERMINAL',retired_at=?,retirement_reason='RUN_TERMINAL',
                       end_iteration=(SELECT MAX(iteration_id) FROM agent_iterations)
                   WHERE status='ACTIVE'""",
                (now,),
            )
            conn.commit()
        self.metadata = self.repo.metadata()
        return {**self.summary(), "stop_reason": reason, "detail": detail,
                "budget_exhausted": remaining == 0}

    def summary(self) -> dict:
        top = self.top_status()
        best = self.repo.best_molecules(1, generated_only=True)
        with connect(self.db_path, readonly=True) as conn:
            seed_count = conn.execute("SELECT COUNT(*) FROM mols WHERE parent_id IS NULL").fetchone()[0]
            seed_success = conn.execute("SELECT COUNT(*) FROM mols WHERE parent_id IS NULL AND docking_status='SUCCESS'").fetchone()[0]
            submitted = conn.execute("SELECT COUNT(*) FROM mols WHERE parent_id IS NOT NULL").fetchone()[0]
            pending = conn.execute(
                "SELECT COUNT(*) FROM mols WHERE parent_id IS NOT NULL AND docking_status='PENDING'"
            ).fetchone()[0]
            failed = conn.execute("SELECT COUNT(*) FROM mols WHERE parent_id IS NOT NULL AND docking_status='FAILED'").fetchone()[0]
            not_docked = conn.execute(
                "SELECT COUNT(*) FROM mols WHERE parent_id IS NOT NULL AND docking_status='NOT_DOCKED'"
            ).fetchone()[0]
            success = self.repo.generated_success_count(conn)
            iterations = conn.execute("SELECT COUNT(*) FROM agent_iterations WHERE status='COMPLETE'").fetchone()[0]
            aborted = conn.execute("SELECT COUNT(*) FROM agent_iterations WHERE status='ABORTED'").fetchone()[0]
            generation_metrics = self._generation_metrics(conn)
            generation_metrics.update({
                "unique_candidates_submitted": int(submitted),
                "pending_candidate_dockings": int(pending),
                "successful_candidate_dockings": int(success),
                "failed_candidate_dockings": int(failed),
                "not_docked_candidates": int(not_docked),
            })
        return {
            "seed_molecules": seed_count, "successfully_docked_seeds": seed_success,
            "generated_molecules_submitted": submitted, "generated_docking_failures": failed,
            "generated_molecules_not_docked": not_docked,
            "successfully_docked_generated_molecules": success,
            "generation_metrics": generation_metrics,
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
