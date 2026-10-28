from __future__ import annotations

import ctypes
import fcntl
import hashlib
from importlib import resources
import itertools
import json
import logging
import os
import re
import selectors
import signal
import secrets
import sqlite3
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from .errors import AgentToolError, ConfigurationError, HardContextRefusalError, LocalProviderError, StateError
from .cli_support import error_envelope
from .local_provider import (LOCAL_API_KEY_ENV, LOCAL_PREFLIGHT_METADATA_ENV,
                             DEFAULT_PREFLIGHT_SAMPLES, LOCAL_SYSTEM_PROMPT, MAX_COMMAND_BYTES,
                             LocalHTTPProvider, LocalProviderConfig)
from .provider_usage import (USAGE_FIELDS as _USAGE_FIELDS,
                             summarize_provider_usage, usage_value)
from .rpc import DEFAULT_SOCKET, call as rpc_call
from .service import AgentService
from .crem_adapter import CREM_SIZE_GUIDANCE
from .tool_api import (ALLOWED_TOOLS, ALIAS_TOOLS as _ALIAS_TOOLS, RUNNER_MANAGED_TOOLS, TOOL_PARAM_SCHEMAS, TOOL_PARAM_TYPES,
                       PATH_STEP_REQUIRED_TYPES, PATH_STEP_OPTIONAL_TYPES,
                       dispatch_tool, validate_tool_params)
from .util import canonical_json, sanitize_provider_event, utcnow


_MAX_PROVIDER_EVENT_CHARS = 24 * 1024 * 1024


_SAFE_ENV_NAMES = frozenset({
    "HOME", "USER", "LOGNAME", "SHELL", "PATH", "TERM", "COLORTERM",
    "LANG", "LANGUAGE", "LC_ALL", "TMPDIR", "TMP", "TEMP", "CODEX_HOME",
    "CLAUDE_CONFIG_DIR",
    "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME",
    "CONDA_PREFIX", "CONDA_DEFAULT_ENV", "VIRTUAL_ENV", "LD_LIBRARY_PATH",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
    "CREM_AGENT_FILESYSTEM_ISOLATED", "CREM_AGENT_PROTEIN_H_PATH",
})
_SAFE_ENV_PREFIXES = (
    "CUDA_", "NVIDIA_", "SLURM_", "OMP_", "MKL_", "OPENBLAS_",
    "APPTAINER_", "SINGULARITY_",
)
LOGGER = logging.getLogger(__name__)
_SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{7,255}$")
_MANAGEMENT_TOKEN_ENV = "CREM_AGENT_MANAGEMENT_TOKEN"
_AGENT_SESSION_TOKEN_ENV = "CREM_AGENT_SESSION_TOKEN"
# A measured prompt can grow by an assistant action, a command result, and the
# checkpoint instruction before rollover. Keep a deterministic reserve for that
# unmeasured growth instead of treating max_output_tokens as the only headroom.
LOCAL_ROLLOVER_RESERVE_TOKENS = 4_096
_LOCAL_CHECKPOINT_PROMPT_RESERVE_BYTES = 2_048
_MIN_LOCAL_COMMAND_RESULT_BYTES = 256
# A practical estimate for deciding when to cross the soft rollover threshold.
# Hard context-capacity checks below use one byte per token instead.
_LOCAL_CONTEXT_BYTES_PER_TOKEN = 2
_LOCAL_HARD_CAPACITY_BYTES_PER_TOKEN = 1
_LOCAL_CHAT_TEMPLATE_RESERVE_TOKENS = 64
_MAX_PROVIDER_EVENT_CHARS = 24 * 1024 * 1024


def _projected_context_tokens(peak_context_tokens: int, *payload_bytes: int,
                              bytes_per_token: int = _LOCAL_CONTEXT_BYTES_PER_TOKEN) -> int:
    """Project context tokens from measured tokens plus UTF-8 byte counts."""
    if (isinstance(peak_context_tokens, bool) or not isinstance(peak_context_tokens, int)
            or peak_context_tokens < 0
            or isinstance(bytes_per_token, bool) or not isinstance(bytes_per_token, int)
            or bytes_per_token <= 0
            or any(isinstance(size, bool) or not isinstance(size, int) or size < 0
                   for size in payload_bytes)):
        raise ValueError(
            "context projection inputs must be non-negative integers and bytes_per_token positive"
        )
    return peak_context_tokens + sum(
        (size + bytes_per_token - 1) // bytes_per_token
        for size in payload_bytes
    )


def _available_local_result_bytes(checkpoint_input_limit: int, peak_context_tokens: int,
                                  action_content_bytes: int) -> int:
    # The hard capacity guard must be safe even for payloads that tokenize at one
    # token per source byte.  The softer 2-byte estimate remains appropriate for
    # rollover timing and avoids the archived 20-KB-result false-positive loop.
    used_tokens = _projected_context_tokens(
        peak_context_tokens, action_content_bytes, _LOCAL_CHECKPOINT_PROMPT_RESERVE_BYTES,
        bytes_per_token=_LOCAL_HARD_CAPACITY_BYTES_PER_TOKEN,
    )
    return (
        max(checkpoint_input_limit - used_tokens, 0)
        * _LOCAL_HARD_CAPACITY_BYTES_PER_TOKEN
    )


def _projected_local_request_tokens(messages: list[dict], observed_tokens: int) -> int:
    """Conservatively bound the next prompt from the last measured request."""
    if (isinstance(observed_tokens, bool) or not isinstance(observed_tokens, int)
            or observed_tokens < 0):
        raise ValueError("observed_tokens must be a non-negative integer")
    start = 0
    if observed_tokens:
        # A new invocation appends exactly one user prompt. If the preceding
        # response was deliberately not replayed, there is no assistant marker;
        # the existing messages were nevertheless part of the measured request.
        start = max(len(messages) - 1, 0)
        for index in range(len(messages) - 1, -1, -1):
            if messages[index].get("role") == "assistant":
                # The latest assistant message is output from the measured request,
                # so it and everything after it are new input for the next request.
                start = index
                break
    new_messages = messages[start:]
    content_bytes = 0
    for message in new_messages:
        content = message.get("content")
        if not isinstance(content, str):
            raise ValueError("local provider message content must be text")
        content_bytes += len(content.encode("utf-8"))
    return (
        observed_tokens
        + content_bytes // _LOCAL_HARD_CAPACITY_BYTES_PER_TOKEN
        + _LOCAL_CHAT_TEMPLATE_RESERVE_TOKENS * (len(new_messages) + 1)
    )


def _mark_local_context_rollover(state: dict, *, observed_tokens: int,
                                 projected_tokens: int, threshold_tokens: int,
                                 reason: str) -> None:
    state["context_rollover_required"] = True
    state["last_rollover_projection"] = {
        "observed_context_tokens": observed_tokens,
        "projected_context_tokens": projected_tokens,
        "threshold_tokens": threshold_tokens,
        "reason": reason,
    }
    print(
        f"[{utcnow()}] CREM-AGENT stage=context-rollover reason={reason} "
        f"observed_context_tokens={observed_tokens} "
        f"projected_context_tokens={projected_tokens} "
        f"threshold_tokens={threshold_tokens}",
        flush=True,
    )


def _make_process_nondumpable() -> None:
    """Prevent sandbox descendants from reading runner memory or environment via procfs."""
    if sys.platform != "linux":
        raise ConfigurationError("isolated runner authentication requires Linux")
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(4, 0, 0, 0, 0) != 0:  # PR_SET_DUMPABLE
        raise ConfigurationError("could not protect isolated runner credentials")


def _redact_exact_secret(value, secret: str | None):
    if not secret:
        return value
    if isinstance(value, dict):
        return {key: _redact_exact_secret(item, secret) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_exact_secret(item, secret) for item in value]
    if isinstance(value, str):
        return value.replace(secret, "REDACTED")
    return value


def _local_command_result_content(result: dict) -> str:
    return "Command result:\n" + canonical_json(result)


def _bound_local_command_result(result: dict, max_content_bytes: int) -> dict | None:
    """Fit the model-facing result into a conservative UTF-8 context allowance.

    One tokenizer token cannot represent less than one source byte, so bounding
    UTF-8 bytes is conservative without coupling the runner to a model tokenizer.
    The complete sanitized result remains in the provider event for provenance.
    """
    if max_content_bytes < _MIN_LOCAL_COMMAND_RESULT_BYTES:
        return None
    if len(_local_command_result_content(result).encode("utf-8")) <= max_content_bytes:
        return result
    output = result.get("output")
    if not isinstance(output, str):
        return None
    marker = f"\n[output truncated for model context: {len(output.encode('utf-8'))} bytes]"
    low, high = 0, len(output)
    best = None
    while low <= high:
        middle = (low + high) // 2
        candidate = {**result, "output": output[:middle] + marker}
        if len(_local_command_result_content(candidate).encode("utf-8")) <= max_content_bytes:
            best = candidate
            low = middle + 1
        else:
            high = middle - 1
    return best


def subscription_status_command(agent: str, executable: str | Path) -> list[str]:
    """Return the non-interactive subscription-status command for one provider."""
    if agent == "codex":
        return [str(executable), "login", "status"]
    if agent == "claude":
        return [str(executable), "auth", "status", "--json"]
    raise ConfigurationError(f"unsupported autonomous agent provider: {agent}")


def validate_subscription_status(agent: str, returncode: int, output: str) -> None:
    """Validate provider status output without disclosing authentication material."""
    if agent == "codex":
        if returncode != 0 or "Logged in using ChatGPT" not in output:
            raise ConfigurationError(
                "Codex CLI must be logged in through ChatGPT subscription authentication"
            )
        return
    if agent != "claude":
        raise ConfigurationError(f"unsupported autonomous agent provider: {agent}")
    try:
        status = json.loads(output or "{}")
    except (json.JSONDecodeError, TypeError) as exc:
        raise ConfigurationError("could not verify Claude subscription authentication") from exc
    if not isinstance(status, dict) or returncode != 0 or not status.get("loggedIn"):
        raise ConfigurationError("Claude CLI is not logged in")
    if (status.get("authMethod") != "claude.ai" or status.get("apiProvider") != "firstParty"
            or not status.get("subscriptionType")):
        raise ConfigurationError(
            "Claude CLI must be logged in through a Claude.ai subscription, not API or cloud-provider auth"
        )


