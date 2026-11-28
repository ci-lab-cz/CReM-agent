from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

from .sqlite_state import corruption_error, quarantine_database, require_run_policy

SCHEMA_VERSION = 22

MOLS_COLUMNS = {
    "iteration": "INTEGER NOT NULL DEFAULT 0",
    "parent_id": "TEXT",
    "parent_original_id": "TEXT",
    "mw": "REAL",
    "rtb": "INTEGER",
    "logp": "REAL",
    "tpsa": "REAL",
    "qed": "REAL",
    "scaffold": "TEXT",
    "fcsp3_bm": "REAL",
    "docking_status": "TEXT NOT NULL DEFAULT 'PENDING' CHECK (docking_status IN ('PENDING','SUCCESS','FAILED','NOT_DOCKED'))",
    "docking_error": "TEXT",
    "pose_available": "INTEGER",
    "pose_error": "TEXT",
}


class _ClosingConnection(sqlite3.Connection):
    """Keep SQLite commit/rollback semantics and close when the scope exits."""
    def __exit__(self, *args):
        error = corruption_error(args[1])
        try:
            try:
                result = super().__exit__(*args)
            except sqlite3.Error as exc:
                error = corruption_error(exc)
                if error is None:
                    raise
            if error is not None:
                quarantine_database(self.database_path, error)
                raise error from args[1]
            return result
        finally:
            self.close()


def connect(path: Path | str, readonly: bool = False) -> sqlite3.Connection:
    require_run_policy(path)
    if readonly:
        uri = Path(path).resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=90, factory=_ClosingConnection)
    else:
        conn = sqlite3.connect(path, timeout=90, factory=_ClosingConnection)
    conn.database_path = Path(path).resolve()
    try:
        conn.row_factory = sqlite3.Row
        mode = conn.execute('PRAGMA journal_mode').fetchone()[0]
        if mode.lower() != 'delete':
            from .errors import DatabasePolicyError
            raise DatabasePolicyError()
        conn.execute("PRAGMA foreign_keys=ON")
        if readonly:
            conn.execute("PRAGMA query_only=ON")
        else:
            conn.execute("PRAGMA synchronous=EXTRA")
        return conn
    except BaseException as exc:
        conn.close()
        error = corruption_error(exc)
        if error is not None:
            quarantine_database(path, error)
            raise error from exc
        raise


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}


def schema_version(path: Path | str) -> int | None:
    """Read the agent schema version without creating or modifying the database."""
    with connect(path, readonly=True) as conn:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
        ).fetchone()
        if exists is None:
            return None
        row = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
        return int(row[0]) if row is not None and row[0] is not None else None


