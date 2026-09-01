from __future__ import annotations

import importlib.metadata
import json
import os
import random
import re
import hashlib
import shutil
import shlex
from pathlib import Path
from typing import Any

from rdkit import Chem

from .chemistry import (canonical_smiles, filter_reasons, mol_from_smiles, properties,
                        select_stereoisomer, stereoisomers, validate_final)
from .analysis import analyze_interactions as calculate_interactions
from .config import RunConfig
from .crem_adapter import CReMDatabase
from .docking import EasyDockAdapter, FakeDockingAdapter, dock_pending
from .errors import ConfigurationError, DuplicateMoleculeError, StateError
from .repository import RunRepository, optimization_score
from .schema import connect, migrate
from .util import canonical_json, dependency_provenance, dependency_versions, environment_inventory, file_sha256, git_commit, source_tree_sha256, stable_child_seed, utcnow


def _crem_commit(version: str) -> str:
    match = re.search(r"\+g([0-9a-f]+)", version)
    return match.group(1) if match else "UNKNOWN"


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


def _input_files(config: RunConfig) -> list[tuple[str, Path]]:
    files: list[tuple[str, Path]] = []
    if config.docking_config:
        dock_config = config.docking_config.resolve()
        files.append(("docking_config", dock_config))
        try:
            import yaml
            parsed = yaml.safe_load(dock_config.read_text()) or {}
        except Exception as exc:
            raise ConfigurationError(f"cannot archive docking configuration: {exc}") from exc
        for key in ("protein", "protein_setup", "script_file"):
            value = parsed.get(key)
            if isinstance(value, str):
                path = Path(value)
                path = path if path.is_absolute() else dock_config.parent / path
                if path.is_file():
                    files.append((f"docking_config:{key}", path.resolve()))
                elif key in ("protein", "protein_setup"):
                    raise ConfigurationError(f"docking configuration {key} does not exist: {path}")
                elif key == "script_file":
                    command = shlex.split(value)
                    executable = shutil.which(command[0]) if command else None
                    if executable:
                        files.append(("docking_config:script_executable", Path(executable).resolve()))
    if config.receptor:
        files.append(("receptor", config.receptor.resolve()))
    # Deduplicate roles that resolve to the same path while retaining every role.
    return files