_TOOL_NOTES = {
    "inspect_run_state": (
        "reports authoritative seeds, required_seeds, and missing_seeds; use missing_seeds to size the initial "
        "select_crem_seeds request without a probing mutation"
    ),
    "select_crem_seeds": (
        "selections must contain exactly the missing seed count; each item has fragment_id, "
        "membership_row_id from its run-configured seed-radius query_seed_fragments result, rationale, "
        "and optional metrics; unassigned stereochemistry is sampled automatically"
    ),
    "inspect_fragment": (
        "detailed fragment/environment record at one required explicit radius; seeding does not need it, so do not "
        "use it to rank or revalidate seeds, because query_seed_fragments already returns the authoritative "
        "seed-radius membership and select_crem_seeds revalidates that exact row"
    ),
    "query_compatible_fragments": (
        "requires an agent-selected replace_ids atom set (and replace_ids_2 plus second_smiles for link); "
        "parameters are "
        "CReM constraints such as min_freq/size (use min_freq, not min_frequency); timeout is non-authoritative "
        "and direct row proposals remain allowed; each returned fragment_row_id is compatible only with the exact "
        "queried parent, operation, radius, replace_ids, replace_ids_2, second_smiles, and parameters, so never "
        "transfer a row ID to another site or parent because its fragment looks suitable. "
        + CREM_SIZE_GUIDANCE
    ),
    "apply_crem_operation": (
        "optional preliminary enumeration when inspecting alternative products helps selection; "
        "enumerates products for one fragment_row_id and agent-selected site; fragment_id, membership_row_id and "
        "fragment_row_id are different identifiers, and application requires the exact fragment_row_id returned or "
        "inspected for this operation; production requires event_key, reused only for an idempotent retry of the "
        "identical request; it does not create or submit a candidate token; to reproduce an enumerated product, "
        "use apply_multistep_path with the same operation/site/fragment/parameter fields; "
        "scope is IN_RUN or POSTHOC, while CReM constraints "
        "belong in parameters"
    ),
    "apply_multistep_path": (
        "may be called directly without preliminary enumeration, including for a single transformation; "
        "steps are ordered CReM requests containing operation, radius, fragment_row_id, selected atom IDs and "
        "zero-based product_index choices within a page; when reproducing enumeration, match product_offset to "
        "apply_crem_operation.offset and preserve max_products; explicit product_index is required for multiple "
        "products, truncated pages or a nonzero offset; requires event_key "
        "(reused only for an idempotent retry of the identical request) "
        "and primary_parent_id unless extending candidate_token; each step operates on the exact selected product "
        "of its preceding step, so choose atom IDs and compatible rows for that intermediate rather than for the "
        "original parent; persisted link steps must use second_source_id for an authoritative molecule listed in "
        "source_mol_ids, not second_smiles, and both molecules' attachment sites are inspected and chosen "
        "independently on their exact SMILES; returns a server token for one automatically stereo-assigned candidate; "
        "exact fields are in this tool's step_fields; phases.GENERATION shows enumeration -> token -> submission -> docking"
    ),
    "record_hypothesis": "references is a JSON value/list describing evidence; returns hypothesis_id",
    "record_rejection": (
        "reason must be DUPLICATE, PHYSICOCHEM_FILTER, INVALID_STRUCTURE, CREM_OPERATION_FAILED, "
        "NO_COMPATIBLE_FRAGMENT, NOT_SELECTED, or OTHER"
    ),
    "reject_candidate_token": (
        "atomically rejects a READY candidate token; rejected tokens cannot be submitted or extended and do not "
        "consume docking budget"
    ),
    "conclude_hypothesis": (
        "status must be SUPPORTED, REFUTED, INCONCLUSIVE, or ABANDONED; conclusion closes/updates one previously "
        "returned hypothesis_id"
    ),
    "record_shortlist": (
        "candidates are incremental unique rows with candidate_smiles, reason and optional source_mol_ids, path, "
        "metrics, rank, selected; advisory only: neither creates a candidate token nor submits for docking"
    ),
    "filter_candidates": (
        "smiles is a list; optional rejection_contexts is an aligned list carrying event_key/token/hypothesis/path"
    ),
    "deduplicate_candidates": (
        "smiles is a list; optional rejection_contexts is an aligned list carrying event_key/token/hypothesis/path"
    ),
    "get_candidate_properties": (
        "smiles is exactly one SMILES string; call once per molecule, never pass a list"
    ),
    "submit_for_docking": (
        "submits the concrete automatically stereo-assigned molecule bound to one READY server candidate_token "
        "after deterministic replay; use the exact candidate_token issued by apply_multistep_path"
    ),
    "dock_seeds": "terminally docks only iteration-0 seed rows with the frozen protocol",
    "dock_pending": (
        "requires at least one pending row before the first transition to DOCKING and docks pending rows with the "
        "frozen protocol; an empty pre-docking call is rejected without changing phase, while an empty retry of "
        "an already-DOCKING iteration is idempotent; submit the complete intended batch before calling it; "
        "a DockingBackendError with retryable false must not be repeated identically: stop the run with ERROR "
        "and include its incident ID so an operator can find the exact service-side failure"
    ),
    "list_best_molecules": (
        "authoritative score ordering; docking_score, best_raw_docking_score, best_score_before and "
        "best_score_after are raw backend values, smaller better for minimize and larger better for maximize, "
        "while optimization_score is always larger-is-better and score_change is a candidate's optimization-score "
        "change against its recorded parent, so positive is improvement"
    ),
    "finish_iteration": (
        "requires no pending rows; observation/conclusion are strings, ranking_method and state are structured JSON; "
        "state requires current_strategy and next_step_priorities in isolated mode; persists the authoritative "
        "strategy snapshot and may require a provider-session rollover"
    ),
    "record_agent_state": "compatibility alias of finish_iteration with the same required payload",
    "get_current_handoff": (
        "returns the latest authoritative bounded session handoff and SHA-256, or null before the first rollover"
    ),
    "list_ready_candidates": (
        "read-only authoritative lookup for an open iteration's existing READY candidate proofs; "
        "returns candidate_token, candidate_smiles, primary_parent_mol_id, status, created_at; "
        "limit defaults to 10 (maximum 20), canonical JSON response is capped at 16 KiB; "
        "follow next_cursor if has_more, ordered by token, not scientific rank; "
        "lookup never generates, submits, or consumes tokens; use this instead of transcript search"
    ),
    "list_provider_sessions": (
        "lists bounded authoritative provider-session history metadata without loading transcripts"
    ),
    "search_session_history": (
        "searches sanitized archived provider events with bounded excerpts and an opaque continuation cursor"
    ),
    "get_session_history_page": (
        "retrieves one bounded page of sanitized archived provider events; use only when older detail is useful"
    ),
    "register_provider_session": "runner-managed session lifecycle operation; do not call manually",
    "record_custom_analysis": (
        "stores bounded agent-generated evidence; parameters/result/provenance are JSON and optional artifact_ids "
        "refer to separately imported artifacts"
    ),
    "analyze_interactions": (
        "calculates and records a ProLIF fingerprint once, reusing an existing analysis only when its pose, raw "
        "mapping data, receptor contents, interaction selection, and analysis runtime match; returns compact exact "
        "interaction-type and residue counts rather than raw occurrences; in isolated mode the service automatically "
        "uses the immutable archived protein_h.pdb when supplied, so do not pass receptor; "
        "for seed analysis before iteration 1, omit iteration or use null; never invent an iteration ID"
    ),
    "get_interaction_details": (
        "retrieves stable bounded pages from a stored ProLIF analysis without recalculation; residues view groups "
        "all residues alphabetically without ranking them, occurrences returns full raw records, and ligand_atoms "
        "or protein_atoms returns the corresponding relevant atom table; "
        "optional limit defaults to 25 and is capped at 100"
    ),
    "inspect_pose": (
        "returns the exact stored CReM SMILES with a compact pose summary, CReM atom-mapping status, closest "
        "protein contact, and associated ProLIF analysis IDs without atom coordinates; a symmetry_equivalent "
        "mapping is one complete deterministically selected graph isomorphism whose IDs are chemically equivalent "
        "and safe for CReM; mapped atom elements/charges describe the parent molecule, raw pose and ProLIF indices "
        "are separate index spaces, and a null crem_atom_id marks an unmapped atom such as an added hydrogen"
    ),
    "get_pose_atoms": (
        "returns a deterministic bounded page of pose atoms, CReM atom IDs, coordinates, and closest protein "
        "contacts; optional limit defaults to 25 and is capped at 100"
    ),
    "record_open_iteration_checkpoint": (
        "runner-requested bounded continuation for the open iteration; state requires a current_strategy object "
        "and next_step_priorities list and may add an important_evidence list and in_flight object; "
        "database-derivable context is added automatically, and the retiring session keeps authority until this "
        "succeeds"
    ),
    "stop_run": (
        "reason is BUDGET_EXHAUSTED, NO_VALID_ACTIONS, or ERROR; detail is optional; "
        "when get_budget_status reports remaining=0, reason must be BUDGET_EXHAUSTED unless an "
        "unrecoverable failure is why the run is terminating, in which case use ERROR and keep its "
        "incident detail; NO_VALID_ACTIONS is rejected at remaining=0; "
        "budget exhaustion is recorded separately as run state, so neither reason hides the other"
    ),
}


@dataclass(frozen=True)
class AutonomousConfig:
    run_id: str
    socket_path: Path = DEFAULT_SOCKET
    model: str | None = None
    workspace: Path | None = None
    analysis_prefix: Path = Path(sys.prefix)
    codex_executable: Path | None = None
    max_agent_turns: int = 0
    max_stalled_turns: int = 3
    # Context size is the real driver of provider cost, so it is the primary rollover
    # trigger; the request cap is a deterministic fallback if usage stops being reported.
    rollover_context_tokens: int | None = None
    rollover_provider_requests: int = 0
    max_output_length_recoveries_per_iteration: int = 2
    agent: str = "codex"
    claude_executable: Path | None = None
    db_path: Path | None = None
    local_dev: bool = False
    effort: str | None = None
    # Claude's harness ships ~27 built-in tools (Cron*, DesignSync, Workflow, Task,
    # WebSearch, ...) unrelated to this contract; every one is a fixed per-session
    # token cost regardless of use. Only Bash actually drives the typed CLI; Read and
    # Write cover the workspace-file conventions the contract already describes. This
    # has no effect on Codex, whose harness has no comparable built-in-tool surface.
    claude_tools: str = "Bash,Read,Write"
    local_base_url: str | None = None
    local_allow_remote: bool = False
    local_timeout_seconds: float = 10_800.0
    local_max_context_tokens: int = 32_768
    local_max_output_tokens: int = 4_096
    local_temperature: float = 0.2
    local_top_p: float = 0.9
    local_seed: int = 0
    local_backend: str = "openai-compatible"
    local_model_sha256: str | None = None
    local_backend_version: str | None = None
    local_preflight_samples: int = DEFAULT_PREFLIGHT_SAMPLES
    local_reasoning_api: str | None = None
    local_thinking: bool | None = None
    local_preflight_max_output_tokens: int | None = None
    local_preflight_multiturn: bool = False
    local_tool_mode: str = "structured-command"
    local_progress_reminders: bool = True

    def __post_init__(self) -> None:
        if self.rollover_context_tokens is None:
            object.__setattr__(
                self, "rollover_context_tokens", 0,
            )

    def validate(self) -> None:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", self.run_id):
            raise ConfigurationError("run must be a simple 1..128 character run ID")
        if self.model is not None and (not self.model.strip() or len(self.model) > 128):
            raise ConfigurationError("model must be a non-empty string of at most 128 characters")
        if self.agent not in ("codex", "claude", "local"):
            raise ConfigurationError("agent must be codex, claude, or local")
        valid_efforts = {
            "claude": ("low", "medium", "high", "xhigh", "max"),
            "codex": ("minimal", "low", "medium", "high", "xhigh"),
            "local": ("low", "medium", "high"),
        }
        if self.effort is not None and self.effort not in valid_efforts[self.agent]:
            allowed = ", ".join(valid_efforts[self.agent])
            raise ConfigurationError(f"effort for {self.agent} must be one of: {allowed}")
        if self.db_path is not None and not self.local_dev:
            raise ConfigurationError("direct database mode requires explicit local_dev acknowledgement")
        if self.local_dev and self.db_path is None:
            raise ConfigurationError("local_dev autonomous mode requires db_path")
        if self.max_agent_turns < 0:
            raise ConfigurationError("max_agent_turns must be non-negative (0 means until terminal)")
        if self.max_stalled_turns <= 0:
            raise ConfigurationError("max_stalled_turns must be positive")
        if self.rollover_context_tokens is None or self.rollover_context_tokens < 0:
            raise ConfigurationError("rollover_context_tokens must be non-negative (0 disables)")
        if self.rollover_provider_requests < 0:
            raise ConfigurationError("rollover_provider_requests must be non-negative (0 disables)")
        if (isinstance(self.max_output_length_recoveries_per_iteration, bool)
                or not isinstance(self.max_output_length_recoveries_per_iteration, int)
                or self.max_output_length_recoveries_per_iteration < 0):
            raise ConfigurationError("max_output_length_recoveries_per_iteration must be non-negative")
        if self.agent == "claude" and self.claude_tools != "default":
            names = self.claude_tools.split(",")
            if any(not re.fullmatch(r"[A-Za-z][A-Za-z0-9]*", n) for n in names):
                raise ConfigurationError(
                    'claude_tools must be "default" or a comma-separated list of tool names'
                )
            if "Bash" not in names:
                raise ConfigurationError(
                    "claude_tools must include Bash; it is the only way the agent can "
                    "reach the typed crem-agent CLI"
                )
        if self.local_thinking is not None and self.agent != "local":
            raise ConfigurationError("local thinking requires --agent local")
        if self.local_tool_mode != "structured-command" and self.agent != "local":
            raise ConfigurationError("local tool mode requires --agent local")
        if not isinstance(self.local_progress_reminders, bool):
            raise ConfigurationError("local_progress_reminders must be a boolean")
        if not self.local_progress_reminders and self.agent != "local":
            raise ConfigurationError("local progress reminders require --agent local")
        if self.agent == "local":
            if self.local_base_url is None or self.model is None:
                raise ConfigurationError("local provider requires local_base_url and model")
            LocalProviderConfig(
                base_url=self.local_base_url, model=self.model,
                allow_remote=self.local_allow_remote,
                timeout_seconds=self.local_timeout_seconds,
                max_context_tokens=self.local_max_context_tokens,
                max_output_tokens=self.local_max_output_tokens,
                temperature=self.local_temperature, top_p=self.local_top_p,
                seed=self.local_seed, backend=self.local_backend,
                reasoning_effort=self.effort,
                model_sha256=self.local_model_sha256,
                backend_version=self.local_backend_version,
                preflight_samples=self.local_preflight_samples,
                reasoning_api=self.local_reasoning_api,
                thinking=self.local_thinking,
                preflight_max_output_tokens=self.local_preflight_max_output_tokens,
                preflight_multiturn=self.local_preflight_multiturn,
                tool_mode=self.local_tool_mode,
            ).validate()
            if (self.rollover_context_tokens
                    and self.rollover_context_tokens + self.local_max_output_tokens
                    + LOCAL_ROLLOVER_RESERVE_TOKENS > self.local_max_context_tokens):
                raise ConfigurationError(
                    "local rollover threshold must leave room for local_max_output_tokens "
                    "and checkpoint growth"
                )
        if not self.analysis_prefix.is_dir() or not (self.analysis_prefix / "bin" / "python").is_file():
            raise ConfigurationError("analysis_prefix must be an existing Python environment")