def _create_base(conn: sqlite3.Connection) -> None:
    script = """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            applied_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS setup (
            key TEXT PRIMARY KEY,
            content TEXT
        );
        CREATE TABLE IF NOT EXISTS variables (
            module TEXT NOT NULL,
            name TEXT NOT NULL,
            value_type TEXT,
            value TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (module, name)
        );
        CREATE TABLE IF NOT EXISTS plif_names (
            plif_id INTEGER PRIMARY KEY AUTOINCREMENT,
            contact_name TEXT UNIQUE
        );
        CREATE TABLE IF NOT EXISTS plif_res (
            mols_rowid INTEGER,
            pose INTEGER,
            plif_id INTEGER,
            UNIQUE(mols_rowid, pose, plif_id),
            FOREIGN KEY (mols_rowid) REFERENCES mols(rowid),
            FOREIGN KEY (plif_id) REFERENCES plif_names(plif_id)
        );
        CREATE TABLE IF NOT EXISTS mols (
            id TEXT NOT NULL,
            stereo_id INTEGER NOT NULL DEFAULT 0,
            smi_input TEXT,
            smi TEXT NOT NULL UNIQUE,
            smi_protonated TEXT,
            source_mol_block_input TEXT,
            source_mol_block TEXT,
            source_mol_block_protonated TEXT,
            docking_score REAL,
            raw_block TEXT,
            mol_block TEXT,
            dock_time REAL,
            time TEXT,
            iteration INTEGER NOT NULL DEFAULT 0,
            parent_id TEXT,
            parent_original_id TEXT,
            mw REAL,
            rtb INTEGER,
            logp REAL,
            tpsa REAL,
            qed REAL,
            scaffold TEXT,
            fcsp3_bm REAL,
            -- NOT_DOCKED is terminal and distinct from FAILED: the molecule was
            -- never evaluated by the backend, so it is neither a docking failure
            -- nor a docking success and must not be counted as either.
            docking_status TEXT NOT NULL DEFAULT 'PENDING'
              CHECK (docking_status IN ('PENDING','SUCCESS','FAILED','NOT_DOCKED')),
            docking_error TEXT,
            pose_available INTEGER,
            pose_error TEXT,
            PRIMARY KEY (id, stereo_id),
            FOREIGN KEY (parent_id) REFERENCES mols(id)
        );
        CREATE TABLE IF NOT EXISTS run_metadata (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            run_start TEXT NOT NULL,
            run_end TEXT,
            tool_git_commit TEXT NOT NULL,
            tool_source_sha256 TEXT NOT NULL DEFAULT 'UNKNOWN',
            crem_git_commit TEXT NOT NULL,
            crem_version TEXT NOT NULL,
            crem_db_path TEXT NOT NULL,
            crem_db_identity_json TEXT NOT NULL DEFAULT '{}',
            crem_db_schema INTEGER NOT NULL,
            crem_set TEXT NOT NULL,
            receptor_sha256 TEXT,
            docking_config_sha256 TEXT,
            docking_backend TEXT NOT NULL,
            docking_score_direction TEXT NOT NULL DEFAULT 'minimize'
              CHECK (docking_score_direction IN ('minimize','maximize')),
            docking_backend_version TEXT,
            protonation_config TEXT,
            agent_provider TEXT NOT NULL DEFAULT 'codex'
              CHECK (agent_provider IN ('codex','claude')),
            agent_model TEXT,
            agent_environment_json TEXT NOT NULL,
            dependency_versions_json TEXT NOT NULL,
            random_seed INTEGER NOT NULL,
            property_limits_json TEXT NOT NULL,
            radius_min INTEGER NOT NULL,
            radius_max INTEGER NOT NULL,
            n_seeds INTEGER NOT NULL,
            max_successful_dockings INTEGER NOT NULL,
            max_dock_batch INTEGER NOT NULL,
            top_n INTEGER NOT NULL,
            min_top_scaffolds INTEGER NOT NULL,
            max_ringless_fraction REAL NOT NULL,
            store_shortlist INTEGER NOT NULL,
            ncpu INTEGER NOT NULL,
            session_rollover_every INTEGER NOT NULL DEFAULT 0
              CHECK (session_rollover_every >= 0),
            config_json TEXT NOT NULL,
            final_stop_reason TEXT,
            final_success_count INTEGER,
            final_best_score REAL,
            final_diversity_json TEXT
        );

        CREATE TABLE IF NOT EXISTS agent_seed_selection (
            selection_rank INTEGER PRIMARY KEY,
            mol_id TEXT NOT NULL UNIQUE REFERENCES mols(id),
            provenance TEXT NOT NULL CHECK (provenance IN ('USER_INPUT','AGENT_CREM_SELECTION')),
            source_fragment_id INTEGER,
            fragment_set TEXT,
            source_fragment_smiles TEXT,
            selection_rationale TEXT NOT NULL,
            metrics_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS agent_iterations (
            iteration_id INTEGER PRIMARY KEY,
            status TEXT NOT NULL CHECK (status IN ('STARTED','GENERATING','DOCKING','ANALYZED','COMPLETE','FAILED','ABORTED')),
            start_time TEXT NOT NULL,
            end_time TEXT,
            success_count_before INTEGER NOT NULL,
            success_count_after INTEGER,
            remaining_budget INTEGER NOT NULL,
            best_score_before REAL,
            best_score_after REAL,
            number_transformation_steps INTEGER NOT NULL DEFAULT 0,
            number_generated_candidates INTEGER NOT NULL DEFAULT 0,
            number_chemically_valid INTEGER NOT NULL DEFAULT 0,
            number_physchem_failed INTEGER NOT NULL DEFAULT 0,
            duplicate_count INTEGER NOT NULL DEFAULT 0,
            number_shortlisted INTEGER NOT NULL DEFAULT 0,
            number_selected INTEGER NOT NULL DEFAULT 0,
            number_docking_successful INTEGER NOT NULL DEFAULT 0,
            number_docking_failed INTEGER NOT NULL DEFAULT 0,
            top_scaffold_count INTEGER,
            top_ringless_fraction REAL,
            observation_summary TEXT,
            iteration_conclusion TEXT,
            ranking_method_json TEXT,
            n_molecules_to_dock INTEGER,
            ncpu_total INTEGER,
            ncpu_per_complex INTEGER,
            dock_in_parallel INTEGER
        );

        CREATE TABLE IF NOT EXISTS agent_hypotheses (
            hypothesis_id INTEGER PRIMARY KEY AUTOINCREMENT,
            iteration_id INTEGER NOT NULL REFERENCES agent_iterations(iteration_id),
            hypothesis TEXT NOT NULL,
            expected_effect TEXT NOT NULL,
            references_json TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'ACTIVE',
            conclusion TEXT,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS agent_actions (
            action_id INTEGER PRIMARY KEY AUTOINCREMENT,
            iteration_id INTEGER NOT NULL REFERENCES agent_iterations(iteration_id),
            hypothesis_id INTEGER REFERENCES agent_hypotheses(hypothesis_id),
            primary_parent_mol_id TEXT NOT NULL REFERENCES mols(id),
            source_mol_ids_json TEXT NOT NULL,
            final_mol_id TEXT NOT NULL UNIQUE REFERENCES mols(id),
            operation_summary TEXT NOT NULL,
            transformation_path_json TEXT NOT NULL,
            selected_sites_json TEXT NOT NULL,
            radii_json TEXT NOT NULL,
            atom_ids_json TEXT NOT NULL,
            fragment_ids_json TEXT NOT NULL,
            fragment_smiles_json TEXT NOT NULL,
            fragment_set TEXT NOT NULL,
            frequencies_json TEXT NOT NULL,
            crem_parameters_json TEXT NOT NULL,
            transient_smiles_json TEXT NOT NULL,
            final_candidate_smiles TEXT NOT NULL,
            agent_rationale TEXT NOT NULL,
            expected_effect TEXT NOT NULL,
            deterministic_seed INTEGER NOT NULL,
            docking_outcome TEXT,
            score_change REAL,
            conclusion TEXT,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS agent_candidate_tokens (
            token TEXT PRIMARY KEY,
            iteration_id INTEGER NOT NULL REFERENCES agent_iterations(iteration_id),
            primary_parent_mol_id TEXT NOT NULL REFERENCES mols(id),
            source_mol_ids_json TEXT NOT NULL,
            requested_steps_json TEXT NOT NULL,
            replayed_path_json TEXT NOT NULL,
            candidate_smiles TEXT NOT NULL,
            created_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'READY'
              CHECK (status IN ('READY','SUBMITTED','REJECTED','EXPIRED')),
            submitted_at TEXT,
            rejected_at TEXT,
            expired_at TEXT,
            final_mol_id TEXT REFERENCES mols(id),
            rejection_id INTEGER REFERENCES agent_rejections(rejection_id)
        );

        CREATE TABLE IF NOT EXISTS agent_generation_events (
            event_id TEXT PRIMARY KEY,
            iteration_id INTEGER REFERENCES agent_iterations(iteration_id),
            scope TEXT NOT NULL CHECK (scope IN ('IN_RUN','POSTHOC')),
            event_key TEXT NOT NULL,
            tool TEXT NOT NULL CHECK (tool IN ('apply_crem_operation','apply_multistep_path')),
            request_sha256 TEXT NOT NULL,
            request_summary_json TEXT NOT NULL,
            candidate_token TEXT REFERENCES agent_candidate_tokens(token),
            returned_candidates INTEGER NOT NULL CHECK (returned_candidates >= 0),
            chemically_valid_candidates INTEGER NOT NULL CHECK (chemically_valid_candidates >= 0),
            transformation_steps INTEGER NOT NULL CHECK (transformation_steps >= 0),
            page_offset INTEGER,
            page_limit INTEGER,
            truncated INTEGER CHECK (truncated IN (0,1)),
            next_offset INTEGER,
            result_sha256 TEXT NOT NULL,
            created_at TEXT NOT NULL,
            CHECK ((scope='IN_RUN' AND iteration_id IS NOT NULL) OR
                   (scope='POSTHOC' AND iteration_id IS NULL))
        );
        CREATE INDEX IF NOT EXISTS idx_agent_generation_events_iteration
            ON agent_generation_events(iteration_id);

        CREATE TABLE IF NOT EXISTS run_input_files (
            role TEXT PRIMARY KEY,
            original_path TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            content BLOB NOT NULL
        );
        CREATE TABLE IF NOT EXISTS run_external_dependencies (
            role TEXT PRIMARY KEY,
            dependency_kind TEXT NOT NULL,
            resolved_reference TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            version TEXT,
            metadata_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS run_docking_protocol (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            manifest_json TEXT NOT NULL,
            manifest_sha256 TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS agent_rejections (
            rejection_id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id TEXT NOT NULL,
            iteration_id INTEGER NOT NULL REFERENCES agent_iterations(iteration_id),
            hypothesis_id INTEGER REFERENCES agent_hypotheses(hypothesis_id),
            candidate_smiles TEXT,
            reason TEXT NOT NULL CHECK (reason IN ('DUPLICATE','PHYSICOCHEM_FILTER','INVALID_STRUCTURE','CREM_OPERATION_FAILED','NO_COMPATIBLE_FRAGMENT','NOT_SELECTED','OTHER')),
            details_json TEXT NOT NULL,
            event_context_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS agent_candidate_shortlist (
            shortlist_id INTEGER PRIMARY KEY AUTOINCREMENT,
            iteration_id INTEGER NOT NULL REFERENCES agent_iterations(iteration_id),
            source_mol_ids_json TEXT NOT NULL,
            candidate_smiles TEXT NOT NULL,
            proposed_path_json TEXT NOT NULL,
            metrics_json TEXT NOT NULL,
            agent_rank INTEGER,
            reason TEXT NOT NULL,
            selected INTEGER NOT NULL DEFAULT 0 CHECK (selected IN (0,1)),
            UNIQUE(iteration_id, candidate_smiles)
        );

        CREATE TABLE IF NOT EXISTS agent_state_snapshots (
            snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT,
            iteration_id INTEGER NOT NULL UNIQUE REFERENCES agent_iterations(iteration_id),
            state_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS agent_provider_sessions (
            session_id TEXT PRIMARY KEY,
            provider TEXT NOT NULL CHECK (provider IN ('codex','claude')),
            model TEXT NOT NULL,
            tool_surface TEXT,
            session_token_sha256 TEXT,
            status TEXT NOT NULL CHECK (status IN ('ACTIVE','RETIRED','TERMINAL')),
            started_at TEXT NOT NULL,
            retired_at TEXT,
            retirement_reason TEXT,
            start_iteration INTEGER,
            end_iteration INTEGER
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_provider_sessions_one_active
            ON agent_provider_sessions(status) WHERE status='ACTIVE';
        CREATE TABLE IF NOT EXISTS agent_session_rollovers (
            rollover_id INTEGER PRIMARY KEY AUTOINCREMENT,
            completed_iteration INTEGER NOT NULL UNIQUE
              REFERENCES agent_iterations(iteration_id),
            provider TEXT NOT NULL CHECK (provider IN ('codex','claude')),
            model TEXT NOT NULL,
            retired_session_id TEXT NOT NULL UNIQUE
              REFERENCES agent_provider_sessions(session_id),
            handoff_json TEXT NOT NULL,
            handoff_sha256 TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS agent_session_checkpoints (
            checkpoint_id INTEGER PRIMARY KEY AUTOINCREMENT,
            iteration_id INTEGER NOT NULL REFERENCES agent_iterations(iteration_id),
            session_id TEXT NOT NULL REFERENCES agent_provider_sessions(session_id),
            trigger TEXT NOT NULL CHECK (trigger IN ('CONTEXT_THRESHOLD','TURN_THRESHOLD')),
            observed_context_tokens INTEGER,
            provider_requests INTEGER,
            checkpoint_json TEXT NOT NULL,
            checkpoint_sha256 TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_agent_session_checkpoints_iteration
            ON agent_session_checkpoints(iteration_id, checkpoint_id);
        CREATE TABLE IF NOT EXISTS agent_provider_history_events (
            history_event_id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL REFERENCES agent_provider_sessions(session_id),
            sequence INTEGER NOT NULL CHECK (sequence > 0),
            event_key TEXT NOT NULL,
            provider_invocation_id TEXT NOT NULL,
            provider_turn_index INTEGER CHECK (provider_turn_index > 0),
            archive_name TEXT NOT NULL,
            archive_offset INTEGER NOT NULL CHECK (archive_offset >= 0),
            compressed_size INTEGER NOT NULL CHECK (compressed_size > 0),
            uncompressed_size INTEGER NOT NULL CHECK (uncompressed_size > 0),
            payload_sha256 TEXT NOT NULL,
            event_type TEXT,
            iteration_id INTEGER REFERENCES agent_iterations(iteration_id),
            recorded_at TEXT NOT NULL,
            UNIQUE(session_id, sequence),
            UNIQUE(session_id, event_key)
        );
        CREATE INDEX IF NOT EXISTS idx_agent_provider_history_session
            ON agent_provider_history_events(session_id, sequence);
        CREATE INDEX IF NOT EXISTS idx_agent_provider_history_iteration
            ON agent_provider_history_events(iteration_id, history_event_id);
        CREATE TABLE IF NOT EXISTS agent_provider_history_retrievals (
            retrieval_id INTEGER PRIMARY KEY AUTOINCREMENT,
            requesting_session_id TEXT REFERENCES agent_provider_sessions(session_id),
            requested_session_id TEXT REFERENCES agent_provider_sessions(session_id),
            tool TEXT NOT NULL CHECK (tool IN ('list_provider_sessions','search_session_history',
                                               'get_session_history_page')),
            request_json TEXT NOT NULL,
            result_count INTEGER NOT NULL CHECK (result_count >= 0),
            returned_bytes INTEGER NOT NULL CHECK (returned_bytes >= 0),
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS agent_environment_snapshots (
            environment_snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT,
            iteration_id INTEGER REFERENCES agent_iterations(iteration_id),
            rationale TEXT NOT NULL,
            packages_json TEXT NOT NULL,
            environment_kind TEXT NOT NULL DEFAULT 'SERVICE'
              CHECK (environment_kind IN ('SERVICE','ANALYSIS')),
            provenance_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS agent_analyses (
            analysis_id INTEGER PRIMARY KEY AUTOINCREMENT,
            iteration_id INTEGER REFERENCES agent_iterations(iteration_id),
            mol_id TEXT REFERENCES mols(id),
            analysis_type TEXT NOT NULL,
            parameters_json TEXT NOT NULL,
            result_json TEXT NOT NULL,
            provenance_json TEXT NOT NULL DEFAULT '{}',
            artifact_ids_json TEXT NOT NULL DEFAULT '[]',
            evidence_class TEXT NOT NULL DEFAULT 'DETERMINISTIC_TOOL'
              CHECK (evidence_class IN ('DETERMINISTIC_TOOL','AGENT_GENERATED')),
            analysis_scope TEXT NOT NULL DEFAULT 'IN_RUN'
              CHECK (analysis_scope IN ('IN_RUN','POSTHOC')),
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS agent_artifacts (
            artifact_id TEXT PRIMARY KEY,
            logical_name TEXT NOT NULL,
            artifact_type TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
            relative_path TEXT NOT NULL UNIQUE,
            metadata_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        """
    # sqlite3.Connection.executescript() commits an existing transaction before
    # running. Execute complete statements individually so migrate() remains one
    # rollback-safe BEGIN IMMEDIATE transaction.
    statement = ""
    for line in script.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            conn.execute(statement)
            statement = ""
    if statement.strip():
        raise sqlite3.OperationalError("incomplete base-schema statement")


