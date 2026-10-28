import gzip
import json

import pytest

from crem_agent.boundary import RunStore
from crem_agent.errors import ConfigurationError, StateError
from crem_agent.schema import connect
from crem_agent.server import AgentRPCServer
from crem_agent.service import AgentService


SESSION_1 = "session-history-0001"
SESSION_2 = "session-history-0002"


def _service_with_session(run_db, session_id=SESSION_1):
    with connect(run_db) as conn:
        conn.execute("UPDATE run_metadata SET agent_model='test-model'")
    service = AgentService(run_db)
    service.register_provider_session(session_id, "codex", "test-model")
    return service


def _archive(
    service, session_id, event, recorded_at, *, event_key=None,
    invocation_id=None, turn_index=None,
):
    ordinal = getattr(service, "_test_archive_ordinal", 0) + 1
    service._test_archive_ordinal = ordinal
    return service.archive_provider_event(
        session_id, event, recorded_at,
        event_key=event_key or f"test-event-{ordinal:04d}",
        provider_invocation_id=invocation_id or f"test-invocation-{ordinal:04d}",
        provider_turn_index=turn_index,
    )


def test_provider_events_are_sanitized_and_stored_as_gzip_members(run_db):
    service = _service_with_session(run_db)
    first = _archive(service, SESSION_1, {
        "type": "agent_message",
        "message": (
            "zinc hypothesis from /home/user/other-run/result.sdf and "
            "file:///home/user/other-run/pose.sdf"
        ),
        "authorization": "Bearer provider-secret-value",
        "message_detail": "refresh_token=synthetic-refresh-123456",
        "cookie": "session=synthetic-cookie-123456",
        "management_token": "synthetic-management-123456",
        "candidate_token": "scientific-candidate-token",
    }, "2026-09-04T10:00:00+00:00")
    second = _archive(service, SESSION_1, {
        "type": "tool_result", "message": "second event",
    }, "2026-09-04T10:00:01+00:00")

    assert (first["sequence"], second["sequence"]) == (1, 2)
    archives = list((run_db.parent / "provider-history").glob("*.jsonl.gz"))
    assert len(archives) == 1
    with gzip.open(archives[0], "rt", encoding="utf-8") as stream:
        archived = stream.read()
    assert "zinc hypothesis" in archived and "second event" in archived
    assert "provider-secret-value" not in archived and "/home/user" not in archived
    assert "synthetic-refresh-123456" not in archived
    assert "synthetic-cookie-123456" not in archived
    assert "synthetic-management-123456" not in archived
    assert "file://" not in archived
    assert "scientific-candidate-token" in archived

    sessions = service.list_provider_sessions()
    assert sessions["sessions"][0]["archived_events"] == 2
    assert "archive_name" not in sessions["sessions"][0]
    assert "archive_path" not in sessions["sessions"][0]


def test_provider_event_archival_is_idempotent_and_rejects_key_conflicts(run_db):
    service = _service_with_session(run_db)
    event = {"type": "turn.completed", "usage": {"output_tokens": 7}}
    first = _archive(
        service, SESSION_1, event, "2026-09-04T10:00:00+00:00",
        event_key="stable-event-0001", invocation_id="stable-invocation-0001",
        turn_index=1,
    )
    second = _archive(
        service, SESSION_1, event, "2026-09-04T10:00:00+00:00",
        event_key="stable-event-0001", invocation_id="stable-invocation-0001",
        turn_index=1,
    )

    assert first["sequence"] == second["sequence"] == 1
    assert first["reused"] is False and second["reused"] is True
    with connect(run_db, readonly=True) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM agent_provider_history_events"
        ).fetchone()[0] == 1
    with pytest.raises(StateError, match="conflicts"):
        _archive(
            service, SESSION_1,
            {"type": "turn.completed", "usage": {"output_tokens": 8}},
            "2026-09-04T10:00:00+00:00",
            event_key="stable-event-0001", invocation_id="stable-invocation-0001",
            turn_index=1,
        )


def test_history_search_is_bounded_filterable_paginated_and_audited(run_db, repo):
    service = _service_with_session(run_db)
    iteration = repo.start_iteration()["iteration_id"]
    for mol_id in ("candidate-a", "candidate-b"):
        _archive(service, SESSION_1, {
            "type": "command_execution", "tool": "analyze_interactions",
            "mol_id": mol_id, "hypothesis_id": 7,
            "message": f"zinc contact for {mol_id}",
        }, "2026-09-04T10:00:00+00:00")

    first = service.search_session_history(
        "zinc", session_id=SESSION_1, iteration=iteration,
        tool="analyze_interactions", hypothesis_id=7, limit=1,
    )
    assert len(first["matches"]) == 1 and first["has_more"] is True
    second = service.search_session_history(
        "zinc", session_id=SESSION_1, iteration=iteration,
        tool="analyze_interactions", hypothesis_id=7, limit=1,
        cursor=first["next_cursor"],
    )
    assert len(second["matches"]) == 1
    assert second["matches"][0]["sequence"] != first["matches"][0]["sequence"]

    with connect(run_db, readonly=True) as conn:
        audits = list(conn.execute(
            """SELECT requesting_session_id,requested_session_id,tool,returned_bytes
               FROM agent_provider_history_retrievals ORDER BY retrieval_id"""
        ))
    assert len(audits) == 2
    assert all(row[0] == SESSION_1 and row[1] == SESSION_1 for row in audits)
    assert all(row[2] == "search_session_history" and row[3] <= 64 * 1024 for row in audits)


