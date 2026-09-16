Continue the same autonomous molecular-search run from its authoritative checkpoint.
Do not read `AGENT_CONTRACT.md`: this is a bounded continuation session, and rereading
the full contract would defeat context rollover.

Use only the typed command prefix below for authoritative actions:

```text
{{CALL_PREFIX}}
```

`{{MANIFEST_PATH}}` contains exact tool fields and operational notes. Query only the
specific entries needed with bounded Python; do not print the whole manifest. Append the
tool name and a JSON object to the prefix, using `--json-file` for nontrivial payloads.
Begin by calling `inspect_run_state`, then call `get_current_handoff` and verify its
reported hash.
Recover the persisted strategy and continue from the handoff without repeating completed
work; if it reports an open iteration, continue that exact iteration.

Keep all authoritative mutations on typed tools; never write the run database or service
files directly, invent results, or bypass validation. Keep reads and outputs bounded and
decision-directed. Scientific choices remain yours. For docking candidates, enumerate
with `apply_crem_operation`, reproduce the selected step with `apply_multistep_path` and
its `product_index`, submit the returned READY token with `submit_for_docking`, and call
`dock_pending` only after the intended batch is submitted. Use authoritative budget and
score ordering, preserve the scientific record, and stop only for a contract-valid reason.
