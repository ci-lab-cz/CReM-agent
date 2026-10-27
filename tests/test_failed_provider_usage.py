from copy import deepcopy

import pytest

from crem_agent.provider_usage import summarize_provider_events


def failed(request_id="r1", session="s1", **overrides):
    telemetry = {
        "request_id": request_id, "input_tokens": 100, "output_tokens": 20,
        "reasoning_tokens": 15, "total_tokens": 120,
        "cache_read_input_tokens": 30, "cache_creation_input_tokens": 5,
    }
    telemetry.update(overrides)
    return {
        "provider_session_id": session, "provider_event_key": "failure-key",
        "event": {"type": "local.request.failed", "details": {"telemetry": telemetry}},
    }


def summarize(*events):
    return summarize_provider_events(events, "local")


def test_full_failed_usage_is_counted_once_without_reasoning_double_count():
    event = failed()
    summary = summarize(event, deepcopy(event))
    assert summary["status"] == "COMPLETE"
    assert summary["records"] == summary["turns_count"] == 1
    assert summary["input_tokens"] == 100
    assert summary["output_tokens"] == 20
    assert summary["reasoning_output_tokens"] == 15
    assert "total_tokens" not in summary  # Preserve the existing public total keys.
    assert summary["cache_read_tokens"] == 30
    assert summary["cache_write_tokens"] == 5
    assert summary["reasoning_output_tokens_source"] == "reported"
    assert not any(summary["missing_usage_fields"].values())


def test_missing_failure_telemetry_remains_incomplete_and_deduplicated():
    event = failed()
    event["event"]["details"] = {}
    summary = summarize(event, event)
    assert summary["status"] == "INCOMPLETE"
    assert summary["missing_terminal_turns"] == summary["turns_count"] == 1
    assert summary["input_tokens"] == summary["output_tokens"] == 0
    assert summary["records"] == 0
    assert all(value == 1 for value in summary["missing_usage_fields"].values())
    assert summary["reasoning_output_tokens_source"] == "unreported"


@pytest.mark.parametrize("field,summary_field", [
    ("input_tokens", "input_tokens"), ("output_tokens", "output_tokens"),
    ("reasoning_tokens", "reasoning_output_tokens"), ("total_tokens", "total_tokens"),
])
@pytest.mark.parametrize("value", [None, True, -1, 1.5, "10"])
def test_missing_or_invalid_counters_are_never_guessed(field, summary_field, value):
    summary = summarize(failed(**{field: value}))
    assert summary["status"] == "INCOMPLETE"
    if summary_field != "total_tokens":
        assert summary[summary_field] == 0
    assert summary["missing_usage_fields"][summary_field] == 1
    assert summary["missing_terminal_turns"] == 1


def test_partial_records_merge_reported_values_without_order_dependence():
    first = failed(output_tokens=None, total_tokens=None, reasoning_tokens=None)
    second = failed(input_tokens=None, cache_read_input_tokens=None)
    summary = summarize(first, second)
    assert summary == summarize(second, first)
    assert summary["status"] == "COMPLETE"
    assert summary["input_tokens"] == 100
    assert summary["output_tokens"] == 20
    assert summary["turns_count"] == 1
    assert summary["reasoning_output_tokens_source"] == "reported"


def test_completed_and_failed_same_request_are_not_added_twice():
    completed = {
        "provider_session_id": "s1", "provider_event_key": "completion-key",
        "event": {"type": "local.request.completed", "request_id": "r1",
                  "usage": {"prompt_tokens": 100, "completion_tokens": 20,
                            "reasoning_output_tokens": 15}},
    }
    summary = summarize(failed(), completed)
    assert summary == summarize(completed, failed())
    assert summary["status"] == "COMPLETE"
    assert summary["turns_count"] == summary["records"] == 1
    assert summary["input_tokens"] == 100
    completed["event"]["usage"]["prompt_tokens"] = 101
    conflict = summarize(failed(), completed)
    assert conflict["status"] == "INCONSISTENT"
    assert conflict["conflicting_terminal_turns"] == 1
    assert conflict["input_tokens"] == conflict["records"] == 0


