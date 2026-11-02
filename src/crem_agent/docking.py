from __future__ import annotations

import hashlib
import importlib
import json
import logging
import re
import shlex
import shutil
import sqlite3
import subprocess
import tempfile
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Protocol

from rdkit import Chem

from .errors import AgentToolError, ConfigurationError, DockingBackendError, StateError
from .util import utcnow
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
        raise DockingBackendError(
            message, stage=stage, incident_id=incident_id, backend=backend,
        ) from exc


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
        self.selected_allocation: CPUAllocation | None = None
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

    def _protonate_file_container(self, eadb, db_path: Path, mol_ids: list[str]) -> set[str]:
        """Run the EasyDock 1.2 file-based SIF protocol and return omitted molecule IDs."""
        if self.pH != 7.4:
            raise ConfigurationError(
                "the legacy MolGpKa SIF protocol supports only its fixed pH 7.4"
            )
        runtime = shutil.which("apptainer") or shutil.which("singularity")
        if runtime is None:
            raise RuntimeError("neither apptainer nor singularity is available")

        placeholders = ",".join("?" for _ in mol_ids)
        with connect(db_path, readonly=True) as conn:
            rows = conn.execute(
                f"""SELECT smi,id || '_' || stereo_id
                    FROM mols
                    WHERE smi IS NOT NULL AND docking_score IS NULL
                      AND smi_protonated IS NULL AND docking_status='PENDING'
                      AND id IN ({placeholders})
                    ORDER BY rowid""",
                mol_ids,
            ).fetchall()
        if not rows:
            return set()

        expected_names = {name for _, name in rows}
        name_to_id = {name: name.rsplit("_", 1)[0] for name in expected_names}
        with tempfile.TemporaryDirectory(prefix="crem-agent-protonation-") as directory:
            directory_path = Path(directory)
            input_path = directory_path / "input.smi"
            output_path = directory_path / "output.smi"
            input_path.write_text(
                "".join(f"{smiles}\t{name}\n" for smiles, name in rows),
                encoding="utf-8",
            )
            command = [
                runtime,
                "run",
                "--bind",
                f"{directory_path}:{directory_path}",
                str(Path(self.protonation).resolve()),
                "protonate",
                "-i",
                str(input_path),
                "-o",
                str(output_path),
            ]
            completed = subprocess.run(command, capture_output=True, text=True, check=False)
            if completed.returncode != 0:
                stderr = completed.stderr.strip() or "<empty stderr>"
                raise RuntimeError(
                    f"MolGpKa container exited with code {completed.returncode}: {stderr}"
                )
            if not output_path.is_file():
                raise RuntimeError("MolGpKa container did not create its output file")

            items: list[tuple[str, str]] = []
            returned_names: set[str] = set()
            for line_number, line in enumerate(output_path.read_text(encoding="utf-8").splitlines(), 1):
                fields = line.split()
                if len(fields) < 2:
                    raise RuntimeError(f"malformed MolGpKa output at line {line_number}")
                smiles, name = fields[:2]
                if name not in expected_names:
                    raise RuntimeError(f"MolGpKa returned unexpected molecule ID {name!r}")
                if name in returned_names:
                    raise RuntimeError(f"MolGpKa returned duplicate molecule ID {name!r}")
                if Chem.MolFromSmiles(smiles) is None:
                    raise RuntimeError(f"MolGpKa returned invalid SMILES for molecule {name!r}")
                returned_names.add(name)
                items.append((smiles, name))

        if not items:
            raise RuntimeError("MolGpKa returned no protonated molecules")
        with connect(db_path) as conn:
            eadb.update_db_protonated_smiles(conn, items)
        with connect(db_path, readonly=True) as conn:
            persisted_names = {
                row[0]
                for row in conn.execute(
                    f"""SELECT id || '_' || stereo_id FROM mols
                        WHERE smi_protonated IS NOT NULL AND id IN ({placeholders})""",
                    mol_ids,
                )
            }
        return {name_to_id[name] for name in expected_names - returned_names} | (
            {name_to_id[name] for name in returned_names - persisted_names}
        )

    def dock(self, db_path: Path, mol_ids: list[str], allocation: CPUAllocation):
        self.selected_allocation = None
        eadb, run_dock, dock_module = self._imports(self.backend)
        placeholders = ",".join("?" for _ in mol_ids)
        with connect(db_path) as conn:
            setup = json.dumps({"protonation": self.protonation})
            conn.execute("INSERT INTO setup(key,content) VALUES ('args',?) ON CONFLICT(key) DO UPDATE SET content=excluded.content", (setup,))
        quoted = ",".join("'" + x.replace("'", "''") + "'" for x in mol_ids)
        # EasyDock appends add_sql directly to a base query without inserting
        # whitespace, so this fragment must include its own leading separator.
        add_sql = f" AND docking_status='PENDING' AND id IN ({quoted})"
        protonation_failures: set[str] = set()
        if self.protonation:
            if Path(self.protonation).suffix.lower() == ".sif":
                with _docking_backend_stage("protonation-execution", self.backend):
                    # TODO: retire this EasyDock 1.2 compatibility path after the
                    # production SIF implements EasyDock 1.3's streaming protocol and
                    # file/streaming protonation outputs have been proven equivalent.
                    protonation_failures = self._protonate_file_container(
                        eadb, db_path, mol_ids
                    )
            else:
                with _docking_backend_stage("protonation-selection", self.backend):
                    eadb.add_protonation(
                        str(db_path), program=self.protonation, tautomerize=False,
                        add_sql=add_sql, ncpu=allocation.ncpu_total, pH=self.pH,
                    )
        with _docking_backend_stage("molecule-selection", self.backend):
            with connect(db_path) as conn:
                mols = list(eadb.select_mols_to_dock(conn, add_sql=add_sql))
        # Match CReM-opt: divide CPUs by the structures actually sent to docking,
        # after protonation may have removed or expanded the pending input set.
        selected = allocate_docking_cpus(allocation.ncpu_total, len(mols), self.backend)
        # Keep the existing requested-molecule count in the reported allocation.
        allocation = CPUAllocation(
            allocation.n_molecules_to_dock, allocation.ncpu_total,
            selected.ncpu_per_complex, selected.dock_in_parallel,
        )
        self.selected_allocation = allocation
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
                    error = (
                        "MolGpKa produced no protonated structure"
                        if mol_id in protonation_failures
                        else "EasyDock returned no result"
                    )
                    yield mol_id, None, error, False
        finally:
            if "tmp" in locals():
                tmp.unlink(missing_ok=True)


