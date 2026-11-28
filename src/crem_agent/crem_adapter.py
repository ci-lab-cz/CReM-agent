from __future__ import annotations

import json
import logging
import multiprocessing
import os
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

from rdkit import Chem

from .chemistry import canonical_smiles, mol_from_smiles, properties
from .errors import AgentToolError, ChemistryError, ConfigurationError, QueryTooBroadError
from .crem_parameters import parameter_choices, validate_parameters, validate_radii
from .crem_sqlite import crem, connect_immutable, get_db_info, validate_sealed_database

OPERATIONS = ("mutate", "grow", "link", "make_cycle")
LOGGER = logging.getLogger(__name__)
_QUERY_MEMORY_EXIT = 86
_POTENTIAL_MAX_OCCURRENCES = 50_000
_POTENTIAL_MAX_SECONDS = 15.0
_POTENTIAL_MAX_MEMORY_MB = 4096
_POTENTIAL_WORKER_LOCK = threading.Lock()
_UNREAPED_POTENTIAL_WORKERS: list[multiprocessing.Process] = []
_POTENTIAL_COUNT_SEMANTICS = (
    "One unsampled CReM iterator yield per compatible replacement row in an enumerated "
    "source context, excluding equal source and replacement cores. Repeated contexts may "
    "count the same row again. Not a count of unique sites or final molecules."
)
_QUERY_REFINEMENTS = [
    "increase parameters.min_freq",
    "tighten fragment size/property parameters",
    "choose a narrower atom site or atom set",
    "inspect the read-only CReM DB and propose a fragment_row_id directly",
]


def _set_address_space_limit(memory_mb: int) -> bool:
    """Constrain a disposable query worker without changing the service process."""
    try:
        import resource
    except ImportError:
        return False
    if not hasattr(resource, "RLIMIT_AS"):
        return False
    requested = memory_mb * 1024 * 1024
    _soft, hard = resource.getrlimit(resource.RLIMIT_AS)
    limit = requested if hard == resource.RLIM_INFINITY else min(requested, hard)
    resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    return True


def _compatible_query_worker(connection, request: dict) -> None:
    """Spawn target. Only JSON-like request/result values cross this boundary."""
    try:
        memory_limit_enforced = _set_address_space_limit(request["memory_mb"])
        database = CReMDatabase(
            request["path"], request["fragment_set"], request["radius_min"], request["radius_max"],
            compatible_query_timeout_seconds=request["timeout_seconds"],
            compatible_query_memory_mb=request["memory_mb"],
            fixed_parameters=request.get("fixed_parameters", {}),
        )
        if "potential" in request:
            if not memory_limit_enforced:
                connection.send({"kind": "limited", "termination_reason": "resource_limit_unavailable",
                                 "memory_limit_enforced": False})
                return
            result = database._count_transformation_potential(**request["potential"])
            import resource
            result["worker_peak_rss_mib"] = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
                                                  / (1024 ** (2 if os.uname().sysname == "Darwin" else 1)), 3)
            connection.send({"kind": "result", "result": result,
                             "memory_limit_enforced": memory_limit_enforced})
            return
        last_reported = -1
        last_report_time = 0.0

        def progress(rows_discovered: int) -> None:
            nonlocal last_reported, last_report_time
            now = time.monotonic()
            if rows_discovered != last_reported and now - last_report_time >= 0.25:
                connection.send({"kind": "progress", "rows_discovered": rows_discovered})
                last_reported = rows_discovered
                last_report_time = now

        result = database._compatible_fragments_unbounded(
            **request["query"], progress_callback=progress
        )
        connection.send({"kind": "result", "result": result,
                         "memory_limit_enforced": memory_limit_enforced})
    except MemoryError:
        try:
            connection.send({"kind": "limited", "termination_reason": "memory_limit"})
        except Exception:
            os._exit(_QUERY_MEMORY_EXIT)
    except sqlite3.Error as exc:
        if "potential" in request and getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_NOMEM:
            connection.send({"kind": "limited", "termination_reason": "memory_limit"})
        else:
            connection.send({"kind": "internal_error", "error": type(exc).__name__})
    except AgentToolError as exc:
        connection.send({"kind": "tool_error", "error": type(exc).__name__, "message": str(exc)})
    except Exception as exc:
        # Unexpected defects are deliberately not converted to a chemistry/query-limit error.
        connection.send({"kind": "internal_error", "error": type(exc).__name__})
    finally:
        connection.close()


def _stop_query_worker(process) -> bool:
    if process.is_alive():
        process.terminate()
        process.join(2)
    if process.is_alive():
        process.kill()
        process.join(2)
    stopped = not process.is_alive()
    if stopped:
        process.close()
    return stopped


def _cleanup_potential_worker(process) -> bool:
    """Finish cleanup and publish any surviving handle under the admission lock."""
    if process.pid is None:
        process.close()
        return True
    stopped = False
    try:
        process.join(0.05)
        stopped = _stop_query_worker(process)
    except OSError:
        pass
    finally:
        if not stopped:
            _UNREAPED_POTENTIAL_WORKERS.append(process)
            LOGGER.error("transformation potential worker cleanup failed; new workers blocked until it exits")
    return stopped