def test_unreported_completed_reasoning_placeholder_is_not_a_conflict():
    completed = {
        "provider_session_id": "s1",
        "event": {"type": "local.request.completed", "request_id": "r1",
                  "usage": {"prompt_tokens": 100, "completion_tokens": 20,
                            "reasoning_output_tokens": 0,
                            "reasoning_output_tokens_source": "unreported"}},
    }
    summary = summarize(completed, failed())
    assert summary["status"] == "COMPLETE"
    assert summary["reasoning_output_tokens"] == 15
    assert summary["turns_count"] == 1


@pytest.mark.parametrize("field", [
    "input_tokens", "output_tokens", "reasoning_tokens", "total_tokens",
    "cache_read_input_tokens", "cache_creation_input_tokens",
])
def test_conflicting_reported_counters_exclude_whole_request(field):
    conflict = failed(**{field: 999})
    summary = summarize(failed(), conflict, failed(request_id="r2"))
    assert summary["status"] == "INCONSISTENT"
    assert summary["conflicting_terminal_turns"] == 1
    assert summary["records"] == 1
    assert summary["turns_count"] == 2
    assert summary["input_tokens"] == 100
    assert summary["output_tokens"] == 20


def test_request_identity_is_session_scoped_and_precedes_archive_key():
    summary = summarize(failed(), failed(session="s2"), failed(request_id="r2"))
    assert summary["sessions_count"] == 2
    assert summary["turns_count"] == 3
    assert summary["input_tokens"] == 300


def test_request_and_archive_key_namespaces_do_not_collide():
    summary = summarize(failed(request_id="failure-key"), failed(request_id=None))
    assert summary["turns_count"] == 2


def test_identity_fallbacks_and_legacy_events():
    event = failed(request_id=None)
    event.pop("provider_event_key")
    assert summarize(event, event)["turns_count"] == 2
    event.update(provider_invocation_id="invocation", provider_turn_index=1)
    assert summarize(event, event)["turns_count"] == 1
    other = deepcopy(event)
    other["provider_turn_index"] = 2
    assert summarize(event, other)["turns_count"] == 2


def test_telemetry_session_used_for_unwrapped_failure():
    event = failed()["event"]
    event["details"]["telemetry"]["provider_session_id"] = "s1"
    assert summarize(event, failed())["turns_count"] == 1


def test_zero_is_reported_and_optional_cache_absence_is_visible():
    summary = summarize(failed(
        input_tokens=0, output_tokens=0, reasoning_tokens=0, total_tokens=0,
        cache_read_input_tokens=None, cache_creation_input_tokens=None,
    ))
    assert summary["status"] == "COMPLETE"
    assert summary["reasoning_output_tokens_source"] == "reported_zero"
    assert summary["missing_usage_fields"]["cache_read_tokens"] == 1
    assert summary["missing_usage_fields"]["cache_write_tokens"] == 1


def test_unrelated_events_and_private_telemetry_are_not_in_summary():
    event = failed(reasoning_content="private reasoning", credential="secret")
    summary = summarize(event, {"event": {"type": "local.prompt"}})
    assert summary == summarize(failed())
    assert summarize({"event": {"type": "local.prompt"}}) is None


def test_partial_request_id_is_resolved_by_runner_turn_in_either_order():
    complete = failed()
    partial = failed(request_id=None, reasoning_tokens=None, total_tokens=None)
    for event in (complete, partial):
        event.update(provider_invocation_id="inv", provider_turn_index=1)
    result = summarize(complete, partial)
    assert result == summarize(partial, complete)
    assert result["turns_count"] == 1
    assert result["input_tokens"] == 100
    assert result["status"] == "COMPLETE"


def test_multiple_request_ids_in_one_turn_are_not_falsely_merged():
    events = [failed(), failed(request_id="r2"), failed(request_id=None)]
    for event in events:
        event.update(provider_invocation_id="inv", provider_turn_index=1)
    result = summarize(*events)
    assert result["turns_count"] == 3
    assert result["input_tokens"] == 300


def test_reasoning_source_metadata_does_not_override_matching_counters():
    completed = {
        "provider_session_id": "s1",
        "event": {"type": "local.request.completed", "request_id": "r1",
                  "usage": {"prompt_tokens": 100, "completion_tokens": 20,
                            "reasoning_output_tokens": 0,
                            "reasoning_output_tokens_source": "reported"}},
    }
    result = summarize(completed, failed(reasoning_tokens=0))
    assert result["status"] == "COMPLETE"
    assert result["reasoning_output_tokens"] == 0