def dock_pending(repo: RunRepository, iteration: int, ncpu: int, backend: str, adapter: DockingAdapter) -> dict:
    repo.require_active_run()
    from .seed_policy import reconcile_seed_attempts
    with connect(repo.path) as conn:
        reconcile_seed_attempts(conn)
    if iteration == 0:
        mol_ids = [row["id"] for row in repo.pending(iteration)]
    else:
        with connect(repo.path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            repo._require_active_run(conn)
            status = repo._require_open_iteration(conn, iteration)
            mol_ids = [row[0] for row in conn.execute(
                "SELECT id FROM mols WHERE docking_status='PENDING' AND iteration=? ORDER BY id",
                (iteration,),
            )]
            if not mol_ids:
                if status != "DOCKING":
                    raise StateError(
                        "no pending molecules to dock; submit the intended candidate batch first"
                    )
                repo._reconcile_iteration_docking_counts(conn, iteration)
                allocation = allocate_docking_cpus(ncpu, 0, backend)
                return {
                    "allocation": allocation.__dict__, "successful": 0, "failed": 0,
                    "pending_transient": 0, "already_complete": True,
                    "progress": repo.docking_progress(iteration),
                    "invocation": {"selected": 0, "newly_completed_successful": 0,
                                   "newly_completed_failed": 0, "still_pending": 0},
                }
            allocation = allocate_docking_cpus(ncpu, len(mol_ids), backend)
            conn.execute(
                """UPDATE agent_iterations SET status='DOCKING',n_molecules_to_dock=?,ncpu_total=?,
                   ncpu_per_complex=?,dock_in_parallel=? WHERE iteration_id=?""",
                (len(mol_ids), ncpu, allocation.ncpu_per_complex, allocation.dock_in_parallel, iteration),
            )
    allocation = allocate_docking_cpus(ncpu, len(mol_ids), backend)
    successes = failures = transient = 0
    seed_attempts = []
    with connect(repo.path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        for mol_id in mol_ids:
            if conn.execute("SELECT 1 FROM agent_seed_introductions WHERE mol_id=?",(mol_id,)).fetchone():
                conn.execute("UPDATE agent_seed_evaluation_attempts SET ended_at=?,outcome='INTERRUPTED' WHERE mol_id=? AND ended_at IS NULL",(utcnow(),mol_id))
                cursor = conn.execute("INSERT INTO agent_seed_evaluation_attempts(mol_id,started_at) VALUES (?,?)",(mol_id,utcnow()))
                seed_attempts.append(cursor.lastrowid)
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
        if seed_attempts:
            with connect(repo.path) as conn:
                for attempt_id in seed_attempts:
                    conn.execute("""UPDATE agent_seed_evaluation_attempts SET ended_at=?,
                        outcome=(SELECT docking_status FROM mols WHERE mols.id=agent_seed_evaluation_attempts.mol_id)
                        WHERE attempt_id=? AND ended_at IS NULL""",(utcnow(),attempt_id))
        if isinstance(adapter, EasyDockAdapter) and adapter.selected_allocation is not None:
            allocation = adapter.selected_allocation
        if iteration != 0:
            with connect(repo.path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "UPDATE agent_iterations SET ncpu_per_complex=?,dock_in_parallel=? WHERE iteration_id=?",
                    (allocation.ncpu_per_complex, allocation.dock_in_parallel, iteration),
                )
                repo._reconcile_iteration_docking_counts(conn, iteration)
    progress = repo.docking_progress(iteration, mol_ids)
    return {"allocation": allocation.__dict__, "successful": successes, "failed": failures,
            "pending_transient": transient, "progress": progress,
            "invocation": {"selected": len(mol_ids),
                           "newly_completed_successful": progress["successful_scored_evaluations"],
                           "newly_completed_failed": progress["counts"]["failed"],
                           "still_pending": progress["counts"]["pending"]}}
