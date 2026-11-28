from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any, Iterable

from .chemistry import MolecularProperties, canonical_smiles, has_unassigned_stereo, validate_final
from .config import PropertyLimits
from .errors import (
    BudgetError, ChemistryError, ConfigurationError, DuplicateMoleculeError,
    InvalidArgumentsError, StateError,
)
from .schema import connect
from .search_strategy import (PHASES, normalize_search_strategy, scheduled_boundary,
                              scheduled_phase, validate_phase_decision)
from .util import canonical_json, utcnow


def _dict(row: sqlite3.Row | None) -> dict | None:
    return dict(row) if row is not None else None


def _seed_batch_insert_stage(_rank: int) -> None:
    """Fault-injection seam for atomic seed-batch tests."""


REJECTION_REASONS = (
    "DUPLICATE",
    "PHYSICOCHEM_FILTER",
    "INVALID_STRUCTURE",
    "CREM_OPERATION_FAILED",
    "NO_COMPATIBLE_FRAGMENT",
    "NOT_SELECTED",
    "OTHER",
)


_MOLECULE_SUMMARY_COLUMNS = """
    id, stereo_id, smi, iteration, parent_id, parent_original_id,
    docking_score, dock_time, time, mw, rtb, logp, tpsa, qed, scaffold,
    fcsp3_bm, docking_status, docking_error, pose_available, pose_error,
    CASE WHEN raw_block IS NOT NULL AND raw_block != '' THEN 1 ELSE 0 END AS raw_pose_available,
    CASE WHEN mol_block IS NOT NULL AND mol_block != '' THEN 1 ELSE 0 END AS mol_block_available
"""

_ACTION_SUMMARY_COLUMNS = """
    action_id, iteration_id, hypothesis_id, primary_parent_mol_id, source_mol_ids_json,
    operation_summary, final_candidate_smiles, expected_effect, docking_outcome, score_change
"""


_GENERATED_SUCCESS = "parent_id IS NOT NULL AND docking_status='SUCCESS' AND docking_score IS NOT NULL"


def validate_rejection_reason(reason: object) -> str:
    if not isinstance(reason, str) or reason not in REJECTION_REASONS:
        raise InvalidArgumentsError(
            f"reason must be one of {', '.join(REJECTION_REASONS)}"
        )
    return reason