def _default_workspace(run_id: str) -> Path:
    state_home = os.environ.get("XDG_STATE_HOME")
    root = Path(state_home) if state_home else Path.home() / ".local" / "state"
    return root / "crem-agent" / "runs" / run_id


def _child_environment(analysis_prefix: Path) -> dict[str, str]:
    """Build an allowlisted environment; hosted-LLM credential variables are never inherited."""
    environment = {
        key: value for key, value in os.environ.items()
        if key in _SAFE_ENV_NAMES or key.startswith(_SAFE_ENV_PREFIXES)
    }
    existing_path = environment.get("PATH", os.defpath)
    environment["PATH"] = existing_path
    if environment.get("CREM_AGENT_FILESYSTEM_ISOLATED") != "1":
        environment["PATH"] = os.pathsep.join((str(analysis_prefix / "bin"), existing_path))
    environment["CONDA_PREFIX"] = str(analysis_prefix)
    environment["VIRTUAL_ENV"] = str(analysis_prefix)
    environment["PYTHONNOUSERSITE"] = "1"
    return environment


def _tool_manifest(*, filesystem_isolated: bool = False, local_dev: bool = False) -> dict:
    tools = {}
    for name in sorted(ALLOWED_TOOLS - RUNNER_MANAGED_TOOLS - _ALIAS_TOOLS):
        required, optional = TOOL_PARAM_SCHEMAS[name]
        tools[name] = {"required": sorted(required), "optional": sorted(optional),
                       "notes": _TOOL_NOTES.get(name, "read-only inspection or direct typed operation")}
    tools["apply_multistep_path"]["step_fields"] = {
        "required": dict(PATH_STEP_REQUIRED_TYPES), "optional": dict(PATH_STEP_OPTIONAL_TYPES),
        "guidance": (
            "Each step acts on its parent's current exact SMILES; do not put smiles inside a step. "
            "Copy the compatible row, sites, radius and parameters from the query/enumeration. "
            "product_index is zero-based within the enumerated page, not a global index; match "
            "product_offset to apply_crem_operation.offset and retain the page's max_products. "
            "Choose an explicit product_index when multiple products, truncation or a nonzero offset exists. "
            "Persisted link steps require second_source_id in root source_mol_ids, not second_smiles."
        ),
    }
    tools["apply_multistep_path"]["example"] = {
        "iteration": 1,
        "event_key": "example-path-0001",
        "primary_parent_id": "<parent_mol_id>",
        "source_mol_ids": ["<parent_mol_id>", "<second_source_mol_id>"],
        "steps": [
            {"operation": "grow", "radius": 3, "fragment_row_id": 101,
             "replace_ids": [0], "parameters": {},
             "product_index": 1, "product_offset": 5, "max_products": 5},
            {"operation": "link", "radius": 3, "fragment_row_id": 202,
             "replace_ids": [2], "replace_ids_2": [0],
             "second_source_id": "<second_source_mol_id>", "parameters": {},
             "product_index": 0, "product_offset": 0, "max_products": 5},
        ],
    }
    tools["apply_multistep_path"]["example_notes"] = (
        "Syntax only, not a chemistry recommendation: replace all example IDs, sites, radii and parameters "
        "with valid choices under the run constraints, and use the current iteration and a fresh event_key. "
        "Each step uses the exact preceding product; choose its sites/compatible row for that intermediate. "
        "If reproducing enumeration, retain its max_products and map offset to product_offset; product_index "
        "is zero-based within that page (1 selects its second product), not a global index. "
        "For link, second_source_id names a persisted molecule in source_mol_ids; replace_ids_2 uses that "
        "molecule's atom IDs. Do not put smiles/second_smiles inside persisted steps."
    )
    # import_artifact and export_readonly_snapshot are RPC-boundary operations owned by
    # the service process. Same-user --local-dev calls dispatch straight into the library
    # and cannot reach them, so advertising them there would offer unusable tools.
    if not local_dev:
        tools["import_artifact"] = {
            "required": ["content_base64", "logical_name"],
            "optional": ["artifact_type", "metadata", "sha256"],
            "notes": "copies bounded base64 content into service-owned evidence storage; never accepts a path",
        }
        if not filesystem_isolated:
            tools["export_readonly_snapshot"] = {
                "required": [], "optional": [],
                "notes": "exports a disposable non-authoritative SQLite snapshot for unrestricted analysis",
            }
    seeding_tools = ("query_seed_fragments", "select_crem_seeds", "dock_seeds")
    examples = (
        {"limit": 10},
        {"selections": [{"fragment_id": 1, "membership_row_id": 2,
                         "rationale": "State the target-binding/elaboration hypothesis"}]},
        {},
    )
    generation_examples = (
        ("apply_crem_operation", {
            "operation": "grow", "smiles": "<exact_parent_smiles>", "radius": 3,
            "replace_ids": [0], "fragment_row_id": 1, "parameters": {},
            "max_products": 5, "offset": 0, "iteration": 1, "event_key": "example-enumerate",
        }),
        ("apply_multistep_path", {
            "primary_parent_id": "<parent_mol_id>", "iteration": 1, "event_key": "example-token",
            "steps": [{"operation": "grow", "radius": 3, "replace_ids": [0],
                       "fragment_row_id": 1, "parameters": {}, "max_products": 5,
                       "product_offset": 0, "product_index": 0}],
        }),
        ("submit_for_docking", {
            "iteration": 1, "hypothesis_id": 1, "candidate_token": "<returned_READY_candidate_token>",
            "rationale": "<expected docking benefit>", "expected_effect": "<hypothesis prediction>",
            "event_key": "example-submit",
        }),
        ("dock_pending", {"iteration": 1}),
    )
    return {
        "protocol": "crem-agent typed RPC", "tools": tools,
        "phases": {"SEEDING": {
            "prerequisite": "inspect_run_state: latest_iteration is null",
            "guidance": (
                "Query only when missing_seeds > 0. Selection examples are syntax only: "
                "replace IDs with returned fragment_id/membership_row_id and supply exactly "
                "missing_seeds entries with your own scientific rationales. If seeds are already "
                "selected, skip selection; dock_seeds resumes pending seed docking. Finish seed "
                "docking before start_iteration. Molecules and scientific choices are yours."
            ),
            "calls": [{
                "tool": name, "required": tools[name]["required"],
                "optional": [field for field in tools[name]["optional"]
                             if field not in {"fake", "failures"}],
                "types": {field: kind for field, kind in TOOL_PARAM_TYPES[name].items()
                          if field not in {"fake", "failures"}}, "example_params": example,
                **({"selection_fields": {
                    "required": {"fragment_id": "integer", "membership_row_id": "integer",
                                 "rationale": "non-empty string"},
                    "optional": {"metrics": "object"},
                }} if name == "select_crem_seeds" else {}),
            } for name, example in zip(seeding_tools, examples)],
        }, "GENERATION": {
            "prerequisite": "Seeds docked; existing open iteration and an appropriate recorded hypothesis; compatible fragment query already returned rows.",
            "guidance": (
                "Syntax example only: replace every parent, SMILES, atom, row, iteration, hypothesis, "
                "token and event key with authoritative values and your own scientific choices. Copy "
                "the actual operation/radius/sites/parameters; grow and index 0 illustrate syntax, not "
                "a search or selection policy. Enumerating products does not create a token: choose "
                "a returned page-local product_index, then apply_multistep_path issues the proof. "
                "Submit only a READY token whose eligible_for_docking is true. Repeat for the justified "
                "intended batch before dock_pending; max_dock_batch is a ceiling, not a quota. Reuse "
                "existing tokens and committed work. Event keys are reused only for identical retries."
            ),
            "calls": [{"tool": name, "required": tools[name]["required"],
                       "optional": [field for field in tools[name]["optional"] if field not in {"fake", "failures"}],
                       "types": {field: kind for field, kind in TOOL_PARAM_TYPES[name].items() if field not in {"fake", "failures"}},
                       "example_params": example} for name, example in generation_examples],
        }},
    }


def _sanitize_event(value):
    """Backward-compatible wrapper for the shared provider-event sanitizer."""
    return sanitize_provider_event(value)


_TEMPLATES = {
    "contract": "autonomous_contract.md",
    "local_dev_boundary": "local_dev_boundary.md",
    "isolated_boundary": "isolated_boundary.md",
    "protein_h_input": "protein_h_input.md",
    "active_site_input": "active_site_input.md",
    "rollover_prompt": "rollover_prompt.md",
    "checkpoint_prompt": "checkpoint_prompt.md",
    "resume_prompt": "resume_prompt.md",
}
_CONTRACT_PLACEHOLDERS = frozenset({
    "RUN_ID", "CALL_PREFIX", "ANALYSIS_PREFIX", "AGENT_NAME",
    "EXECUTION_BOUNDARY", "ANALYSIS_INPUTS",
})
_TEMPLATE_PLACEHOLDER_PATTERN = re.compile(r"\{\{([^{}\r\n]+)\}\}")


def _load_template(name: str) -> str:
    filename = _TEMPLATES.get(name)
    if filename is None:
        raise ConfigurationError(f"unknown autonomous template: {name}")
    try:
        return resources.files("crem_agent").joinpath("templates", filename).read_text(encoding="utf-8")
    except (FileNotFoundError, ModuleNotFoundError, OSError) as exc:
        raise ConfigurationError(f"autonomous template is unavailable: {filename}") from exc


def _load_contract_template() -> str:
    return _load_template("contract")


def _render_template(template: str, values: dict[str, str]) -> str:
    found = set(_TEMPLATE_PLACEHOLDER_PATTERN.findall(template))
    malformed_source = _TEMPLATE_PLACEHOLDER_PATTERN.sub("", template)
    malformed = "{{" in malformed_source or "}}" in malformed_source
    expected = set(values)
    unknown = found - expected
    missing = expected - found
    if unknown or missing or malformed:
        details = []
        if unknown:
            details.append(f"unknown placeholders: {sorted(unknown)!r}")
        if missing:
            details.append(f"missing placeholders: {sorted(missing)!r}")
        if malformed:
            details.append("malformed placeholder syntax")
        raise ConfigurationError("invalid autonomous template: " + "; ".join(details))
    rendered = template
    for name in sorted(expected):
        value = values[name]
        if not isinstance(value, str):
            raise ConfigurationError(f"invalid autonomous template value for {name}")
        rendered = rendered.replace(f"{{{{{name}}}}}", value)
    return rendered.rstrip() + "\n"


