Continue the same molecular-search run in a fresh provider session. Start from the
bounded authoritative state; do not routinely reread the full contract. Read a relevant
section of AGENT_CONTRACT.md if a rule is missing or unclear.

Use only this typed command prefix for authoritative actions:

```text
{{CALL_PREFIX}}
```

Tool parameters are JSON keys: use `--json` for small payloads or `--json-file` for
nontrivial payloads. Extract only needed entries from `{{MANIFEST_PATH}}` using Python;
do not print the whole manifest.

Call `inspect_run_state` and `get_current_handoff`. If a handoff exists, verify its
reported hash and recover strategy from it. Otherwise use authoritative run records.
If no iteration exists, complete seed selection (including `finalize_initial_seeds` in
optional mode) and `dock_seeds`; preserve
existing seeds. Continue an existing open iteration rather than creating another.
Recover its READY tokens with `list_ready_candidates`; submit selected existing tokens
without regenerating them or searching transcripts for identifiers. Resume pending
`dock_pending` work without resubmitting completed molecules.

Read `crem_constraints`: database/set and configured parameter values or choices remain
fixed. Use allowed radii and exact CReM SMILES/atom mappings. Scientific selection stays
yours. `apply_multistep_path` issues candidate tokens and can be called directly for a
single transformation; preliminary enumeration is optional. Use `product_index` within its
page and matching `product_offset`/`max_products` when reproducing an enumerated product.
`record_shortlist` does not create or submit tokens. Submit the intended batch before
docking. Preserve hypotheses, conclusions and strategy through typed tools.

Never modify authoritative databases, frozen inputs or deterministic infrastructure;
never inspect credentials, invoke hosted LLM APIs or other agents, or invent results. Custom analysis belongs in the writable
workspace/analysis environment. Keep reads bounded, use authoritative score ordering
and budget counts, and treat analysis as guidance rather than docking evidence.
Continue toward the docking budget; diminishing returns or diversity alone do not
justify stopping early. Use NO_VALID_ACTIONS only after exhausting reasonable valid
alternatives. At zero remaining budget use BUDGET_EXHAUSTED, except an unrecoverable
failure remains ERROR with its incident detail. Integrity drift and non-retryable
backend failures require ERROR; do not repair or bypass them. After required rollover
or a runner-requested checkpoint, end the turn. Check the relevant contract section
before an unfamiliar mutation or terminal decision.