class RunRepository:
    def __init__(self, path: Path | str):
        self.path = Path(path)

    def metadata(self) -> dict:
        with connect(self.path, readonly=True) as conn:
            row = conn.execute("SELECT * FROM run_metadata WHERE id=1").fetchone()
            if row is None:
                raise StateError("run metadata is missing")
            return dict(row)

    @staticmethod
    def _require_active_run(conn: sqlite3.Connection) -> None:
        row = conn.execute("SELECT final_stop_reason FROM run_metadata WHERE id=1").fetchone()
        if row is None:
            raise StateError("run metadata is missing")
        if row[0] is not None:
            raise StateError(f"run is stopped ({row[0]}); optimization state is immutable")

    def require_active_run(self) -> None:
        with connect(self.path, readonly=True) as conn:
            self._require_active_run(conn)

    def known_smiles(self) -> set[str]:
        with connect(self.path, readonly=True) as conn:
            return {row[0] for row in conn.execute("SELECT smi FROM mols")}

    def generated_success_count(self, conn: sqlite3.Connection | None = None) -> int:
        own = conn is None
        conn = conn or connect(self.path, readonly=True)
        try:
            return int(conn.execute(
                f"SELECT COUNT(*) FROM mols WHERE {_GENERATED_SUCCESS}"
            ).fetchone()[0])
        finally:
            if own:
                conn.close()

    def budget_status(self) -> dict:
        md = self.metadata()
        success = self.generated_success_count()
        remaining = max(md["max_successful_dockings"] - success, 0)
        return {
            "successful_generated_dockings": success,
            "maximum": md["max_successful_dockings"],
            "remaining": remaining,
            "allowed_batch": min(md["max_dock_batch"], remaining),
        }

    def insert_seed(
        self,
        *,
        mol_id: str,
        smiles: str,
        props: MolecularProperties,
        rank: int,
        provenance: str,
        rationale: str,
        metrics: dict,
        source_fragment_id: int | None = None,
        source_fragment_smiles: str | None = None,
        fragment_set: str | None = None,
    ) -> None:
        smi = canonical_smiles(smiles)
        now = utcnow()
        with connect(self.path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._require_active_run(conn)
            if conn.execute("SELECT 1 FROM mols WHERE smi=?", (smi,)).fetchone():
                raise DuplicateMoleculeError(smi)
            conn.execute(
                """INSERT INTO mols(id,stereo_id,smi_input,smi,iteration,parent_id,mw,rtb,logp,tpsa,qed,scaffold,fcsp3_bm,docking_status,time)
                   VALUES (?,0,?,?,0,NULL,?,?,?,?,?,?,?,'PENDING',?)""",
                (mol_id, smi, smi, props.mw, props.rtb, props.logp, props.tpsa, props.qed, props.scaffold, props.fcsp3_bm, now),
            )
            # CReM-opt sets the seed lineage root to the seed's own ID after insertion.
            conn.execute("UPDATE mols SET parent_original_id=id WHERE id=?", (mol_id,))
            conn.execute(
                """INSERT INTO agent_seed_selection(selection_rank,mol_id,provenance,source_fragment_id,fragment_set,
                   source_fragment_smiles,selection_rationale,metrics_json,created_at) VALUES (?,?,?,?,?,?,?,?,?)""",
                (rank, mol_id, provenance, source_fragment_id, fragment_set, source_fragment_smiles, rationale, canonical_json(metrics), now),
            )
            conn.commit()

    def insert_seed_batch(self, seeds: list[dict], *, expected_existing_count: int) -> list[str]:
        """Insert a validated seed batch atomically, assigning contiguous ranks and IDs."""
        with connect(self.path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._require_active_run(conn)
            existing_count = int(conn.execute(
                "SELECT COUNT(*) FROM mols WHERE parent_id IS NULL"
            ).fetchone()[0])
            if existing_count != expected_existing_count:
                raise StateError("seed selection changed during validation; retry the complete request")
            configured_count = int(conn.execute(
                "SELECT n_seeds FROM run_metadata WHERE id=1"
            ).fetchone()[0])
            if existing_count + len(seeds) > configured_count:
                raise StateError("seed batch would exceed the configured seed count")
            inserted = []
            for offset, seed in enumerate(seeds, 1):
                rank = existing_count + offset
                mol_id = f"seed-{rank:02d}"
                smi = canonical_smiles(seed["smiles"])
                if conn.execute("SELECT 1 FROM mols WHERE smi=?", (smi,)).fetchone():
                    raise DuplicateMoleculeError(smi)
                now = utcnow()
                props = seed["props"]
                conn.execute(
                    """INSERT INTO mols(id,stereo_id,smi_input,smi,iteration,parent_id,mw,rtb,logp,tpsa,qed,scaffold,fcsp3_bm,docking_status,time)
                       VALUES (?,0,?,?,0,NULL,?,?,?,?,?,?,?,'PENDING',?)""",
                    (mol_id, smi, smi, props.mw, props.rtb, props.logp, props.tpsa,
                     props.qed, props.scaffold, props.fcsp3_bm, now),
                )
                conn.execute("UPDATE mols SET parent_original_id=id WHERE id=?", (mol_id,))
                pose = seed.get("initial_pose")
                if pose is not None:
                    conn.execute(
                        """UPDATE mols SET mol_block=?,pose_available=1,docking_score=?,docking_status='SUCCESS',
                           smi_input=COALESCE(?,smi_input),smi_protonated=?
                           WHERE id=?""",
                        (pose["mol_block"], pose["docking_score"], pose.get("input_pose_smiles"),
                         pose.get("input_pose_smiles"), mol_id),
                    )
                conn.execute(
                    """INSERT INTO agent_seed_selection(selection_rank,mol_id,provenance,source_fragment_id,fragment_set,
                       source_fragment_smiles,selection_rationale,metrics_json,created_at) VALUES (?,?,?,?,?,?,?,?,?)""",
                    (rank, mol_id, seed["provenance"], seed.get("source_fragment_id"),
                     seed.get("fragment_set"), seed.get("source_fragment_smiles"), seed["rationale"],
                     canonical_json(seed.get("metrics", {})), now),
                )
                inserted.append(mol_id)
                _seed_batch_insert_stage(rank)
            conn.commit()
            return inserted

    def iteration_phase_decision(self, iteration_id: int, conn: sqlite3.Connection | None = None) -> dict | None:
        if conn is None:
            with connect(self.path, readonly=True) as reader:
                reader.execute("BEGIN")
                return self.iteration_phase_decision(iteration_id, reader)
        metadata = conn.execute("SELECT config_json FROM run_metadata WHERE id=1").fetchone()
        strategy = normalize_search_strategy(json.loads(metadata[0]).get("search_strategy"))
        if strategy["mode"] == "original":
            return None
        return self._iteration_phase_decision(conn, iteration_id)

    @staticmethod
    def _iteration_phase_decision(conn: sqlite3.Connection, iteration_id: int) -> dict | None:
        row = conn.execute(
            """SELECT i.iteration_id, i.start_time, i.success_count_before, i.remaining_budget,
                      d.phase, d.previous_phase, d.reason, d.evidence_json
               FROM agent_iterations i LEFT JOIN agent_iteration_phase_decisions d USING (iteration_id)
               WHERE i.iteration_id=?""",
            (iteration_id,),
        ).fetchone()
        if row is None:
            return None
        if row["phase"] is None:
            raise StateError("tracked optimization iteration is missing its phase decision")
        decision = dict(row)
        decision["changed"] = decision["previous_phase"] not in (None, decision["phase"])
        decision["evidence"] = json.loads(decision.pop("evidence_json"))
        return decision

    def search_phase_status(self, conn: sqlite3.Connection | None = None) -> dict | None:
        if conn is None:
            with connect(self.path, readonly=True) as reader:
                reader.execute("BEGIN")
                return self.search_phase_status(reader)
        metadata = conn.execute(
            "SELECT config_json,max_successful_dockings,final_stop_reason FROM run_metadata WHERE id=1"
        ).fetchone()
        strategy = normalize_search_strategy(json.loads(metadata["config_json"]).get("search_strategy"))
        if strategy["mode"] == "original":
            return None
        maximum = metadata["max_successful_dockings"]
        boundary = scheduled_boundary(strategy, maximum)
        successful = self.generated_success_count(conn)
        remaining = max(maximum - successful, 0)
        latest_id = open_id = boundary_reached_id = crossing_id = None
        realized = dict.fromkeys(PHASES, 0)
        for row in conn.execute(
            f"""WITH outcomes AS (
                    SELECT iteration, COUNT(*) AS successful FROM mols
                    WHERE {_GENERATED_SUCCESS} GROUP BY iteration
                )
                SELECT i.iteration_id,i.status,i.success_count_before,d.phase,
                       COALESCE(o.successful, 0) AS successful
                FROM agent_iterations i
                LEFT JOIN agent_iteration_phase_decisions d USING(iteration_id)
                LEFT JOIN outcomes o ON o.iteration=i.iteration_id
                ORDER BY i.iteration_id"""
        ):
            latest_id = row["iteration_id"]
            if row["phase"] is None:
                raise StateError("tracked optimization iteration is missing its phase decision")
            if row["status"] not in ("COMPLETE", "FAILED", "ABORTED"):
                open_id = latest_id
            realized[row["phase"]] += row["successful"]
            if boundary is not None and row["phase"] == "EXPLORATION":
                before = row["success_count_before"]
                after = before + row["successful"]
                if before < boundary <= after and boundary_reached_id is None:
                    boundary_reached_id = latest_id
                if before < boundary < after and crossing_id is None:
                    crossing_id = latest_id
        latest = self._iteration_phase_decision(conn, latest_id) if latest_id is not None else None
        active = latest if open_id == latest_id else None
        if open_id is not None and open_id != latest_id:
            active = self._iteration_phase_decision(conn, open_id)
        return {
            "active_iteration_id": open_id,
            "active_phase": active["phase"] if active else None,
            "active_decision": active,
            "latest_decision": latest,
            "recommended_next_phase": scheduled_phase(boundary, successful)
            if boundary is not None and remaining and metadata["final_stop_reason"] is None else None,
            "successful_generated_dockings": successful,
            "remaining_budget": remaining,
            "requested_exploration_fraction": strategy.get("exploration_fraction"),
            "scheduled_boundary": boundary,
            "realized_successful_dockings": realized,
            "unattributed_successful_dockings": successful - sum(realized.values()),
            "boundary_reached_iteration_id": boundary_reached_id,
            "boundary_crossing_iteration_id": crossing_id,
            "exploration_overshoot": max(realized["EXPLORATION"] - boundary, 0) if boundary is not None else None,
        }

    def start_iteration(self, observation: str | None = None, phase_decision: dict | None = None) -> dict:
        with connect(self.path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._require_active_run(conn)
            if conn.execute("SELECT 1 FROM agent_iterations WHERE status NOT IN ('COMPLETE','FAILED','ABORTED')").fetchone():
                raise StateError("an incomplete iteration already exists; resume it")
            md = dict(conn.execute("SELECT * FROM run_metadata WHERE id=1").fetchone())
            count = self.generated_success_count(conn)
            iteration = int(conn.execute("SELECT COALESCE(MAX(iteration_id),0)+1 FROM agent_iterations").fetchone()[0])
            strategy = normalize_search_strategy(json.loads(md["config_json"]).get("search_strategy"))
            decision = None
            if strategy["mode"] != "original":
                decision = validate_phase_decision(phase_decision)
                boundary = scheduled_boundary(strategy, md["max_successful_dockings"])
                if boundary is not None:
                    phase = scheduled_phase(boundary, count)
                    if decision["phase"] is not None and decision["phase"] != phase:
                        raise InvalidArgumentsError("phase_decision.phase conflicts with the scheduled phase")
                    decision["phase"] = phase
                elif decision["phase"] is None:
                    raise InvalidArgumentsError("auto mode requires phase_decision.phase")
                previous = self._iteration_phase_decision(conn, iteration - 1)
            elif phase_decision is not None:
                raise InvalidArgumentsError("phase_decision applies only to auto or scheduled mode")
            best = self._best_raw_docking_score(conn, md["docking_score_direction"])
            conn.execute(
                """INSERT INTO agent_iterations(iteration_id,status,start_time,success_count_before,remaining_budget,
                   best_score_before,observation_summary) VALUES (?,'STARTED',?,?,?,?,?)""",
                (iteration, utcnow(), count, max(md["max_successful_dockings"] - count, 0), best, observation),
            )
            result = dict(conn.execute("SELECT * FROM agent_iterations WHERE iteration_id=?", (iteration,)).fetchone())
            if decision is not None:
                conn.execute(
                    """INSERT INTO agent_iteration_phase_decisions
                       (iteration_id,phase,previous_phase,reason,evidence_json) VALUES (?,?,?,?,?)""",
                    (iteration, decision["phase"], previous["phase"] if previous else None,
                     decision["reason"], canonical_json(decision["evidence"])),
                )
                result["phase_decision"] = self._iteration_phase_decision(conn, iteration)
            conn.commit()
            return result

    @staticmethod
    def _require_open_iteration(conn: sqlite3.Connection, iteration: int) -> str:
        row = conn.execute("SELECT status FROM agent_iterations WHERE iteration_id=?", (iteration,)).fetchone()
        if row is None or row[0] in ("COMPLETE", "FAILED", "ABORTED"):
            raise StateError(f"iteration {iteration} is unknown or already complete")
        return row[0]

    def set_iteration_status(self, iteration: int, status: str) -> None:
        allowed = {"STARTED", "GENERATING", "DOCKING", "ANALYZED", "COMPLETE", "FAILED"}
        if status not in allowed:
            raise StateError(f"invalid iteration status: {status}")
        with connect(self.path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._require_active_run(conn)
            changed = conn.execute("UPDATE agent_iterations SET status=? WHERE iteration_id=?", (status, iteration)).rowcount
            if not changed:
                raise StateError(f"unknown iteration: {iteration}")

    def record_hypothesis(self, iteration: int, hypothesis: str, expected: str, references: dict | list) -> int:
        with connect(self.path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._require_active_run(conn)
            self._require_open_iteration(conn, iteration)
            cur = conn.execute(
                "INSERT INTO agent_hypotheses(iteration_id,hypothesis,expected_effect,references_json,created_at) VALUES (?,?,?,?,?)",
                (iteration, hypothesis, expected, canonical_json(references), utcnow()),
            )
            return int(cur.lastrowid)

    def conclude_hypothesis(self, hypothesis_id: int, status: str, conclusion: str) -> None:
        if status not in {"SUPPORTED", "REFUTED", "INCONCLUSIVE", "ABANDONED"}:
            raise StateError("invalid hypothesis conclusion status")
        with connect(self.path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._require_active_run(conn)
            changed = conn.execute(
                "UPDATE agent_hypotheses SET status=?,conclusion=? WHERE hypothesis_id=?",
                (status, conclusion, hypothesis_id),
            ).rowcount
            if not changed:
                raise StateError(f"unknown hypothesis: {hypothesis_id}")

    def _insert_candidate_action(
        self,
        *,
        iteration: int,
        hypothesis_id: int | None,
        primary_parent_id: str,
        source_mol_ids: list[str],
        final_smiles: str,
        path: list[dict],
        rationale: str,
        expected_effect: str,
        deterministic_seed: int,
        candidate_token: str,
    ) -> str:
        smi = canonical_smiles(final_smiles)
        with connect(self.path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._require_active_run(conn)
            it = conn.execute("SELECT status FROM agent_iterations WHERE iteration_id=?", (iteration,)).fetchone()
            if it is None or it[0] not in ("STARTED", "GENERATING"):
                raise StateError("candidate submission requires a STARTED/GENERATING iteration")
            if hypothesis_id is not None and conn.execute(
                "SELECT 1 FROM agent_hypotheses WHERE hypothesis_id=? AND iteration_id=?",
                (hypothesis_id, iteration),
            ).fetchone() is None:
                raise StateError("hypothesis does not belong to the candidate iteration")
            token_row = conn.execute(
                """SELECT iteration_id,primary_parent_mol_id,source_mol_ids_json,replayed_path_json,
                          candidate_smiles FROM agent_candidate_tokens
                   WHERE token=? AND status='READY'""",
                (candidate_token,),
            ).fetchone()
            if token_row is None:
                raise StateError("candidate insertion requires a valid READY server token")
            if int(token_row["iteration_id"]) != iteration:
                raise StateError("candidate token iteration mismatch")
            if token_row["primary_parent_mol_id"] != primary_parent_id:
                raise StateError("candidate token primary parent mismatch")
            if token_row["source_mol_ids_json"] != canonical_json(source_mol_ids):
                raise StateError("candidate token source molecule mismatch")
            if token_row["replayed_path_json"] != canonical_json(path):
                raise StateError("candidate token transformation path mismatch")
            stored_path = json.loads(token_row["replayed_path_json"])
            if not stored_path or "product_smiles" not in stored_path[-1]:
                raise StateError("candidate token has no terminal CReM product")
            if canonical_smiles(stored_path[-1]["product_smiles"]) != canonical_smiles(
                token_row["candidate_smiles"]
            ):
                raise StateError("candidate token path and assigned molecule disagree")
            token_final = canonical_smiles(token_row["candidate_smiles"])
            if token_final != smi:
                raise StateError("candidate token final molecule mismatch")
            if has_unassigned_stereo(token_final):
                raise StateError("candidate token has unassigned stereochemistry")
            md = dict(conn.execute("SELECT * FROM run_metadata WHERE id=1").fetchone())
            smi, props = validate_final(
                token_final,
                PropertyLimits(**json.loads(md["property_limits_json"])),
            )
            selected = conn.execute("SELECT COUNT(*) FROM mols WHERE iteration=? AND parent_id IS NOT NULL", (iteration,)).fetchone()[0]
            remaining = md["max_successful_dockings"] - self.generated_success_count(conn)
            allowed = min(md["max_dock_batch"], remaining)
            if selected >= allowed:
                raise BudgetError(f"iteration docking batch limit reached ({allowed})")
            if conn.execute("SELECT 1 FROM mols WHERE smi=?", (smi,)).fetchone():
                raise DuplicateMoleculeError(smi)
            parent = conn.execute("SELECT parent_original_id FROM mols WHERE id=? AND docking_status='SUCCESS'", (primary_parent_id,)).fetchone()
            if parent is None:
                raise StateError("primary parent must be a successfully docked persisted molecule")
            for source in source_mol_ids:
                if conn.execute("SELECT 1 FROM mols WHERE id=?", (source,)).fetchone() is None:
                    raise StateError(f"unknown persisted source molecule: {source}")
            mol_id = f"{iteration:03d}-{selected + 1:06d}-00"
            now = utcnow()
            conn.execute(
                """INSERT INTO mols(id,stereo_id,smi_input,smi,iteration,parent_id,parent_original_id,mw,rtb,logp,tpsa,
                   qed,scaffold,fcsp3_bm,docking_status,time) VALUES (?,0,?,?,?,?,?,?,?,?,?,?,?,?,'PENDING',?)""",
                (mol_id, smi, smi, iteration, primary_parent_id, parent[0], props.mw, props.rtb, props.logp, props.tpsa,
                 props.qed, props.scaffold, props.fcsp3_bm, now),
            )
            operations = [step["operation"] for step in path]
            conn.execute(
                """INSERT INTO agent_actions(iteration_id,hypothesis_id,primary_parent_mol_id,source_mol_ids_json,
                   final_mol_id,operation_summary,transformation_path_json,selected_sites_json,radii_json,atom_ids_json,
                   fragment_ids_json,fragment_smiles_json,fragment_set,frequencies_json,crem_parameters_json,
                   transient_smiles_json,final_candidate_smiles,agent_rationale,expected_effect,deterministic_seed,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (iteration, hypothesis_id, primary_parent_id, canonical_json(source_mol_ids), mol_id, " -> ".join(operations),
                 canonical_json(path), canonical_json([s.get("site") for s in path]), canonical_json([s.get("radius") for s in path]),
                 canonical_json([{"replace_ids": s.get("replace_ids"), "protected_ids": s.get("protected_ids")} for s in path]),
                 canonical_json([s.get("fragment_id") for s in path]), canonical_json([s.get("fragment_smiles") for s in path]),
                 md["crem_set"], canonical_json([s.get("frequency") for s in path]), canonical_json([s.get("parameters", {}) for s in path]),
                 canonical_json([s.get("product_smiles") for s in path[:-1]]), smi, rationale, expected_effect, deterministic_seed, now),
            )
            conn.execute("UPDATE agent_iterations SET status='GENERATING',number_selected=number_selected+1 WHERE iteration_id=?", (iteration,))
            changed = conn.execute(
                """UPDATE agent_candidate_tokens
                   SET status='SUBMITTED',submitted_at=?,final_mol_id=?
                   WHERE token=? AND status='READY'""",
                (now, mol_id, candidate_token),
            ).rowcount
            if not changed:
                raise StateError("candidate token was already consumed")
            conn.commit()
            return mol_id

    def reject_candidate_token(
        self, *, candidate_token: str, reason: str, details: dict,
        hypothesis_id: int | None = None, event_key: str | None = None,
    ) -> dict:
        validate_rejection_reason(reason)
        with connect(self.path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._require_active_run(conn)
            token = conn.execute(
                """SELECT iteration_id,candidate_smiles,replayed_path_json,status,rejection_id
                   FROM agent_candidate_tokens WHERE token=?""",
                (candidate_token,),
            ).fetchone()
            if token is None:
                raise StateError("unknown candidate token")
            if token["status"] == "SUBMITTED":
                raise StateError("submitted candidate token cannot be rejected")
            iteration = int(token["iteration_id"])
            path = json.loads(token["replayed_path_json"])
            if token["status"] == "REJECTED":
                existing = conn.execute(
                    """SELECT reason,details_json,event_context_json FROM agent_rejections
                       WHERE rejection_id=?""",
                    (token["rejection_id"],),
                ).fetchone()
                context = json.loads(existing["event_context_json"]) if existing else {}
                if (existing is None or existing["reason"] != reason
                        or existing["details_json"] != canonical_json(details)
                        or context.get("event_key") != event_key
                        or context.get("hypothesis_id") != hypothesis_id):
                    raise StateError("candidate token was already rejected with different details")
                return {"status": "rejected", "rejection_id": int(token["rejection_id"])}
            rejection_id = self._record_rejection_event(
                conn, iteration, reason, details, token["candidate_smiles"],
                hypothesis_id, candidate_token, event_key, path,
                event_kind="TOKEN_REJECTION",
            )
            now = utcnow()
            changed = conn.execute(
                """UPDATE agent_candidate_tokens
                   SET status='REJECTED',rejected_at=?,rejection_id=?
                   WHERE token=? AND status='READY'""",
                (now, rejection_id, candidate_token),
            ).rowcount
            if not changed:
                raise StateError("candidate token is no longer ready")
            self._reconcile_iteration_rejection_counts(conn, iteration)
            return {"status": "rejected", "rejection_id": rejection_id}

    @staticmethod
    def _rejection_counts(conn: sqlite3.Connection, iteration: int) -> dict[str, int]:
        row = conn.execute(
            """SELECT
               COALESCE(SUM(CASE WHEN reason='DUPLICATE' THEN 1 ELSE 0 END),0),
               COALESCE(SUM(CASE WHEN reason='PHYSICOCHEM_FILTER' THEN 1 ELSE 0 END),0)
               FROM agent_rejections WHERE iteration_id=?""",
            (iteration,),
        ).fetchone()
        return {"duplicate": int(row[0]), "physchem": int(row[1])}

    @classmethod
    def _reconcile_iteration_rejection_counts(cls, conn: sqlite3.Connection, iteration: int) -> dict[str, int]:
        counts = cls._rejection_counts(conn, iteration)
        conn.execute(
            "UPDATE agent_iterations SET duplicate_count=?,number_physchem_failed=? WHERE iteration_id=?",
            (counts["duplicate"], counts["physchem"], iteration),
        )
        return counts

    def _record_rejection_event(
        self,
        conn: sqlite3.Connection,
        iteration: int,
        reason: str,
        details: dict,
        smiles: str | None = None,
        hypothesis_id: int | None = None,
        candidate_token: str | None = None,
        event_key: str | None = None,
        path: list[dict] | None = None,
        event_kind: str = "RECORD",
    ) -> int:
        if event_key is not None and (
            not isinstance(event_key, str) or not event_key.strip() or len(event_key) > 256
        ):
            raise StateError("event_key must be a non-empty string of at most 256 characters")
        if candidate_token is not None and (not isinstance(candidate_token, str) or not candidate_token):
            raise StateError("candidate_token must be a non-empty string")
        if path is not None and not isinstance(path, list):
            raise StateError("rejection path must be a list")
        candidate = smiles
        if smiles is not None and reason != "INVALID_STRUCTURE":
            candidate = canonical_smiles(smiles)
        path_json = canonical_json(path) if path is not None else None
        if candidate_token is not None:
            identity = {"kind": "candidate_token", "value": candidate_token}
        elif event_key is not None:
            identity = {"kind": "event_key", "value": event_key}
        elif hypothesis_id is not None or path_json is not None:
            identity = {
                "kind": "hypothesis_path", "hypothesis_id": hypothesis_id,
                "path_sha256": hashlib.sha256(path_json.encode()).hexdigest() if path_json is not None else None,
            }
        else:
            identity = {"kind": "fallback"}
        event_payload = {
            "iteration": iteration, "reason": reason, "candidate_smiles": candidate,
            "identity": identity, "event_kind": event_kind,
        }
        event_id = hashlib.sha256(canonical_json(event_payload).encode()).hexdigest()
        event_context = {
            **identity,
            "event_key": event_key,
            "candidate_token": candidate_token,
            "hypothesis_id": hypothesis_id,
            "path_sha256": hashlib.sha256(path_json.encode()).hexdigest() if path_json is not None else None,
            "event_kind": event_kind,
        }
        self._require_open_iteration(conn, iteration)
        if hypothesis_id is not None and conn.execute(
            "SELECT 1 FROM agent_hypotheses WHERE hypothesis_id=? AND iteration_id=?",
            (hypothesis_id, iteration),
        ).fetchone() is None:
            raise StateError("hypothesis does not belong to the rejection iteration")
        if candidate_token is not None and conn.execute(
            "SELECT 1 FROM agent_candidate_tokens WHERE token=?", (candidate_token,)
        ).fetchone() is None:
            raise StateError("unknown candidate token in rejection context")
        conn.execute(
            """INSERT INTO agent_rejections(event_id,iteration_id,hypothesis_id,candidate_smiles,reason,
               details_json,event_context_json,created_at) VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(event_id) DO NOTHING""",
            (event_id, iteration, hypothesis_id, candidate, reason, canonical_json(details),
             canonical_json(event_context), utcnow()),
        )
        row = conn.execute(
            """SELECT rejection_id,iteration_id,candidate_smiles,reason,event_context_json
               FROM agent_rejections WHERE event_id=?""",
            (event_id,),
        ).fetchone()
        if row is None or row["iteration_id"] != iteration or row["candidate_smiles"] != candidate or row["reason"] != reason:
            raise StateError("rejection event ID conflicts with a different persisted event")
        return int(row["rejection_id"])

    def record_rejection_events(self, events: list[dict]) -> list[int]:
        if not events:
            return []
        # Validate the complete batch before opening a write transaction. The
        # SQLite CHECK constraint remains a secondary integrity safeguard.
        for event in events:
            validate_rejection_reason(event.get("reason"))
        with connect(self.path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._require_active_run(conn)
            rejection_ids = [self._record_rejection_event(conn, **event) for event in events]
            for iteration in sorted({event["iteration"] for event in events}):
                self._reconcile_iteration_rejection_counts(conn, iteration)
            return rejection_ids

    def record_rejection_event(
        self,
        iteration: int,
        reason: str,
        details: dict,
        smiles: str | None = None,
        hypothesis_id: int | None = None,
        candidate_token: str | None = None,
        event_key: str | None = None,
        path: list[dict] | None = None,
    ) -> int:
        return self.record_rejection_events([{
            "iteration": iteration, "reason": reason, "details": details, "smiles": smiles,
            "hypothesis_id": hypothesis_id, "candidate_token": candidate_token,
            "event_key": event_key, "path": path,
        }])[0]

    def record_rejection(
        self,
        iteration: int,
        reason: str,
        details: dict,
        smiles: str | None = None,
        hypothesis_id: int | None = None,
        candidate_token: str | None = None,
        event_key: str | None = None,
        path: list[dict] | None = None,
    ) -> int:
        """Backward-compatible entry point for the authoritative rejection ledger."""
        return self.record_rejection_event(
            iteration, reason, details, smiles, hypothesis_id, candidate_token, event_key, path
        )

    def pending(self, iteration: int | None = None) -> list[dict]:
        sql = "SELECT * FROM mols WHERE docking_status='PENDING'"
        args: tuple = ()
        if iteration is not None:
            sql += " AND iteration=?"
            args = (iteration,)
        sql += " ORDER BY id"
        with connect(self.path, readonly=True) as conn:
            return [dict(r) for r in conn.execute(sql, args)]

    @staticmethod
    def _iteration_docking_counts(conn: sqlite3.Connection, iteration: int) -> dict[str, int]:
        row = conn.execute(
            """SELECT COALESCE(SUM(CASE WHEN docking_status='SUCCESS' THEN 1 ELSE 0 END),0) AS successful,
                      COALESCE(SUM(CASE WHEN docking_status='FAILED' THEN 1 ELSE 0 END),0) AS failed
               FROM mols WHERE iteration=? AND parent_id IS NOT NULL""",
            (iteration,),
        ).fetchone()
        return {"successful": int(row[0]), "failed": int(row[1])}

    @classmethod
    def _reconcile_iteration_docking_counts(cls, conn: sqlite3.Connection,
                                            iteration: int) -> dict[str, int]:
        counts = cls._iteration_docking_counts(conn, iteration)
        changed = conn.execute(
            """UPDATE agent_iterations SET number_docking_successful=?,number_docking_failed=?
               WHERE iteration_id=?""",
            (counts["successful"], counts["failed"], iteration),
        ).rowcount
        if not changed:
            raise StateError(f"unknown iteration: {iteration}")
        return counts

    def _reconcile_all_iteration_docking_counts(self) -> dict[int, dict[str, int]]:
        """Repair derived docking counters from authoritative molecule rows."""
        with connect(self.path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            iterations = [row[0] for row in conn.execute(
                "SELECT iteration_id FROM agent_iterations ORDER BY iteration_id"
            )]
            return {
                iteration: self._reconcile_iteration_docking_counts(conn, iteration)
                for iteration in iterations
            }

    @staticmethod
    def _iteration_generation_counts(conn: sqlite3.Connection, iteration: int) -> dict[str, int]:
        row = conn.execute(
            """SELECT COALESCE(SUM(returned_candidates),0),
                      COALESCE(SUM(chemically_valid_candidates),0),
                      COALESCE(SUM(transformation_steps),0)
               FROM agent_generation_events
               WHERE iteration_id=? AND scope='IN_RUN'""",
            (iteration,),
        ).fetchone()
        return {
            "generated": int(row[0]),
            "chemically_valid": int(row[1]),
            "transformation_steps": int(row[2]),
        }

    @classmethod
    def _reconcile_iteration_generation_counts(cls, conn: sqlite3.Connection,
                                               iteration: int) -> dict[str, int]:
        counts = cls._iteration_generation_counts(conn, iteration)
        changed = conn.execute(
            """UPDATE agent_iterations SET number_generated_candidates=?,
                      number_chemically_valid=?,number_transformation_steps=?
               WHERE iteration_id=?""",
            (counts["generated"], counts["chemically_valid"],
             counts["transformation_steps"], iteration),
        ).rowcount
        if not changed:
            raise StateError(f"unknown iteration: {iteration}")
        return counts

    def docking_progress(self, iteration: int, mol_ids: list[str] | None = None) -> dict:
        """Derive bounded batch feedback from one consistent authoritative read."""
        from .progress import SCORE_TOLERANCE, endpoint_evidence, finite_score, gain_class
        with connect(self.path, readonly=True) as conn:
            conn.execute("BEGIN")
            direction = conn.execute("SELECT docking_score_direction FROM run_metadata WHERE id=1").fetchone()[0]
            before = conn.execute("SELECT best_score_before FROM agent_iterations WHERE iteration_id=?", (iteration,)).fetchone()
            rows = conn.execute(
                """SELECT m.id,m.docking_status,m.docking_score,
                          CASE WHEN p.docking_status='SUCCESS' THEN p.docking_score END AS parent_score,
                          a.transformation_path_json,a.primary_parent_mol_id,a.source_mol_ids_json
                   FROM mols m LEFT JOIN agent_actions a ON a.final_mol_id=m.id
                   LEFT JOIN mols p ON p.id=COALESCE(a.primary_parent_mol_id,m.parent_id) WHERE m.iteration=? ORDER BY m.id""",
                (iteration,),
            ).fetchall()
            successful = conn.execute(
                "SELECT id,docking_score,parent_id,iteration FROM mols WHERE docking_status='SUCCESS' AND docking_score IS NOT NULL"
            ).fetchall()
        successful = [row for row in successful if finite_score(row[1])]
        scores = {row[0]: row[1] for row in successful}
        best = max if direction == "maximize" else min
        generated = [row[1] for row in successful if row[3] > 0]
        seeds = [row[1] for row in successful if row[3] == 0]
        baseline = before[0] if before is not None and finite_score(before[0]) else None
        selected = None if mol_ids is None else set(mol_ids)
        counts = dict(improved=0, unchanged=0, worsened=0, failed=0, pending=0,
                      not_docked=0, uncomparable=0, beat_iteration_best=0)
        candidates = []

        total = invalid_success = completed_successful = 0
        for row in rows:
            if selected is not None and row["id"] not in selected:
                continue
            total += 1
            evidence = endpoint_evidence(dict(row), scores, baseline, direction)
            parent_gain = evidence['gain_over_parent']
            if row["docking_status"] == "SUCCESS":
                invalid_success += int(not finite_score(row["docking_score"]))
                completed_successful += int(finite_score(row["docking_score"]))
                category = gain_class(parent_gain)
                counts[category] += 1
                counts["beat_iteration_best"] += int(evidence['beat_best_before_iteration'] is True)
            else:
                category = {"FAILED": "failed", "PENDING": "pending", "NOT_DOCKED": "not_docked"}[row["docking_status"]]
                counts[category] += 1
            if len(candidates) < 20:
                candidates.append(evidence)
        return {
            "scope": "iteration" if selected is None else "batch", "iteration": iteration,
            "score_direction": direction, "positive_gain_means": "improvement", "tie_tolerance": SCORE_TOLERANCE,
            "population": "seeds" if iteration == 0 else "generated",
            "iteration_best_raw_score_before": baseline,
            "best_generated_raw_docking_score": best(generated) if generated else None,
            "best_seed_raw_docking_score": best(seeds) if seeds else None,
            "best_overall_raw_docking_score": best([*generated, *seeds]) if generated or seeds else None,
            "successful_scored_evaluations": completed_successful, "invalid_success_records": invalid_success,
            "counts": counts, "counts_relative_to": "primary_parent",
            "total_candidates": total, "candidates": candidates, "candidates_truncated": total > len(candidates),
        }

    def search_diagnostics(self, window_evaluations: int = 30, limit: int = 5) -> dict:
        from .search_diagnostics import search_diagnostics
        return search_diagnostics(self.path, window_evaluations, limit)

    def set_docking_result(self, mol_id: str, result: dict | None, error: str | None = None, transient: bool = False) -> None:
        with connect(self.path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._require_active_run(conn)
            row = conn.execute("SELECT docking_status,iteration FROM mols WHERE id=?", (mol_id,)).fetchone()
            if row is None:
                raise StateError(f"unknown molecule: {mol_id}")
            if row[0] != "PENDING":
                raise StateError(f"only PENDING rows may be updated, got {row[0]}")
            if transient:
                return
            if result is None or result.get("docking_score") is None:
                conn.execute("UPDATE mols SET docking_status='FAILED',docking_error=? WHERE id=?", (error or "molecule-specific docking failure", mol_id))
                conn.execute("UPDATE agent_actions SET docking_outcome='FAILED',conclusion=? WHERE final_mol_id=?", (error, mol_id))
            else:
                pose_available = bool(result.get("mol_block"))
                pose_error = result.get("pose_error")
                if not pose_available and not pose_error:
                    pose_error = "docking score available but pose conversion was unavailable"
                conn.execute(
                    """UPDATE mols SET docking_status='SUCCESS',docking_error=NULL,docking_score=?,raw_block=?,mol_block=?,
                       dock_time=?,smi_protonated=COALESCE(?,smi_protonated),source_mol_block_protonated=COALESCE(?,source_mol_block_protonated),
                       pose_available=?,pose_error=?
                       WHERE id=?""",
                    (result["docking_score"], result.get("raw_block"), result.get("mol_block"), result.get("dock_time"),
                     result.get("smi_protonated"), result.get("source_mol_block_protonated"), int(pose_available),
                     pose_error, mol_id),
                )
                direction = conn.execute("SELECT docking_score_direction FROM run_metadata WHERE id=1").fetchone()[0]
                parent_score = conn.execute(
                    "SELECT p.docking_score FROM mols c JOIN mols p ON p.id=c.parent_id WHERE c.id=?", (mol_id,)
                ).fetchone()
                delta = None
                if parent_score and parent_score[0] is not None:
                    delta = optimization_score(result["docking_score"], direction) - optimization_score(parent_score[0], direction)
                conn.execute("UPDATE agent_actions SET docking_outcome='SUCCESS',score_change=? WHERE final_mol_id=?", (delta, mol_id))
            if row[1] != 0:
                self._reconcile_iteration_docking_counts(conn, row[1])
            conn.commit()

    @staticmethod
    def _best_raw_docking_score(conn: sqlite3.Connection, backend: str) -> float | None:
        aggregate = "MAX" if score_direction(backend) == "maximize" else "MIN"
        row = conn.execute(
            f"SELECT {aggregate}(docking_score) FROM mols "
            "WHERE docking_status='SUCCESS' AND docking_score IS NOT NULL"
        ).fetchone()
        return float(row[0]) if row is not None and row[0] is not None else None

    @staticmethod
    def _molecule_summary(row: sqlite3.Row, direction: str) -> dict:
        """Return the bounded molecule fields suitable for typed agent responses.

        Full structure/pose blocks deliberately remain available to service internals and
        explicit SQLite analysis, but must not enter ordinary provider tool context.
        """
        item = {
            key: row[key]
            for key in (
                "id", "stereo_id", "smi", "iteration", "parent_id", "parent_original_id",
                "docking_score", "dock_time", "time", "mw", "rtb", "logp", "tpsa", "qed",
                "scaffold", "fcsp3_bm", "docking_status", "docking_error", "pose_available",
                "pose_error",
            )
        }
        item["optimization_score"] = (
            None if item["docking_score"] is None
            else optimization_score(item["docking_score"], direction)
        )
        item["raw_pose_available"] = bool(row["raw_pose_available"])
        item["mol_block_available"] = bool(row["mol_block_available"])
        return item

    @staticmethod
    def _action_summary(row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        source_mol_ids = json.loads(row["source_mol_ids_json"])
        operations = row["operation_summary"].split(" -> ")
        return {
            "action_id": row["action_id"],
            "iteration_id": row["iteration_id"],
            "hypothesis_id": row["hypothesis_id"],
            "primary_parent_mol_id": row["primary_parent_mol_id"],
            "source_mol_ids": source_mol_ids,
            "operation_summary": row["operation_summary"],
            "transformation_step_count": len(operations),
            "final_candidate_smiles": row["final_candidate_smiles"],
            "expected_effect": row["expected_effect"],
            "docking_outcome": row["docking_outcome"],
            "score_change": row["score_change"],
        }

    def best_molecules(self, limit: int = 20, generated_only: bool = False, offset: int = 0) -> list[dict]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ConfigurationError("limit must be an integer from 1 to 500")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ConfigurationError("offset must be a non-negative integer")
        md = self.metadata()
        direction = "DESC" if md["docking_score_direction"] == "maximize" else "ASC"
        where = "docking_status='SUCCESS' AND docking_score IS NOT NULL"
        if generated_only:
            where += " AND parent_id IS NOT NULL"
        with connect(self.path, readonly=True) as conn:
            rows = conn.execute(
                f"SELECT {_MOLECULE_SUMMARY_COLUMNS} FROM mols WHERE {where} "
                f"ORDER BY docking_score {direction},smi ASC LIMIT ? OFFSET ?",
                (limit, offset),
            )
            return [self._molecule_summary(row, md["docking_score_direction"]) for row in rows]

    def molecule(self, mol_id: str) -> dict:
        with connect(self.path, readonly=True) as conn:
            row = conn.execute("SELECT * FROM mols WHERE id=?", (mol_id,)).fetchone()
            if row is None:
                raise StateError(f"unknown molecule: {mol_id}")
            action = conn.execute("SELECT * FROM agent_actions WHERE final_mol_id=?", (mol_id,)).fetchone()
            return {"molecule": dict(row), "action": _dict(action)}

    def molecule_summary(self, mol_id: str) -> dict:
        """Return a compact molecule and action view for the typed RPC surface."""
        with connect(self.path, readonly=True) as conn:
            row = conn.execute(
                f"SELECT {_MOLECULE_SUMMARY_COLUMNS} FROM mols WHERE id=?", (mol_id,)
            ).fetchone()
            if row is None:
                raise StateError(f"unknown molecule: {mol_id}")
            action = conn.execute(
                f"SELECT {_ACTION_SUMMARY_COLUMNS} FROM agent_actions WHERE final_mol_id=?", (mol_id,)
            ).fetchone()
            direction = self.metadata()["docking_score_direction"]
            return {
                "molecule": self._molecule_summary(row, direction),
                "action": self._action_summary(action),
            }


def score_direction(backend: str) -> str:
    if backend in {"minimize", "maximize"}:
        return backend
    name = backend.lower()
    return "maximize" if name.startswith("gnina") and "affinity" not in name else "minimize"


def optimization_score(raw_score: float, backend: str) -> float:
    return float(raw_score) if score_direction(backend) == "maximize" else -float(raw_score)