def _allow_aborted_iterations(conn: sqlite3.Connection) -> None:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='agent_iterations'"
    ).fetchone()
    if row is None or "'ABORTED'" in row[0]:
        return
    old_sql = row[0]
    status_check = "'STARTED','GENERATING','DOCKING','ANALYZED','COMPLETE','FAILED'"
    if status_check not in old_sql:
        raise sqlite3.OperationalError("cannot identify agent_iterations status constraint")
    columns = [item[1] for item in conn.execute("PRAGMA table_info(agent_iterations)")]
    dependent_schema = [
        item[0] for item in conn.execute(
            """SELECT sql FROM sqlite_master WHERE tbl_name='agent_iterations'
               AND type IN ('index','trigger') AND sql IS NOT NULL ORDER BY type,name"""
        )
    ]
    definitions = old_sql[old_sql.index("("):].replace(
        status_check, status_check + ",'ABORTED'", 1
    )
    conn.execute("CREATE TABLE agent_iterations_new " + definitions)
    names = ",".join('"' + name.replace('"', '""') + '"' for name in columns)
    conn.execute(f"INSERT INTO agent_iterations_new ({names}) SELECT {names} FROM agent_iterations")
    conn.execute("DROP TABLE agent_iterations")
    conn.execute("ALTER TABLE agent_iterations_new RENAME TO agent_iterations")
    for statement in dependent_schema:
        conn.execute(statement)