def _render_contract_template(template: str, values: dict[str, str]) -> str:
    unexpected_values = set(values) - _CONTRACT_PLACEHOLDERS
    if unexpected_values:
        raise ConfigurationError(
            f"invalid autonomous contract values: {sorted(unexpected_values)!r}"
        )
    return _render_template(template, values)


def _contract(
    run_id: str,
    call_prefix: str,
    analysis_prefix: Path,
    agent_name: str = "Codex",
    *,
    execution_boundary: str = "",
    analysis_inputs: str = "",
) -> str:
    return _render_contract_template(
        _load_contract_template(),
        {
            "RUN_ID": run_id,
            "CALL_PREFIX": call_prefix,
            "ANALYSIS_PREFIX": str(analysis_prefix),
            "AGENT_NAME": agent_name,
            "EXECUTION_BOUNDARY": execution_boundary,
            "ANALYSIS_INPUTS": analysis_inputs,
        },
    )


#: Read-only mount that the isolated boundary uses for archived analysis inputs.
#: This directory, not an environment variable, is the authoritative record of which
#: scientific inputs the agent can actually open.
SANDBOX_ANALYSIS_ROOT = "/workspace/inputs/analysis"
_ANALYSIS_INPUTS = (
    ("protein_h.pdb", "CREM_AGENT_PROTEIN_H_PATH", "protein_h_input", "PROTEIN_H_PATH"),
    ("active_site.pdb", "CREM_AGENT_ACTIVE_SITE_PATH", "active_site_input", "ACTIVE_SITE_PATH"),
)


def _isolated_analysis_inputs() -> str:
    """Describe every mounted analysis input, failing closed on any mapping mismatch.

    A recognized input that exists but cannot be advertised at an agent-visible path,
    or an advertised path the agent cannot open, is a boundary defect: raise before the
    provider launches rather than silently omitting the input from the contract.
    """
    root = Path(SANDBOX_ANALYSIS_ROOT)
    sections = []
    for logical_name, variable, template, placeholder in _ANALYSIS_INPUTS:
        expected = f"{SANDBOX_ANALYSIS_ROOT}/{logical_name}"
        advertised = os.environ.get(variable)
        mounted = (root / logical_name).is_file()
        if advertised is not None and advertised != expected:
            raise ConfigurationError(
                f"{variable} is {advertised!r}, which is not the isolated analysis-input "
                f"mount {expected}; refusing to launch with an unmappable scientific input"
            )
        if mounted and advertised is None:
            raise ConfigurationError(
                f"archived analysis input {logical_name} is mounted at {expected} but "
                f"{variable} is unset; refusing to hide it from the agent contract"
            )
        if advertised is not None and not mounted:
            raise ConfigurationError(
                f"{variable} advertises {expected}, but the agent cannot read that file; "
                "refusing to launch with a missing scientific input"
            )
        if not mounted:
            continue
        sections.append(_render_template(_load_template(template), {placeholder: expected}))
    return "\n".join(sections)


def _atomic_json(path: Path, value: dict) -> None:
    fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, sort_keys=True, separators=(",", ":"))
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _authoritative_target(config: AutonomousConfig) -> dict[str, str]:
    if config.db_path is not None:
        return {"development_db": str(config.db_path.expanduser().resolve())}
    return {"service_socket": str(config.socket_path.expanduser().resolve())}


def _load_state(path: Path, config: AutonomousConfig) -> dict:
    target = _authoritative_target(config)
    if not path.exists():
        fresh = {"run_id": config.run_id, "agent": config.agent, "model": config.model,
                 "effort": config.effort, "session_id": None,
                 **target, "turn_count": 0, "created_at": utcnow()}
        if config.agent == "claude":
            fresh["claude_tools"] = config.claude_tools
        return fresh
    try:
        value = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError, TypeError) as exc:
        raise ConfigurationError("autonomous session state is unreadable or invalid") from exc
    if not isinstance(value, dict) or value.get("run_id") != config.run_id:
        raise ConfigurationError("autonomous session state belongs to another run")
    unexpected_target = "service_socket" if "development_db" in target else "development_db"
    if unexpected_target in value:
        raise ConfigurationError("autonomous session state belongs to another execution mode")
    for key, expected in target.items():
        if value.get(key, expected) != expected:
            raise ConfigurationError("autonomous session state belongs to another authoritative target")
        value[key] = expected
    if value.get("agent", "codex") != config.agent:
        raise ConfigurationError("autonomous session state belongs to another agent provider")
    value["agent"] = config.agent
    session_id = value.get("session_id")
    if session_id is not None and (not isinstance(session_id, str) or not _SESSION_ID.fullmatch(session_id)):
        raise ConfigurationError("autonomous session state contains an invalid agent session ID")
    stored_model = value.get("model")
    if config.model is not None and stored_model not in (None, config.model):
        raise ConfigurationError("requested model differs from the persisted agent session")
    if config.model is None:
        value["model"] = stored_model
    stored_effort = value.get("effort")
    if config.effort is not None and stored_effort not in (None, config.effort):
        raise ConfigurationError("requested effort differs from the persisted agent session")
    if config.effort is None:
        value["effort"] = stored_effort
    else:
        value["effort"] = config.effort
    if config.agent == "claude":
        stored_tools = value.get("claude_tools")
        if stored_tools is None and session_id is not None:
            # Sessions created before tool-surface pinning used Claude's full set.
            # Never silently resume one with the new trimmed default.
            stored_tools = "default"
        if stored_tools is not None and stored_tools != config.claude_tools:
            raise ConfigurationError(
                "requested claude_tools differs from the persisted agent session; the "
                "built-in tool surface must stay fixed for one session, like the model"
            )
        value["claude_tools"] = config.claude_tools
    return value


def observed_context_tokens(event: object) -> int:
    """Effective context of one provider request, not a cumulative total.

    Cumulative cache reads would trigger a rollover merely because many cheap requests
    occurred; what matters is how large the next request will be.
    """
    if not isinstance(event, dict):
        return 0
    message = event.get("message")
    usage = message.get("usage") if isinstance(message, dict) else event.get("usage")
    if not isinstance(usage, dict):
        return 0
    total = 0
    # Claude and Codex name the same three quantities differently.
    for field in ("input_tokens",
                  "cache_read_input_tokens", "cached_input_tokens",
                  "cache_creation_input_tokens", "cache_write_input_tokens"):
        value = usage.get(field)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            total += value
    return total


def _session_id_from_event(event: object) -> str | None:
    if not isinstance(event, dict):
        return None
    event_type = event.get("type")
    if event_type not in {"thread.started", "session.started"} and not (
        event_type == "system" and event.get("subtype") == "init"
    ):
        return None
    for key in ("thread_id", "session_id"):
        value = event.get(key)
        if isinstance(value, str) and _SESSION_ID.fullmatch(value):
            return value
    return None