def initialize_run(config: RunConfig, input_seeds: Path | None = None) -> dict:
    config.validate()
    score_direction = _resolve_score_direction(config)
    protonation = _protonation_config(config.protonation)
    input_files = _input_files(config)
    CReMDatabase(config.crem_db, config.crem_set, config.radius_min, config.radius_max)
    if config.output_db.exists() and config.output_db.stat().st_size:
        raise ConfigurationError(f"output DB already exists; use resume_run: {config.output_db}")
    migrate(config.output_db, utcnow())
    master_seed = config.seed if config.seed is not None else random.SystemRandom().randrange(1, 2**31)
    versions = dependency_versions()
    dependencies = {"versions": versions, "direct_urls": dependency_provenance()}
    receptor_hash = file_sha256(config.receptor) if config.receptor else None
    dock_hash = file_sha256(config.docking_config) if config.docking_config else None
    root = Path(__file__).resolve().parents[2]
    with connect(config.output_db) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """INSERT INTO run_metadata(id,run_start,tool_git_commit,tool_source_sha256,crem_git_commit,crem_version,crem_db_path,
               crem_db_sha256,crem_db_schema,crem_set,receptor_sha256,docking_config_sha256,docking_backend,
               docking_score_direction,
               docking_backend_version,protonation_config,agent_model,agent_environment_json,dependency_versions_json,
               random_seed,property_limits_json,radius_min,radius_max,n_seeds,max_successful_dockings,max_dock_batch,
               top_n,min_top_scaffolds,max_ringless_fraction,store_shortlist,ncpu,config_json)
               VALUES (1,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (utcnow(), git_commit(root), source_tree_sha256(root), _crem_commit(versions["crem"] or ""), versions["crem"] or "UNKNOWN",
             str(config.crem_db.resolve()), file_sha256(config.crem_db), 2, config.crem_set, receptor_hash, dock_hash,
             config.docking_backend, score_direction, versions.get("easydock"), canonical_json(protonation),
             config.agent_model, canonical_json({"python": os.sys.version.split()[0], "platform": os.sys.platform}),
             canonical_json(dependencies), master_seed, canonical_json(config.limits.__dict__), config.radius_min,
             config.radius_max, config.n_seeds, config.max_successful_dockings, config.max_dock_batch, config.top_n,
             config.min_top_scaffolds, config.max_ringless_fraction, config.store_shortlist, config.ncpu,
             canonical_json(config.serializable())),
        )
        conn.execute("INSERT OR REPLACE INTO setup(key,content) VALUES ('args',?)", (canonical_json({"protonation": protonation["program"]}),))
        for role, path in input_files:
            conn.execute(
                "INSERT OR REPLACE INTO run_input_files(role,original_path,sha256,content) VALUES (?,?,?,?)",
                (role, str(path), file_sha256(path), path.read_bytes()),
            )
        conn.commit()
    service = AgentService(config.output_db)
    if input_seeds:
        service.add_user_seeds(input_seeds)
    return service.inspect_run_state()


class AgentService:
    def __init__(self, db_path: Path | str):
        self.repo = RunRepository(db_path)
        self.metadata = self.repo.metadata()
        self.crem = CReMDatabase(
            self.metadata["crem_db_path"], self.metadata["crem_set"], self.metadata["radius_min"], self.metadata["radius_max"]
        )

    @property
    def db_path(self) -> Path:
        return self.repo.path

    @classmethod
    def resume(cls, db_path: Path | str, expected: RunConfig | None = None) -> "AgentService":
        migrate(db_path, utcnow())
        service = cls(db_path)
        service._verify_current_inputs()
        if expected:
            expected.validate()
            comparisons = {
                "crem_db_path": str(expected.crem_db.resolve()), "crem_set": expected.crem_set,
                "docking_backend": expected.docking_backend, "max_successful_dockings": expected.max_successful_dockings,
                "max_dock_batch": expected.max_dock_batch, "radius_min": expected.radius_min, "radius_max": expected.radius_max,
            }
            mismatches = {k: (service.metadata[k], v) for k, v in comparisons.items() if service.metadata[k] != v}
            if mismatches:
                raise ConfigurationError(f"restart configuration mismatch: {mismatches}")
            if file_sha256(expected.crem_db) != service.metadata["crem_db_sha256"]:
                raise ConfigurationError("CReM DB hash differs from the initialized run")
            if canonical_json(_protonation_config(expected.protonation)) != service.metadata["protonation_config"]:
                raise ConfigurationError("protonation program/container or container hash differs from the initialized run")
        return service

    def _verify_current_inputs(self) -> None:
        crem_path = Path(self.metadata["crem_db_path"])
        if not crem_path.is_file() or file_sha256(crem_path) != self.metadata["crem_db_sha256"]:
            raise ConfigurationError("CReM DB is missing or its hash differs from the initialized run")
        with connect(self.db_path, readonly=True) as conn:
            archived = [dict(row) for row in conn.execute(
                "SELECT role,original_path,sha256 FROM run_input_files ORDER BY role"
            )]
        for item in archived:
            path = Path(item["original_path"])
            if not path.is_file() or file_sha256(path) != item["sha256"]:
                raise ConfigurationError(f"restart input differs from archived {item['role']}: {path}")
        archived_roles = {item["role"] for item in archived}
        config = json.loads(self.metadata["config_json"])
        for role, key, hash_key in (("docking_config", "docking_config", "docking_config_sha256"),
                                    ("receptor", "receptor", "receptor_sha256")):
            value = config.get(key)
            expected_hash = self.metadata.get(hash_key)
            if role not in archived_roles and value and expected_hash:
                path = Path(value).expanduser().resolve()
                if not path.is_file() or file_sha256(path) != expected_hash:
                    raise ConfigurationError(f"restart {role} is missing or differs from the initialized run")
        protonation = json.loads(self.metadata["protonation_config"] or "{}")
        if protonation.get("kind") == "apptainer_sif":
            path = Path(protonation["program"])
            if not path.is_file() or file_sha256(path) != protonation.get("sha256"):
                raise ConfigurationError("protonation container is missing or changed since initialization")

    def inspect_run_state(self) -> dict:
        with connect(self.db_path, readonly=True) as conn:
            seeds = conn.execute("SELECT COUNT(*) FROM mols WHERE parent_id IS NULL").fetchone()[0]
            docked_seeds = conn.execute("SELECT COUNT(*) FROM mols WHERE parent_id IS NULL AND docking_status='SUCCESS'").fetchone()[0]
            iteration = conn.execute("SELECT * FROM agent_iterations ORDER BY iteration_id DESC LIMIT 1").fetchone()
            snapshot = conn.execute("SELECT * FROM agent_state_snapshots ORDER BY iteration_id DESC LIMIT 1").fetchone()
            failures = conn.execute("SELECT COUNT(*) FROM mols WHERE docking_status='FAILED'").fetchone()[0]
        return {
            "seeds": seeds, "successfully_docked_seeds": docked_seeds, "budget": self.repo.budget_status(),
            "latest_iteration": dict(iteration) if iteration else None,
            "latest_state_snapshot": dict(snapshot) if snapshot else None,
            "known_molecules": len(self.repo.known_smiles()), "docking_failures": failures,
            "top_status": self.top_status(), "stopped": self.metadata["final_stop_reason"] is not None,
        }

    def add_user_seeds(self, path: Path) -> list[str]:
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
        inserted = []
        for smi, props, source in unique:
            rank = self._seed_count() + 1
            mol_id = f"seed-{rank:02d}"
            self.repo.insert_seed(mol_id=mol_id, smiles=smi, props=props, rank=rank, provenance="USER_INPUT",
                                  rationale=f"User-provided seed from {source}", metrics={"input_sha256": file_sha256(path)})
            inserted.append(mol_id)
        return inserted

    def select_crem_seeds(self, selections: list[dict]) -> list[str]:
        remaining = self.metadata["n_seeds"] - self._seed_count()
        if len(selections) != remaining:
            raise ConfigurationError(f"exactly {remaining} autonomous CReM seed selections are required")
        inserted = []
        for selection in selections:
            fragment_id = int(selection["fragment_id"])
            fragment = self.crem.inspect_fragment(fragment_id)
            if not any(fragment["memberships"][str(radius)]
                       for radius in range(self.metadata["radius_min"], self.metadata["radius_max"] + 1)):
                raise ConfigurationError(f"fragment {fragment_id} does not belong to selected set")
            smi, props = validate_final(
                select_stereoisomer(fragment["capped_smiles"], selection.get("stereoisomer_smiles")),
                self._limits(),
            )
            rank = self._seed_count() + 1
            mol_id = f"seed-{rank:02d}"
            self.repo.insert_seed(
                mol_id=mol_id, smiles=smi, props=props, rank=rank, provenance="AGENT_CREM_SELECTION",
                rationale=selection["rationale"], metrics=selection.get("metrics", {}), source_fragment_id=fragment_id,
                source_fragment_smiles=fragment["core_smi"], fragment_set=self.metadata["crem_set"],
            )
            inserted.append(mol_id)
        return inserted

    def start_iteration(self, observation: str | None = None) -> dict:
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

    def apply_path(self, steps: list[dict], primary_parent_id: str | None = None,
                   source_mol_ids: list[str] | None = None, candidate_token: str | None = None) -> dict:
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
        with connect(self.db_path) as conn:
            conn.execute(
                """INSERT INTO agent_candidate_tokens(token,primary_parent_mol_id,source_mol_ids_json,
                   requested_steps_json,replayed_path_json,final_transient_smiles,created_at)
                   VALUES (?,?,?,?,?,?,?) ON CONFLICT(token) DO NOTHING""",
                (token, primary_parent_id, canonical_json(source_ids), canonical_json(complete_steps),
                 canonical_json(complete_path), final_smi, utcnow()),
            )
        return {"candidate_token": token, "final_smiles": final_smi, "properties": props.to_dict(),
                "filter_reasons": reasons, "eligible_for_docking": not reasons, "path": complete_path,
                "stereoisomers": stereoisomers(final_smi),
                "source_mol_ids": source_ids,
                "executed_transformation_steps": len(steps),
                "enumerated_products": sum(x.get("enumerated_products", 0) for x in extension)}

    def submit_for_docking(self, *, iteration: int, hypothesis_id: int | None, candidate_token: str,
                           rationale: str, expected_effect: str,
                           stereoisomer_smiles: str | None = None) -> str:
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
        smi, _ = validate_final(select_stereoisomer(replayed, stereoisomer_smiles), self._limits())
        seed = stable_child_seed(self.metadata["random_seed"], iteration, smi, len(path))
        try:
            return self.repo._insert_candidate_action(
                iteration=iteration, hypothesis_id=hypothesis_id, primary_parent_id=primary_parent_id,
                source_mol_ids=source_mol_ids, final_smiles=smi, path=path,
                rationale=rationale, expected_effect=expected_effect, deterministic_seed=seed,
                candidate_token=candidate_token,
            )
        except DuplicateMoleculeError:
            self.repo.record_rejection(iteration, "DUPLICATE", {"candidate_token": candidate_token}, smi, hypothesis_id)
            raise

    def dock_seeds(self, fake: bool = False, failures: set[str] | None = None) -> dict:
        if self._seed_count() != self.metadata["n_seeds"]:
            raise StateError("all seeds must be selected before initial docking")
        adapter = FakeDockingAdapter(failures=failures) if fake else self._real_docking_adapter()
        return dock_pending(self.repo, 0, self.metadata["ncpu"], self.metadata["docking_backend"], adapter)

    def dock_pending(self, iteration: int, fake: bool = False, failures: set[str] | None = None) -> dict:
        if fake:
            adapter = FakeDockingAdapter(failures=failures)
        else:
            adapter = self._real_docking_adapter()
        return dock_pending(self.repo, iteration, self.metadata["ncpu"], self.metadata["docking_backend"], adapter)

    def _real_docking_adapter(self) -> EasyDockAdapter:
        with connect(self.db_path, readonly=True) as conn:
            row = conn.execute("SELECT original_path FROM run_input_files WHERE role='docking_config'").fetchone()
        if row is None:
            raise ConfigurationError("real docking requires an archived docking_config")
        protonation = json.loads(self.metadata["protonation_config"])["program"]
        return EasyDockAdapter(self.metadata["docking_backend"], Path(row[0]), protonation)

    def record_shortlist(self, iteration: int, candidates: list[dict]) -> int:
        maximum = self.metadata["store_shortlist"]
        if maximum == 0:
            return 0
        if len(candidates) > maximum:
            raise ConfigurationError(f"shortlist exceeds configured maximum {maximum}")
        with connect(self.db_path) as conn:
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
            conn.execute("UPDATE agent_iterations SET number_shortlisted=? WHERE iteration_id=?", (len(candidates), iteration))
        return len(candidates)

    def record_environment_snapshot(self, rationale: str, iteration: int | None = None) -> dict:
        if not rationale.strip():
            raise ConfigurationError("an installation/environment-change rationale is required")
        packages = environment_inventory()
        with connect(self.db_path) as conn:
            cur = conn.execute(
                """INSERT INTO agent_environment_snapshots(iteration_id,rationale,packages_json,created_at)
                   VALUES (?,?,?,?)""",
                (iteration, rationale, canonical_json(packages), utcnow()),
            )
            snapshot_id = int(cur.lastrowid)
        return {"environment_snapshot_id": snapshot_id, "package_count": len(packages), "rationale": rationale}

    def add_iteration_statistics(self, iteration: int, **increments: int) -> None:
        allowed = {
            "number_transformation_steps", "number_generated_candidates", "number_chemically_valid",
            "number_physchem_failed", "duplicate_count"
        }
        if not increments or set(increments) - allowed or any(not isinstance(v, int) or v < 0 for v in increments.values()):
            raise ConfigurationError("iteration statistic increments must be non-negative integers for known counters")
        assignments = ",".join(f"{name}={name}+?" for name in increments)
        with connect(self.db_path) as conn:
            self.repo._require_open_iteration(conn, iteration)
            changed = conn.execute(
                f"UPDATE agent_iterations SET {assignments} WHERE iteration_id=?",
                (*increments.values(), iteration),
            ).rowcount
            if not changed:
                raise StateError(f"unknown iteration: {iteration}")

    def analyze_interactions(self, mol_id: str, receptor: Path, interactions="all", iteration: int | None = None) -> dict:
        result = calculate_interactions(self.repo, mol_id, receptor, interactions)
        with connect(self.db_path) as conn:
            cur = conn.execute(
                """INSERT INTO agent_analyses(iteration_id,mol_id,analysis_type,parameters_json,result_json,created_at)
                   VALUES (?,?,'PROLIF',?,?,?)""",
                (iteration, mol_id, canonical_json({"receptor": str(receptor), "interactions": interactions}),
                 canonical_json(result), utcnow()),
            )
            result["analysis_id"] = int(cur.lastrowid)
        return result

    def finish_iteration(self, iteration: int, *, observation: str, conclusion: str, ranking_method: dict | None, state: dict) -> dict:
        if self.repo.pending(iteration):
            raise StateError("cannot finish an iteration while docking rows are PENDING")
        top = self.top_status()
        with connect(self.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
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
        if reason == "BUDGET_EXHAUSTED" and self.repo.budget_status()["remaining"] != 0:
            raise StateError("BUDGET_EXHAUSTED is invalid while successful-docking budget remains")
        summary = self.summary()
        with connect(self.db_path) as conn:
            conn.execute(
                """UPDATE run_metadata SET run_end=?,final_stop_reason=?,final_success_count=?,final_best_score=?,
                   final_diversity_json=? WHERE id=1""",
                (utcnow(), reason, summary["successfully_docked_generated_molecules"], summary["best_optimization_score"],
                 canonical_json({**summary["top_status"], "detail": detail})),
            )
        self.metadata = self.repo.metadata()
        return {**summary, "stop_reason": reason, "detail": detail}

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
        return {
            "seed_molecules": seed_count, "successfully_docked_seeds": seed_success,
            "generated_molecules_submitted": submitted, "generated_docking_failures": failed,
            "successfully_docked_generated_molecules": success,
            "best_raw_docking_score": best[0]["docking_score"] if best else None,
            "best_optimization_score": best[0]["optimization_score"] if best else None,
            "top_status": top, "total_iterations": iterations,
        }

    def _limits(self):
        from .config import PropertyLimits
        return PropertyLimits(**json.loads(self.metadata["property_limits_json"]))

    def _seed_count(self) -> int:
        with connect(self.db_path, readonly=True) as conn:
            return int(conn.execute("SELECT COUNT(*) FROM agent_seed_selection").fetchone()[0])