def create_search_phase_table(conn: sqlite3.Connection) -> None:
    """Initialize the optional phase ledger alongside new experimental metadata."""
    conn.execute(
        """CREATE TABLE agent_iteration_phase_decisions (
            iteration_id INTEGER PRIMARY KEY REFERENCES agent_iterations(iteration_id),
            phase TEXT NOT NULL CHECK (phase IN ('EXPLORATION','EXPLOITATION')),
            previous_phase TEXT CHECK (previous_phase IN ('EXPLORATION','EXPLOITATION')),
            reason TEXT NOT NULL,
            evidence_json TEXT NOT NULL
        )"""
    )


def migrate(path: Path | str, now: str) -> None:
    with connect(path) as conn:
        has_versions = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
        ).fetchone()
        existing_version = (
            conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
            if has_versions else None
        )
        if existing_version is not None and existing_version != SCHEMA_VERSION:
            raise sqlite3.OperationalError(
                f"agent schema migration is unsupported: found {existing_version}, expected {SCHEMA_VERSION}"
            )
        # Rebuilding a referenced table requires foreign-key enforcement to be
        # temporarily disabled. Its dependent tables are checked before commit.
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("BEGIN IMMEDIATE")
        _create_base(conn)
        # Upgrade an EasyDock/CReM-opt mols table without repurposing its columns.
        existing = _columns(conn, "mols")
        docking_status_added = "docking_status" not in existing
        for name, definition in MOLS_COLUMNS.items():
            if name not in existing:
                conn.execute(f'ALTER TABLE mols ADD COLUMN "{name}" {definition}')
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_mols_id_unique ON mols(id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_mols_iteration ON mols(iteration)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_mols_status ON mols(docking_status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_mols_parent ON mols(parent_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_candidate_ready ON agent_candidate_tokens(iteration_id,status,token)")
        # ALTER TABLE backfills a newly added NOT NULL column with PENDING, so
        # NULL-only repair is insufficient for pre-agent CReM-opt/EasyDock DBs.
        if docking_status_added:
            conn.execute("UPDATE mols SET docking_status='SUCCESS' WHERE docking_score IS NOT NULL AND docking_status='PENDING'")
        conn.execute("UPDATE mols SET docking_status='PENDING' WHERE docking_status IS NULL")
        metadata_columns = _columns(conn, "run_metadata")
        if "docking_score_direction" not in metadata_columns:
            conn.execute("ALTER TABLE run_metadata ADD COLUMN docking_score_direction TEXT NOT NULL DEFAULT 'minimize'")
        if "tool_source_sha256" not in metadata_columns:
            conn.execute("ALTER TABLE run_metadata ADD COLUMN tool_source_sha256 TEXT NOT NULL DEFAULT 'UNKNOWN'")
        if "crem_db_identity_json" not in metadata_columns:
            conn.execute("ALTER TABLE run_metadata ADD COLUMN crem_db_identity_json TEXT NOT NULL DEFAULT '{}'")
        if "agent_provider" not in metadata_columns:
            conn.execute("ALTER TABLE run_metadata ADD COLUMN agent_provider TEXT NOT NULL DEFAULT 'codex'")
        if "session_rollover_every" not in metadata_columns:
            conn.execute(
                "ALTER TABLE run_metadata ADD COLUMN session_rollover_every INTEGER NOT NULL DEFAULT 1"
            )
        provider_session_columns = _columns(conn, "agent_provider_sessions")
        if "session_token_sha256" not in provider_session_columns:
            conn.execute("ALTER TABLE agent_provider_sessions ADD COLUMN session_token_sha256 TEXT")
        if "tool_surface" not in provider_session_columns:
            conn.execute("ALTER TABLE agent_provider_sessions ADD COLUMN tool_surface TEXT")
        iteration_columns = _columns(conn, "agent_iterations")
        if "number_transformation_steps" not in iteration_columns:
            conn.execute("ALTER TABLE agent_iterations ADD COLUMN number_transformation_steps INTEGER NOT NULL DEFAULT 0")
        if "number_generated_candidates" not in iteration_columns:
            conn.execute("ALTER TABLE agent_iterations ADD COLUMN number_generated_candidates INTEGER NOT NULL DEFAULT 0")
        if "number_physchem_failed" not in iteration_columns:
            conn.execute("ALTER TABLE agent_iterations ADD COLUMN number_physchem_failed INTEGER NOT NULL DEFAULT 0")
        if "duplicate_count" not in iteration_columns:
            conn.execute("ALTER TABLE agent_iterations ADD COLUMN duplicate_count INTEGER NOT NULL DEFAULT 0")
        analysis_columns = _columns(conn, "agent_analyses")
        if "provenance_json" not in analysis_columns:
            conn.execute("ALTER TABLE agent_analyses ADD COLUMN provenance_json TEXT NOT NULL DEFAULT '{}'")
        if "artifact_ids_json" not in analysis_columns:
            conn.execute("ALTER TABLE agent_analyses ADD COLUMN artifact_ids_json TEXT NOT NULL DEFAULT '[]'")
        if "evidence_class" not in analysis_columns:
            conn.execute("ALTER TABLE agent_analyses ADD COLUMN evidence_class TEXT NOT NULL DEFAULT 'DETERMINISTIC_TOOL'")
        if "analysis_scope" not in analysis_columns:
            conn.execute("ALTER TABLE agent_analyses ADD COLUMN analysis_scope TEXT NOT NULL DEFAULT 'IN_RUN'")
        environment_columns = _columns(conn, "agent_environment_snapshots")
        if "environment_kind" not in environment_columns:
            conn.execute("ALTER TABLE agent_environment_snapshots ADD COLUMN environment_kind TEXT NOT NULL DEFAULT 'SERVICE'")
        if "provenance_json" not in environment_columns:
            conn.execute("ALTER TABLE agent_environment_snapshots ADD COLUMN provenance_json TEXT NOT NULL DEFAULT '{}'")
        rejection_columns = _columns(conn, "agent_rejections")
        if "event_id" not in rejection_columns:
            conn.execute("ALTER TABLE agent_rejections ADD COLUMN event_id TEXT")
        if "event_context_json" not in rejection_columns:
            conn.execute("ALTER TABLE agent_rejections ADD COLUMN event_context_json TEXT NOT NULL DEFAULT '{}'")
        for row in conn.execute(
            """SELECT rejection_id,iteration_id,hypothesis_id,candidate_smiles,reason,details_json,created_at
               FROM agent_rejections WHERE event_id IS NULL OR event_id='' ORDER BY rejection_id"""
        ):
            payload = json.dumps(
                {"legacy_rejection_id": row[0], "iteration": row[1], "hypothesis_id": row[2],
                 "candidate_smiles": row[3], "reason": row[4], "details_json": row[5], "created_at": row[6]},
                sort_keys=True, separators=(",", ":"), ensure_ascii=False,
            )
            event_id = hashlib.sha256(payload.encode()).hexdigest()
            conn.execute(
                "UPDATE agent_rejections SET event_id=?,event_context_json=? WHERE rejection_id=?",
                (event_id, json.dumps({"legacy_rejection_id": row[0]}, separators=(",", ":")), row[0]),
            )
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_rejections_event_id ON agent_rejections(event_id)")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_agent_rejections_iteration_reason "
            "ON agent_rejections(iteration_id,reason)"
        )
        conn.execute(
            """CREATE TRIGGER IF NOT EXISTS trg_agent_rejections_event_id_required
               BEFORE INSERT ON agent_rejections
               WHEN NEW.event_id IS NULL OR NEW.event_id=''
               BEGIN SELECT RAISE(ABORT, 'agent_rejections.event_id is required'); END"""
        )
        conn.execute(
            """UPDATE agent_iterations SET
               duplicate_count=(SELECT COUNT(*) FROM agent_rejections r
                                WHERE r.iteration_id=agent_iterations.iteration_id AND r.reason='DUPLICATE'),
               number_physchem_failed=(SELECT COUNT(*) FROM agent_rejections r
                                      WHERE r.iteration_id=agent_iterations.iteration_id
                                        AND r.reason='PHYSICOCHEM_FILTER')"""
        )
        _allow_aborted_iterations(conn)
        conn.execute(
            """INSERT OR IGNORE INTO variables(module,name,value_type,value)
               VALUES ('database','raw_format','str','pdbqt')"""
        )
        conn.execute("INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?,?)", (SCHEMA_VERSION, now))
        iteration_children = (
            "agent_hypotheses", "agent_actions", "agent_rejections",
            "agent_candidate_shortlist", "agent_state_snapshots",
            "agent_environment_snapshots", "agent_analyses", "agent_generation_events",
            "agent_session_rollovers", "agent_session_checkpoints",
            "agent_provider_history_events",
            "agent_provider_history_retrievals",
        )
        violations = [
            violation
            for table in iteration_children
            for violation in conn.execute(f'PRAGMA foreign_key_check("{table}")').fetchall()
        ]
        if violations:
            raise sqlite3.IntegrityError(f"foreign-key violations after migration: {violations[:5]}")
        conn.commit()
        conn.execute("PRAGMA foreign_keys=ON")