class AutonomousRunner:
    def __init__(self, config: AutonomousConfig):
        self.management_token = os.environ.pop(_MANAGEMENT_TOKEN_ENV, None)
        if self.management_token is not None:
            if len(self.management_token) < 32:
                raise ConfigurationError("runner management capability is invalid")
            _make_process_nondumpable()
        config.validate()
        self.config = config
        self.socket_path = config.socket_path.expanduser().resolve()
        self.db_path = config.db_path.expanduser().resolve() if config.db_path is not None else None
        if self.db_path is not None and (self.db_path.is_symlink() or not self.db_path.is_file()):
            raise ConfigurationError("development database must be an existing regular non-symlink file")
        self.workspace = (config.workspace or _default_workspace(config.run_id)).expanduser().resolve()
        self.workspace.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.workspace.is_symlink() or not self.workspace.is_dir():
            raise ConfigurationError("autonomous workspace must be a real directory")
        self.state_path = self.workspace / "orchestrator.json"
        self.event_log = self.workspace / f"{config.agent}-events.jsonl"
        self.local_provider = None
        if config.agent == "local":
            if os.environ.get("CREM_AGENT_FILESYSTEM_ISOLATED") != "1":
                raise ConfigurationError("the local provider is initially supported only by isolated-run")
            api_key = os.environ.pop(LOCAL_API_KEY_ENV, None)
            self.local_provider = LocalHTTPProvider(LocalProviderConfig(
                base_url=config.local_base_url or "", model=config.model or "",
                allow_remote=config.local_allow_remote,
                timeout_seconds=config.local_timeout_seconds,
                max_context_tokens=config.local_max_context_tokens,
                max_output_tokens=config.local_max_output_tokens,
                temperature=config.local_temperature, top_p=config.local_top_p,
                seed=config.local_seed, backend=config.local_backend,
                reasoning_effort=config.effort,
                model_sha256=config.local_model_sha256,
                backend_version=config.local_backend_version,
                preflight_samples=config.local_preflight_samples,
                reasoning_api=config.local_reasoning_api,
                thinking=config.local_thinking,
                preflight_max_output_tokens=config.local_preflight_max_output_tokens,
                preflight_multiturn=config.local_preflight_multiturn,
                tool_mode=config.local_tool_mode,
            ), api_key=api_key)
            try:
                metadata = json.loads(os.environ.pop(LOCAL_PREFLIGHT_METADATA_ENV, "{}"))
            except json.JSONDecodeError as exc:
                raise ConfigurationError("local provider preflight metadata is invalid") from exc
            if not isinstance(metadata, dict):
                raise ConfigurationError("local provider preflight metadata is invalid")
            self.local_provider.server_metadata = metadata
            self.agent_executable = None
        else:
            configured = config.codex_executable if config.agent == "codex" else config.claude_executable
            executable = configured or (Path(found) if (found := shutil.which(config.agent)) else None)
            if executable is None or not executable.is_file():
                raise ConfigurationError(f"{config.agent.title()} CLI executable was not found")
            self.agent_executable = executable.resolve()
        # Compatibility for direct callers/tests of the original Codex runner.
        self.codex_executable = self.agent_executable if config.agent == "codex" else None
        client = shutil.which("crem-agent")
        if client is None:
            raise ConfigurationError("crem-agent client executable was not found")
        self.client_executable = Path(client).resolve()
        self.environment = _child_environment(config.analysis_prefix.resolve())

    @staticmethod
    def _merge_provider_usage(first: dict | None, second: dict | None) -> dict | None:
        values = [item for item in (first, second) if isinstance(item, dict)]
        if not values:
            return None
        result = {"provider": values[0].get("provider"), "records": 0}
        for field in _USAGE_FIELDS:
            result[field] = 0
        for value in values:
            result["records"] += usage_value(value.get("records"))
            for field in _USAGE_FIELDS:
                result[field] += usage_value(value.get(field))
        if result["provider"] == "local":
            reasoning_sources = set()
            for value in values:
                source = value.get("reasoning_output_tokens_source", "unreported")
                if source not in {"reported", "reported_zero", "unreported", "mixed"}:
                    source = "unreported"
                reasoning_sources.add(source)
            result["reasoning_output_tokens_source"] = (
                next(iter(reasoning_sources))
                if len(reasoning_sources) == 1 else "mixed"
            )
        if any("complete" in value for value in values):
            result["sessions_count"] = sum(
                usage_value(value.get("sessions_count")) for value in values
            )
            result["missing_terminal_sessions"] = sum(
                usage_value(value.get("missing_terminal_sessions")) for value in values
            )
            result["conflicting_terminal_sessions"] = sum(
                usage_value(value.get("conflicting_terminal_sessions")) for value in values
            )
            for field in (
                "turns_count", "missing_terminal_turns", "conflicting_terminal_turns",
            ):
                if any(field in value for value in values):
                    result[field] = sum(usage_value(value.get(field)) for value in values)
            result["listed_cost_usd"] = sum(
                float(value.get("listed_cost_usd", 0))
                for value in values
                if isinstance(value.get("listed_cost_usd", 0), (int, float))
                and not isinstance(value.get("listed_cost_usd", 0), bool)
            )
            statuses = {value.get("status") for value in values}
            result["status"] = (
                "INCONSISTENT" if "INCONSISTENT" in statuses
                else "INCOMPLETE" if "INCOMPLETE" in statuses
                else "COMPLETE"
            )
            result["complete"] = result["status"] == "COMPLETE"
        return result

    def _with_provider_usage(self, result: dict, state: dict | None = None) -> dict:
        if self.management_token is not None:
            usage = self._tool_call("get_provider_usage", {})
        else:
            usage = self._merge_provider_usage(
                state.get("retired_provider_usage") if isinstance(state, dict) else None,
                summarize_provider_usage(self.event_log, self.config.agent),
            )
        return result if usage is None else {**result, "provider_usage": usage}

    def _retire_local_event_log(self, state: dict) -> None:
        """Keep retired transcripts accessible only through bounded audited history tools."""
        if not self.event_log.exists():
            return
        if self.event_log.is_symlink() or not self.event_log.is_file():
            raise StateError("provider event log is not a regular file")
        current = summarize_provider_usage(self.event_log, self.config.agent)
        state["retired_provider_usage"] = self._merge_provider_usage(
            state.get("retired_provider_usage"), current,
        )
        self.event_log.unlink()

    def _register_provider_session(self, session_id: str, model: str,
                                   session_token: str | None = None) -> None:
        params = {
            "session_id": session_id,
            "provider": self.config.agent,
            "model": model,
        }
        if session_token is not None:
            params["session_token"] = session_token
        if self.config.agent == "claude":
            params["tool_surface"] = self.config.claude_tools
        if self.config.agent == "local" and self.local_provider is not None:
            params["provider_metadata"] = {
                **self.local_provider.config.provenance(),
                **self.local_provider.server_metadata,
            }
        self._tool_call("register_provider_session", params)

    def _archive_provider_event(
        self, session_id: str, event: object, recorded_at: str, *, event_key: str,
        provider_invocation_id: str, provider_turn_index: int | None,
    ) -> None:
        self._tool_call("archive_provider_event", {
            "session_id": session_id, "event": event, "recorded_at": recorded_at,
            "event_key": event_key,
            "provider_invocation_id": provider_invocation_id,
            "provider_turn_index": provider_turn_index,
        })

    def _synchronize_provider_session(self, state: dict, run_state: dict, model: str) -> bool:
        """Make disposable session state follow the authoritative lifecycle record."""
        local = state.get("session_id")
        active = run_state.get("active_provider_session")
        rollover = run_state.get("current_session_rollover")
        last_retired = run_state.get("last_retired_session")
        active_id = active.get("session_id") if isinstance(active, dict) else None
        active_tools = active.get("tool_surface") if isinstance(active, dict) else None
        retired_id = rollover.get("retired_session_id") if isinstance(rollover, dict) else None
        if (self.config.agent == "claude" and active_id is not None
                and active_tools != self.config.claude_tools):
            raise ConfigurationError(
                "requested claude_tools differs from the authoritative provider session"
            )
        # Either rollover kind retires the session; the checkpoint kind records no
        # completed-iteration rollover row, so fall back to the authoritative status.
        if retired_id is None and isinstance(last_retired, dict):
            retired_id = last_retired.get("session_id")
        if local is not None and local == retired_id:
            self._retire_local_event_log(state)
            state["session_id"] = None
            state.pop("local_messages", None)
            state["last_retired_session_id"] = local
            state["provider_requests_since_rollover"] = 0
            state["observed_context_tokens"] = 0
            state.pop("context_rollover_required", None)
            state.pop("last_rollover_projection", None)
            state["updated_at"] = utcnow()
            return True
        if local is None and active_id is not None:
            state["session_id"] = active_id
            if self.config.agent == "claude":
                state["claude_tools"] = active_tools
            state["updated_at"] = utcnow()
            return True
        if local is not None and active_id is None:
            self._register_provider_session(local, model)
            return False
        if local is not None and active_id != local:
            raise StateError("disposable provider session differs from authoritative session state")
        return False

    def _restore_local_messages(self, state: dict) -> bool:
        if self.config.agent != "local" or state.get("local_messages") is not None:
            return False
        session_id = state.get("session_id")
        if session_id is None:
            return False
        replay = self._tool_call("get_local_session_replay", {"session_id": session_id})
        messages = [{"role": "system", "content": self.local_provider.system_prompt
                     if getattr(self.config, "local_tool_mode", "structured-command") == "structured-tool" else LOCAL_SYSTEM_PROMPT}]
        provider_requests = 0
        peak_context = 0
        for event in replay.get("events", []):
            if not isinstance(event, dict):
                raise StateError("local provider replay contains an invalid event")
            event_type = event.get("type")
            if event_type == "local.prompt":
                messages.append({"role": "user", "content": event["content"]})
            elif event_type == "local.request.completed":
                if event.get("replay", True):
                    messages.append({"role": "assistant", "content": event["content"]})
                else:
                    state["context_rollover_required"] = True
                provider_requests += 1
                usage = event.get("usage")
                if isinstance(usage, dict):
                    prompt_tokens = usage.get("prompt_tokens")
                    if isinstance(prompt_tokens, int) and not isinstance(prompt_tokens, bool):
                        peak_context = max(peak_context, prompt_tokens)
            elif event_type == "local.command.completed":
                model_result = event.get("model_result", event["result"])
                messages.append({
                    "role": "user",
                    "content": _local_command_result_content(model_result),
                })
        state["local_messages"] = messages
        state["provider_requests_since_rollover"] = max(
            int(state.get("provider_requests_since_rollover", 0)), provider_requests,
        )
        state["observed_context_tokens"] = max(
            int(state.get("observed_context_tokens", 0)), peak_context,
        )
        state["updated_at"] = utcnow()
        return True

    def _context_rollover_due(self, state: dict) -> bool:
        """Decide on the size of the next request, not on cumulative spend."""
        context = int(state.get("observed_context_tokens", 0))
        requests = int(state.get("provider_requests_since_rollover", 0))
        limit = self.config.rollover_context_tokens
        cap = self.config.rollover_provider_requests
        return bool(
            state.get("context_rollover_required") is True
            or (limit and context >= limit)
            or (cap and requests >= cap)
        )

    @staticmethod
    def _has_open_iteration(run_state: dict) -> bool:
        iteration = run_state.get("latest_iteration") or {}
        return iteration.get("iteration_id") is not None and iteration.get("status") not in {
            None, "COMPLETE", "FAILED", "ABORTED",
        }

    @staticmethod
    def _has_authoritative_handoff(run_state: dict) -> bool:
        handoff = run_state.get("current_handoff")
        return isinstance(handoff, dict) and handoff.get("available") is True

    @staticmethod
    def _needs_bounded_continuation(state: dict, run_state: dict) -> bool:
        """Use the small continuation prompt after any authoritative retirement."""
        retired = run_state.get("last_retired_session")
        retired_id = retired.get("session_id") if isinstance(retired, dict) else None
        local_retired_id = state.get("last_retired_session_id")
        return bool(
            AutonomousRunner._has_authoritative_handoff(run_state)
            or (isinstance(retired_id, str) and retired_id)
            or (isinstance(local_retired_id, str) and local_retired_id)
        )

    @staticmethod
    def _progress_fingerprint(run_state: dict) -> str:
        """Fingerprint scientific state without provider-session bookkeeping."""
        value = dict(run_state)
        for key in (
            "active_provider_session", "last_retired_session",
            "current_session_rollover", "current_handoff",
        ):
            value.pop(key, None)
        return canonical_json(value)

    def _retire_current_session(self, state: dict, reason: str, **telemetry: int) -> bool:
        session_id = state.get("session_id")
        if session_id is None:
            return False
        self._tool_call("retire_provider_session", {
            "session_id": session_id, "reason": reason, **telemetry,
        })
        self._retire_local_event_log(state)
        state["session_id"] = None
        state.pop("local_messages", None)
        state["last_retired_session_id"] = session_id
        state["provider_requests_since_rollover"] = 0
        state["observed_context_tokens"] = 0
        state.pop("context_rollover_required", None)
        state.pop("last_rollover_projection", None)
        state["updated_at"] = utcnow()
        _atomic_json(self.state_path, state)
        return True

    def _checkpoint_and_retire(self, state: dict, run_state: dict, model: str,
                               checkpoint_prompt: str) -> bool:
        """Hand an open iteration to a fresh session without losing authoritative state.

        The retiring session keeps authority until its checkpoint is persisted, so a
        refused or failed checkpoint normally leaves the run exactly as it was. If no
        checkpoint request can fit under the hard input cap, the service records an
        explicit recovery checkpoint before retirement.
        """
        iteration = (run_state.get("latest_iteration") or {})
        iteration_id = iteration.get("iteration_id")
        projection = state.get("last_rollover_projection")
        if (self.config.agent == "local" and isinstance(projection, dict)
                and projection.get("classification") == "HARD_CONTEXT_REFUSAL"):
            # Also covers restart after refusal, before retirement was committed.
            try:
                return self._retire_current_session(
                    state, "HARD_CONTEXT_REFUSAL",
                    observed_context_tokens=projection.get("observed_context_tokens"),
                    projected_context_tokens=projection.get("projected_context_tokens"),
                    threshold_tokens=projection.get("threshold_tokens"),
                    provider_requests=int(state.get("provider_requests_since_rollover", 0)),
                )
            except (StateError, ConfigurationError, OSError, sqlite3.Error) as recovery_error:
                self._archive_provider_event(
                    state.get("session_id"), {
                        "type": "local.recovery.failed", "reason": "HARD_CONTEXT_REFUSAL",
                        "iteration_id": iteration_id, "error": type(recovery_error).__name__,
                        "status": "FAILED", "recovery_cap": 1, "capacity_evidence": projection,
                    }, utcnow(), event_key=f"context-recovery:{secrets.token_hex(16)}",
                    provider_invocation_id=secrets.token_hex(16), provider_turn_index=None,
                )
                raise
        reason = (
            "CONTEXT_THRESHOLD"
            if (state.get("context_rollover_required") is True
                or int(state.get("observed_context_tokens", 0))
                >= (self.config.rollover_context_tokens or 1 << 62))
            else "TURN_THRESHOLD"
        )
        if not self._has_open_iteration(run_state):
            if self.config.agent != "local":
                return False
            # With no in-flight scientific work there is nothing to checkpoint. The
            # service permits direct retirement, including before the first iteration.
            return self._retire_current_session(state, reason)
        session_id = state.get("session_id")
        if session_id is None:
            return False
        before = self._checkpoint_record(iteration_id)
        if before is not None and before.get("session_id") == session_id:
            # The agent may have persisted the requested checkpoint during its
            # ordinary turn, before the runner reaches the rollover boundary. It is
            # already safe to retire this exact session; asking it to checkpoint a
            # second time cannot advance the checkpoint id and can deadlock at the
            # hard input cap.
            return self._retire_current_session(state, reason)
        if (isinstance(projection, dict)
                and projection.get("reason") == "hard-context-capacity"):
            # No provider request can fit, including the checkpoint prompt. Ask the
            # service for its explicit audited recovery checkpoint instead of
            # repeating the same refused request forever.
            return self._retire_current_session(
                state, "HARD_CONTEXT_CAPACITY",
                observed_context_tokens=projection.get("observed_context_tokens"),
                projected_context_tokens=projection.get("projected_context_tokens"),
                threshold_tokens=projection.get("threshold_tokens"),
                provider_requests=int(state.get("provider_requests_since_rollover", 0)),
            )
        token = secrets.token_urlsafe(32) if self.management_token is not None else None
        if token is not None:
            self._register_provider_session(session_id, model, token)
        try:
            exit_code, _discovered, telemetry = self._run_turn(
                state, f'Set `trigger` to "{reason}" for this checkpoint.\n\n{checkpoint_prompt}',
                session_token=token,
            )
        except HardContextRefusalError:
            if self.config.agent != "local":
                raise
            return self._checkpoint_and_retire(
                state, self._tool_call("inspect_run_state", {}), model, checkpoint_prompt,
            )
        state["provider_requests_since_rollover"] = (
            int(state.get("provider_requests_since_rollover", 0))
            + telemetry["provider_requests"]
        )
        # Retain checkpoint-turn usage for diagnostics without changing the trigger
        # that originally caused this checkpoint request.
        state["observed_context_tokens"] = max(
            int(state.get("observed_context_tokens", 0)),
            int(telemetry["observed_context_tokens"]),
        )
        after = self._checkpoint_record(iteration_id)
        if (exit_code != 0 or after is None
                or after.get("checkpoint_id") == (
                    before.get("checkpoint_id") if before is not None else None
                )
                or after.get("session_id") != session_id):
            LOGGER.warning(
                "open-iteration checkpoint was not persisted for iteration %s; "
                "keeping the current provider session", iteration_id,
            )
            state["checkpoint_failed_at"] = utcnow()
            _atomic_json(self.state_path, state)
            return False
        return self._retire_current_session(state, reason)

    def _checkpoint_record(self, iteration: int) -> dict | None:
        handoff = self._tool_call("get_current_handoff", {})
        if not isinstance(handoff, dict):
            return None
        if handoff.get("kind") != "OPEN_ITERATION_CHECKPOINT":
            return None
        if handoff.get("open_iteration") != iteration:
            return None
        checkpoint_id = handoff.get("checkpoint_id")
        if not isinstance(checkpoint_id, int) or isinstance(checkpoint_id, bool):
            return None
        if not isinstance(handoff.get("session_id"), str):
            return None
        return handoff

    def _preflight_subscription(self) -> None:
        if self.config.agent == "local":
            # isolated-run performs the real HTTP/model/action preflight in the
            # production Bubblewrap mount policy before authoritative initialization.
            return
        try:
            completed = subprocess.run(
                subscription_status_command(self.config.agent, self.agent_executable),
                env=self.environment,
                cwd=self.workspace, text=True, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, timeout=30, check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise ConfigurationError(
                f"could not verify {self.config.agent.title()} subscription authentication"
            ) from exc
        validate_subscription_status(
            self.config.agent, completed.returncode, completed.stdout or ""
        )

    def _preflight_claude_subscription(self) -> None:
        # Compatibility for direct callers of the former provider-specific helper.
        self._preflight_subscription()

    def _call_prefix(self) -> str:
        if self.db_path is not None:
            return shlex.join([
                str(self.client_executable), "call", "--db", str(self.db_path), "--local-dev",
            ])
        return shlex.join([
            str(self.client_executable), "call", "--run", self.config.run_id,
            "--socket", str(self.socket_path),
        ])

    def _write_contract(self) -> str:
        prefix = self._call_prefix()
        execution_boundary = ""
        analysis_inputs = ""
        if self.db_path is not None:
            execution_boundary = _render_template(
                _load_template("local_dev_boundary"), {}
            )
        elif os.environ.get("CREM_AGENT_FILESYSTEM_ISOLATED") == "1":
            execution_boundary = _render_template(
                _load_template("isolated_boundary"), {}
            )
            analysis_inputs = _isolated_analysis_inputs()
        contract = _contract(
            self.config.run_id, prefix, self.config.analysis_prefix.resolve(),
            {"claude": "Claude", "codex": "Codex", "local": "Local model"}[self.config.agent],
            execution_boundary=execution_boundary,
            analysis_inputs=analysis_inputs,
        )
        (self.workspace / "AGENT_CONTRACT.md").write_text(contract)
        _atomic_json(
            self.workspace / "tool-manifest.json",
            _tool_manifest(
                filesystem_isolated=os.environ.get("CREM_AGENT_FILESYSTEM_ISOLATED") == "1",
                local_dev=self.db_path is not None,
            ),
        )
        return contract

    def _tool_call(self, tool: str, params: dict) -> dict:
        if self.db_path is None:
            if tool in RUNNER_MANAGED_TOOLS and self.management_token is not None:
                return rpc_call(
                    self.socket_path, self.config.run_id, tool, params,
                    management_token=self.management_token,
                )
            return rpc_call(self.socket_path, self.config.run_id, tool, params)
        return dispatch_tool(AgentService.resume(self.db_path), tool, params)

    def _command(self, state: dict) -> list[str]:
        if self.config.agent == "local":
            raise ConfigurationError("local provider requests do not use a subscription CLI command")
        if self.config.agent == "claude":
            return self._claude_command(state)
        common = ["--json", "--skip-git-repo-check", "--ignore-user-config", "--ignore-rules"]
        writable_dirs = [self.config.analysis_prefix.resolve()]
        if os.environ.get("CREM_AGENT_FILESYSTEM_ISOLATED") == "1":
            writable_dirs.append(Path("/workspace/service"))
        if self.db_path is not None:
            writable_dirs.append(self.db_path.parent)
        access = [
            "--approve-for-me", "--cd", str(self.workspace),
            *(item for directory in writable_dirs for item in ("--add-dir", str(directory))),
        ]
        model = state.get("model") or self.config.model
        model_args = ["--model", model] if model else []
        effort = state.get("effort") or self.config.effort
        effort_args = ["--config", f'model_reasoning_effort="{effort}"'] if effort else []
        last_message = str(self.workspace / "last-agent-message.txt")
        if state.get("session_id"):
            writable_roots = json.dumps([str(directory) for directory in writable_dirs])
            resume_access = [
                "--config", 'sandbox_mode="workspace-write"',
                "--config", 'approval_policy="never"',
                "--config", f"sandbox_workspace_write.writable_roots={writable_roots}",
            ]
            return [str(self.agent_executable), "exec", "resume", *common, *model_args, *effort_args, *resume_access,
                    "--output-last-message", last_message, state["session_id"], "-"]
        return [
            str(self.agent_executable), "exec", *common, "--color", "never", *model_args, *effort_args,
            *access,
            "--output-last-message", last_message, "-",
        ]

    def _claude_command(self, state: dict) -> list[str]:
        model = state.get("model") or self.config.model
        model_args = ["--model", model] if model else []
        effort = state.get("effort") or self.config.effort
        effort_args = ["--effort", effort] if effort else []
        claude_tools = state.get("claude_tools") or self.config.claude_tools
        # "default" restores Claude's full built-in set; --tools defines the surface
        # actually loaded into context, unlike --allowed-tools, which only gates
        # permission for tools whose definitions the harness still sends regardless.
        tools_args = [] if claude_tools == "default" else ["--tools", claude_tools]
        command = [
            str(self.agent_executable), "--print", "--output-format", "stream-json", "--verbose",
            "--safe-mode", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
            "--dangerously-skip-permissions", "--disable-slash-commands",
            "--add-dir", str(self.config.analysis_prefix.resolve()),
            *model_args, *effort_args, *tools_args,
        ]
        if state.get("session_id"):
            command.extend(("--resume", state["session_id"]))
        return command

    def _run_turn(self, state: dict, prompt: str, session_callback=None, *,
                  session_token: str | None = None) -> tuple[int, str | None, dict]:
        if self.config.agent == "local":
            return self._run_local_turn(
                state, prompt, session_callback, session_token=session_token,
            )
        command = self._command(state)
        if self.management_token is not None and session_token is None:
            session_token = secrets.token_urlsafe(32)
        turn_environment = dict(self.environment)
        if session_token is not None:
            turn_environment[_AGENT_SESSION_TOKEN_ENV] = session_token
        try:
            process = subprocess.Popen(
                command, cwd=self.workspace, env=turn_environment, text=True,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                bufsize=1, start_new_session=True,
            )
        except OSError as exc:
            raise ConfigurationError(f"failed to start {self.config.agent.title()} CLI") from exc
        discovered_session = None
        invocation_id = secrets.token_hex(16)
        event_sequence = 0
        peak_context = 0
        provider_requests = 0
        provider_turn_index = 0
        pending_history: list[tuple[str, object, str, int | None]] = []
        try:
            assert process.stdin is not None and process.stdout is not None
            process.stdin.write(prompt)
            process.stdin.close()
            with self.event_log.open("a", encoding="utf-8") as log:
                for line in iter(lambda: process.stdout.readline(_MAX_PROVIDER_EVENT_CHARS + 1), ""):
                    if len(line) > _MAX_PROVIDER_EVENT_CHARS:
                        raise StateError("provider emitted an oversized event line")
                    event_sequence += 1
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        event = {"type": f"{self.config.agent}.output", "text": line.rstrip("\n")[:4000]}
                    event_type = event.get("type") if isinstance(event, dict) else None
                    peak_context = max(peak_context, observed_context_tokens(event))
                    # Counted independently of usage reporting: this cap is the
                    # fallback for exactly the case where usage is missing.
                    if event_type in {"assistant", "turn.completed"}:
                        provider_requests += 1
                    session_id = _session_id_from_event(event)
                    if session_id is not None:
                        discovered_session = session_id
                        if session_callback is not None:
                            session_callback(session_id, session_token)
                    if self.config.agent == "codex":
                        if event_type == "turn.started":
                            provider_turn_index += 1
                        elif event_type == "turn.completed" and provider_turn_index == 0:
                            provider_turn_index = 1
                    event_turn_index = (
                        provider_turn_index
                        if self.config.agent == "codex" and provider_turn_index > 0
                        else None
                    )
                    event_key = f"{invocation_id}:{event_sequence}"
                    safe_event = _redact_exact_secret(_sanitize_event(event), session_token)
                    recorded_at = utcnow()
                    archive_session = discovered_session or state.get("session_id")
                    if archive_session is None:
                        pending_history.append(
                            (recorded_at, safe_event, event_key, event_turn_index)
                        )
                    else:
                        for pending_at, pending_event, pending_key, pending_turn in pending_history:
                            self._archive_provider_event(
                                archive_session, pending_event, pending_at,
                                event_key=pending_key,
                                provider_invocation_id=invocation_id,
                                provider_turn_index=pending_turn,
                            )
                        pending_history.clear()
                        self._archive_provider_event(
                            archive_session, safe_event, recorded_at,
                            event_key=event_key,
                            provider_invocation_id=invocation_id,
                            provider_turn_index=event_turn_index,
                        )
                    print(canonical_json(safe_event), flush=True)
                    log.write(canonical_json({
                        "recorded_at": recorded_at,
                        "provider_session_id": archive_session,
                        "provider_event_key": event_key,
                        "provider_invocation_id": invocation_id,
                        "provider_turn_index": event_turn_index,
                        "event": safe_event,
                    }) + "\n")
                    log.flush()
            return process.wait(), discovered_session, {
                "observed_context_tokens": peak_context,
                "provider_requests": provider_requests,
            }
        except BaseException:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait(timeout=10)
            else:
                # The provider may exit before its spawned command processes.
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            raise

    def _run_local_command(self, command: str, timeout: int,
                           session_token: str | None) -> dict:
        environment = dict(self.environment)
        if session_token is not None:
            environment[_AGENT_SESSION_TOKEN_ENV] = session_token
        process = subprocess.Popen(
            ["/bin/bash", "-lc", command], cwd=self.workspace, env=environment,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
        )
        assert process.stdout is not None
        selector = selectors.DefaultSelector()
        selector.register(process.stdout, selectors.EVENT_READ)
        deadline = time.monotonic() + timeout
        retained = bytearray()
        total_bytes = 0
        timed_out = False
        try:
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    try:
                        os.killpg(process.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                    break
                for key, _mask in selector.select(min(remaining, 0.25)):
                    chunk = os.read(key.fileobj.fileno(), 65536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    total_bytes += len(chunk)
                    if len(retained) < 32 * 1024:
                        retained.extend(chunk[:32 * 1024 - len(retained)])
            if timed_out:
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            returncode = process.wait()
        except BaseException:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait(timeout=10)
            else:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            raise
        finally:
            selector.close()
        output = retained.decode("utf-8", errors="replace")
        if total_bytes > len(retained):
            output += f"\n[output truncated: {total_bytes} bytes total]"
        return {"exit_code": returncode, "timed_out": timed_out, "output": output}

    def _local_tool_command(self, action: dict) -> str:
        """Serialize validated data for the existing CLI/RPC/session boundary.

        Model arguments are quoted as one stdin payload. The tool and CLI prefix
        are trusted selections; the model does not construct shell syntax here.
        """
        from .local_tools import LOCAL_AGENT_TOOLS
        tool = action["tool"]
        if tool not in LOCAL_AGENT_TOOLS:
            raise ConfigurationError("unknown or disallowed local agent tool")
        validate_tool_params(tool, action["params"], isolated=not self.config.local_dev)
        payload = shlex.quote(canonical_json(action["params"]))
        command = f"printf %s {payload} | {self._call_prefix()} {shlex.quote(tool)} --json-file -"
        if len(command.encode("utf-8")) > MAX_COMMAND_BYTES:
            raise ConfigurationError("serialized local tool call exceeds the 64 KiB command limit")
        return command

    def _run_local_turn(self, state: dict, prompt: str, session_callback=None, *,
                        session_token: str | None = None) -> tuple[int, str | None, dict]:
        assert self.local_provider is not None
        progress_enabled = (getattr(self.config, "local_tool_mode", "structured-command") == "structured-tool"
                            and getattr(self.config, "local_progress_reminders", True))
        state["local_progress_reminders_enabled"] = progress_enabled
        if progress_enabled:
            from .local_progress import (PROGRESS_REMINDER_TEXT,
                                         advance_progress, initialize_progress)
            state["local_progress_advisory"] = initialize_progress(
                self._tool_call("inspect_run_state", {}), state.get("local_progress_advisory"),
            )
            _atomic_json(self.state_path, state)
        session_id = state.get("session_id")
        if session_id is None:
            session_id = f"local-{uuid.uuid4()}"
            if session_callback is not None:
                session_callback(session_id, session_token)
        messages = state.get("local_messages")
        if messages is None:
            messages = [{"role": "system", "content": self.local_provider.system_prompt
                         if getattr(self.config, "local_tool_mode", "structured-command") == "structured-tool" else LOCAL_SYSTEM_PROMPT}]
        if not isinstance(messages, list):
            raise StateError("persisted local provider messages are invalid")
        messages.append({"role": "user", "content": prompt})
        invocation_id = secrets.token_hex(16)
        peak_context = 0
        provider_requests = 0
        previous_command_result = None
        identical_command_results = 0
        max_requests = self.config.rollover_provider_requests
        request_sequences = (
            range(1, max_requests + 1) if max_requests else itertools.count(1)
        )
        context_limit = getattr(self.config, "local_max_context_tokens", None)
        output_limit = getattr(self.config, "local_max_output_tokens", None)
        hard_input_limit = (
            context_limit - output_limit
            if isinstance(context_limit, int) and isinstance(output_limit, int)
            else None
        )

        def enforce_hard_input_capacity(*, remove_unsent_prompt: bool = False) -> None:
            if hard_input_limit is None:
                return
            observed_tokens = max(
                peak_context, int(state.get("observed_context_tokens", 0)),
            )
            projected_request_tokens = _projected_local_request_tokens(
                messages, observed_tokens,
            )
            if getattr(self.config, "local_tool_mode", "structured-command") == "structured-tool" and not observed_tokens:
                # The schema is input context too. Later measured prompt usage
                # already includes it; it stays fixed for this provider session.
                projected_request_tokens += (
                    len(canonical_json(self.local_provider.action_schema).encode("utf-8"))
                    // _LOCAL_HARD_CAPACITY_BYTES_PER_TOKEN + _LOCAL_CHAT_TEMPLATE_RESERVE_TOKENS
                )
            if projected_request_tokens <= hard_input_limit:
                return
            if remove_unsent_prompt:
                messages.pop()
            _mark_local_context_rollover(
                state, observed_tokens=observed_tokens,
                projected_tokens=projected_request_tokens,
                threshold_tokens=hard_input_limit,
                reason="hard-context-capacity",
            )
            state["local_messages"] = messages
            state["last_rollover_projection"]["classification"] = "HARD_CONTEXT_REFUSAL"
            state["provider_requests_since_rollover"] = (
                int(state.get("provider_requests_since_rollover", 0)) + provider_requests
            )
            state["observed_context_tokens"] = observed_tokens
            _atomic_json(self.state_path, state)
            raise HardContextRefusalError(
                "local prompt projection exceeds the configured hard input "
                "capacity; refusing to issue an oversized provider request",
                details=dict(state["last_rollover_projection"]),
            )

        # A refused first request never reached the provider. Do not archive or
        # persist its prompt as replayable context, or retries grow forever.
        enforce_hard_input_capacity(remove_unsent_prompt=True)
        with self.event_log.open("a", encoding="utf-8") as log:
            prompt_event = {"type": "local.prompt", "content": prompt}
            prompt_at = utcnow()
            self._archive_provider_event(
                session_id, prompt_event, prompt_at, event_key=f"{invocation_id}:prompt",
                provider_invocation_id=invocation_id, provider_turn_index=None,
            )
            log.write(canonical_json({
                "recorded_at": prompt_at, "provider_session_id": session_id,
                "provider_event_key": f"{invocation_id}:prompt",
                "provider_invocation_id": invocation_id,
                "provider_turn_index": None, "event": prompt_event,
            }) + "\n")
            log.flush()
            for sequence in request_sequences:
                if sequence > 1:
                    enforce_hard_input_capacity()
                try:
                    result = self.local_provider.complete(messages)
                except LocalProviderError as exc:
                    failure = {
                        "type": "local.request.failed",
                        "error": exc.error_code,
                        "message": str(exc),
                        "details": exc.details,
                    }
                    failed_at = utcnow()
                    if exc.details.get("category") == "OUTPUT_LENGTH_EXCEEDED":
                        failure["details"] = {
                            **exc.details, "telemetry": {
                                **exc.details.get("telemetry", {}),
                                "provider_session_id": session_id, "timestamp": failed_at,
                            },
                        }
                    failure_key = f"{invocation_id}:{sequence}:failure"
                    self._archive_provider_event(
                        session_id, failure, failed_at, event_key=failure_key,
                        provider_invocation_id=invocation_id,
                        provider_turn_index=provider_requests + 1,
                    )
                    log.write(canonical_json({
                        "recorded_at": failed_at, "provider_session_id": session_id,
                        "provider_event_key": failure_key,
                        "provider_invocation_id": invocation_id,
                        "provider_turn_index": provider_requests + 1, "event": failure,
                    }) + "\n")
                    log.flush()
                    state["local_messages"] = messages
                    state["provider_requests_since_rollover"] = (
                        int(state.get("provider_requests_since_rollover", 0))
                        + provider_requests
                    )
                    state["observed_context_tokens"] = max(
                        int(state.get("observed_context_tokens", 0)), peak_context,
                    )
                    _atomic_json(self.state_path, state)
                    raise
                provider_requests += 1
                usage = result["usage"]
                peak_context = max(peak_context, usage.get("prompt_tokens", 0))
                event = {
                    "type": "local.request.completed",
                    "request_id": result.get("id") or f"{invocation_id}:{sequence}",
                    "model": result["model"], "usage": usage,
                    "action": result["action"]["action"],
                    "content": result["content"],
                }
                action_content_bytes = len(result["content"].encode("utf-8"))
                rollover_limit = self.config.rollover_context_tokens
                checkpoint_input_limit = (
                    context_limit - output_limit
                    if (rollover_limit and isinstance(context_limit, int)
                        and isinstance(output_limit, int))
                    else None
                )
                available_result_bytes = (
                    _available_local_result_bytes(
                        checkpoint_input_limit, peak_context, action_content_bytes,
                    )
                    if checkpoint_input_limit is not None else None
                )
                discard_action_for_rollover = (
                    available_result_bytes is not None
                    and available_result_bytes < _MIN_LOCAL_COMMAND_RESULT_BYTES
                )
                if discard_action_for_rollover:
                    # The response is still usage/provenance, but replaying or executing
                    # it would leave no room to checkpoint this session safely.
                    event["replay"] = False
                recorded_at = utcnow()
                event_key = f"{invocation_id}:{sequence}:response"
                self._archive_provider_event(
                    session_id, event, recorded_at, event_key=event_key,
                    provider_invocation_id=invocation_id,
                    provider_turn_index=provider_requests,
                )
                log.write(canonical_json({
                    "recorded_at": recorded_at, "provider_session_id": session_id,
                    "provider_event_key": event_key,
                    "provider_invocation_id": invocation_id,
                    "provider_turn_index": provider_requests, "event": event,
                }) + "\n")
                log.flush()
                if discard_action_for_rollover:
                    state["local_messages"] = messages
                    projected_context = _projected_context_tokens(
                        peak_context, action_content_bytes,
                        _LOCAL_CHECKPOINT_PROMPT_RESERVE_BYTES,
                    )
                    _mark_local_context_rollover(
                        state, observed_tokens=peak_context,
                        projected_tokens=projected_context,
                        threshold_tokens=checkpoint_input_limit,
                        reason="checkpoint-input-capacity",
                    )
                    _atomic_json(self.state_path, state)
                    break
                messages.append({"role": "assistant", "content": result["content"]})
                action = result["action"]
                if action["action"] == "yield":
                    projected_context = _projected_context_tokens(
                        peak_context, action_content_bytes,
                        _LOCAL_CHECKPOINT_PROMPT_RESERVE_BYTES,
                    )
                    if rollover_limit and projected_context >= rollover_limit:
                        _mark_local_context_rollover(
                            state, observed_tokens=peak_context,
                            projected_tokens=projected_context,
                            threshold_tokens=rollover_limit, reason="yield-projection",
                        )
                    if action["message"]:
                        print(action["message"], flush=True)
                    state["local_messages"] = messages
                    _atomic_json(self.state_path, state)
                    return 0, session_id, {
                        "observed_context_tokens": peak_context,
                        "provider_requests": provider_requests,
                    }
                command = action.get("command", "")
                validation_error = None
                if action["action"] == "tool_call":
                    if getattr(self.config, "local_tool_mode", "structured-command") != "structured-tool":
                        raise LocalProviderError("local tool actions are disabled", category="INVALID_ACTION")
                    try:
                        command = self._local_tool_command(action)
                    except AgentToolError as exc:
                        validation_error = {"exit_code": 1, "timed_out": False,
                                            "output": canonical_json(error_envelope(
                                                getattr(exc, "error_code", type(exc).__name__), exc,
                                            ))}
                command_result = sanitize_provider_event(
                    validation_error if validation_error is not None else self._run_local_command(
                        command, action["timeout_seconds"], session_token,
                    )
                )
                tool_content = canonical_json(command_result)
                command_result_fingerprint = hashlib.sha256(
                    ((canonical_json(action) if validation_error is not None else command) + "\0" + tool_content).encode()
                ).hexdigest()
                if command_result_fingerprint == previous_command_result:
                    identical_command_results += 1
                else:
                    previous_command_result = command_result_fingerprint
                    identical_command_results = 1
                model_result = (
                    _bound_local_command_result(command_result, available_result_bytes)
                    if available_result_bytes is not None else command_result
                )
                if model_result is None:
                    # Validation reserves enough space for this only when the action
                    # itself was unexpectedly large; do not send another model request.
                    model_result = {
                        "exit_code": command_result.get("exit_code"),
                        "timed_out": command_result.get("timed_out"),
                        "output": "[output omitted: provider context exhausted]",
                    }
                model_content = _local_command_result_content(model_result)
                messages.append({"role": "user", "content": model_content})
                command_event = {
                    "type": "local.command.completed",
                    "request_id": event["request_id"],
                    "command_sha256": hashlib.sha256(command.encode()).hexdigest(),
                    "result": command_result,
                }
                if action["action"] == "tool_call":
                    command_event["tool"] = action["tool"]
                    command_event["action_mode"] = "structured-tool"
                if model_result != command_result:
                    command_event["model_result"] = model_result
                command_key = f"{invocation_id}:{sequence}:command"
                command_at = utcnow()
                self._archive_provider_event(
                    session_id, command_event, command_at, event_key=command_key,
                    provider_invocation_id=invocation_id,
                    provider_turn_index=provider_requests,
                )
                log.write(canonical_json({
                    "recorded_at": command_at, "provider_session_id": session_id,
                    "provider_event_key": command_key,
                    "provider_invocation_id": invocation_id,
                    "provider_turn_index": provider_requests, "event": command_event,
                }) + "\n")
                log.flush()
                projected_context = _projected_context_tokens(
                    peak_context, action_content_bytes,
                    len(model_content.encode("utf-8")),
                    _LOCAL_CHECKPOINT_PROMPT_RESERVE_BYTES,
                )
                if rollover_limit and projected_context >= rollover_limit:
                    _mark_local_context_rollover(
                        state, observed_tokens=peak_context,
                        projected_tokens=projected_context,
                        threshold_tokens=rollover_limit, reason="command-result-projection",
                    )
                state["local_messages"] = messages
                _atomic_json(self.state_path, state)
                try:
                    command_envelope = json.loads(command_result["output"])
                except (json.JSONDecodeError, TypeError):
                    command_envelope = None
                command_value = (
                    command_envelope.get("result")
                    if isinstance(command_envelope, dict) and command_envelope.get("ok") is True
                    else None
                )
                if (isinstance(command_value, dict)
                        and (command_value.get("session_rollover_required") is True
                             or command_value.get("status") in {"terminal", "already_terminal"})):
                    break
                if state.get("context_rollover_required") is True:
                    break
                if progress_enabled:
                    progress_state = (
                        command_value if action.get("tool") == "inspect_run_state"
                        and isinstance(command_value, dict) else self._tool_call("inspect_run_state", {})
                    )
                    advisory, decision = advance_progress(state["local_progress_advisory"], progress_state)
                    state["local_progress_advisory"] = advisory
                    _atomic_json(self.state_path, state)
                    if progress_state.get("stopped"):
                        break
                    if decision is not None:
                        content = PROGRESS_REMINDER_TEXT
                        progress_event = {
                            "type": "local.prompt", "content": content,
                            "classification": "LOCAL_PROGRESS_REMINDER",
                            "progress_advisory": advisory,
                        }
                        progress_at = utcnow()
                        progress_key = f"{invocation_id}:{sequence}:progress-advisory"
                        self._archive_provider_event(
                            session_id, progress_event, progress_at, event_key=progress_key,
                            provider_invocation_id=invocation_id, provider_turn_index=provider_requests,
                        )
                        log.write(canonical_json({
                            "recorded_at": progress_at, "provider_session_id": session_id,
                            "provider_event_key": progress_key, "provider_invocation_id": invocation_id,
                            "provider_turn_index": provider_requests, "event": progress_event,
                        }) + "\n")
                        log.flush()
                        messages.append({"role": "user", "content": content})
                        state["local_messages"] = messages
                        _atomic_json(self.state_path, state)
                if identical_command_results >= 3:
                    guard_content = (
                        "Safety guard: the previous command and its result were identical "
                        "for three consecutive attempts. Do not execute that command again "
                        "against unchanged state; choose a different decision-directed "
                        "action or yield."
                    )
                    guard_event = {"type": "local.prompt", "content": guard_content}
                    guard_at = utcnow()
                    guard_key = f"{invocation_id}:{sequence}:duplicate-guard"
                    self._archive_provider_event(
                        session_id, guard_event, guard_at, event_key=guard_key,
                        provider_invocation_id=invocation_id,
                        provider_turn_index=provider_requests,
                    )
                    log.write(canonical_json({
                        "recorded_at": guard_at, "provider_session_id": session_id,
                        "provider_event_key": guard_key,
                        "provider_invocation_id": invocation_id,
                        "provider_turn_index": provider_requests, "event": guard_event,
                    }) + "\n")
                    log.flush()
                    messages.append({"role": "user", "content": guard_content})
                    state["local_messages"] = messages
                    _atomic_json(self.state_path, state)
                    LOGGER.warning(
                        "local model repeated an identical command and result three times; "
                        "ending the turn so the no-progress guard can intervene"
                    )
                    break
        return 0, session_id, {
            "observed_context_tokens": peak_context,
            "provider_requests": provider_requests,
        }

    def run(self) -> dict:
        self._preflight_subscription()
        initial = self._tool_call("inspect_run_state", {})
        if initial["stopped"]:
            return self._with_provider_usage({
                "status": "already_terminal", "run_id": self.config.run_id,
                "summary": self._tool_call("summary", {}),
            })
        recorded_model = initial.get("agent_model")
        recorded_provider = initial.get("agent_provider", "codex")
        if recorded_provider != self.config.agent:
            raise ConfigurationError(
                f"requested {self.config.agent} agent differs from immutable run provider {recorded_provider}"
            )
        if recorded_model is None:
            raise ConfigurationError(
                "run metadata has no agent_model; initialize the run with the exact provider model"
            )
        if self.config.model is not None and self.config.model != recorded_model:
            raise ConfigurationError("requested model differs from immutable run metadata")

        lock_path = self.workspace / ".orchestrator.lock"
        with lock_path.open("a+") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise StateError("another autonomous launcher is already active for this workspace") from exc
            state = _load_state(self.state_path, self.config)
            protocol = initial.get("docking_protocol_sha256")
            if state.get("docking_protocol_sha256") not in (None, protocol):
                raise ConfigurationError("persisted agent session belongs to a different docking protocol")
            state["docking_protocol_sha256"] = protocol
            if state.get("model") not in (None, recorded_model):
                raise ConfigurationError("persisted agent model differs from immutable run metadata")
            state["model"] = recorded_model
            if self._synchronize_provider_session(state, initial, recorded_model):
                _atomic_json(self.state_path, state)
            if self._restore_local_messages(state):
                _atomic_json(self.state_path, state)
            contract = self._write_contract()
            rollover_prompt = _render_template(_load_template("rollover_prompt"), {
                "CALL_PREFIX": self._call_prefix(),
                "MANIFEST_PATH": str((self.workspace / "tool-manifest.json").resolve()),
            })
            checkpoint_prompt = _render_template(_load_template("checkpoint_prompt"), {})
            resume_prompt = _render_template(_load_template("resume_prompt"), {})
            current_state = initial
            previous_fingerprint = self._progress_fingerprint(initial)
            stalled_turns = 0
            while True:
                if (self.config.agent == "local"
                        and state.get("session_id") is not None
                        and self._context_rollover_due(state)):
                    if self._checkpoint_and_retire(
                            state, current_state, recorded_model, checkpoint_prompt):
                        current_state = self._tool_call("inspect_run_state", {})
                        previous_fingerprint = self._progress_fingerprint(current_state)
                turn_count = int(state.get("turn_count", 0))
                if self.config.max_agent_turns and turn_count >= self.config.max_agent_turns:
                    raise StateError("maximum agent turn count reached while the run is still active")
                if state.get("session_id"):
                    prompt = resume_prompt
                elif self._needs_bounded_continuation(state, current_state):
                    prompt = rollover_prompt
                else:
                    prompt = contract
                turn_session_token = (
                    secrets.token_urlsafe(32) if self.management_token is not None else None
                )
                if state.get("session_id") is not None and turn_session_token is not None:
                    self._register_provider_session(
                        state["session_id"], recorded_model, turn_session_token
                    )

                def persist_session(session_id: str, session_token: str | None = None) -> None:
                    existing = state.get("session_id")
                    if existing is not None and existing != session_id:
                        raise StateError("agent resume returned a different session ID")
                    self._register_provider_session(session_id, recorded_model, session_token)
                    if existing is None:
                        state["session_id"] = session_id
                        state["model"] = recorded_model
                        state["updated_at"] = utcnow()
                        _atomic_json(self.state_path, state)

                try:
                    exit_code, discovered, telemetry = self._run_turn(
                        state, prompt, persist_session, session_token=turn_session_token
                    )
                except HardContextRefusalError:
                    if self.config.agent != "local":
                        raise
                    current = self._tool_call("inspect_run_state", {})
                    if current["stopped"]:
                        raise
                    if not self._checkpoint_and_retire(
                            state, current, recorded_model, checkpoint_prompt):
                        raise StateError("hard-context recovery has no active session")
                    current_state = self._tool_call("inspect_run_state", {})
                    previous_fingerprint = self._progress_fingerprint(current_state)
                    continue
                except LocalProviderError as exc:
                    if exc.details.get("category") != "OUTPUT_LENGTH_EXCEEDED":
                        raise
                    current = self._tool_call("inspect_run_state", {})
                    if current["stopped"]:
                        raise
                    # The service checkpoints and enforces the persisted cap atomically.
                    # No further request is sent to the failed conversation.
                    recovery_session_id = state.get("session_id")
                    try:
                        if not self._retire_current_session(
                            state, "OUTPUT_LENGTH_EXCEEDED",
                            max_output_length_recoveries_per_iteration=(
                                self.config.max_output_length_recoveries_per_iteration
                            ),
                        ):
                            raise StateError("output-length recovery has no active session")
                    except Exception as recovery_error:
                        self._archive_provider_event(
                            recovery_session_id, {
                                "type": "local.recovery.failed",
                                "reason": "OUTPUT_LENGTH_EXCEEDED",
                                "iteration_id": (current.get("latest_iteration") or {}).get("iteration_id"),
                                "error": type(recovery_error).__name__,
                                "status": "FAILED",
                                "recovery_cap": self.config.max_output_length_recoveries_per_iteration,
                            }, utcnow(), event_key=f"output-recovery:{secrets.token_hex(16)}",
                            provider_invocation_id=secrets.token_hex(16), provider_turn_index=None,
                        )
                        raise
                    current_state = self._tool_call("inspect_run_state", {})
                    previous_fingerprint = self._progress_fingerprint(current_state)
                    continue
                state["observed_context_tokens"] = telemetry["observed_context_tokens"]
                state["provider_requests_since_rollover"] = (
                    int(state.get("provider_requests_since_rollover", 0))
                    + telemetry["provider_requests"]
                )
                if state.get("session_id") is None:
                    if discovered is None:
                        raise StateError("agent did not report a persistent session ID; run cannot be resumed safely")
                    state["session_id"] = discovered
                elif discovered is not None and discovered != state["session_id"]:
                    raise StateError("agent resume returned a different session ID")
                state["turn_count"] = turn_count + 1
                state["model"] = state.get("model") or self.config.model
                state["last_exit_code"] = exit_code
                state["updated_at"] = utcnow()
                _atomic_json(self.state_path, state)
                if exit_code != 0:
                    raise StateError(
                        f"{self.config.agent.title()} session exited with status {exit_code}; rerun the same command to resume"
                    )

                current = self._tool_call("inspect_run_state", {})
                if current["stopped"]:
                    state["terminal_at"] = utcnow()
                    _atomic_json(self.state_path, state)
                    return self._with_provider_usage({
                        "status": "terminal", "run_id": self.config.run_id,
                        "session_id": state["session_id"], "turn_count": state["turn_count"],
                        "summary": self._tool_call("summary", {}),
                    }, state)
                rolled_over = self._synchronize_provider_session(state, current, recorded_model)
                if rolled_over:
                    _atomic_json(self.state_path, state)
                elif self._context_rollover_due(state):
                    rolled_over = self._checkpoint_and_retire(
                        state, current, recorded_model, checkpoint_prompt,
                    )
                    if rolled_over:
                        current = self._tool_call("inspect_run_state", {})
                current_state = current
                fingerprint = self._progress_fingerprint(current)
                stalled_turns = stalled_turns + 1 if fingerprint == previous_fingerprint else 0
                previous_fingerprint = fingerprint
                if stalled_turns >= self.config.max_stalled_turns:
                    raise StateError(
                        "agent ended repeatedly without changing authoritative run state; session remains resumable"
                    )


def run_autonomous(config: AutonomousConfig) -> dict:
    return AutonomousRunner(config).run()


def local_run_id(path: Path) -> str:
    resolved = str(path.expanduser().resolve())
    digest = hashlib.sha256(resolved.encode()).hexdigest()[:12]
    safe_stem = re.sub(r"[^A-Za-z0-9_.-]", "-", path.stem)[:80] or "run"
    return f"local-{safe_stem}-{digest}"