def _run_potential_worker(request: dict, *, deadline: float) -> dict:
    """Accept a worker result only after bounded cleanup succeeds."""
    cleanup_failure = {"kind": "limited", "termination_reason": "worker_cleanup_failed"}
    context = multiprocessing.get_context("spawn")
    receive, send = context.Pipe(duplex=False)
    process = context.Process(target=_compatible_query_worker, args=(send, request),
                              name="crem-transformation-potential", daemon=True)
    stopped = True
    try:
        with _POTENTIAL_WORKER_LOCK:
            # All adapters in this service process share the guard, including
            # adapters created after a local RPC reopens a run.
            for previous in tuple(_UNREAPED_POTENTIAL_WORKERS):
                try:
                    alive = previous.is_alive()
                except ValueError:
                    # Cleanup may have closed the handle just before an interrupt.
                    _UNREAPED_POTENTIAL_WORKERS.remove(previous)
                    continue
                if not alive:
                    previous.join(0)
                    previous.close()
                    _UNREAPED_POTENTIAL_WORKERS.remove(previous)
            if _UNREAPED_POTENTIAL_WORKERS:
                return cleanup_failure
            if time.monotonic() >= deadline:
                return {"kind": "limited", "termination_reason": "timeout"}
            try:
                process.start()
            except BaseException:
                # start() may raise after publishing the child. Keep admission
                # locked until the child is stopped or its handle is retained.
                worker, process = process, None
                try:
                    _cleanup_potential_worker(worker)
                except BaseException:
                    LOGGER.exception("transformation potential worker cleanup interrupted after startup failure")
                raise
        send.close()
        message = {"kind": "limited", "termination_reason": "timeout"}
        if receive.poll(max(0, deadline - time.monotonic())):
            try:
                message = receive.recv()
            except EOFError:
                process.join(0.1)
                reason = "resource_limit" if process.exitcode == _QUERY_MEMORY_EXIT else "worker_error"
                message = {"kind": "limited", "termination_reason": reason}
            if message.get("termination_reason") == "memory_limit":
                message["termination_reason"] = "resource_limit"
                message["memory_limit_enforced"] = True
    finally:
        try:
            try:
                receive.close()
            finally:
                send.close()
        finally:
            if process is not None:
                entered_cleanup = False
                try:
                    with _POTENTIAL_WORKER_LOCK:
                        entered_cleanup = True
                        stopped = _cleanup_potential_worker(process)
                except KeyboardInterrupt:
                    if not entered_cleanup:
                        # The helper did not take ownership. Reacquire before
                        # propagating the interrupt so the child is accounted for.
                        with _POTENTIAL_WORKER_LOCK:
                            _cleanup_potential_worker(process)
                    raise
    return message if stopped else cleanup_failure


def _query_log(**values) -> None:
    LOGGER.info(json.dumps({"event": "compatible_fragment_query", **values},
                           sort_keys=True, separators=(",", ":")))


def _quote_identifier(value: str) -> str:
    if not value or not value.replace("_", "").isalnum():
        raise ConfigurationError(f"unsafe SQLite identifier: {value!r}")
    return '"' + value + '"'


def _crem_products(function, *args, **kwargs):
    """Expose upstream argument errors without hiding unexpected defects."""
    try:
        yield from function(*args, **kwargs)
    except (ValueError, TypeError) as exc:
        message = str(exc)
        parameter_error = (
            isinstance(exc, ValueError) and message.startswith((
                "Column ", "Column(s) ", "Value for ", "dist must ",
                "ring_size must ", "replace_cycles must ",
            ))
        ) or (isinstance(exc, TypeError) and any(marker in message for marker in (
            "got an unexpected keyword argument", "got multiple values for keyword argument",
            "got multiple values for argument",
        )))
        if parameter_error:
            raise ConfigurationError(f"invalid CReM parameters: {message}") from exc
        raise


