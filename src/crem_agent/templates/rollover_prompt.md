Continue the same autonomous molecular-search run after its previous provider session
was retired.
Do not read `AGENT_CONTRACT.md`: this is a bounded continuation session, and rereading
the full contract would defeat context rollover.

Use only the typed command prefix below for authoritative actions:

```text
{{CALL_PREFIX}}
```

`{{MANIFEST_PATH}}` contains exact tool fields and operational notes. Query only the
specific entries needed with bounded Python; do not print the whole manifest. Append the
tool name with `--json JSON` for small payloads or `--json-file FILE` for nontrivial
payloads. Tool fields are JSON keys, not separate command-line flags. For example:
`{{CALL_PREFIX}} query_seed_fragments --json '{"limit": 10}'`.
Begin by calling `inspect_run_state`, then call `get_current_handoff`. If a handoff is
available, verify its reported hash and recover the persisted strategy from it. If no
handoff is available, continue from the authoritative run state without repeating
completed work. Authoritative run state determines the phase; do not assume an iteration
exists merely because a provider session was retired.

If `latest_iteration` is null, continue initial seeding (`SEEDING`), not iteration
recovery. Preserve already selected seeds. Read the manifest's `phases.SEEDING`
schemas/examples for query → selection → docking. If `missing_seeds` is positive, use one
bounded radius-3 `query_seed_fragments` result and select exactly the remaining seed count with
`select_crem_seeds` (`selections`, each with `fragment_id`, `membership_row_id`, and a
non-empty scientific `rationale`). Use the manifest for exact query fields; do not send
an unsupported `radius` argument. Choose credible target-binding/elaboration hypotheses
and diversity roles, not fragment frequency alone. Refine or page the query only when
available results cannot support credible choices, and state the missing evidence; do
not repeatedly browse equivalent pools or use `inspect_fragment` to revalidate seeds.
Once all seeds are selected, use `dock_seeds` if seed docking remains pending; it skips
completed docking work. Do not start iteration 1 before seed docking is complete, or
use iteration candidate-token recovery while no iteration exists.

If authoritative state reports an open iteration, continue that exact iteration.
For an open iteration, call `list_ready_candidates` with its `iteration` and a small
`limit`; follow `next_cursor` only as needed. Select and submit existing READY tokens
through normal validation, without regenerating them. Candidate proof tokens may be
redacted in handoffs/history; recover them from this tool, not old transcripts. Resume
existing pending docking with `dock_pending`; never resubmit or redock completed work.
Use history only for a specific missing scientific fact, with bounded excerpts; do not
replay whole sessions to reconstruct candidate identifiers.

Keep all authoritative mutations on typed tools; never write the run database or service
files directly, invent results, or bypass validation. Keep reads and outputs bounded and
decision-directed. Scientific choices remain yours. For docking candidates, enumerate
with `apply_crem_operation` using `operation`, `smiles`, `radius`, `fragment_row_id`, and
an `event_key`; `grow` also requires explicit agent-selected `replace_ids`. Reproduce a
selected product with `apply_multistep_path`: supply top-level `steps`, `event_key`, and
`primary_parent_id` unless extending a candidate token, and give each step `operation`,
`radius` in 3..5, `fragment_row_id`, and `product_index` when multiple products exist.
Submit the returned READY token with `submit_for_docking`, and call `dock_pending` only
after the intended batch is submitted. A checkpoint `trigger` must be
`CONTEXT_THRESHOLD` or `TURN_THRESHOLD`. Use authoritative budget and score ordering,
preserve the scientific record, and stop only for a contract-valid reason.
