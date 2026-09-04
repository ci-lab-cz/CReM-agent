from __future__ import annotations

import json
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


def summarize_provider_events(events: Iterable[object], provider: str) -> dict | None:
    """Deduplicate and total provider-reported usage from stored event objects."""
    if provider not in {"claude", "codex"}:
        raise ConfigurationError(f"unsupported autonomous agent provider: {provider}")
    totals = {field: 0 for field in USAGE_FIELDS}
    records = 0
    seen_requests = set()
    for stored in events:
        event = stored.get("event", stored) if isinstance(stored, dict) else None
        if not isinstance(event, dict):
            continue
        if provider == "claude":
            message = event.get("message")
            if not isinstance(message, dict) or message.get("role") != "assistant":
                continue
            usage = message.get("usage")
            request_id = event.get("request_id")
            if not isinstance(usage, dict) or not isinstance(request_id, str) or not request_id:
                continue
            scope = stored.get("provider_session_id") if isinstance(stored, dict) else None
            request_key = (scope, request_id)
            if request_key in seen_requests:
                continue
            seen_requests.add(request_key)
            totals["input_tokens"] += usage_value(usage.get("input_tokens"))
            totals["cache_write_tokens"] += _claude_cache_creation_tokens(usage)
            totals["cache_read_tokens"] += usage_value(usage.get("cache_read_input_tokens"))
            totals["output_tokens"] += usage_value(usage.get("output_tokens"))
            records += 1
        elif event.get("type") == "turn.completed" and isinstance(event.get("usage"), dict):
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