def test_history_search_stops_at_uncompressed_scan_budget(run_db, monkeypatch):
    service = _service_with_session(run_db)
    for message in ("first filler", "second target", "third target"):
        _archive(service,
            SESSION_1, {"type": "agent_message", "message": message},
            "2026-09-04T10:00:00+00:00",
        )
    with connect(run_db, readonly=True) as conn:
        first_size = conn.execute(
            "SELECT uncompressed_size FROM agent_provider_history_events WHERE sequence=1"
        ).fetchone()[0]
    monkeypatch.setattr("crem_agent.service._HISTORY_SEARCH_SCAN_BYTES", first_size + 1)

    first = service.search_session_history("target")
    second = service.search_session_history("target", cursor=first["next_cursor"])

    assert first["matches"] == [] and first["scanned_events"] == 1
    assert first["has_more"] is True
    assert second["matches"][0]["sequence"] == 2


def test_history_page_can_reconstruct_large_unicode_event_with_bounded_responses(run_db):
    service = _service_with_session(run_db)
    message = "αβγδ" * 9000
    _archive(service,
        SESSION_1, {"type": "agent_message", "message": message},
        "2026-09-04T10:00:00+00:00",
    )

    cursor = None
    fragments = []
    pages = 0
    while True:
        page = service.get_session_history_page(
            SESSION_1, cursor=cursor, max_bytes=28672,
        )
        assert len(json.dumps(page, sort_keys=True, separators=(",", ":")).encode()) <= 64 * 1024
        assert page["content_bytes"] <= 28672
        fragments.extend(record["content"] for record in page["records"])
        pages += 1
        if not page["has_more"]:
            break
        assert page["next_cursor"] != cursor
        cursor = page["next_cursor"]
        assert pages < 10

    reconstructed = json.loads("".join(fragments))
    assert reconstructed["event"]["message"] == message
    assert pages > 1


def test_history_page_advances_from_exact_event_boundary_cursor(run_db):
    service = _service_with_session(run_db)
    _archive(service,
        SESSION_1, {"type": "agent_message", "message": "first"},
        "2026-09-04T10:00:00+00:00",
    )
    _archive(service,
        SESSION_1, {"type": "agent_message", "message": "second"},
        "2026-09-04T10:00:01+00:00",
    )
    first = service.get_session_history_page(SESSION_1, limit=1)
    # A normal complete record advances to sequence 2. Recreate the equivalent
    # exact-end position for sequence 1 to exercise defensive cursor handling.
    from crem_agent.service import _history_cursor
    end_cursor = _history_cursor("provider-history-page", {
        "sequence": 1,
        "byte_offset": len(first["records"][0]["content"].encode()),
    })

    page = service.get_session_history_page(SESSION_1, cursor=end_cursor)

    assert page["records"][0]["sequence"] == 2
    assert "second" in page["records"][0]["content"]


def test_session_listing_uses_stable_cursor_without_exposing_archives(run_db):
    service = _service_with_session(run_db)
    _archive(service,
        SESSION_1, {"type": "agent_message", "message": "one"},
        "2026-09-04T10:00:00+00:00",
    )
    with connect(run_db) as conn:
        conn.execute(
            """UPDATE agent_provider_sessions SET status='RETIRED',retired_at=?,
               retirement_reason='TEST' WHERE session_id=?""",
            ("2026-09-04T10:00:01+00:00", SESSION_1),
        )
    service.register_provider_session(SESSION_2, "codex", "test-model")

    first = service.list_provider_sessions(limit=1)
    second = service.list_provider_sessions(limit=1, cursor=first["next_cursor"])

    assert first["has_more"] is True and second["has_more"] is False
    assert {first["sessions"][0]["session_id"], second["sessions"][0]["session_id"]} == {
        SESSION_1, SESSION_2,
    }
    assert "provider-history" not in json.dumps([first, second])


def test_history_integrity_failure_is_not_silently_returned(run_db):
    service = _service_with_session(run_db)
    _archive(service,
        SESSION_1, {"type": "agent_message", "message": "evidence"},
        "2026-09-04T10:00:00+00:00",
    )
    archive = next((run_db.parent / "provider-history").glob("*.jsonl.gz"))
    damaged = bytearray(archive.read_bytes())
    damaged[-4] ^= 0xFF
    archive.write_bytes(damaged)

    with pytest.raises(StateError, match="corrupt|integrity"):
        service.get_session_history_page(SESSION_1)


