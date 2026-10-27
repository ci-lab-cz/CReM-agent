"""Pure, restart-safe advisory policy for local-provider scientific progress."""

from .errors import StateError

ACTION_WINDOW = 8
MAX_REMINDERS = 2

PROGRESS_REMINDER_TEXT = (
    "What evidence is still missing to choose the next experiment? Use existing "
    "evidence to select a justified next action, or explain why further analysis "
    "will change that choice. Reuse existing valid READY candidate proofs where "
    "applicable rather than regenerating committed work."
)

_SEED_FIELDS = ("seeds", "successfully_docked_seeds")
_GENERATION_FIELDS = (
    "crem_products_returned",
    "candidate_tokens_created",
    "unique_candidates_submitted",
    "pending_candidate_dockings",
    "successful_candidate_dockings",
    "failed_candidate_dockings",
    "not_docked_candidates",
)
_FIELDS = _SEED_FIELDS + _GENERATION_FIELDS


def _counter(value: object) -> bool:
    return type(value) is int and value >= 0


def _fingerprint(run_state: dict) -> dict:
    if not isinstance(run_state, dict):
        raise StateError("local progress requires an authoritative run-state object")
    metrics = run_state.get("generation_metrics", {})
    if not isinstance(metrics, dict):
        raise StateError("local progress generation_metrics must be an object")
    result = {key: run_state.get(key, 0) for key in _SEED_FIELDS}
    result.update({key: metrics.get(key, 0) for key in _GENERATION_FIELDS})
    if not all(_counter(value) for value in result.values()):
        raise StateError("local progress milestone counters must be nonnegative integers")
    return result


def _validate(persisted: dict) -> None:
    if not isinstance(persisted, dict) or set(persisted) != {
        "fingerprint", "actions_without_progress", "reminders_issued"
    }:
        raise StateError("invalid persisted local progress fields")
    fingerprint = persisted["fingerprint"]
    actions = persisted["actions_without_progress"]
    reminders = persisted["reminders_issued"]
    if (
        not isinstance(fingerprint, dict)
        or set(fingerprint) != set(_FIELDS)
        or not all(_counter(value) for value in fingerprint.values())
        or not _counter(actions)
        or not _counter(reminders)
    ):
        raise StateError("invalid persisted local progress counters or fingerprint")
    if reminders != min(actions // ACTION_WINDOW, MAX_REMINDERS):
        raise StateError("inconsistent persisted local progress reminder allowance")


def initialize_progress(run_state: dict, persisted: dict | None = None) -> dict:
    """Initialize without counting an action; validate before any milestone reset."""
    if persisted is not None:
        _validate(persisted)
    fingerprint = _fingerprint(run_state)
    if persisted is not None and persisted["fingerprint"] == fingerprint:
        return {**persisted, "fingerprint": fingerprint}
    return {
        "fingerprint": fingerprint,
        "actions_without_progress": 0,
        "reminders_issued": 0,
    }


def advance_progress(persisted: dict, run_state: dict) -> tuple[dict, str | None]:
    """Count one completed action if its authoritative milestone is unchanged."""
    state = initialize_progress(run_state, persisted)
    if (
        run_state.get("stopped") is True
        or run_state.get("run_status") == "STOPPED"
        or state["fingerprint"] != persisted["fingerprint"]
    ):
        return state, None
    state["actions_without_progress"] += 1
    actions = state["actions_without_progress"]
    if actions % ACTION_WINDOW == 0 and state["reminders_issued"] < MAX_REMINDERS:
        state["reminders_issued"] += 1
        return state, "remind"
    return state, None
