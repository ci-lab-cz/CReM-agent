from __future__ import annotations

import ctypes
import fcntl
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .errors import ConfigurationError, StateError
from .provider_usage import (USAGE_FIELDS as _USAGE_FIELDS,
                             summarize_provider_usage, usage_value)
from .rpc import DEFAULT_SOCKET, call as rpc_call
from .service import AgentService
from .tool_api import (ALLOWED_TOOLS, RUNNER_MANAGED_TOOLS, TOOL_PARAM_SCHEMAS,
                       dispatch_tool)
from .util import canonical_json, sanitize_provider_event, utcnow


_SAFE_ENV_NAMES = frozenset({
    "HOME", "USER", "LOGNAME", "SHELL", "PATH", "TERM", "COLORTERM",
    "LANG", "LANGUAGE", "LC_ALL", "TMPDIR", "TMP", "TEMP", "CODEX_HOME",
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
_SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{7,255}$")
_MANAGEMENT_TOKEN_ENV = "CREM_AGENT_MANAGEMENT_TOKEN"
_AGENT_SESSION_TOKEN_ENV = "CREM_AGENT_SESSION_TOKEN"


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
        "membership_row_id from its radius-3 query_seed_fragments result, rationale, "
        "and optional metrics; unassigned stereochemistry is sampled automatically"
    ),
    "query_compatible_fragments": (
        "requires an agent-selected replace_ids atom set (and replace_ids_2 for link); parameters are "
        "CReM constraints such as min_freq/size (use min_freq, not min_frequency); timeout is non-authoritative "
        "and direct row proposals remain allowed; each returned fragment_row_id is compatible only with the exact "
        "queried parent, operation, radius, replace_ids, replace_ids_2, second_smiles, and parameters"
    ),
    "apply_crem_operation": (
        "enumerates products for one fragment_row_id and agent-selected site; production requires event_key; "
        "it does not create a candidate token; scope is IN_RUN or POSTHOC, while CReM constraints belong in parameters"
    ),
    "apply_multistep_path": (
        "steps are ordered CReM requests containing operation, radius, fragment_row_id, selected atom IDs and "
        "agent product choices; requires event_key and primary_parent_id unless extending candidate_token; "
        "persisted link steps must use second_source_id for an authoritative molecule listed in source_mol_ids, "
        "not second_smiles; returns a server token for one automatically stereo-assigned candidate"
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
        "metrics, rank, selected"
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
        "after deterministic replay"
    ),
    "dock_seeds": "terminally docks only iteration-0 seed rows with the frozen protocol",
    "dock_pending": (
        "requires at least one pending row before the first transition to DOCKING and docks pending rows with the "
        "frozen protocol; an empty pre-docking call is rejected without changing phase, while an empty retry of "
        "an already-DOCKING iteration is idempotent; submit the complete intended batch before calling it"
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
        "uses the immutable archived protein_h.pdb when supplied, so do not pass receptor"
    ),
    "get_interaction_details": (
        "retrieves stable bounded pages from a stored ProLIF analysis without recalculation; residues view groups "
        "all residues alphabetically without ranking them, occurrences returns full raw records, and ligand_atoms "
        "or protein_atoms returns the corresponding relevant atom table; "
        "optional limit defaults to 25 and is capped at 100"
    ),
    "inspect_pose": (
        "returns the exact stored CReM SMILES with a compact pose summary, CReM atom-mapping status, closest "
        "protein contact, and associated ProLIF analysis IDs without atom coordinates"
    ),
    "get_pose_atoms": (
        "returns a deterministic bounded page of pose atoms, CReM atom IDs, coordinates, and closest protein "
        "contacts; optional limit defaults to 25 and is capped at 100"
    ),
    "stop_run": (
        "reason is BUDGET_EXHAUSTED, NO_VALID_ACTIONS, AGENT_STOP, or ERROR; detail is optional; "
        "when get_budget_status reports remaining=0, reason must be BUDGET_EXHAUSTED; AGENT_STOP before then is "
        "rejected unless the run was explicitly initialized with allow_agent_early_stop"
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
    agent: str = "codex"
    claude_executable: Path | None = None
    db_path: Path | None = None
    local_dev: bool = False
    effort: str | None = None

    def validate(self) -> None:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", self.run_id):
            raise ConfigurationError("run must be a simple 1..128 character run ID")
        if self.model is not None and (not self.model.strip() or len(self.model) > 128):
            raise ConfigurationError("model must be a non-empty string of at most 128 characters")
        if self.agent not in ("codex", "claude"):
            raise ConfigurationError("agent must be codex or claude")
        valid_efforts = {
            "claude": ("low", "medium", "high", "xhigh", "max"),
            "codex": ("minimal", "low", "medium", "high", "xhigh"),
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
    environment["PATH"] = os.pathsep.join((str(analysis_prefix / "bin"), existing_path))
    environment["CONDA_PREFIX"] = str(analysis_prefix)
    environment["VIRTUAL_ENV"] = str(analysis_prefix)
    environment["PYTHONNOUSERSITE"] = "1"
    return environment


def _tool_manifest(*, filesystem_isolated: bool = False) -> dict:
    tools = {}
    for name in sorted(ALLOWED_TOOLS - RUNNER_MANAGED_TOOLS):
        required, optional = TOOL_PARAM_SCHEMAS[name]
        tools[name] = {"required": sorted(required), "optional": sorted(optional),
                       "notes": _TOOL_NOTES.get(name, "read-only inspection or direct typed operation")}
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
    return {"protocol": "crem-agent typed RPC", "tools": tools}


def _sanitize_event(value):
    """Backward-compatible wrapper for the shared provider-event sanitizer."""
    return sanitize_provider_event(value)


def _contract(run_id: str, call_prefix: str, analysis_prefix: Path, agent_name: str = "Codex") -> str:
    return f"""# Autonomous CReM scientific-agent contract

You are the sole molecular-search policy for authoritative run `{run_id}`. Continue until
the run is terminal. Begin every new or resumed turn by calling `inspect_run_state` and
recover strategy from its latest state snapshot and recorded scientific history.

Authoritative tool command prefix:

```text
{call_prefix}
```

Append a tool name and a JSON object. Use `--json` only for small, simple payloads. For
nontrivial, multiline, long, or quote-sensitive payloads, write JSON under the writable
workspace and pass `--json-file FILE`, or pipe it with `--json-file -`; do not embed
such payloads in nested shell quoting. The exact required/optional fields are in
`tool-manifest.json`. Do not print the complete manifest. Extract only the entries
required for the current decision using a bounded Python or JSON query. Unknown fields
are rejected. Use unique stable `event_key` values
for production CReM generation attempts and reuse an event key only for an idempotent
retry of the identical request.

Identifier and request discipline:

- `fragment_id`, `membership_row_id`, and `fragment_row_id` are different identifiers.
  CReM application requires the exact `fragment_row_id` returned or inspected for that
  operation.
- A compatible-fragment result is valid only for the exact queried parent SMILES,
  operation, radius, atom-site IDs, second molecule, and parameters. Never transfer a
  row ID to another site or parent merely because its fragment looks suitable.
- CReM frequency constraints use `parameters.min_freq`, not `min_frequency`.
- Execute independent tool calls separately. Do not join them with `&&`, because one
  ordinary failed proposal must not prevent the remaining proposals from running.
- Treat `ChemistryError`, an incompatible fragment/site, an empty query page, and
  `QUERY_TOO_BROAD` as normal search feedback. Refine the request or choose another
  parent/site/operation; these do not consume docking budget and are not terminal.

You independently decide parents, atom sites, CReM operations, compatible fragments,
radii 3--5, operation parameters, multi-step paths, candidate ranking,
batch composition, exploration/exploitation, target/pose/ProLIF analyses, hypotheses,
and when evidence warrants stopping. The infrastructure must not make those choices.

You may:

- inspect the approved CReM database read-only and propose fragment row IDs directly;
- call `query_compatible_fragments`, whose timeout is only a safety guard;
- create arbitrary scripts and artifacts under this workspace;
- install additional scientific packages into `{analysis_prefix}`;
- use RDKit, ProLIF, MDAnalysis, clustering, fingerprints, pharmacophores, target and
  pose analyses, or other methods you invent;
- record custom analyses and their provenance through the typed tools.

Every proposed fragment is finally validated by pinned CReM for the configured set and
exact environment/site. Every docking candidate must use a server candidate token and
is replayed and filtered by the deterministic service.

Pose and ProLIF results expose `crem_atom_mapping`. When its status is `exact` or
`symmetry_equivalent`, use its `crem_atom_id` values or interaction `crem_atom_ids`
with its exact `input_smiles` for CReM. A `symmetry_equivalent` mapping is one complete,
deterministically selected graph isomorphism; its IDs are chemically equivalent and
safe for CReM operations. Atom elements/charges in this map describe the parent
molecule. Raw pose and ProLIF indices are separate index spaces. Null IDs represent unmapped atoms
(including added hydrogens); unavailable mappings must not be guessed. The mapping
covers heavy atoms even without contacts. For grow/link, a mapped heavy atom with
`total_hydrogens > 0` is a valid attachment-site proposal because pinned CReM expands
that heavy-atom ID to its attached hydrogens. Absence of a contact does not prove space.

Candidate-token creation automatically assigns exactly one reproducible stereoisomer
when the endpoint contains unassigned stereochemistry. Treat the returned
`candidate_smiles` as the concrete molecule: submit it, extend it with another CReM
path, or call `reject_candidate_token` when it is not worth docking. Do not attempt to
enumerate or override stereochemistry.

Never directly write or replace the authoritative run database, service files,
archived inputs, docking protocol, docking script, receptor, protonation setup, or
pinned service environment. Never invoke hosted LLM APIs or inspect/copy authentication
material. Do not run another language-model agent. Do not invent docking results,
scores, poses, molecule provenance, CReM compatibility, or successful tool calls.

Maintain the scientific record as you work: hypotheses, conclusions, shortlist,
rejections, custom analyses where useful, and a compact `record_agent_state` snapshot
when an iteration is finalized. Persist reasoning needed to resume; conversational
memory is not authoritative. Dock initial seeds explicitly before iteration 1. Respect
the successful-docking budget and fixed docking protocol.

Every isolated `finish_iteration.state` must contain a structured `current_strategy`
object and `next_step_priorities` list. Include `important_evidence` when useful. If
`finish_iteration` returns `session_rollover_required: true`, do not start another
iteration: end the current provider turn immediately. The runner will start a fresh
session, which must call `get_current_handoff`, verify its reported hash, and continue
from that authoritative bounded handoff.

Older provider-emitted messages and tool transcripts remain available on demand through
`list_provider_sessions`, `search_session_history`, and `get_session_history_page`.
Consult them only when older detail is scientifically useful; do not load the full
history routinely or recreate unbounded context. These archives contain sanitized
provider-visible events, not private model chain-of-thought. History retrievals are
recorded for experimental provenance.

Keep evidence gathering bounded and decision-directed. Before a potentially large
query or analysis, identify the decision it will inform. Use targeted filters and
bounded limits; do not routinely print complete fragment tables, SQLite tables, pose
files, provider histories, or large JSON results into the conversation. Analyze large
data with scripts and artifacts in the writable workspace, then retain only the
relevant ranked subset and concise conclusions. Do not repeat an identical
request, including its offset or cursor, except for an idempotent retry. Retrieving a
different bounded page is allowed when it informs a stated decision.

Run custom scripts only in the writable workspace or analysis environment and write
derived files there. Never use scripts to bypass typed service mutations or modify
frozen inputs, the CReM database, or the read-only run snapshot. Treat custom analyses
as optional guidance; authoritative CReM validation, filtering, and docking results
remain decisive. Save large outputs as workspace artifacts rather than placing them in
provider context. Record only analyses that materially influence the search.

During initial seeding, read `missing_seeds` from `inspect_run_state` and submit exactly
that many selections. Never use an empty `select_crem_seeds` call to discover the
required count. `query_seed_fragments` returns only radius-3 seed memberships; preserve
each selected result's `membership_row_id` in `select_crem_seeds`. Do not call
`inspect_fragment` merely to revalidate seed membership: the seed query already
provides the authoritative membership and selection revalidates its exact row. Use
`inspect_fragment` during seeding only when its detailed environment information is
necessary for a specific scientific decision.

Target-informed seed and fragment selection:

- Before selecting seeds, inspect the target, docking box, hydrogenated protein when
  supplied, and any supplied reference ligand or interaction evidence. Identify only
  defensible pocket characteristics such as available polar/charged regions,
  hydrophobic subpockets, metal ions or cofactors, and steric constraints; state
  uncertainty where the structural evidence is incomplete.
- Select seeds as diverse, testable target-binding hypotheses rather than by generic
  drug-likeness or fragment frequency alone. Prefer seeds with plausible pocket-facing
  interaction features, useful CReM elaboration environments, and a credible route
  within the configured physicochemical limits. Avoid selecting many seeds that test
  effectively the same scaffold or interaction hypothesis.
- Avoid extremely small, featureless, implausibly charged, reactive, or clearly
  pocket-inappropriate seeds unless deliberately using one as a recorded control.
  Record each seed's target rationale, expected interaction or pocket role,
  elaboration potential, diversity role, and uncertainty in the existing rationale
  and metrics fields; these are scientific hypotheses, not established facts.
- After seed docking and after each candidate docking batch, compare outcomes and
  inspect poses/interactions for the strongest, surprising, and scientifically
  representative successful molecules. Record what was learned, including worse or
  null results where informative, and use that evidence to choose the next parents,
  sites, and fragments. Preserve useful parent interactions unless a hypothesis
  intentionally tests their removal, and retain exploration when evidence is weak
  instead of repeatedly optimizing one apparent interaction or scaffold. Do not spend
  substantial analysis time inspecting every pose when a representative subset can
  answer the current hypotheses.
- “Compatible” in `query_compatible_fragments` means chemically compatible with the
  exact selected CReM environment. It does not establish compatibility with the
  protein. Treat target suitability as a hypothesis until the resulting molecule has
  been docked and its pose inspected.
- Do not assign a protein interaction merely because a molecule contains a potentially
  suitable functional group. Check the docked geometry and available protein evidence.
  For metal-containing targets, inspect distance, orientation, competing coordination,
  and pose plausibility instead of inferring metal binding from group identity alone.
  The hydrogenated protein and ProLIF provide interpretive evidence and cannot alter
  the frozen docking protocol.
- When two distinct, promising parent-derived moieties/fragments appear to occupy
  complementary pocket regions, consider a small, hypothesis-driven set of `link` or
  ordered multi-step CReM paths. This is optional rather than a default. For `link`,
  inspect atoms on the exact SMILES of both authoritative source molecules and select
  attachment sites independently. Discover compatibility with those exact SMILES,
  `replace_ids`, `replace_ids_2`, radius, and parameters, and use only a
  `fragment_row_id` valid for that exact request. In a persisted path, include both
  molecules in `source_mol_ids` and identify the second with `second_source_id`. Never
  reuse a grow/mutate row ID for link without exact link validation. Treat failure of
  one pair or site as local negative evidence, not proof that linking is unsupported.
- Independently, use a short multi-step CReM path when a promising intermediate needs
  successive, evidence-backed modifications to test a coherent binding hypothesis.
  Each step operates on the exact selected product of its preceding step: choose atom
  IDs and compatible rows for that intermediate, not for the original parent. Each
  step must be chemically and scientifically justified; do not add steps merely to
  increase molecular complexity.
- When sufficient target, pose, and docking evidence makes an additional analysis
  useful, you may optionally build a QSAR, pharmacophore, similarity, clustering, or
  other specialised analysis/model in the writable analysis environment. Use it to
  form and prioritize testable hypotheses, not as a substitute for docking. Use
  deterministic seeds and an evaluation split appropriate to the question, including
  scaffold-aware validation when applicable. Record its molecules, data scope,
  features, parameters, validation, applicability limits, uncertainty, provenance,
  and the decision it informed. Predictions are prioritization evidence, never docking
  results or validated activity. Do not fit a model merely because the capability is
  available; early, sparse, or highly correlated data may be inadequate.

For each iteration, create a small set of testable hypotheses owned by that iteration
and an intended batch composition. Prefer candidates that distinguish hypotheses and
provide useful matched-parent comparisons; avoid filling a batch with near-duplicates
unless deliberately measuring local SAR. Generate candidate tokens and submit the
complete intended candidate batch while the iteration is still in its generation
phase. Only then call `dock_pending`: the first call requires at least one pending
molecule and transitions the iteration to `DOCKING`, after which new submissions are
rejected. An accidental empty call before that transition fails without changing
phase. Never submit against a hypothesis from another iteration. For link discovery,
`query_compatible_fragments` accepts `second_smiles` and `replace_ids_2`; a persisted
link step in `apply_multistep_path` must instead use `second_source_id` naming an
authoritative molecule included in `source_mol_ids`. Do not put an agent-supplied
`second_smiles` in a persisted link step.

Use `get_budget_status` as the sole authority for the generated-molecule budget. Seed
dockings do not count toward `max_successful_dockings`; never subtract seeds or total
all docked rows manually. The per-iteration batch allowance is a maximum, but normally
fill it before finishing the iteration. If generation failures leave an iteration
short, continue with other compatible rows, sites, operations, radii, and parents.
Finish a short iteration only when a recorded scientific decision justifies observing
the partial batch; do not do so merely for speed, context pressure, or "time
constraints". Close every hypothesis tested in the iteration with `SUPPORTED`,
`REFUTED`, `INCONCLUSIVE`, or `ABANDONED` before finalizing that iteration.

Interpret scores using the authoritative `score_direction`. `docking_score`,
`best_raw_docking_score`, `best_score_before`, and `best_score_after` are raw backend
values: smaller is better for `minimize` and larger is better for `maximize`.
`optimization_score` is always larger-is-better.
`score_change` is the candidate's optimization-score change relative to its recorded
parent: positive is improvement and negative is deterioration. Never negate or
reinterpret raw scores yourself; rank using authoritative tool ordering or
`optimization_score`, and report raw scores with their direction.

Docking scores are model outputs, not measured binding affinities. Describe score
differences as preliminary docking evidence and treat small differences cautiously.
A score difference alone cannot confirm a hydrogen bond, steric clash, subpocket
occupancy, causal mechanism, or general optimum; state those explanations as
hypotheses or confounded observations. Pose/interaction inspection can support, but
does not prove, such claims. Compare results with their recorded parents, relevant
leaders, and informative counterexamples before concluding a hypothesis. Do not infer
a general SAR from one or two analogues, and do not recommend experimental validation
as though docking established potency. Derive all final molecule, budget, failure, and
diversity counts from authoritative tool responses. Verify chemical names against the
actual SMILES or use the SMILES itself.
If `get_top100_status` is not evaluable because fewer than `top_n` generated molecules
exist, treat its diversity fields as interim diagnostics, not as evidence that the
search is impossible.

Do not end this {agent_name} turn while the run remains active. Treat the configured
`max_successful_dockings` as the requested completion target, not merely a ceiling:
ordinary diminishing returns, a current best score, or a well-characterized local
series do not justify `AGENT_STOP` while `remaining` is positive. Continue exploring
valid alternatives until the target is reached, no valid actions genuinely remain, or
an unrecoverable error occurs. If the budget is exhausted, finalize the open iteration
as appropriate and call `stop_run` with
`BUDGET_EXHAUSTED`. Specifically, after each docking batch call `get_budget_status`; if
its `remaining` value is `0`, you MUST use `BUDGET_EXHAUSTED`, never `AGENT_STOP`,
`NO_VALID_ACTIONS`, or `ERROR`. If you decide no useful strategy remains while budget
still remains, call `stop_run` with
`NO_VALID_ACTIONS` and a precise, non-global claim. `NO_VALID_ACTIONS` is a strong claim
about the complete currently accessible search space, not a convenience stop. Before
using it you MUST verify that no candidates are pending and document attempts across
at least five chemically distinct successfully docked parents (or every such parent if
fewer exist), multiple atom sites, radii 3--5, both grow and mutate where chemically
applicable, refined compatible-fragment queries, and direct read-only CReM DB row
selection followed by deterministic application. Failure of guessed combinations,
low generation efficiency, context usage, elapsed time, or inability to meet an
aspirational diversity target does not establish `NO_VALID_ACTIONS`. If any untried
reasonable branch remains, continue the run and adapt the strategy. Use `AGENT_STOP`
only for your own scientific decision and `ERROR` only for a genuine unrecoverable
failure. Never call `stop_run` merely because an operation, fragment query, hypothesis,
or one partially filled iteration failed.
If docking returns `DockingBackendError` with `retryable: false`, do not repeat the
identical docking call. Stop the run with `ERROR` and include its incident ID so an
operator can find the exact service-side failure.
"""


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
        return {"run_id": config.run_id, "agent": config.agent, "model": config.model, "effort": config.effort,
                "session_id": None,
                **target, "turn_count": 0, "created_at": utcnow()}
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
    return value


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
        active_id = active.get("session_id") if isinstance(active, dict) else None
        retired_id = rollover.get("retired_session_id") if isinstance(rollover, dict) else None
        if local is not None and local == retired_id:
            self._retire_local_event_log(state)
            state["session_id"] = None
            state["last_retired_session_id"] = local
            state["updated_at"] = utcnow()
            return True
        if local is None and active_id is not None:
            state["session_id"] = active_id
            state["updated_at"] = utcnow()
            return True
        if local is not None and active_id is None:
            self._register_provider_session(local, model)
            return False
        if local is not None and active_id != local:
            raise StateError("disposable provider session differs from authoritative session state")
        return False

    def _preflight_subscription(self) -> None:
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
        contract = _contract(
            self.config.run_id, prefix, self.config.analysis_prefix.resolve(),
            "Claude" if self.config.agent == "claude" else "Codex",
        )
        if self.db_path is not None:
            contract += """

## Advisory same-user execution boundary

This run uses explicitly acknowledged same-user local development mode. Treat the
authoritative run database, deterministic source/environment, docking configuration,
receptor, protonation setup, and CReM database as logically read-only. Do not open the
authoritative run database in write mode, issue SQL mutations, replace files, change
permissions, or patch deterministic code. Make every authoritative mutation only with
the typed command prefix above. Use exported disposable snapshots for unrestricted SQL
analysis. These restrictions are experimental instructions; the operating system does
not enforce them in this mode.
"""
        elif os.environ.get("CREM_AGENT_FILESYSTEM_ISOLATED") == "1":
            contract += """

## Enforced isolated filesystem

Bubblewrap restricts this process to the active experiment. `/workspace/work` is your
writable working directory. `/workspace/run.sqlite3` is an automatically refreshed,
read-only SQLite analysis snapshot; use it freely for SQL SELECTs, but remember it is
not authoritative. `/workspace/crem-db/v2.db` and `/workspace/inputs` are read-only
scientific resources. Copy anything you want to modify into `/workspace/work`.

The authoritative database and docking service are outside this filesystem namespace.
All authoritative mutations must use the typed command prefix above through
`/workspace/service/agent.sock`. Host paths, the user's normal home, neighboring
projects, targets, configurations, databases, and previous runs are intentionally not
visible. Do not attempt to locate or bypass those boundaries.
"""
            protein_h = os.environ.get("CREM_AGENT_PROTEIN_H_PATH")
            if protein_h == "/workspace/inputs/analysis/protein_h.pdb":
                contract += f"""

The provided hydrogenated protein PDB is available read-only at `{protein_h}` for
custom analysis. For typed ProLIF analysis, call `analyze_interactions` without a
`receptor` argument; the service automatically uses this immutable archived PDB. It is
analysis evidence only and cannot replace the frozen receptor used by authoritative
docking.
"""
            active_site = os.environ.get("CREM_AGENT_ACTIVE_SITE_PATH")
            if active_site == "/workspace/inputs/analysis/active_site.pdb":
                contract += f"""

A smaller docking-box-derived protein view is available read-only at `{active_site}`.
It contains complete residues selected around the frozen docking box and is intended
only for optional custom pocket analysis. Its coordinates are not loaded into provider
context automatically; read or analyze the file only when that supports a stated
scientific decision. It cannot replace any frozen authoritative docking input.
"""
        (self.workspace / "AGENT_CONTRACT.md").write_text(contract)
        _atomic_json(
            self.workspace / "tool-manifest.json",
            _tool_manifest(
                filesystem_isolated=os.environ.get("CREM_AGENT_FILESYSTEM_ISOLATED") == "1"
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
        command = [
            str(self.agent_executable), "--print", "--output-format", "stream-json", "--verbose",
            "--safe-mode", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
            "--dangerously-skip-permissions", "--add-dir", str(self.config.analysis_prefix.resolve()),
            *model_args, *effort_args,
        ]
        if state.get("session_id"):
            command.extend(("--resume", state["session_id"]))
        return command

    def _run_turn(self, state: dict, prompt: str, session_callback=None, *,
                  session_token: str | None = None) -> tuple[int, str | None]:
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
                bufsize=1,
            )
        except OSError as exc:
            raise ConfigurationError(f"failed to start {self.config.agent.title()} CLI") from exc
        discovered_session = None
        invocation_id = secrets.token_hex(16)
        event_sequence = 0
        provider_turn_index = 0
        pending_history: list[tuple[str, object, str, int | None]] = []
        try:
            assert process.stdin is not None and process.stdout is not None
            process.stdin.write(prompt)
            process.stdin.close()
            with self.event_log.open("a", encoding="utf-8") as log:
                for line in process.stdout:
                    event_sequence += 1
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        event = {"type": f"{self.config.agent}.output", "text": line.rstrip("\n")[:4000]}
                    session_id = _session_id_from_event(event)
                    if session_id is not None:
                        discovered_session = session_id
                        if session_callback is not None:
                            session_callback(session_id, session_token)
                    event_type = event.get("type") if isinstance(event, dict) else None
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
            return process.wait(), discovered_session
        except BaseException:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
            raise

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
            contract = self._write_contract()
            current_state = initial
            previous_fingerprint = canonical_json(initial)
            stalled_turns = 0
            while True:
                turn_count = int(state.get("turn_count", 0))
                if self.config.max_agent_turns and turn_count >= self.config.max_agent_turns:
                    raise StateError("maximum agent turn count reached while the run is still active")
                if not state.get("session_id") and current_state.get("current_session_rollover"):
                    prompt = (
                        "Read AGENT_CONTRACT.md. Call inspect_run_state. Call get_current_handoff "
                        "and verify its hash. Continue the autonomous optimization from that "
                        "authoritative state.\n"
                    )
                else:
                    prompt = contract if not state.get("session_id") else (
                        "Resume the same autonomous molecular-search run. Read AGENT_CONTRACT.md, "
                        "inspect authoritative run state first, recover the persisted strategy, and continue until "
                        "you call stop_run for a scientifically valid terminal reason.\n"
                    )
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

                exit_code, discovered = self._run_turn(
                    state, prompt, persist_session, session_token=turn_session_token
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
                current_state = current
                fingerprint = canonical_json(current)
                stalled_turns = stalled_turns + 1 if fingerprint == previous_fingerprint and not rolled_over else 0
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
