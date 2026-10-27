from __future__ import annotations

import json
import math
from collections.abc import Iterable
from pathlib import Path

from .errors import ConfigurationError


USAGE_FIELDS = (
    "input_tokens", "cache_write_tokens", "cache_read_tokens", "output_tokens",
    "reasoning_output_tokens",
)


def usage_value(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _claude_cache_creation_tokens(usage: dict) -> int:
    if "cache_creation_input_tokens" in usage:
        return usage_value(usage.get("cache_creation_input_tokens"))
    creation = usage.get("cache_creation")
    if not isinstance(creation, dict):
        return 0
    return sum(
        usage_value(value.get("input_tokens"))
        for value in creation.values() if isinstance(value, dict)
    )


def _nonnegative_number(value: object) -> int | float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    if value < 0 or not math.isfinite(value):
        return 0
    return value


def _claude_usage_tuple(event: dict) -> tuple[int, int, int, int, int, int | float]:
    usage = event["usage"]
    return (
        usage_value(usage.get("input_tokens")),
        _claude_cache_creation_tokens(usage),
        usage_value(usage.get("cache_read_input_tokens")),
        usage_value(usage.get("output_tokens")),
        usage_value(usage.get("reasoning_output_tokens")),
        _nonnegative_number(event.get("total_cost_usd")),
    )


def _codex_usage_tuple(event: dict) -> tuple[int, int, int, int, int]:
    usage = event["usage"]
    return (
        usage_value(usage.get("input_tokens")),
        usage_value(usage.get("cache_write_input_tokens")),
        usage_value(usage.get("cached_input_tokens")),
        usage_value(usage.get("output_tokens")),
        usage_value(usage.get("reasoning_output_tokens")),
    )


def _summarize_claude_events(events: list[object]) -> dict | None:
    observed_sessions: set[str] = set()
    terminal_usage: dict[
        str, dict[int, set[tuple[int, int, int, int, int, int | float]]]
    ] = {}
    for index, stored in enumerate(events):
        event = stored.get("event", stored) if isinstance(stored, dict) else None
        if not isinstance(event, dict):
            continue
        archived_session = stored.get("provider_session_id") if isinstance(stored, dict) else None
        event_session = event.get("session_id")
        session_id = archived_session if isinstance(archived_session, str) else event_session
        if isinstance(session_id, str) and session_id:
            observed_sessions.add(session_id)
        if event.get("type") != "result" or not isinstance(event.get("usage"), dict):
            continue
        # A real Claude terminal result contains a session ID. Keep malformed
        # terminal records visible as their own incomplete scope rather than
        # merging unrelated invocations.
        if not isinstance(session_id, str) or not session_id:
            session_id = f"__unscoped_terminal_{index}"
            observed_sessions.add(session_id)
        num_turns = event.get("num_turns")
        if isinstance(num_turns, bool) or not isinstance(num_turns, int) or num_turns < 0:
            # Older/synthetic result records may lack num_turns. Their stream
            # position is still a stable terminal boundary within this input.
            num_turns = index
        terminal_usage.setdefault(session_id, {}).setdefault(num_turns, set()).add(
            _claude_usage_tuple(event)
        )

    if not observed_sessions:
        return None

    conflicting = {
        session
        for session, boundaries in terminal_usage.items()
        if any(len(values) > 1 for values in boundaries.values())
    }
    missing = observed_sessions - terminal_usage.keys()
    valid = {
        session: next(iter(boundaries[max(boundaries)]))
        for session, boundaries in terminal_usage.items()
        if session not in conflicting
    }
    totals = {field: 0 for field in USAGE_FIELDS}
    listed_cost = 0.0
    for values in valid.values():
        for field, value in zip(USAGE_FIELDS, values[:5], strict=True):
            totals[field] += value
        listed_cost += float(values[5])

    status = "INCONSISTENT" if conflicting else "INCOMPLETE" if missing else "COMPLETE"
    return {
        "provider": "claude",
        "status": status,
        "complete": status == "COMPLETE",
        "sessions_count": len(observed_sessions),
        "records": len(valid),
        "missing_terminal_sessions": len(missing),
        "conflicting_terminal_sessions": len(conflicting),
        **totals,
        "listed_cost_usd": listed_cost,
    }


def _summarize_codex_events(events: list[object]) -> dict | None:
    observed_sessions: set[str] = set()
    observed_turns: set[tuple[str, str, int]] = set()
    terminal_usage: dict[tuple[str, str, int], set[tuple[int, int, int, int, int]]] = {}
    for index, stored in enumerate(events):
        event = stored.get("event", stored) if isinstance(stored, dict) else None
        if not isinstance(event, dict):
            continue
        archived_session = stored.get("provider_session_id") if isinstance(stored, dict) else None
        if isinstance(archived_session, str) and archived_session:
            observed_sessions.add(archived_session)
            session_scope = archived_session
        else:
            session_scope = "__unscoped"
        invocation_id = (
            stored.get("provider_invocation_id") if isinstance(stored, dict) else None
        )
        turn_index = stored.get("provider_turn_index") if isinstance(stored, dict) else None
        has_stable_identity = (
            isinstance(invocation_id, str) and bool(invocation_id)
            and isinstance(turn_index, int) and not isinstance(turn_index, bool)
            and turn_index > 0
        )
        # Legacy local event logs lack runner-generated turn identities. Keep
        # each completion distinct rather than risking false deduplication.
        identity = (
            (session_scope, invocation_id, turn_index)
            if has_stable_identity
            else (session_scope, f"__legacy_event_{index}", 1)
        )
        event_type = event.get("type")
        if event_type in {"turn.started", "turn.completed"}:
            observed_turns.add(identity)
        if event_type == "turn.completed" and isinstance(event.get("usage"), dict):
            terminal_usage.setdefault(identity, set()).add(_codex_usage_tuple(event))

    if not observed_turns and not terminal_usage:
        return None
    conflicting = {
        identity for identity, values in terminal_usage.items() if len(values) > 1
    }
    missing = observed_turns - terminal_usage.keys()
    valid = {
        identity: next(iter(values))
        for identity, values in terminal_usage.items()
        if identity not in conflicting
    }
    totals = {field: 0 for field in USAGE_FIELDS}
    for values in valid.values():
        for field, value in zip(USAGE_FIELDS, values, strict=True):
            totals[field] += value
    status = "INCONSISTENT" if conflicting else "INCOMPLETE" if missing else "COMPLETE"
    return {
        "provider": "codex",
        "status": status,
        "complete": status == "COMPLETE",
        "sessions_count": len(observed_sessions),
        "turns_count": len(observed_turns),
        "records": len(valid),
        "missing_terminal_turns": len(missing),
        "conflicting_terminal_turns": len(conflicting),
        **totals,
    }


def _summarize_local_events(events: list[object]) -> dict | None:
    observed_sessions: set[str] = set()
    fields = (*USAGE_FIELDS, "total_tokens")
    requests: dict[tuple, dict[str, set[int]]] = {}
    sources: dict[tuple, set[str]] = {}
    failed_requests: set[tuple] = set()
    # A partial archive may lack the response ID. Resolve its runner identity
    # only when that identity identifies exactly one reported request.
    request_aliases: dict[tuple, set[str]] = {}
    for stored in events:
        if not isinstance(stored, dict):
            continue
        event = stored.get("event", stored)
        if not isinstance(event, dict) or event.get("type") not in {
            "local.request.completed", "local.request.failed",
        }:
            continue
        details = event.get("details")
        telemetry = details.get("telemetry") if isinstance(details, dict) else None
        telemetry = telemetry if isinstance(telemetry, dict) else {}
        session = stored.get("provider_session_id")
        if not isinstance(session, str) or not session:
            session = telemetry.get("provider_session_id")
        session = session if isinstance(session, str) and session else "__unscoped"
        request = (telemetry if event.get("type") == "local.request.failed" else event).get("request_id")
        invocation, turn = stored.get("provider_invocation_id"), stored.get("provider_turn_index")
        if (isinstance(request, str) and request and isinstance(invocation, str)
                and invocation and isinstance(turn, int) and not isinstance(turn, bool)
                and turn > 0):
            request_aliases.setdefault((session, invocation, turn), set()).add(request)
    for index, stored in enumerate(events):
        event = stored.get("event", stored) if isinstance(stored, dict) else None
        if not isinstance(event, dict):
            continue
        details = event.get("details")
        telemetry = details.get("telemetry") if isinstance(details, dict) else None
        telemetry = telemetry if isinstance(telemetry, dict) else {}
        session_id = stored.get("provider_session_id") if isinstance(stored, dict) else None
        if not isinstance(session_id, str) or not session_id:
            session_id = telemetry.get("provider_session_id")
        if not isinstance(session_id, str) or not session_id:
            session_id = "__unscoped"
        event_type = event.get("type")
        if event_type not in {"local.request.completed", "local.request.failed"}:
            continue
        observed_sessions.add(session_id)
        failed = event_type == "local.request.failed"
        request_id = telemetry.get("request_id") if failed else event.get("request_id")
        if isinstance(request_id, str) and request_id:
            identity = (session_id, "request", request_id)
        else:
            invocation = stored.get("provider_invocation_id")
            turn = stored.get("provider_turn_index")
            event_key = stored.get("provider_event_key")
            if (isinstance(invocation, str) and invocation and isinstance(turn, int)
                    and not isinstance(turn, bool) and turn > 0):
                aliases = request_aliases.get((session_id, invocation, turn), set())
                identity = (
                    (session_id, "request", next(iter(aliases))) if len(aliases) == 1
                    else (session_id, "turn", invocation, turn)
                )
            elif isinstance(event_key, str) and event_key:
                identity = (session_id, "event", event_key)
            else:
                # No stable identity: do not collapse unrelated legacy requests.
                identity = (session_id, "legacy", index)
        if failed:
            failed_requests.add(identity)
        usage = telemetry if failed else event.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        names = (
            ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens",
             "output_tokens", "reasoning_tokens", "total_tokens") if failed else
            ("prompt_tokens", "cache_creation_input_tokens", "cache_read_input_tokens",
             "completion_tokens", "reasoning_output_tokens", "total_tokens")
        )
        counters = requests.setdefault(identity, {field: set() for field in fields})
        for field, name in zip(fields, names, strict=True):
            value = usage.get(name)
            # Completed local events use zero as a placeholder for unreported
            # reasoning. It must not conflict with later reported telemetry.
            if (not failed and field == "reasoning_output_tokens"
                    and usage.get("reasoning_output_tokens_source") == "unreported"
                    and value == 0):
                continue
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                counters[field].add(value)
        reasoning_source = usage.get("reasoning_output_tokens_source")
        if failed:
            value = usage.get("reasoning_tokens")
            reasoning_source = (
                "reported" if usage_value(value) > 0 else "reported_zero"
                if isinstance(value, int) and not isinstance(value, bool) and value == 0
                else "unreported"
            )
        if reasoning_source not in {"reported", "reported_zero", "unreported"}:
            reasoning_source = "unreported"
        sources.setdefault(identity, set()).add(reasoning_source)
    if not requests:
        return None
    conflicting = {
        identity for identity, counters in requests.items()
        if any(len(values) > 1 for values in counters.values())
    }
    valid = {
        identity: {field: next(iter(values)) if values else None
                   for field, values in counters.items()}
        for identity, counters in requests.items() if identity not in conflicting
    }
    # Input/output are required for all requests. Failed telemetry also promises
    # nullable reasoning/total counters: keep their absence explicitly incomplete.
    # Optional cache counters do not determine terminal completeness.
    missing = {
        identity for identity, values in valid.items()
        if any(values[field] is None for field in (
            ("input_tokens", "output_tokens", "reasoning_output_tokens", "total_tokens")
            if identity in failed_requests else ("input_tokens", "output_tokens")
        ))
    }
    totals = {
        field: sum(values[field] or 0 for values in valid.values()) for field in USAGE_FIELDS
    }
    missing_fields = {
        field: sum(values[field] is None for values in valid.values()) for field in fields
    }
    status = "INCONSISTENT" if conflicting else "INCOMPLETE" if missing else "COMPLETE"
    reasoning_sources = {
        ("reported_zero" if values["reasoning_output_tokens"] == 0 else "reported")
        if sources[identity] - {"unreported"} and values["reasoning_output_tokens"] is not None
        else "unreported"
        for identity, values in valid.items()
    }
    reasoning_source = (
        next(iter(reasoning_sources)) if len(reasoning_sources) == 1
        else "mixed" if reasoning_sources else "unreported"
    )
    return {
        "provider": "local", "status": status, "complete": status == "COMPLETE",
        "sessions_count": len(observed_sessions),
        "records": sum(any(value is not None for value in values.values())
                       for values in valid.values()),
        "conflicting_terminal_sessions": 0,
        "missing_terminal_sessions": 0,
        "conflicting_terminal_turns": len(conflicting),
        "missing_terminal_turns": len(missing),
        "turns_count": len(requests),
        **totals,
        "missing_usage_fields": missing_fields,
        "reasoning_output_tokens_source": reasoning_source,
    }


def summarize_provider_events(events: Iterable[object], provider: str) -> dict | None:
    """Deduplicate and total provider-reported usage from stored event objects."""
    if provider not in {"claude", "codex", "local"}:
        raise ConfigurationError(f"unsupported autonomous agent provider: {provider}")
    stored_events = list(events)
    if provider == "claude":
        return _summarize_claude_events(stored_events)
    if provider == "codex":
        return _summarize_codex_events(stored_events)
    return _summarize_local_events(stored_events)


def summarize_provider_usage(event_log: Path, provider: str) -> dict | None:
    """Summarize provider usage from a local sanitized JSONL event log."""
    try:
        stream = event_log.open(encoding="utf-8")
    except OSError:
        return None
    with stream:
        def events():
            for line in stream:
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    continue

        return summarize_provider_events(events(), provider)