def test_trailing_events_can_be_archived_after_session_retirement(run_db):
    service = _service_with_session(run_db)
    with connect(run_db) as conn:
        conn.execute(
            """UPDATE agent_provider_sessions SET status='RETIRED',retired_at=?,
               retirement_reason='COMPLETED_ITERATION' WHERE session_id=?""",
            ("2026-09-04T10:00:00+00:00", SESSION_1),
        )

    result = _archive(service,
        SESSION_1, {"type": "turn.completed", "message": "final provider event"},
        "2026-09-04T10:00:01+00:00",
    )

    assert result["archived"] is True
    page = service.get_session_history_page(SESSION_1)
    assert "final provider event" in "".join(row["content"] for row in page["records"])


def test_provider_usage_is_reconstructed_across_terminal_and_retired_sessions(run_db):
    with connect(run_db) as conn:
        conn.execute(
            "UPDATE run_metadata SET agent_provider='claude',agent_model='test-model'"
        )
    service = AgentService(run_db)
    service.register_provider_session(SESSION_1, "claude", "test-model")
    _archive(service, SESSION_1, {
        "type": "assistant", "session_id": SESSION_1,
        "message": {"role": "assistant", "usage": {
            "input_tokens": 200, "cache_creation_input_tokens": 300,
            "cache_read_input_tokens": 500, "output_tokens": 700,
        }},
    }, "2026-09-04T10:00:00+00:00")
    _archive(service, SESSION_1, {
        "type": "result", "session_id": SESSION_1, "num_turns": 3, "usage": {
            "input_tokens": 2, "cache_creation_input_tokens": 3,
            "cache_read_input_tokens": 5, "output_tokens": 7,
        }, "total_cost_usd": 0.25,
    }, "2026-09-04T10:00:00+00:00")
    _archive(service, SESSION_1, {
        "type": "result", "session_id": SESSION_1, "num_turns": 3, "usage": {
            "input_tokens": 2, "cache_creation_input_tokens": 3,
            "cache_read_input_tokens": 5, "output_tokens": 7,
        }, "total_cost_usd": 0.25,
    }, "2026-09-04T10:00:00+00:00")
    with connect(run_db) as conn:
        conn.execute(
            """UPDATE agent_provider_sessions SET status='RETIRED',retired_at=?,
               retirement_reason='COMPLETED_ITERATION' WHERE session_id=?""",
            ("2026-09-04T10:00:01+00:00", SESSION_1),
        )
    service.register_provider_session(SESSION_2, "claude", "test-model")
    _archive(service, SESSION_2, {
        "type": "result", "session_id": SESSION_2, "num_turns": 4, "usage": {
            "input_tokens": 13, "cache_creation_input_tokens": 17,
            "cache_read_input_tokens": 19, "output_tokens": 23,
        }, "total_cost_usd": 0.75,
    }, "2026-09-04T10:00:02+00:00")
    with connect(run_db) as conn:
        conn.execute(
            """UPDATE agent_provider_sessions SET status='TERMINAL',retired_at=?,
               retirement_reason='RUN_TERMINAL' WHERE session_id=?""",
            ("2026-09-04T10:00:03+00:00", SESSION_2),
        )

    assert service.provider_usage() == {
        "provider": "claude", "status": "COMPLETE", "complete": True,
        "sessions_count": 2, "records": 2, "missing_terminal_sessions": 0,
        "conflicting_terminal_sessions": 0, "input_tokens": 15,
        "cache_write_tokens": 20, "cache_read_tokens": 24,
        "output_tokens": 30, "reasoning_output_tokens": 0,
        "listed_cost_usd": 1.0,
    }


def test_history_tools_are_available_through_isolated_rpc_boundary(tmp_path, run_db):
    store = RunStore(tmp_path / "runs", tmp_path / "exports")
    run_dir = store.create_run_layout("history-run")
    with connect(run_db, readonly=True) as source, connect(run_dir / "run.sqlite") as target:
        source.backup(target)
    with connect(run_dir / "run.sqlite") as conn:
        conn.execute("UPDATE run_metadata SET agent_model='test-model'")
    service = AgentService(run_dir / "run.sqlite")
    service.register_provider_session(SESSION_1, "codex", "test-model")
    _archive(service,
        SESSION_1, {"type": "agent_message", "message": "zinc coordination evidence"},
        "2026-09-04T10:00:00+00:00",
    )
    server = AgentRPCServer(tmp_path / "agent.sock", store, service_factory=AgentService)

    listing = server.dispatch({
        "run_id": "history-run", "tool": "list_provider_sessions", "params": {},
    })
    search = server.dispatch({
        "run_id": "history-run", "tool": "search_session_history",
        "params": {"query": "zinc"},
    })
    page = server.dispatch({
        "run_id": "history-run", "tool": "get_session_history_page",
        "params": {"session_id": SESSION_1},
    })

    assert listing["sessions"][0]["session_id"] == SESSION_1
    assert search["matches"][0]["session_id"] == SESSION_1
    assert "zinc coordination evidence" in page["records"][0]["content"]
    with pytest.raises(ConfigurationError, match="history cursor"):
        server.dispatch({
            "run_id": "history-run", "tool": "get_session_history_page",
            "params": {"session_id": SESSION_1, "cursor": listing["next_cursor"] or "invalid"},
        })
