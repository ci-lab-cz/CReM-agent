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
tool name and a JSON object to the prefix, using `--json-file` for nontrivial payloads.
Begin by calling `inspect_run_state`, then call `get_current_handoff`. If a handoff is
available, verify its reported hash and recover the persisted strategy from it. If no
handoff is available, continue from the authoritative run state without repeating
completed work. If either reports an open iteration, continue that exact iteration.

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
