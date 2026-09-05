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


def summarize_provider_events(events: Iterable[object], provider: str) -> dict | None:
    """Deduplicate and total provider-reported usage from stored event objects."""
    if provider not in {"claude", "codex"}:
        raise ConfigurationError(f"unsupported autonomous agent provider: {provider}")
    stored_events = list(events)
    if provider == "claude":
        return _summarize_claude_events(stored_events)
    totals = {field: 0 for field in USAGE_FIELDS}
    records = 0
    for stored in stored_events:
        event = stored.get("event", stored) if isinstance(stored, dict) else None
        if not isinstance(event, dict):
            continue
        if event.get("type") == "turn.completed" and isinstance(event.get("usage"), dict):
            usage = event["usage"]
            totals["input_tokens"] += usage_value(usage.get("input_tokens"))
            totals["cache_write_tokens"] += usage_value(usage.get("cache_write_input_tokens"))
            totals["cache_read_tokens"] += usage_value(usage.get("cached_input_tokens"))
            totals["output_tokens"] += usage_value(usage.get("output_tokens"))
            totals["reasoning_output_tokens"] += usage_value(usage.get("reasoning_output_tokens"))
            records += 1
    if records == 0:
        return None
    return {"provider": provider, "records": records, **totals}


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
