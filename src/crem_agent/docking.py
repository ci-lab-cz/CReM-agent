from __future__ import annotations

import hashlib
import importlib
import json
import logging
import re
import shlex
import shutil
import sqlite3
import tempfile
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Protocol

from rdkit import Chem

from .errors import AgentToolError, ConfigurationError, DockingBackendError
from .repository import RunRepository
from .schema import connect


LOGGER = logging.getLogger(__name__)


@contextmanager
def _docking_backend_stage(stage: str, backend: str):
    """Log exact backend failures locally and expose only safe structured context."""
    try:
        yield
    except AgentToolError:
        raise
    except Exception as exc:
        incident_id = uuid.uuid4().hex
        LOGGER.exception(
            "docking backend failure incident_id=%s stage=%s backend=%s",
            incident_id,
            stage,
            backend,
        )
        message = f"Docking backend failed during {stage.replace('-', ' ')}."
        raise DockingBackendError(message, stage=stage, incident_id=incident_id) from exc


@dataclass(frozen=True)
class CPUAllocation:
    n_molecules_to_dock: int
    ncpu_total: int
    ncpu_per_complex: int
    dock_in_parallel: int


def allocate_docking_cpus(ncpu: int, n_molecules: int, backend: str) -> CPUAllocation:
    if ncpu < 1 or n_molecules < 0:
        raise ValueError("ncpu must be positive and n_molecules non-negative")
    per_complex = min(max(ncpu // max(n_molecules, 1), 1), ncpu, 5)
    parallel = max(ncpu // per_complex, 1)
    if parallel > 1:
        parallel += 1  # retained exactly from CReM-opt/EasyDock scheduling
    if backend.lower() in {"vina-gpu", "vinagpu"}:
        parallel = 2
    return CPUAllocation(n_molecules, ncpu, per_complex, parallel)


class DockingAdapter(Protocol):
    def dock(self, db_path: Path, mol_ids: list[str], allocation: CPUAllocation) -> Iterable[tuple[str, dict | None, str | None, bool]]:
        """Yield (mol_id, result, error, transient_infrastructure_failure)."""


class FakeDockingAdapter:
    """Deterministic inexpensive adapter for tests and dry scientific workflows."""

    def __init__(self, failures: set[str] | None = None, transient_failures: set[str] | None = None):
        self.failures = failures or set()
        self.transient_failures = transient_failures or set()

    def dock(self, db_path: Path, mol_ids: list[str], allocation: CPUAllocation):
        with connect(db_path, readonly=True) as conn:
            smis = dict(conn.execute(
                f"SELECT id,smi FROM mols WHERE id IN ({','.join('?' for _ in mol_ids)})", mol_ids
            )) if mol_ids else {}
        for mol_id in mol_ids:
            if mol_id in self.transient_failures:
                yield mol_id, None, "simulated infrastructure interruption", True
            elif mol_id in self.failures:
                yield mol_id, None, "simulated molecule-specific docking failure", False
            else:
                score = -(int.from_bytes(hashlib.sha256(smis[mol_id].encode()).digest()[:4], "big") % 10000) / 1000
                yield mol_id, {"docking_score": score, "mol_block": Chem.MolToMolBlock(Chem.MolFromSmiles(smis[mol_id]))}, None, False


class EasyDockAdapter:
    """Thin adapter over the installed EasyDock protonation and docking workflow."""

    def __init__(self, backend: str, config_path: Path, protonation: str | None = None, pH: float = 7.4):
        self.backend = backend
        self.config_path = Path(config_path)
        self.protonation = protonation
        self.pH = pH
        if not self.config_path.is_file():
            raise ConfigurationError(f"docking config not found: {self.config_path}")

    @staticmethod
    def _imports(backend: str):
        try:
            database = importlib.import_module("easydock.database")
            run_dock = importlib.import_module("easydock.run_dock")
            module_name = "vinagpu_dock" if backend in {"vina-gpu", "vinagpu"} else f"{backend}_dock"
            dock_module = importlib.import_module(f"easydock.dock.{module_name}")
        except ImportError as exc:
            raise ConfigurationError("EasyDock is unavailable; install the 'docking' extra in crem-agent") from exc
        return database, run_dock, dock_module

    def dock(self, db_path: Path, mol_ids: list[str], allocation: CPUAllocation):
        eadb, run_dock, dock_module = self._imports(self.backend)
        placeholders = ",".join("?" for _ in mol_ids)
        with connect(db_path) as conn:
            setup = json.dumps({"protonation": self.protonation})
            conn.execute("INSERT INTO setup(key,content) VALUES ('args',?) ON CONFLICT(key) DO UPDATE SET content=excluded.content", (setup,))
        quoted = ",".join("'" + x.replace("'", "''") + "'" for x in mol_ids)
        # EasyDock appends add_sql directly to a base query without inserting
        # whitespace, so this fragment must include its own leading separator.
        add_sql = f" AND docking_status='PENDING' AND id IN ({quoted})"
        if self.protonation:
            with _docking_backend_stage("protonation-selection", self.backend):
                eadb.add_protonation(
                    str(db_path), program=self.protonation, tautomerize=False, add_sql=add_sql,
                    ncpu=allocation.ncpu_total, pH=self.pH,
                )
        with _docking_backend_stage("molecule-selection", self.backend):
            with connect(db_path) as conn:
                mols = list(eadb.select_mols_to_dock(conn, add_sql=add_sql))
        config = self.config_path.read_text()
        try:
            import yaml
            parsed = yaml.safe_load(config) or {}
            config_dir = self.config_path.resolve().parent
            # EasyDock resolves these relative to the YAML it reads. We write a temporary
            # YAML, so resolve them against the original file first (CReM-opt fix C5).
            for key in ("protein", "protein_setup"):
                value = parsed.get(key)
                if isinstance(value, str) and not Path(value).is_absolute():
                    resolved = (config_dir / value).resolve()
                    if not resolved.exists():
                        raise ConfigurationError(f"docking config {key} does not exist: {resolved}")
                    parsed[key] = str(resolved)
            script_file = parsed.get("script_file")
            if isinstance(script_file, str):
                command = shlex.split(script_file)
                if not command:
                    raise ConfigurationError("docking config script_file may not be empty")
                if len(command) != 1:
                    raise ConfigurationError("docking config script_file must identify one executable without shell arguments")
                executable = Path(command[0])
                pinned_server_image = (
                    self.backend == "server"
                    and re.fullmatch(r".+@sha256:[0-9a-f]{64}", command[0]) is not None
                )
                if not pinned_server_image and not executable.is_absolute():
                    local_script = (config_dir / executable).resolve()
                    if local_script.is_file():
                        command[0] = str(local_script)
                    elif "/" not in command[0]:
                        resolved = shutil.which(command[0])
                        if resolved is None:
                            raise ConfigurationError(
                                f"docking executable is not available on PATH: {command[0]}"
                            )
                        command[0] = str(Path(resolved).resolve())
                    else:
                        raise ConfigurationError(f"docking script does not exist: {local_script}")
                parsed["script_file"] = shlex.join(command)
            if self.backend == "generic":
                for key, value in (parsed.get("program_args") or {}).items():
                    if isinstance(value, str) and not Path(value).is_absolute():
                        parsed["program_args"][key] = str((config_dir / value).resolve())
            if self.backend == "server":
                def resolve_server_inputs(value):
                    if isinstance(value, dict):
                        return {key: resolve_server_inputs(item) for key, item in value.items()}
                    if isinstance(value, list):
                        return [resolve_server_inputs(item) for item in value]
                    if isinstance(value, str) and not Path(value).is_absolute():
                        candidate = config_dir / value
                        if candidate.is_file():
                            return str(candidate.resolve())
                    return value

                if isinstance(parsed.get("init_server"), dict):
                    parsed["init_server"] = resolve_server_inputs(parsed["init_server"])
                else:
                    control = {
                        "script_file", "server_cwd", "score_mode", "startup_timeout",
                        "request_timeout", "boron_replacement", "ligand_in_format",
                        "ligand_out_format", "info_server", "init_server",
                    }
                    for key in sorted(set(parsed) - control):
                        parsed[key] = resolve_server_inputs(parsed[key])
            if self.backend not in {"vina-gpu", "vinagpu"}:
                # CReM-opt supplies +4 because EasyDock backends subtract their fixed preparation overhead.
                parsed["ncpu"] = allocation.ncpu_per_complex + 4
            with tempfile.NamedTemporaryFile("w", suffix=".yml", delete=False) as fh:
                yaml.safe_dump(parsed, fh)
                tmp = Path(fh.name)
            returned = set()
            with _docking_backend_stage("docking-execution", self.backend):
                for returned_id, result in run_dock.docking(
                    iter(mols), dock_func=dock_module.mol_dock, dock_config=str(tmp),
                    ncpu=allocation.dock_in_parallel,
                ):
                    base_id = returned_id.rsplit("_", 1)[0]
                    if base_id not in mol_ids or base_id in returned:
                        continue
                    returned.add(base_id)
                    if result and result.get("docking_score") is not None:
                        if not result.get("mol_block"):
                            result = {**result, "pose_error": result.get("pose_error") or
                                      "EasyDock pose conversion produced no mol block"}
                        yield base_id, result, None, False
                    else:
                        yield base_id, None, "EasyDock produced no docking score", False
            for mol_id in mol_ids:
                if mol_id not in returned:
                    yield mol_id, None, "EasyDock returned no result", False
        finally:
            if "tmp" in locals():
                tmp.unlink(missing_ok=True)


def dock_pending(repo: RunRepository, iteration: int, ncpu: int, backend: str, adapter: DockingAdapter) -> dict:
    repo.require_active_run()
    pending = repo.pending(iteration)
    mol_ids = [row["id"] for row in pending]
    allocation = allocate_docking_cpus(ncpu, len(mol_ids), backend)
    if iteration != 0:
        with connect(repo.path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            repo._require_active_run(conn)
            changed = conn.execute(
                """UPDATE agent_iterations SET status='DOCKING',n_molecules_to_dock=?,ncpu_total=?,
                   ncpu_per_complex=?,dock_in_parallel=? WHERE iteration_id=?
                   AND status NOT IN ('COMPLETE','FAILED','ABORTED')""",
                (len(mol_ids), ncpu, allocation.ncpu_per_complex, allocation.dock_in_parallel, iteration),
            ).rowcount
            if not changed:
                raise ConfigurationError(f"iteration {iteration} is unknown or already complete")
    successes = failures = transient = 0
    try:
        for mol_id, result, error, retryable in adapter.dock(repo.path, mol_ids, allocation):
            repo.set_docking_result(mol_id, result, error, retryable)
            if retryable:
                transient += 1
            elif result is None or result.get("docking_score") is None:
                failures += 1
            else:
                successes += 1
    finally:
        if iteration != 0:
            with connect(repo.path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                repo._reconcile_iteration_docking_counts(conn, iteration)
    return {"allocation": allocation.__dict__, "successful": successes, "failed": failures, "pending_transient": transient}