class CReMDatabase:
    def __init__(self, path: Path | str, fragment_set: str, radius_min: int = 3, radius_max: int = 5,
                 compatible_query_timeout_seconds: float = 360.0,
                 compatible_query_memory_mb: int = 8192, fixed_parameters: dict | None = None,
                 seed_query_timeout_seconds: float = 30.0, seed_query_memory_mb: int = 8192,
                 seed_query_max_rows: int = 20000, seed_query_max_offset: int = 1000):
        from .seed_queries import validate_limits
        validate_limits(seed_query_timeout_seconds, seed_query_memory_mb, seed_query_max_rows, seed_query_max_offset)
        self.seed_query_timeout_seconds = seed_query_timeout_seconds
        self.seed_query_memory_mb = seed_query_memory_mb
        self.seed_query_max_rows = seed_query_max_rows
        self.seed_query_max_offset = seed_query_max_offset
        self.path = Path(path).resolve()
        self.fragment_set = fragment_set
        self.radius_min = radius_min
        self.radius_max = radius_max
        validate_radii(radius_min, radius_max)
        self.seed_radius = radius_min
        validate_parameters(fixed_parameters if fixed_parameters is not None else {})
        self.fixed_parameters = json.loads(json.dumps(fixed_parameters if fixed_parameters is not None else {}))
        self.compatible_query_timeout_seconds = float(compatible_query_timeout_seconds)
        self.compatible_query_memory_mb = int(compatible_query_memory_mb)
        if self.compatible_query_timeout_seconds <= 0:
            raise ConfigurationError("compatible query timeout must be positive")
        if self.compatible_query_memory_mb < 1024:
            raise ConfigurationError("compatible query memory limit must be at least 1024 MiB")
        validate_sealed_database(self.path)
        try:
            self.info = get_db_info(self.path)
        except (sqlite3.Error, ValueError) as exc:
            raise ConfigurationError(
                f"CReM fragment DB immutable_read_only metadata read failed: {exc}"
            ) from exc
        self.validate()

    def validate(self) -> None:
        if self.info["version"] != 2:
            raise ConfigurationError(f"only CReM schema v2 is supported, got {self.info['version']}")
        for radius in range(self.radius_min, self.radius_max + 1):
            table = f"radius{radius}"
            if table not in self.info["radius_tables"]:
                raise ConfigurationError(f"CReM DB has no {table}")
            if self.fragment_set not in self.info["radius_tables"][table]:
                raise ConfigurationError(f"fragment set {self.fragment_set!r} is unavailable in {table}")

    def _connect(self) -> sqlite3.Connection:
        conn = connect_immutable(self.path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        return conn

    def inspect(self) -> dict:
        return {**self.info, "selected_set": self.fragment_set,
                "database_path": str(self.path), "database_access": "READ_ONLY_EXTERNAL_PINNED",
                "allowed_radii": list(range(self.radius_min, self.radius_max + 1)),
                "seed_radius": self.seed_radius,
                "fixed_parameters": self.fixed_parameters,
                "operations": list(OPERATIONS),
                "seed_query_limits": {
                    "timeout_seconds": self.seed_query_timeout_seconds, "memory_mb": self.seed_query_memory_mb,
                    "max_rows": self.seed_query_max_rows, "max_offset": self.seed_query_max_offset,
                },
                "compatible_query_limits": {
                    "timeout_seconds": self.compatible_query_timeout_seconds,
                    "memory_mb": self.compatible_query_memory_mb,
                }}

    def seed_fragments(self, *, limit: int = 50, offset: int = 0, min_frequency: int = 1,
                       filters: dict | None = None, smarts: str | None = None) -> list[dict]:
        """Preserve ordered, canonical-deduplicated pages within explicit work bounds."""
        from .seed_queries import run_query
        result = run_query(self, 'browse', dict(limit=limit,offset=offset,min_frequency=min_frequency,
                                               filters=filters,smarts=smarts))
        return result['fragments']

    def sample_seed_fragments(self, *, sampling_seed: int = 0, limit: int = 50,
                              min_frequency: int = 1, filters: dict | None = None,
                              smarts: str | None = None) -> dict:
        from .seed_queries import run_query
        return run_query(self, 'sample', dict(sampling_seed=sampling_seed,limit=limit,
                                             min_frequency=min_frequency,filters=filters,smarts=smarts))

    def get_seed_fragment(self, fragment_id: int, membership_row_id: int) -> dict:
        from .seed_queries import run_query
        return run_query(self, 'lookup', dict(fragment_id=fragment_id,membership_row_id=membership_row_id))

    def seed_fragment(self, fragment_id: int, membership_row_id: int) -> dict:
        """Validate one exact membership in the run's seed-radius table by rowid."""
        set_col = _quote_identifier(self.fragment_set)
        with self._connect() as conn:
            row = conn.execute(
                f"""SELECT f.*,f.core_smi_id AS fragment_id,h.smi AS capped_smiles,
                           r.rowid AS membership_row_id,
                           {self.seed_radius} AS membership_radius,r.{set_col} AS frequency
                    FROM radius{self.seed_radius} r JOIN frags f ON f.core_smi_id=r.core_smi_id
                    JOIN frags_h h ON h.core_smi_h_id=f.core_smi_h_id
                    WHERE r.rowid=? AND r.core_smi_id=? AND r.{set_col}>0""",
                (membership_row_id, fragment_id),
            ).fetchone()
        if row is None:
            raise ConfigurationError(
                f"fragment {fragment_id} is not the supplied radius-{self.seed_radius} membership in the selected set"
            )
        return dict(row)

    def inspect_fragment(self, fragment_id: int, radius: int) -> dict:
        """Inspect one fragment's detailed environments at one explicit radius."""
        self._validate_radius(radius)
        set_col = _quote_identifier(self.fragment_set)
        with self._connect() as conn:
            frag = conn.execute(
                """SELECT f.*,h.smi AS capped_smiles FROM frags f LEFT JOIN frags_h h
                   ON h.core_smi_h_id=f.core_smi_h_id WHERE f.core_smi_id=?""", (fragment_id,)
            ).fetchone()
            if frag is None:
                raise ConfigurationError(f"unknown fragment ID: {fragment_id}")
            memberships = {}
            membership_rows = [dict(x) for x in conn.execute(
                f"""SELECT x.rowid AS row_id,e.env,x.core_num_atoms,x.dist2,x.{set_col} AS frequency
                    FROM radius{radius} x JOIN envs e ON e.env_id=x.env_id
                    WHERE x.core_smi_id=? AND x.{set_col}>0 ORDER BY x.rowid LIMIT 101""", (fragment_id,)
            )]
            memberships[str(radius)] = membership_rows[:100]
            memberships[f"{radius}_truncated"] = len(membership_rows) > 100
            memberships[f"{radius}_returned"] = min(len(membership_rows), 100)
            return {**dict(frag), "selected_set": self.fragment_set, "memberships": memberships}

    def inspect_atoms(self, smiles: str) -> dict:
        """Expose stable molecular topology so the agent can propose CReM atom sets."""
        mol = mol_from_smiles(smiles)
        atoms = []
        for atom in mol.GetAtoms():
            atoms.append({
                "atom_id": atom.GetIdx(), "element": atom.GetSymbol(), "atomic_number": atom.GetAtomicNum(),
                "formal_charge": atom.GetFormalCharge(), "aromatic": atom.GetIsAromatic(),
                "in_ring": atom.IsInRing(), "degree": atom.GetDegree(), "total_hydrogens": atom.GetTotalNumHs(),
                "neighbors": sorted(x.GetIdx() for x in atom.GetNeighbors()),
            })
        bonds = [{"begin_atom_id": bond.GetBeginAtomIdx(), "end_atom_id": bond.GetEndAtomIdx(),
                  "order": str(bond.GetBondType()), "aromatic": bond.GetIsAromatic(),
                  "in_ring": bond.IsInRing()} for bond in mol.GetBonds()]
        return {"input_smiles": smiles, "canonical_smiles": canonical_smiles(mol),
                "atom_id_basis": "parsed input_smiles; reuse that exact SMILES with these atom IDs",
                "atoms": atoms, "bonds": bonds}

    def transformation_potential(self, operation: str, smiles: str, radius: int, *,
                                 replace_ids: list[int] | None = None,
                                 parameters: dict | None = None) -> dict:
        """Count bounded, unsampled replacement occurrences without assembling molecules."""
        if operation not in ("grow", "mutate"):
            raise ConfigurationError("transformation potential supports grow and mutate only")
        self._validate_radius(radius)
        if not isinstance(smiles, str) or not smiles.strip() or len(smiles) > 2048:
            raise ConfigurationError("transformation potential requires 1–2048 characters of SMILES")
        if replace_ids is not None and (
            not isinstance(replace_ids, list) or not 1 <= len(replace_ids) <= 128
            or any(type(atom_id) is not int or atom_id < 0 for atom_id in replace_ids)
            or len(set(replace_ids)) != len(replace_ids)
        ):
            raise ConfigurationError("replace_ids must contain 1–128 distinct non-negative integers")
        effective = self._potential_parameters(operation, parameters)
        limits = {
            "max_occurrences": _POTENTIAL_MAX_OCCURRENCES,
            "timeout_seconds": min(self.compatible_query_timeout_seconds, _POTENTIAL_MAX_SECONDS),
            "memory_mb": min(self.compatible_query_memory_mb, _POTENTIAL_MAX_MEMORY_MB),
        }
        request = {
            "path": str(self.path), "fragment_set": self.fragment_set,
            "radius_min": self.radius_min, "radius_max": self.radius_max,
            "memory_mb": limits["memory_mb"], "timeout_seconds": limits["timeout_seconds"],
            "potential": {"operation": operation, "smiles": smiles, "radius": radius,
                          "replace_ids": replace_ids, "effective": effective,
                          "cap": limits["max_occurrences"]},
        }
        started = time.monotonic()
        message = _run_potential_worker(request, deadline=started + limits["timeout_seconds"])
        if message["kind"] == "tool_error":
            error = {"ConfigurationError": ConfigurationError,
                     "ChemistryError": ChemistryError}.get(message["error"], AgentToolError)
            raise error(message["message"])
        if message["kind"] == "result":
            result = message["result"]
        else:
            result = {"occurrence_count": None, "heavy_atoms": None, "complete": False,
                      "truncated": False, "status": message.get("termination_reason", "worker_error")}
        return {**result, "operation": operation, "radius": radius, "geometry_filter_applied": False,
                "input_smiles": smiles, "fragment_set": self.fragment_set,
                "effective_parameters": effective,
                "site_scope": {"replace_ids": replace_ids, "atom_id_basis":
                               "parsed input with appended hydrogens for grow; parsed input for mutate"},
                "count_semantics": _POTENTIAL_COUNT_SEMANTICS,
                "limits": {**limits, "memory_limit_enforced": message.get("memory_limit_enforced")},
                "elapsed_seconds": round(time.monotonic() - started, 6)}

    def _potential_parameters(self, operation: str, parameters: dict | None) -> dict:
        effective = self._effective_parameters(operation, parameters)
        defaults = {"min_freq": 0, "symmetry_fixes": False}
        if operation == "grow":
            defaults.update(min_atoms=1, max_atoms=2, min_rel_size=0, max_rel_size=1,
                            replace_cycles="no")
            # grow_mol forwards these kwargs to mutate_mol.
            shared = {name: effective[name] for name in ("min_rel_size", "max_rel_size", "replace_cycles")
                      if name in effective}
            validate_parameters({"mutate": shared}, check_defaults=True, allow_choices=False)
        else:
            defaults.update(min_size=0, max_size=10, min_rel_size=0, max_rel_size=1,
                            min_inc=-2, max_inc=2, replace_cycles="partial_exo",
                            discard_ring_geometry=True)
        reserved = {"return_frag_smi_only", "dist"}
        if operation == "grow":
            reserved.update({"min_size", "max_size", "min_inc", "max_inc", "discard_ring_geometry"})
        properties = {name for names in self.info["properties"].values() for name in names}
        if len(effective) > 32 or len(json.dumps(effective).encode()) > 2048:
            raise ConfigurationError("transformation potential parameters exceed supported bounds")
        for name in effective:
            if name in reserved or (name not in defaults and name not in properties):
                raise ConfigurationError(f"unsupported transformation potential parameter: {name}")
        return {**defaults, **effective}

    def _count_transformation_potential(self, *, operation, smiles, radius, replace_ids,
                                        effective, cap):
        mol = mol_from_smiles(smiles)
        heavy_atoms = mol.GetNumHeavyAtoms()
        if not 1 <= heavy_atoms <= 128:
            raise ChemistryError("transformation potential requires 1–128 heavy atoms")
        arguments = dict(effective)
        if operation == "grow":
            mol = Chem.AddHs(mol)
            arguments.update(min_size=0, max_size=0,
                             min_inc=arguments.pop("min_atoms"), max_inc=arguments.pop("max_atoms"))
        # CReM applies this when assembling a final ring, which a count never does.
        arguments.pop("discard_ring_geometry", None)
        for name, value in arguments.items():
            if isinstance(value, dict) and set(value) == {"range"}:
                arguments[name] = tuple(value["range"])
        protected = None
        if replace_ids is not None:
            if max(replace_ids) >= mol.GetNumAtoms():
                raise ConfigurationError("replace_ids contains an atom outside the CReM input")
            selected = set(replace_ids)
            for atom_id in replace_ids:
                site = mol.GetAtomWithIdx(atom_id)
                if operation == "mutate" or site.GetAtomicNum() != 1:
                    selected.update(atom.GetIdx() for atom in site.GetNeighbors()
                                    if atom.GetAtomicNum() == 1)
            protected = [atom.GetIdx() for atom in mol.GetAtoms() if atom.GetIdx() not in selected
                         and (operation == "mutate" or atom.GetAtomicNum() == 1)]
        iterator = _crem_products(crem.get_replacements, mol, str(self.path), radius,
                                  protected_ids_1=protected, set_names=self.fragment_set, **arguments)
        count = 0
        with closing(iterator):
            for count, _ in enumerate(iterator, start=1):
                if count > cap:
                    break
        complete = count <= cap
        return {"occurrence_count": min(count, cap), "complete": complete,
                "truncated": not complete, "status": "complete" if complete else "truncated",
                "heavy_atoms": heavy_atoms}

    def compatible_fragments(
        self,
        *,
        operation: str,
        smiles: str,
        radius: int,
        second_smiles: str | None = None,
        replace_ids: list[int] | None = None,
        replace_ids_2: list[int] | None = None,
        parameters: dict | None = None,
        limit: int = 50,
        offset: int = 0,
        fragment_smarts: str | None = None,
    ) -> dict:
        query = {
            "operation": operation, "smiles": smiles, "radius": radius,
            "second_smiles": second_smiles, "replace_ids": replace_ids,
            "replace_ids_2": replace_ids_2, "parameters": parameters,
            "limit": limit, "offset": offset, "fragment_smarts": fragment_smarts,
        }
        self._validate_compatible_query(**query)
        request = {
            "path": str(self.path), "fragment_set": self.fragment_set,
            "radius_min": self.radius_min, "radius_max": self.radius_max,
            "fixed_parameters": self.fixed_parameters,
            "timeout_seconds": self.compatible_query_timeout_seconds,
            "memory_mb": self.compatible_query_memory_mb, "query": query,
        }
        started = time.monotonic()
        rows_discovered = 0
        context = multiprocessing.get_context("spawn")
        receive, send = context.Pipe(duplex=False)
        process = context.Process(target=_compatible_query_worker, args=(send, request),
                                  name="crem-compatible-query", daemon=True)
        try:
            process.start()
        except Exception:
            receive.close()
            send.close()
            process.close()
            raise
        send.close()
        message = None
        try:
            deadline = started + self.compatible_query_timeout_seconds
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                if receive.poll(min(remaining, 0.25)):
                    try:
                        incoming = receive.recv()
                    except EOFError:
                        break
                    if incoming.get("kind") == "progress":
                        rows_discovered = max(rows_discovered, int(incoming["rows_discovered"]))
                        continue
                    message = incoming
                    break
                if not process.is_alive():
                    # The worker may have sent its terminal result immediately
                    # before exiting; drain the pipe before treating exit as loss.
                    if receive.poll(0):
                        try:
                            message = receive.recv()
                        except EOFError:
                            pass
                    break
        except BaseException:
            # Cleanup only; external interruption and programming defects must propagate.
            _stop_query_worker(process)
            raise
        finally:
            receive.close()

        elapsed = time.monotonic() - started
        if message is None and process.is_alive():
            _stop_query_worker(process)
            details = self._query_limit_details(
                elapsed, rows_discovered, "timeout", limit=limit, offset=offset,
            )
            _query_log(operation=operation, radius=radius, **details)
            raise QueryTooBroadError(
                "compatible-fragment query exceeded its run-configured time limit; refine the query or propose a fragment directly",
                details=details,
            )

        process.join(1)
        exitcode = process.exitcode
        if process.is_alive():
            _stop_query_worker(process)
        else:
            process.close()

        if message is None:
            if exitcode in (_QUERY_MEMORY_EXIT, -9):
                reason = "memory_limit"
                details = self._query_limit_details(
                    elapsed, rows_discovered, reason, limit=limit, offset=offset,
                )
                _query_log(operation=operation, radius=radius, **details)
                raise QueryTooBroadError(
                    "compatible-fragment query exceeded its run-configured memory limit; refine the query or propose a fragment directly",
                    details=details,
                )
            raise RuntimeError(f"compatible-fragment worker exited unexpectedly ({exitcode})")

        if message["kind"] == "limited":
            details = self._query_limit_details(
                elapsed, rows_discovered, message["termination_reason"], limit=limit, offset=offset,
            )
            _query_log(operation=operation, radius=radius, **details)
            raise QueryTooBroadError(
                "compatible-fragment query exceeded its run-configured memory limit; refine the query or propose a fragment directly",
                details=details,
            )
        if message["kind"] == "tool_error":
            _query_log(operation=operation, radius=radius, elapsed_seconds=round(elapsed, 6),
                       rows_returned=0, rows_discovered=rows_discovered, truncated=True,
                       termination_reason="tool_error", error=message["error"])
            error_type = {"ConfigurationError": ConfigurationError,
                          "ChemistryError": ChemistryError}.get(message["error"], AgentToolError)
            raise error_type(message["message"])
        if message["kind"] == "internal_error":
            _query_log(operation=operation, radius=radius, elapsed_seconds=round(elapsed, 6),
                       rows_returned=0, rows_discovered=rows_discovered, truncated=True,
                       termination_reason="internal_error", error=message["error"])
            raise RuntimeError(f"compatible-fragment worker failed with {message['error']}")
        if message["kind"] != "result":
            raise RuntimeError("compatible-fragment worker returned an invalid message")

        result = message["result"]
        telemetry = {
            "elapsed_seconds": round(elapsed, 6),
            "rows_returned": len(result["fragments"]),
            "rows_discovered": result["total_compatible"],
            "truncated": result["offset"] + len(result["fragments"]) < result.get("total_matching", result["total_compatible"]),
            "termination_reason": "completed",
            "timeout_seconds": self.compatible_query_timeout_seconds,
            "memory_limit_mb": self.compatible_query_memory_mb,
            "memory_limit_enforced": bool(message["memory_limit_enforced"]),
        }
        _query_log(operation=operation, radius=radius, **telemetry)
        return {**result, "query_execution": telemetry}

    def _query_limit_details(self, elapsed: float, rows_discovered: int, reason: str, *,
                             limit: int, offset: int) -> dict:
        return {
            "elapsed_seconds": round(elapsed, 6), "rows_returned": 0,
            "rows_discovered": rows_discovered, "truncated": True,
            "termination_reason": reason,
            "timeout_seconds": self.compatible_query_timeout_seconds,
            "memory_limit_mb": self.compatible_query_memory_mb,
            "requested_limit": limit, "requested_offset": offset,
            "suggested_refinements": list(_QUERY_REFINEMENTS),
        }

    def _validate_compatible_query(
        self, *, operation: str, smiles: str, radius: int,
        second_smiles: str | None = None, replace_ids: list[int] | None = None,
        replace_ids_2: list[int] | None = None, parameters: dict | None = None,
        limit: int = 50, offset: int = 0,
        fragment_smarts: str | None = None,
    ) -> None:
        if fragment_smarts is not None and (not isinstance(fragment_smarts, str)
                or not fragment_smarts.strip() or len(fragment_smarts) > 512):
            raise ConfigurationError("fragment_smarts must contain 1-512 characters")
        self._validate_operation(operation, radius, second_smiles)
        self._effective_parameters(operation, parameters)
        self._require_agent_site(operation, replace_ids, replace_ids_2)
        if not 1 <= limit <= 500 or offset < 0:
            raise ConfigurationError("limit must be 1..500 and offset must be non-negative")

    def _compatible_fragments_unbounded(
        self, *, operation: str, smiles: str, radius: int,
        second_smiles: str | None = None, replace_ids: list[int] | None = None,
        replace_ids_2: list[int] | None = None, parameters: dict | None = None,
        limit: int = 50, offset: int = 0, progress_callback=None,
        fragment_smarts: str | None = None,
    ) -> dict:
        self._validate_compatible_query(
            operation=operation, smiles=smiles, radius=radius, second_smiles=second_smiles,
            replace_ids=replace_ids, replace_ids_2=replace_ids_2, parameters=parameters,
            limit=limit, offset=offset, fragment_smarts=fragment_smarts,
        )
        pattern = Chem.MolFromSmarts(fragment_smarts) if fragment_smarts is not None else None
        if fragment_smarts is not None and pattern is None:
            raise ConfigurationError("invalid fragment_smarts pattern")
        compatible: set[int] = set()

        def collect(row_ids, cursor, query_radius):
            compatible.update(int(x) for x in row_ids)
            if progress_callback is not None:
                progress_callback(len(compatible))
            return []

        generator = self._generate(
            operation=operation, smiles=smiles, second_smiles=second_smiles, radius=radius,
            replace_ids=replace_ids, replace_ids_2=replace_ids_2, parameters=parameters or {}, filter_func=collect,
        )
        list(generator)  # callback collects CReM-authorized rows; no products are constructed.
        ordered = sorted(compatible)
        if pattern is not None:
            matching = []
            unmatchable = 0
            for start in range(0, len(ordered), 256):
                for record in self._radius_records(radius, ordered[start:start+256]):
                    capped = record.get('capped_smiles')
                    if not isinstance(capped, str) or not capped:
                        unmatchable += 1
                        continue
                    try:
                        molecule = mol_from_smiles(capped)
                    except ChemistryError:
                        unmatchable += 1
                        continue
                    if molecule.HasSubstructMatch(pattern, useChirality=True):
                        matching.append(record['fragment_row_id'])
            selected = matching[offset:offset+limit]
            return {"total_compatible": len(compatible), "total_matching": len(matching),
                    "offset": offset, "limit": limit, "fragments": self._radius_records(radius,selected),
                    "fragment_filter": {"smarts": fragment_smarts,"representation":"capped_smiles",
                                        "use_chirality":True,"unmatchable_fragments":unmatchable}}
        selected = ordered[offset:offset + limit]
        records = self._radius_records(radius, selected)
        return {"total_compatible": len(compatible), "offset": offset, "limit": limit, "fragments": records}

    def apply(
        self,
        *,
        operation: str,
        smiles: str,
        radius: int,
        fragment_row_id: int,
        second_smiles: str | None = None,
        replace_ids: list[int] | None = None,
        replace_ids_2: list[int] | None = None,
        protected_ids: list[int] | None = None,
        protected_ids_2: list[int] | None = None,
        parameters: dict | None = None,
        max_products: int = 100,
        offset: int = 0,
    ) -> dict:
        self._validate_operation(operation, radius, second_smiles)
        parameters = self._effective_parameters(operation, parameters)
        self._require_agent_site(operation, replace_ids, replace_ids_2)
        if not 1 <= max_products <= 1000 or offset < 0:
            raise ConfigurationError("max_products must be 1..1000 and offset must be non-negative")
        record = self._radius_records(radius, [fragment_row_id])
        if not record:
            raise ConfigurationError(f"fragment row {fragment_row_id} is not a member of {self.fragment_set} at radius {radius}")

        def exact(row_ids, cursor, query_radius):
            return [fragment_row_id] if fragment_row_id in row_ids else []

        output = []
        examined = 0
        truncated = False
        for item in self._generate(
            operation=operation, smiles=smiles, second_smiles=second_smiles, radius=radius,
            replace_ids=replace_ids, replace_ids_2=replace_ids_2, protected_ids=protected_ids,
            protected_ids_2=protected_ids_2, parameters=parameters or {}, filter_func=exact,
        ):
            # return_rxn + return_rxn_freq makes every CReM operation yield [smi, rxn, freq].
            product, reaction, frequency = item
            if examined < offset:
                examined += 1
                continue
            if len(output) == max_products:
                truncated = True
                break
            examined += 1
            output.append({
                "product_smiles": canonical_smiles(product), "reaction": reaction, "frequency": frequency,
                "fragment_row_id": fragment_row_id, "fragment_id": record[0]["fragment_id"],
                "fragment_smiles": record[0]["fragment_smiles"], "radius": radius, "operation": operation,
                "parameters": parameters,
            })
        if not output and examined == 0:
            raise ChemistryError("selected fragment is not compatible with the requested CReM operation/site")
        return {"products": output, "offset": offset, "limit": max_products, "returned": len(output),
                "truncated": truncated, "next_offset": offset + len(output) if truncated else None}

    def apply_path(self, initial_smiles: str, steps: list[dict], source_smiles: dict[str, str] | None = None) -> list[dict]:
        current = canonical_smiles(initial_smiles)
        seen = {current}
        path = []
        for index, raw in enumerate(steps, 1):
            step = dict(raw)
            second = step.get("second_smiles")
            if second is None and step.get("second_source_id"):
                if not source_smiles or step["second_source_id"] not in source_smiles:
                    raise ConfigurationError(f"missing second source molecule for path step {index}")
                second = source_smiles[step["second_source_id"]]
            result = self.apply(
                operation=step["operation"], smiles=current, second_smiles=second, radius=int(step["radius"]),
                fragment_row_id=int(step["fragment_row_id"]), replace_ids=step.get("replace_ids"),
                replace_ids_2=step.get("replace_ids_2"), protected_ids=step.get("protected_ids"),
                protected_ids_2=step.get("protected_ids_2"), parameters=step.get("parameters"),
                max_products=int(step.get("max_products", 100)), offset=int(step.get("product_offset", 0)),
            )
            products = result["products"]
            multiple_possible = len(products) > 1 or result["truncated"] or result["offset"] > 0
            if multiple_possible and "product_index" not in step:
                raise ConfigurationError(f"path step {index} returned multiple products; agent must specify product_index")
            choice = int(step.get("product_index", 0))
            if choice < 0 or choice >= len(products):
                raise ConfigurationError(f"product_index {choice} is invalid at path step {index}")
            selected = dict(products[choice])
            crem_product = selected["product_smiles"]
            current = canonical_smiles(crem_product)
            selected["crem_product_smiles"] = crem_product
            selected["product_smiles"] = current
            mol_from_smiles(current)  # intermediates must be chemically valid, but need not pass hard limits.
            if current in seen:
                raise ChemistryError(f"transient path cycle detected at step {index}")
            seen.add(current)
            path.append({**step, **selected, "enumerated_products": len(products),
                         "products_truncated": result["truncated"], "product_offset": result["offset"],
                         "site": {"replace_ids": step.get("replace_ids"), "replace_ids_2": step.get("replace_ids_2")}})
        return path

    def _radius_records(self, radius: int, row_ids: list[int]) -> list[dict]:
        if not row_ids:
            return []
        set_col = _quote_identifier(self.fragment_set)
        placeholders = ",".join("?" for _ in row_ids)
        with self._connect() as conn:
            rows = conn.execute(
                f"""SELECT r.rowid AS fragment_row_id,r.core_smi_id AS fragment_id,f.core_smi AS fragment_smiles,
                           h.smi AS capped_smiles,e.env,r.core_num_atoms,r.dist2,r.{set_col} AS frequency,
                           f.mw,f.logp,f.rtb,f.tpsa,f.fcsp3
                    FROM radius{radius} r JOIN envs e ON e.env_id=r.env_id
                    JOIN frags f ON f.core_smi_id=r.core_smi_id LEFT JOIN frags_h h ON h.core_smi_h_id=f.core_smi_h_id
                    WHERE r.rowid IN ({placeholders}) AND r.{set_col}>0 ORDER BY r.rowid""", row_ids
            )
            return [dict(x) for x in rows]

    def _generate(self, *, operation: str, smiles: str, radius: int, second_smiles: str | None,
                  replace_ids, replace_ids_2, protected_ids=None, protected_ids_2=None, parameters: dict, filter_func):
        parameters = self._effective_parameters(operation, parameters)
        mol = mol_from_smiles(smiles)
        # JSON represents upstream's native range tuples as arrays.
        for name in ("dist", "ring_size"):
            if isinstance(parameters.get(name), list):
                parameters[name] = tuple(parameters[name])
        for name, value in parameters.items():
            if isinstance(value, dict) and set(value) == {"range"}:
                parameters[name] = tuple(value["range"])
        min_freq = parameters.pop("min_freq", 0)
        common = dict(db_name=str(self.path), radius=radius, min_freq=min_freq, set_names=self.fragment_set,
                      return_rxn=True, return_rxn_freq=True, ncores=1, seed=0xF00D,
                      filter_func=filter_func, **parameters)
        if operation == "mutate":
            return _crem_products(crem.mutate_mol, mol, replace_ids=replace_ids, protected_ids=protected_ids, **common)
        if operation == "grow":
            return _crem_products(crem.grow_mol, mol, replace_ids=replace_ids, protected_ids=protected_ids, **common)
        if operation == "link":
            return _crem_products(crem.link_mols, mol, mol_from_smiles(second_smiles), replace_ids_1=replace_ids,
                                  replace_ids_2=replace_ids_2, protected_ids_1=protected_ids,
                                  protected_ids_2=protected_ids_2, **common)
        return _crem_products(crem.make_cycle, mol, replace_ids=replace_ids, protected_ids=protected_ids, **common)

    def _effective_parameters(self, operation: str, parameters: dict | None) -> dict:
        if parameters is None:
            parameters = {}
        if not isinstance(parameters, dict):
            raise ConfigurationError("CReM parameters must be an object")
        effective = dict(parameters)
        for name, rule in self.fixed_parameters.get(operation, {}).items():
            choices = parameter_choices(name, rule)
            if choices is not None and len(choices) > 1:
                if name not in effective:
                    raise ConfigurationError(f"CReM {operation}.{name}: choose one configured allowed value explicitly")
                if effective[name] not in choices:
                    raise ConfigurationError(f"CReM {operation}.{name} is outside the allowed values for this run")
            else:
                fixed = choices[0] if choices is not None else rule
                if name in effective and effective[name] != fixed:
                    raise ConfigurationError(f"CReM {operation} parameters are fixed for this run: {name}")
                effective[name] = fixed
        if operation == "mutate":
            effective.setdefault("replace_cycles", "partial_exo")
        validate_parameters({operation: effective}, check_defaults=True, allow_choices=False)
        return effective

    def _validate_radius(self, radius: int) -> None:
        validate_radii(radius, radius)
        if not self.radius_min <= radius <= self.radius_max:
            raise ConfigurationError(f"radius must be in {self.radius_min}..{self.radius_max}; no fallback is performed")

    def _validate_operation(self, operation: str, radius: int, second_smiles: str | None) -> None:
        self._validate_radius(radius)
        if operation not in OPERATIONS:
            raise ConfigurationError(f"operation must be one of {OPERATIONS}")
        if operation == "link" and not second_smiles:
            raise ConfigurationError("link requires second_smiles")
        if operation != "link" and second_smiles is not None:
            raise ConfigurationError(f"{operation} does not accept second_smiles")

    @staticmethod
    def _require_agent_site(operation: str, replace_ids, replace_ids_2) -> None:
        if not replace_ids:
            raise ConfigurationError(f"{operation} requires explicit agent-selected replace_ids")
        if operation == "link" and not replace_ids_2:
            raise ConfigurationError("link requires explicit agent-selected replace_ids_2")
