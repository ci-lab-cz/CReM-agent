# Implement an Autonomous Agent-Driven CReM Molecular Optimization / De Novo Design Tool

## 1. Goal

Implement a new molecular optimization/de novo design tool in which a long-running **Codex or Claude agent session is the search policy**.

The agent must iteratively learn from accumulated docking results and decide how to modify molecules using the current **development version of CReM**.

The scientific purpose is to test whether a general-purpose agent can autonomously develop an effective molecular-design strategy from:

* molecular structures;
* CReM fragment database contents;
* available CReM transformations;
* docking scores and poses;
* accumulated molecular history;
* protein–ligand interaction information;
* cheminformatics analyses;
* previous successful and unsuccessful hypotheses.

Do not implement a hidden fixed optimization algorithm that decides molecular transformations and merely asks the agent to approve them.

The agent itself must determine the search policy.

---

# 2. Reference implementations and dependencies

You will be given the existing **CReM-opt** source code as a reference implementation only; the new tool must be developed as an independent repository.
/home/sany/Workspace/Projects/articles/crem_opt_git/dock-crem-grow

Study it before implementing anything.

Reuse only minimal deterministic infrastructure that is already correct and useful, particularly:

* SQLite database creation and updates;
* EasyDock integration;
* ligand protonation/preparation;
* docking execution;
* conversion and storage of docking poses;
* physicochemical property calculation;
* molecular filtering;
* molecule standardization;
* duplicate detection;
* existing molecule-table conventions;
* PLIF calculation;
* atom-contribution calculation where useful;
* RMSD/pose handling where useful;
* restart-safe database operations.

Do **not** inherit CReM-opt's search algorithm.

In particular, do not carry over its:

* GeneticAlgorithm search policy;
* population model;
* survival logic;
* elitism;
* lifetime logic;
* softmax selection policy;
* fitness sharing;
* GA mutation-selection policy;
* archive-refresh policy;
* population replacement rules;
* convergence policy;
* implicit exploration/exploitation heuristics.

Those belong to CReM-opt and must not define the new algorithm.

Make minimal changes to reusable CReM-opt code. Prefer adding a new agent-oriented layer and extracting/reusing narrowly scoped helpers over refactoring unrelated CReM-opt functionality.

---

# 3. CReM version

Use the current `dev` version of:

https://github.com/DrrDom/crem/tree/dev

Pin and record the exact CReM git commit used for every run.

Study the installed/pinned CReM dev code and documentation before implementing its interface. Do not rely on assumptions from older CReM versions.

The agent must be able to use **all molecular-generation operations supported by the pinned CReM dev version**.

At minimum, the current required operations are:

* `mutate`
* `grow`
* `link`
* `make_cycle`

The architecture should make it straightforward to expose additional generation operations if the pinned dev version introduces them.

Do not manually emulate a CReM transformation with arbitrary RDKit graph editing when CReM provides the relevant operation. Molecular transformations must remain chemically constrained by CReM.

---

# 4. Fundamental architecture

Strictly separate:

## Agent-controlled decisions

The agent decides:

* which molecules to explore;
* which molecules to use as parents;
* whether to exploit good molecules or explore new chemistry;
* which CReM operation to use;
* which molecular site or atoms to modify;
* which fragment/replacement to use;
* which CReM-compatible fragments are promising for a particular attachment site;
* which context radius to use within the allowed range;
* other CReM operation parameters;
* whether to use a single-step or multi-step CReM transformation;
* how many transient candidates to generate;
* how to rank transient candidates;
* which candidates are worth docking;
* how many candidates to dock in the current iteration, up to the allowed batch maximum;
* what docking-score normalization/ranking strategy to use internally;
* whether and how to use PLIFs;
* whether and how to use docking poses;
* whether and how to use atom contributions;
* whether and how to use RDKit descriptors/fingerprints;
* whether and how to use MDAnalysis;
* whether and how to use pharmacophore/geometric information;
* whether and how to use scaffold or similarity analysis;
* what previous search outcomes imply;
* when a hypothesis has failed;
* when a lineage should be abandoned;
* what new hypothesis should be tested;
* how to satisfy the required final chemical diversity.

The agent is expected to **invent and adapt its own molecular search strategy**.

Do not hard-code chemistry rules such as:

* always mutate the worst atom;
* always preserve a particular interaction;
* always prefer high-frequency CReM fragments;
* always use radius 5 after failure;
* always perform exploitation before exploration;
* always use PLIFs;
* always select fragments using Tanimoto;
* always follow the current best-scoring molecule.

Such approaches may be chosen by the agent, but must not be imposed by the deterministic framework.

## Deterministic tool responsibilities

Deterministic code must control:

* molecular sanitization;
* physicochemical calculations;
* hard physicochemical filtering;
* canonicalization;
* duplicate detection;
* SQLite writes;
* database consistency;
* ligand preparation/protonation;
* docking execution;
* pose storage;
* docking-result parsing;
* raw docking-score storage;
* score-direction conversion;
* budget accounting;
* CReM database access;
* reproducibility metadata;
* failure-state handling;
* restart safety.

The agent must not directly modify the SQLite database or bypass these deterministic interfaces.

---

# 5. One agent session per optimization problem

A normal optimization run corresponds to:

* one target;
* one receptor/docking setup;
* one CReM database;
* one docking backend/scoring configuration;
* one persistent agent session.

The agent should accumulate knowledge during that session and adapt its strategy from previous iterations.

Do not switch between docking scoring functions or docking protocols during one run.

This immutability is scoped to a single run. Different targets/runs may use
different administrator-selected docking protocols. At initialization, persist
a canonical hashed protocol manifest and verify it before every real docking
call; the agent-facing docking tools must not accept protocol, executable,
configuration, or path overrides.

Restart/resume support is nevertheless required for interrupted jobs. A resumed agent must reconstruct its previous search state from persistent data rather than begin reasoning from scratch.

The persistent database/state is authoritative; conversational context is not.

The production CLI must provide `crem-agent run --run <run-id>` as the autonomous
launcher around the already initialized isolated run. Trusted initialization remains a
separate administrator/service-identity operation; do not collapse it into the
search-agent command and thereby grant the agent authoritative filesystem access.

The launcher must use the selected locally installed Codex or Claude Code CLI through
ChatGPT or Claude.ai subscription authentication, never an SDK or hosted-LLM API
credential. It must reject API-key and cloud-provider authentication, verify the
reported authentication mode, preserve the exact `agent_provider` and `agent_model`
fixed in run metadata, create a
writable analysis workspace, supply a generated scientific contract and exact typed
tool manifest, and start one persistent non-ephemeral provider session. Record its session ID
and JSON events only as non-authoritative analysis-workspace state. Persist the thread
ID as soon as the provider reports it, so external interruption cannot lose resumability.

On launcher restart, resume that same thread. Before every new/resumed turn, require the
agent to inspect authoritative run state and reconstruct strategy from database history
and the latest state snapshot. If a successful agent turn ends while the run remains
active, resume it with a neutral continuation instruction; do not inject molecular
choices. Stop automatic continuation after a configurable number of consecutive turns
with no authoritative state change and leave the run/session resumable. Never infer a
scientific stop reason in deterministic orchestration.

The agent child receives an allowlisted environment rooted in the writable analysis
Python environment. It may install scientific packages and create arbitrary analysis
scripts/artifacts there, but it cannot mutate the service-owned run DB, frozen docking
protocol, archived inputs, deterministic code, or service environment. The generated
contract must preserve freedom to select parents/sites/fragments/operations, inspect
the read-only CReM DB, use target/pose/ProLIF or invented analyses, and propose fragment
row IDs directly for official CReM validation.

When a cluster does not permit `sudo` or separate Unix identities, the launcher may
also provide an explicitly acknowledged same-user mode:

```text
crem-agent run --db <initialized-run.sqlite> --local-dev ...
```

This mode must require the explicit flag, use the same typed tool schemas and
deterministic validation, and generate instructions declaring the authoritative DB,
deterministic code/environment, docking protocol and inputs, CReM DB, and protonation
image logically read-only. The agent must make authoritative mutations only through
typed tools. Documentation must state clearly that these restrictions are advisory:
without distinct identities or filesystem permissions, same-user code can technically
write those files and the production OS-level trust boundary is not enforced.

---

# 6. Starting molecules

The agent must choose exactly 10 initial seed molecules from the configured CReM fragment set within the supplied CReM database.

Seed selection itself is part of the experiment.

Do not prescribe random selection, MaxMin selection, frequency selection, scaffold selection, etc.

Instead:

1. expose the CReM DB to the agent through read-only query tools;
2. allow the agent to inspect the target structure/binding site;
3. allow it to inspect fragment structures, CReM metadata, frequency, descriptors, attachment information, fragment sets and any other useful computable information;
4. let the agent decide which 10 starting molecules appear most promising.

The agent may use any chemically sensible analysis it chooses.

The chosen seeds must:

* be chemically valid molecules;
* be unique;
* satisfy all hard physicochemical constraints;
* be valid structures for the docking pipeline.

Do not dock raw CReM attachment-point/pseudo-molecule representations directly. Inspect the actual pinned CReM DB schema/API and derive the corresponding valid capped/usable molecular structure using the supported CReM representation.

The CReM database itself must remain immutable/read-only.

## Seed database semantics

Insert the 10 seeds into `mols` using the same starting-molecule semantics as CReM-opt.

In particular:

* `iteration = 0`;
* `parent_id = NULL`;
* `parent_original_id` must follow the current CReM-opt semantics, i.e. become the seed's own molecule ID;
* calculate/store normal CReM-opt molecular properties;
* protonate/dock/update the same `mols` rows using the normal docking workflow.

The 10 seeds are selected **once**.

If one or more seed molecules fail docking, do not select replacement "free" seeds.

For example, if 8 of the 10 seeds dock successfully, the optimization begins with those 8 successfully docked starting points.

Seed docking does **not** consume the 1000-generated-molecule docking budget.

---

# 7. Hard physicochemical constraints

Every generated structure used by the search must satisfy:

* molecular weight `<= 450 Da`
* rotatable bonds `<= 5`
* logP `<= 4`
* TPSA `<= 120 Å²`

implement a script based on provided crem-opt code.

Use the same deterministic RDKit/property definitions as the supplied CReM-opt implementation wherever possible.

These are hard constraints.

The agent may not relax them.

Apply them before a candidate becomes eligible for docking.

For multi-step transformations, every transient intermediate must remain chemically valid, but it may violate these physicochemical limits. Only the final candidate selected for docking must satisfy the hard limits.

Do not silently inherit unrelated CReM-opt filters such as optional Tanimoto restrictions, RMSD restrictions, GA fitness filters, etc. unless they are explicitly required elsewhere in this specification.

The agent may itself calculate or use additional properties when deciding what to do, but they are not additional hard filters unless explicitly configured by the user.

---

# 8. CReM radius

For operations where CReM context radius is applicable:

```text
3 <= radius <= 5
```

The agent selects the radius for each action.

Do not automatically fall back below radius 3.

Do not silently relax the radius because an operation produced no candidates.

Failure to find replacements with a chosen radius is information available to the agent and may influence its next decision.

---

# 9. CReM fragment selection

A major purpose of this tool is to allow the agent to choose **specific promising CReM fragments**, rather than relying solely on random CReM enumeration.

Expose validation and inspection tools allowing the agent to:

* inspect atoms, bonds, and stable atom identifiers, then propose transformation sites itself;
* inspect CReM contexts for a site;
* query compatible replacement fragments;
* retrieve fragment IDs/records where available;
* inspect fragment SMILES;
* inspect fragment frequency;
* inspect CReM fragment sets;
* inspect attachment information;
* calculate RDKit properties/features for fragments;
* rank/filter/query compatible fragments;
* request application of a specific compatible fragment.

The framework must not enumerate or rank mutation sites for the agent. The agent
proposes explicit `replace_ids`/atom pairs, and CReM validates whether the proposed
site has compatible fragments. If an operation produces multiple molecular products,
the agent must explicitly select one; product zero must not be silently chosen.
Bounded product enumeration must report truncation and support offset paging.
Framework-driven CReM sampling that hides unreturned products is not allowed.

When a molecule has unassigned stereochemistry, expose possible stereoisomers and
require an explicit agent-selected stereoisomer at every CReM path step and before
seed insertion or docking.
Automatically choosing the first enumerated stereoisomer is search policy and is not
allowed. Validate that the selection has identical connectivity and does not conflict
with stereochemistry already assigned by CReM or the input.

Use current CReM dev mechanisms such as its supported filtering callbacks or appropriate lower-level read-only DB access where necessary.

The agent must never be allowed to select a fragment that is chemically incompatible with the CReM transformation and force it into the molecule manually.

CReM remains the chemical-validity/action-space authority.

---

# 10. Candidate generation is effectively unlimited

There is **no molecular-generation budget**.

The agent may enumerate/query/generate as many transient CReM candidates as needed.

However, implement generation efficiently:

* support lazy/streaming processing where practical;
* support paging/chunked result inspection;
* avoid loading millions of structures into model context;
* do not persist the entire combinatorial candidate space.

The expensive resource being budgeted is successful docking, not CReM enumeration.

---

# 11. Iteration definition

One agent iteration consists of:

1. inspect current persistent state/database;
2. inspect relevant molecules/poses/history;
3. formulate one or more explicit testable hypotheses;
4. choose parent/source molecule(s);
5. choose CReM operation(s), site(s), fragment(s), and parameters;
6. generate any required transient candidate space;
7. deterministically validate/filter/deduplicate candidates;
8. agent evaluates/ranks the remaining candidates;
9. agent selects at most the allowed docking batch;
10. selected molecules are inserted into `mols`;
11. run ligand preparation/protonation/docking;
12. update the same `mols` rows with docking results;
13. perform any requested PLIF/pose/descriptor analysis;
14. compare outcomes with hypotheses;
15. update persistent agent state;
16. mark the iteration complete.

An iteration may test several hypotheses/actions.

---

# 12. Docking batch size

Maximum number of new molecules selected for docking in one iteration:

```text
20
```

Make it configurable, with default:

```text
--max-dock-batch 20
```

The agent may choose any batch size from 1 up to this maximum.

The deterministic framework must not always force a batch of 20.

Near the end of the run:

```text
allowed_batch =
    min(max_dock_batch,
        max_successful_dockings - successful_generated_dockings)
```

Example:

If 997 generated molecules have docked successfully, no more than 3 new candidates may be submitted in the next docking batch.

If only 2 of those succeed, the remaining successful-docking budget becomes 1.

This guarantees that the run never exceeds the requested successful-docking budget.

---

# 13. Successful docking budget

Default generated-molecule budget:

```text
--max-successful-dockings 1000
```

This budget counts **generated successfully docked unique molecules**, excluding seeds.

Use the same core semantics as CReM-opt:

```sql
parent_id IS NOT NULL
AND docking_score IS NOT NULL
```

Only these molecules consume the 1000-molecule budget.

Therefore:

* seed docking: does not count;
* generated candidate successfully docked: counts;
* generated candidate whose docking fails: does not count;
* duplicate candidate rejected before docking: does not count;
* filtered candidate: does not count;
* transient intermediate: does not count;
* CReM-enumerated candidate never selected for docking: does not count.

---

# 14. `mols` table semantics

Preserve the existing CReM-opt `mols` table and its conventions as much as possible.

Existing relevant fields include:

```text
id
stereo_id
smi_input
smi
smi_protonated
source_mol_block_input
source_mol_block
source_mol_block_protonated
docking_score
raw_block
mol_block
dock_time
time
iteration
parent_id
parent_original_id
mw
rtb
logp
tpsa
qed
scaffold
fcsp3_bm
```

Do not repurpose existing columns with incompatible meanings.

In particular:

* `docking_score` remains the native/raw score produced by the configured docking backend;
* do not overwrite it with an agent normalization;

Add:

```text
docking_status
docking_error
```

`docking_status` must support at least:

```text
PENDING
SUCCESS
FAILED
```

---

# 15. Insert-before-docking workflow

Preserve the CReM-opt model:

```text
agent selects candidate for docking
        ↓
candidate is deduplicated
        ↓
candidate inserted into mols
        ↓
docking_status = PENDING
        ↓
protonation / docking
        ↓
same DB row updated
```

On successful docking:

```text
docking_status = SUCCESS
docking_score = parsed score
pose/raw/mol fields updated
```

On molecule-specific docking failure:

```text
docking_status = FAILED
docking_score = NULL
docking_error = useful error description
```

The failed molecule remains permanently in `mols`.

---

# 16. Docking failure semantics

Distinguish between:

## Molecule/preparation/docking-specific failure

Examples include:

* persistent ligand-preparation failure;
* protonation failure attributable to the structure;
* invalid prepared ligand;
* backend consistently rejecting the molecular structure;
* failure to produce a valid docking pose;
* persistent molecule-specific docking error.

Then:

* retain the existing `mols` row;
* mark `docking_status = FAILED`;
* store an error description;
* do not count it toward the successful-docking budget;
* do not regenerate it later;
* do not redock it later.

## Clearly transient infrastructure failure

Examples include a confirmed:

* worker/node crash;
* scheduler interruption;
* temporary filesystem failure;
* process killed externally;
* docking executable failing to launch because of infrastructure;
* interrupted session before a real docking result was obtained.

Then the molecule may remain/revert to:

```text
docking_status = PENDING
```

and the **same DB row** may be retried.

Do not create a second molecule row.

Unknown/ambiguous persistent failures should default to molecule-specific/non-retryable rather than entering an infinite retry cycle.

---

# 17. Duplicate prevention

Duplicates are not allowed.

Reuse the existing CReM-opt molecule standardization/canonical-SMILES semantics rather than inventing a new tautomer or stereochemistry identity definition.

Deduplicate:

* within each newly generated candidate set;
* across different hypotheses in the same iteration;
* against all existing rows in `mols`;
* against failed docking molecules;
* against seed molecules.

All molecules already present in `mols` count as known molecules regardless of docking success.

A failed docking molecule must therefore never later be generated as a supposedly new candidate.

Do not redock duplicates.

If an agent proposal generates a molecule that already exists, reject that path before docking and optionally record it as an agent rejection.

Do not create an additional genealogy edge to an already known molecule merely because another transformation happened to rediscover it.

---

# 18. Multi-step CReM transformations

The agent may perform several CReM operations before spending docking budget.

Example:

```text
docked parent
    ↓ grow
transient intermediate A
    ↓ mutate
transient intermediate B
    ↓ make_cycle
final candidate
    ↓ docking
```

This is allowed.

Requirements:

* each operation must be a valid CReM operation;
* every intermediate must pass RDKit chemical validation;
* every final selected candidate must satisfy the hard physicochemical constraints, while intermediate can violate it;
* the path must not cycle through repeated transient structures;
* only the final selected candidate is inserted into `mols`;
* transient intermediates are not standalone `mols` rows;
* the complete path must be retained in `agent_actions`.

The agent may choose whether a single-step or multi-step action is appropriate.

Do not impose a fixed maximum number of CReM steps unless required for safety by an actual implementation limitation. If a practical safety limit is required, make it configurable and clearly document it rather than silently truncating paths.

---

# 19. Parent and genealogy semantics

For ordinary single-parent operations:

```text
mols.parent_id = immediate docked source molecule
mols.parent_original_id = originating seed according to CReM-opt semantics
```

For a final molecule produced through several transient transformations:

```text
mols.parent_id
```

must point to the last **persisted/docked primary parent**, not to a transient intermediate that does not exist in `mols`.

The full transformation sequence belongs in `agent_actions`.

## `link` operations

CReM `link` may involve two molecular inputs.

Therefore a single `parent_id` cannot represent the complete genealogy.

For each agent action, store:

```text
primary_parent_mol_id
source_mol_ids
```

where `source_mol_ids` contains all persisted source molecules involved in the action.

For example:

```text
primary_parent_mol_id = 51
source_mol_ids = [51, 84]
operation = link
```

For CReM-opt compatibility:

* `mols.parent_id` uses the agent-designated primary parent;
* `mols.parent_original_id` follows that primary parent's original seed lineage.

The authoritative complete multi-source genealogy is `agent_actions`, not `mols.parent_id`.

If a multi-step path uses a transient intermediate together with another persisted molecule in a later `link` operation, record both the transient path state and the additional persisted source molecule.

---

# 20. Additional database tables

One output database corresponds to one optimization run/target/replica.

Add the following tables.

## `run_metadata`

One authoritative metadata record for the run.

Store at minimum:

* run start/end timestamps;
* tool/code git commit;
* CReM git commit;
* CReM DB path and strong hash;
* CReM DB schema/version information;
* receptor/protein hash;
* docking configuration hash;
* docking backend/version;
* protonation/preparation configuration;
* agent/model identifier where available;
* agent environment information where available;
* random seed;
* hard property limits;
* radius range;
* number of seeds;
* successful-docking budget;
* maximum docking batch;
* top-N diversity size;
* required scaffold count;
* maximum ringless fraction;
* shortlist-storage setting;
* final stop reason;
* final success count;
* final best score;
* final diversity metrics.

Do not depend on timestamps alone for reproducibility.

## `agent_seed_selection`

One row per selected seed.

Store:

* `mol_id`;
* selection rank;
* source CReM fragment identifier/row identifier where available;
* fragment set/table where applicable;
* source fragment SMILES/representation;
* concise selection rationale;
* relevant metrics/features used by the agent;
* timestamp.

This is necessary because seed choice itself is part of the agent's search strategy.

## `agent_iterations`

One row per iteration.

Include at least:

* iteration ID/number;
* status;
* start/end timestamps;
* successful generated docking count before iteration;
* successful generated docking count after iteration;
* remaining budget;
* best score before/after;
* number of chosen CReM transformation steps executed in paths;
* number of CReM candidate products actually enumerated/returned, if tracked;
* number chemically valid;
* number failing physicochemical filters;
* duplicate count;
* number shortlisted;
* number selected for docking;
* number docking-successful;
* number docking-failed;
* current top-100 scaffold count;
* current top-100 ringless fraction;
* concise observation summary;
* concise iteration conclusion;
* normalization/ranking method used by the agent during this iteration, if any.

Use iteration states such as:

```text
STARTED
GENERATING
DOCKING
ANALYZED
COMPLETE
FAILED
ABORTED
```

This allows safe restart after interruption.

`number_transformation_steps` and `number_generated_candidates` are distinct:
the former counts chosen CReM steps executed in paths, while the latter counts
candidate products actually materialized/returned by tracked CReM calls, not the
total theoretical compatible space. Agent-facing generation is recorded in immutable,
idempotent `agent_generation_events`; these iteration statistics are derived from that
ledger rather than incremented by callers. Production RPC generation requires a stable
agent-supplied event key. If iteration is omitted, the service binds the event to the
single open iteration; without one, the caller must explicitly request `POSTHOC` scope.
Direct low-level `CReMDatabase` use is an untracked development primitive. Never use one field for
both meanings. Duplicate and physicochemical-filter counters must each have one
authoritative update path; recording the same rejection must not increment them a
second time.

## `agent_hypotheses`

Each hypothesis should be explicit and testable.

Store:

* hypothesis ID;
* iteration ID;
* concise hypothesis;
* expected effect;
* relevant molecule/site/residue references;
* status;
* conclusion after observing results.

One hypothesis may produce several candidate actions.

Several hypotheses may exist in one iteration.

## `agent_actions`

One row per **final novel candidate selected for docking**, regardless of whether docking ultimately succeeds.

Store:

* action ID;
* iteration ID;
* hypothesis ID;
* primary parent molecule ID;
* all persisted source molecule IDs;
* final `mols.id`;
* operation or operation-sequence summary;
* complete transformation path;
* selected site/atom identifiers;
* radius for each applicable operation;
* relevant replace/protected atom IDs;
* selected CReM fragment IDs where available;
* selected fragment SMILES;
* CReM fragment set;
* CReM frequencies where available;
* exact CReM parameters;
* transient intermediate SMILES;
* final candidate SMILES;
* concise agent rationale;
* expected effect;
* final docking outcome;
* score change relative to appropriate parent/reference;
* conclusion.

The complete multi-step transformation path may be stored as structured JSON if that is the cleanest representation.

`agent_actions` is the authoritative molecular transformation/search graph.

Do not add a second redundant `molecule_genealogy` table unless a concrete implementation requirement makes normalization necessary.

## `agent_rejections`

Store important candidate/action proposals explicitly considered by the agent but rejected before docking.

Possible reasons include:

```text
DUPLICATE
PHYSICOCHEM_FILTER
INVALID_STRUCTURE
CREM_OPERATION_FAILED
NO_COMPATIBLE_FRAGMENT
NOT_SELECTED
OTHER
```

Do **not** dump every raw CReM enumeration failure into this table.

Store useful rejected decisions/evidence, not the complete combinatorial search space.

`agent_rejections` is the authoritative rejection-event ledger. Each event has a
deterministic unique `event_id`; exact retries return the existing event and do not
increment statistics. Identity priority is candidate token, explicit agent-provided
`event_key`, hypothesis plus normalized path identity, then the conservative fallback
of iteration, reason, and canonical candidate SMILES. Batch filtering/deduplication
accepts aligned optional rejection contexts so the agent can pass the same identity
through helper and submission calls. Without richer context, indistinguishable repeated
attempts may be conservatively merged. Distinct event keys, candidate tokens, or
hypothesis/path identities may count separate attempts at the same molecule.

Derive `duplicate_count` and `number_physchem_failed` from `agent_rejections`; no helper
or generic iteration-statistic function may increment them independently. Recording an
event and reconciling its iteration counters must be one transaction.

## `agent_candidate_shortlist`

Optional but enabled by default.

Default:

```text
--store-shortlist 50
```

Use `0` to disable.

Store the most relevant undocked candidates that the agent seriously considered during an iteration, up to the configured maximum.

Repeated `record_shortlist` calls incrementally upsert the iteration shortlist. The
configured maximum applies to the total unique canonical candidate SMILES stored for
that iteration, not to one call. The upsert, total-limit check, and update of
`number_shortlisted` from the authoritative stored-row count must be one transaction.
An empty call preserves existing shortlist rows and reconciles the counter.

Include:

* iteration;
* parent/source molecule;
* candidate SMILES;
* proposed operation/path;
* relevant agent-calculated metrics;
* agent rank/priority if one was used;
* concise reason it was considered;
* whether ultimately selected.

This exists for later analysis of what alternatives the agent considered but did not dock.

It must not dictate how the agent ranks candidates.

## `agent_state_snapshots`

Save a new immutable agent-state snapshot after every completed iteration.

Do not overwrite a single state row.

The state should be structured, preferably JSON, and should contain enough information for another agent session to resume the strategy.

Possible content includes:

* current strategic summary;
* active molecular lineages;
* promising sites;
* promising fragment/chemotype patterns;
* unsuccessful patterns;
* successful transformations;
* failed hypotheses;
* current exploration directions;
* current exploitation directions;
* diversity status;
* current internal normalization/ranking strategy;
* outstanding questions;
* next intended experiments.

These are suggestions for state organization, not hard-coded search heuristics.

The authoritative experimental evidence remains in `mols`, hypotheses and actions. The snapshot is the agent's current interpretation of that evidence.

---

# 21. Agent reasoning log

The scientific output must contain an interpretable record of the agent's strategy.

Do not attempt to store hidden/private chain-of-thought.

Instead store concise, explicit, scientifically useful decision records:

```text
Observation
Hypothesis
Chosen parent/source molecule(s)
Chosen site
Chosen CReM operation
Chosen fragment(s)
Chosen CReM parameters
Expected effect
Number of candidates generated
Filtering/deduplication statistics
Candidate shortlist
Candidates selected for docking
Docking results
Hypothesis conclusion
Strategy update
```

The purpose is to reconstruct and analyze the search policy later.

Every important decision should be attributable to an iteration and hypothesis.

---

# 22. Docking score handling

`mols.docking_score` must remain the native/raw docking score returned by the configured backend.

Do not normalize or invert this stored field.

Provide a deterministic score adapter exposed to the agent such that:

```text
higher optimization_score = always better
```

For minimizing backends such as QVina/Vina:

```text
optimization_score = -docking_score
```

For a maximizing GNINA scoring configuration:

```text
optimization_score = docking_score
```

Determine score direction deterministically from the configured docking backend/scoring mode, consistent with the existing CReM-opt docking semantics.

The run uses only one docking protocol/scoring configuration, so scores remain comparable during the complete optimization.

---

# 23. Agent-controlled normalization

After deterministic score-direction conversion, the agent may choose any additional strategy useful for selecting molecules.

Examples include, but are not limited to:

* raw optimization score;
* improvement relative to parent;
* rank;
* z-score;
* softmax;
* temperature-scaled softmax;
* percentile;
* combinations with structural/diversity information.

Do not provide any as the mandatory default optimization strategy.

The agent may change its strategy during the run if evidence suggests this is useful.

Whenever the agent applies a normalization/ranking transformation, record enough information to understand/reproduce what it did.

Canonical raw docking results must never be altered.

---

# 24. Structural analysis available to the agent

The agent may use any scientific Python tooling that helps it reason about the target and candidates, it can install it in the crem-agent conda enviroment, including:

* RDKit;
* ProLIF;
* MDAnalysis;
* fingerprints;
* pharmacophore features;
* molecular descriptors;
* geometric measurements;
* protein–ligand contacts;
* atom contributions;
* scaffold analysis;
* clustering;
* similarity calculations;
* simple statistical analyses;
* custom Python analysis.

Provide convenient query helpers where doing so avoids repeated ad hoc parsing.

In particular, after docking, make it easy for the agent to obtain structured pose information such as:

* molecule ID;
* docking score;
* pose;
* interacting residues;
* interaction types;
* ligand atom IDs involved;
* distances/geometric information where useful;
* PLIF;
* atom contribution information if available;
* ligand atoms with/without contacts;
* relevant descriptors.

The agent decides whether these analyses are useful.

Do not automatically impose PLIF or atom-contribution optimization objectives.

---

# 25. Target inspection

Before selecting seeds and during optimization, the agent may inspect:

* receptor structure;
* binding-site coordinates;
* docking box;
* protein residues;
* available reference ligand/pose if supplied by the normal docking setup;
* any existing protein preparation information.
* and more target related as agent decides

Allow use of MDAnalysis/RDKit/ProLIF or other available tools for this.

Do not invent a fixed pocket-analysis algorithm unnecessarily.

---

# 26. Diversity requirement

The final quality/diversity criterion applies to the **actual score-ranked top 100 successfully docked generated molecules**.

Seeds are excluded.

Default:

```text
--top-n 100
--min-top-scaffolds 50
--max-ringless-fraction 0.10
```

`--max-ringless-fraction` must be configurable over a valid fraction range, e.g.:

```text
0.10
0.20
```

Default is `0.10`.

For ranking the final top set:

1. include only generated molecules:

   ```text
   parent_id IS NOT NULL
   ```
2. require successful docking;
3. rank by deterministic `optimization_score`, best first;
4. use canonical SMILES as a deterministic tie-breaker if needed;
5. take the first 100.

Do not construct a separate diversity-selected top 100 after ranking.

The actual best-score top 100 must itself satisfy diversity.

## Scaffold definition

For ring-containing molecules, use canonical RDKit Bemis–Murcko scaffold identity.

Use the exact Bemis–Murcko scaffold function rather than the special CReM-opt internal `get_diversity_scaffold()` ringless key.

Ringless molecules therefore have the normal empty Bemis–Murcko scaffold.

Final constraints:

```text
number of distinct canonical Bemis–Murcko scaffolds >= 50
ringless_count / 100 <= max_ringless_fraction
```

For default `0.10`, at most 10 of the top 100 may be ringless.

For `0.20`, at most 20 may be ringless.

The agent must be shown the current values of these metrics during optimization so it can adapt its strategy before exhausting the docking budget.

Do not prescribe how the agent should achieve this diversity.

The agent may invent its own strategy using scaffolds, fingerprints, parent choice, fragment choice, exploration, etc.

If the run ends with fewer than 100 successfully docked generated molecules, report the top-100 diversity requirement as not evaluable/not satisfied; do not silently redefine the denominator.

If the 1000 successful-docking budget is exhausted without satisfying the final diversity requirement, stop at the budget and report the requirement as failed. Do not exceed the budget to repair diversity.

---

# 27. Search-space history and fragment provenance

For every candidate selected for docking, preserve exact CReM provenance wherever available.

Record:

* CReM operation;
* radius;
* source molecule(s);
* selected molecular site;
* attachment atom information;
* `replace_ids`/`protected_ids` or equivalent;
* CReM DB fragment identifier;
* fragment set/table;
* core/fragment SMILES;
* CReM transformation representation;
* fragment frequency;
* CReM operation parameters;
* fragment filter_func, sample_func, **kwargs, etc;
* transient intermediates;
* final candidate.

Use information returned directly by CReM where available rather than attempting to infer transformations afterward.

This provenance is essential for later analysis of questions such as:

* which fragments did the agent learn to prefer?
* which sites were repeatedly explored?
* which CReM operations produced improvements?
* which context radii were productive?
* did successful transformations generalize across different parent molecules?
* did the agent converge on particular chemical motifs?

---

# 28. Candidate storage policy

Do **not** store all raw generated CReM candidates.

Example:

```text
CReM enumerates 50,000
        ↓
valid after hard filters: 8,200
        ↓
agent seriously considers: 50
        ↓
agent selects: 20
        ↓
20 inserted into mols
        ↓
dock
```

Persistence rules:

### `mols`

Store:

* the 10 starting seeds;
* every novel molecule selected for docking;
* successful docking candidates;
* failed docking candidates.

Do not store arbitrary undocked enumeration candidates.

### `agent_actions`

Store:

* complete action/transformation paths for molecules selected for docking.

### `agent_candidate_shortlist`

Store:

* limited configured set of undocked candidates the agent seriously considered.

### `agent_rejections`

Store:

* meaningful rejected decisions/candidates.

### iteration statistics

Store aggregate counts for the full transient generation/filtering process.

---

# 29. CReM database safety

The supplied CReM fragment DB must be treated as immutable input.

Where practical, open it read-only.

Never:

* modify fragment records;
* add agent metadata to it
* add calculated results to the original CReM DB;
* rewrite frequency information;
* change fragment sets.

if needed agent can create its own local database with new metadata.

Any derived caches/indices/properties needed by this tool must go into separate files or the output database.

Record a strong hash of the CReM DB in `run_metadata`.

---
## CReM fragment database set

The CReM schema-v2 database may contain multiple independent fragment sets for each radius. A run must use **exactly one explicitly selected fragment set**.

For the current experiments, the default fragment set is:

```text
chembl33_sa25_noalerts
```

Expose it as a configurable argument, for example:

```text
--crem-set chembl33_sa25_noalerts
```


### Requirements

* The selected fragment set is fixed for the entire optimization run.
* All CReM operations must use **only fragments belonging to this set**.
* Seed selection must use only molecules/fragments originating from this set.
* Agent fragment queries must return only fragments from this set.
* Explicit agent-selected fragments must be validated as members of this set before a CReM operation is executed.
* Random/sampled CReM generation, if requested by the agent, must also be restricted to this set.
* Do not combine fragments from multiple sets within one run.
* Do not silently fall back to another set when no valid transformation is available.
* Do not allow the agent to switch fragment sets during optimization.
* On restart, the selected set must be identical to the original run. A different set requires a new run.
* Record the selected set in `run_metadata`.

At startup, inspect the CReM database schema and validate that:

1. the database uses a supported schema version;
2. the requested fragment set exists;
3. the requested fragment set is available for every CReM radius that may be used by the run, currently radii 3–5.

If the selected set is unavailable for a requested radius, fail early with a clear error rather than silently changing the radius or fragment set.

For example, for the supplied schema-v2 database:

```text
CReM DB: v2.db
schema version: 2
fragment set: chembl33_sa25_noalerts
allowed radii: 3, 4, 5
```

The agent may inspect and reason about all fragments **within the selected set**, including their frequency, structure, properties, attachment context and other available metadata, but it must not query other sets as alternative chemical sources during that run.

The CReM database file itself remains immutable/read-only. Do not compute a full
SHA-256 of this large database by default. Record and validate its filesystem identity
(`st_dev`, `st_ino`, `st_size`, `st_mtime_ns`, and `st_ctime_ns`), schema version, and
configured fragment set. In isolated production mode it must be administrator-owned
and have no filesystem write bits, so neither the non-root service identity nor the
search-agent identity can modify it.

`query_compatible_fragments` must execute in a disposable spawned process under
administrator-configured, run-frozen wall-time and address-space limits. The agent may
not override or disable those limits per call. A completed query reports elapsed time,
rows discovered, rows returned, output truncation, termination reason, and whether the
memory limit was enforced. If either limit is exceeded, terminate the worker, leave the
authoritative service/database unchanged, and return the structured error category
`QUERY_TOO_BROAD` with safe telemetry and suggestions to increase `min_freq`, tighten
fragment constraints, narrow the selected site, or propose a row ID directly. Do not
represent a terminated enumeration as complete.

This safety boundary must not become search policy. The agent may inspect the approved
read-only CReM DB from its separate analysis environment and independently propose any
promising fragment row ID from the run's configured set, using target/pose/ProLIF or
arbitrary custom analysis. It may skip `query_compatible_fragments` entirely.
`apply_crem_operation` must still validate selected-set membership and exact
operation/radius/site/environment compatibility through the pinned official CReM
implementation. An incompatible proposal fails deterministically and cannot enter an
authoritative molecular path.

---
# 30. Restart and recovery

Restart/resume support is mandatory.

After an interruption:

1. open the existing output DB and verify its schema version without performing an
   automatic migration or other write;
2. validate run metadata and configuration compatibility;
3. identify the latest complete `agent_state_snapshot`;
4. inspect `agent_iterations` for an incomplete iteration;
5. recover `PENDING` docking rows appropriately;
6. never redock `SUCCESS`;
7. never redock molecule-specific `FAILED`;
8. reconstruct known molecule SMILES from all `mols` rows;
9. reconstruct successful docking count;
10. restore the agent strategy from persistent state/history;
11. continue without repeating completed molecular experiments.

Normal operation is one continuous agent session, but restart must remain scientifically equivalent to continuation as closely as possible.

Do not rely on conversational memory for restart.

---
# 31. Reproducibility

A run must be reproducible/auditable.

Expose a user-configurable deterministic random seed, for example:

```text
--seed 42
```

If omitted, generate a run seed once at initialization, store it permanently in `run_metadata`, and reuse it on restart.

Record:

* master run random seed;
* any deterministically derived iteration/action/tool seeds;
* all starting seed molecules and their provenance (`USER_INPUT` or `AGENT_CREM_SELECTION`);
* original input-seed file/hash, if supplied;
* agent selection rationale for automatically selected seeds;
* configured CReM fragment set;
* CReM commit;
* CReM DB path and filesystem identity (`st_dev`, `st_ino`, `st_size`, `st_mtime_ns`,
  `st_ctime_ns`), schema version, and configured fragment set;
* tool git commit;
* dependency versions;
* RDKit version;
* EasyDock version;
* docking backend/version;
* docking configuration;
* receptor hash;
* protonation setup;
* physicochemical limits;
* radius limits;
* maximum batch size;
* successful-docking budget;
* top-N diversity criteria;
* maximum ringless fraction;
* agent/model identifier if available.

Where random sampling is used by deterministic helper code, derive child seeds reproducibly from the master run seed together with stable identifiers such as iteration ID and action ID.

Restarting a run must reuse the stored master seed and previously selected molecular seeds; it must never perform seed selection again.

The agent itself may intentionally choose stochastic exploration, but every deterministic random tool invoked on its behalf must receive and log a reproducible seed.

---
## Optional user-provided starting seeds

The user may optionally provide one or more starting molecules through an input SMILES/SDF file, using an argument such as:

```text
--input-seeds seeds.smi
```

or:

```text
--input-seeds seeds.sdf
```

The run uses exactly 10 starting seed molecules in total.

Rules:

* If no `--input-seeds` file is provided, the agent autonomously selects all 10 seeds from the configured CReM fragment set.
* If 1–9 valid unique input seeds are provided, use them and let the agent autonomously select the remaining seeds from the configured CReM fragment set until the total reaches 10.
* If exactly 10 valid unique input seeds are provided, use those 10 and skip autonomous seed selection.
* Reject input containing more than 10 valid unique seeds rather than silently selecting a subset.
* User-provided seeds do not need to originate from the CReM database.
* Deduplicate input seeds against one another and against any automatically selected CReM seeds.
* All seeds use the normal CReM-opt starting-molecule database semantics:

  * `iteration = 0`
  * `parent_id = NULL`
  * `parent_original_id` follows the existing CReM-opt behavior.
* Seed docking does not count toward the generated-molecule successful-docking budget.

For user-provided seeds, record their provenance as `USER_INPUT`.

For automatically selected seeds, record their provenance as `AGENT_CREM_SELECTION` together with the CReM fragment-set/source information and the agent's selection rationale.

The same run may therefore contain both user-provided and agent-selected seeds.

---

# 32. Stop conditions

Support explicit stop reasons such as:

```text
BUDGET_EXHAUSTED
NO_VALID_ACTIONS
AGENT_STOP
ERROR
```

Do not claim the global CReM chemical space is "exhausted" merely because the current agent strategy failed to find a useful transformation.

If the agent decides to stop before reaching the budget, it must record a concise reason.

Stopping makes optimization state terminal and immutable. Every search, candidate,
docking, hypothesis, rejection, shortlist, environment-snapshot, iteration-statistic,
and agent-state mutation must reject a stopped run. If an iteration is still open,
`stop_run` changes it to `ABORTED`, sets its end timestamp, and records the stop reason
as its conclusion; it must not mark an incomplete iteration `COMPLETE`.

Repeating `stop_run` is idempotent only for the exact same reason and detail. A later
attempt to rewrite the terminal record must fail. Read-only inspection remains
available. Custom scientific analysis may be recorded after stopping only as explicit
`POSTHOC` evidence and must not change molecules, docking truth, budget, genealogy,
iterations, or the final run summary. Environment snapshots are not writable after
stop.

At termination, report whether the asked number of successful candidates and final diversity requirement were satisfied.

---

# 33. Agent interface

Expose a compact machine-readable tool/CLI/API surface that the Codex/Claude agent can use repeatedly during one session.

Exact module/command names may follow the repository's existing style, but functionality should include equivalents of:

```text
initialize_run
resume_run

inspect_run_state
inspect_molecule
list_successful_molecules
list_best_molecules
inspect_pose
analyze_interactions

inspect_crem_db
inspect_atoms
query_compatible_fragments
inspect_fragment
apply_crem_operation
apply_multistep_path
enumerate_stereoisomers

filter_candidates
deduplicate_candidates
get_candidate_properties

record_hypothesis
record_rejection
record_shortlist
record_agent_state

submit_for_docking
dock_seeds
dock_pending
get_docking_results

get_budget_status
get_top100_status
finish_iteration
stop_run
```

Initialization must be recoverable and atomically published. Production mode
builds a hidden temporary sibling run directory, stores RUN_OWNED references as
escape-safe paths relative to the run root, keeps EXTERNAL_PINNED dependencies
absolute and hashed, validates all metadata/inputs/protocol/provided seeds,
checkpoints and closes SQLite, and atomically renames the complete directory to
the run ID. Same-user mode uses an atomic sibling SQLite file. A failure at any
initialization phase must leave no visible partial run and retry must succeed.

Do not expose direct unrestricted SQLite writes to the agent.

CLI argument/JSON validation failures and expected database, filesystem, or RPC boundary
failures must return a stable structured error envelope with `ok`, `error`, and `message`.
Translate these failures at their specific parsing/I/O/database boundary; do not wrap
the whole CLI in `except Exception`. Error messages may contain bounded safe context but
must not expose secrets or environment dumps. Unexpected programming defects must still
raise in development and tests.

`apply_multistep_path` must issue a persisted, server-generated candidate token.
It may extend an earlier unconsumed token so an out-of-bounds but chemically valid
transient can be continued in a later call. Repeating an identical path before token
consumption must return the same token with `status: "ready"`. Repeating it after
consumption must return `status: "already_consumed"`, the same token, and its persisted
`final_mol_id`; it must not imply that the token can be submitted again. This behavior
must survive process restart and docking failure. `submit_for_docking` must accept the
token rather than an agent-supplied provenance path, reject token reuse, replay the
complete CReM path from its persisted primary parent, and verify the canonical product
before applying the final physicochemical filter.

Lower-level repository/database helpers must not provide an alternative candidate-
insertion route. Candidate insertion must require and atomically validate the same
unconsumed token, primary parent, persisted sources, replayed path, and agent-selected,
server-validated final stereoisomer before inserting `mols`/`agent_actions` rows and
consuming the token.

Use structured JSON-like outputs where practical.

The interface should let the agent query only the information it currently needs rather than dumping the complete DB/history into context.

---

# 34. Context/token efficiency

The optimization may involve many iterations in one agent session.

Design tools so that the agent does not repeatedly receive:

* every molecule;
* every pose;
* complete action history;
* thousands of fragments;
* full CReM enumeration output.

Instead provide:

* pagination;
* top-N queries;
* filters;
* targeted molecule lookup;
* targeted fragment lookup;
* aggregate iteration summaries;
* compact state summaries;
* delta/history queries.

and open to what agent can require to ask from database.

SQLite/persistent files contain the complete authoritative data.

The model context should contain only the relevant working subset.

---

# 35. Agent autonomy requirements

This is a critical scientific requirement.

The framework must not quietly become another hand-written optimization algorithm.

Do not encode a predetermined sequence such as:

```text
best parent
→ identify poor atom
→ mutate
→ if failed grow
→ if failed change radius
→ select by docking prediction
```

The agent must decide those things.

Likewise, do not force:

* greedy hill climbing;
* a GA;
* beam search;
* MCTS;
* reinforcement learning;
* fixed exploration/exploitation ratios;
* fixed site rankings;
* fixed fragment rankings;
* fixed transformation ordering.

If the agent independently develops one of these strategies during the run, that is valid and should be logged as part of the experiment.

---

# 36. No surrogate model initially

Do not automatically add:

* QSAR surrogate models;
* docking-score predictors;
* learned fragment-success models;
* GNN surrogate scoring;
* RL reward models;
* MCTS policies.

all of it can be developed by the agent itself.

---

# 37. Score and result queries

Provide convenient deterministic queries such as:

* best generated molecules;
* best molecules per seed lineage;
* best molecules per scaffold;
* score distribution;
* parent → child score changes;
* action success rates;
* operation success rates;
* radius success rates;
* fragment reuse/success;
* current top-100 scaffold diversity;
* current top-100 ringless fraction;
* docking failures;
* remaining successful-docking budget.

These queries provide evidence to the agent.

They must not decide what the agent should do.

---

# 38. Tests

Add focused tests for all new deterministic behavior.

At minimum test:

### Database/budget

1. seeds have `parent_id IS NULL`;
2. seed `parent_original_id` follows existing CReM-opt semantics;
3. successful seed docking does not increment generated budget;
4. generated successful docking increments budget;
5. generated failed docking does not increment budget;
6. budget never exceeds configured maximum;
7. docking batch shrinks correctly near budget exhaustion.

### Docking states

8. selected candidate is inserted as `PENDING`;
9. successful docking becomes `SUCCESS`;
10. molecule-specific failure becomes `FAILED`;
11. `FAILED` molecule remains in `mols`;
12. `FAILED` molecule is not selected for docking on restart;
13. a recognized infrastructure interruption may retry the same `PENDING` row;
14. retry does not create a new molecule record.

External `KeyboardInterrupt` or `SystemExit` during docking must propagate after
cleanup rather than becoming a normal result. Results yielded before interruption stay
persisted, unreturned molecules stay `PENDING`, iteration counters are reconciled in a
caller `finally`, temporary docking configuration is deleted in an adapter `finally`,
and restart docks only the remaining pending rows.

### Duplicates

15. duplicate against existing successful molecule is rejected;
16. duplicate against failed docking molecule is rejected;
17. duplicate against a seed is rejected;
18. duplicates within one transient batch are rejected;
19. same final molecule proposed by different hypotheses is docked only once.

### Physicochemical constraints
selected candidates must satisfy the physicochemical constraints:
20. MW >450 rejected;
21. RTB >5 rejected;
22. logP >4 rejected;
23. TPSA >120 rejected;
24. valid boundary values are accepted;
25. a chemically valid transient multi-step intermediate may violate the physicochemical limits when the final candidate satisfies them;

### Genealogy

26. single-step action records correct parent;
27. multi-step transient path is preserved in `agent_actions`;
28. transient intermediates are not inserted into `mols`;
29. `link` records both source molecules;
30. `mols.parent_id` records only the designated primary persisted parent;
31. full link genealogy remains recoverable from `agent_actions`.

### CReM

32. radius outside 3–5 is rejected;
33. no silent radius relaxation occurs;
34. all required pinned-dev CReM operations are exposed;
35. exact selected fragments can be applied through CReM when compatible;
36. CReM DB is not modified.

### Scores

37. QVina/minimization raw score is preserved;
38. QVina optimization score is sign-converted so higher is better;
39. GNINA/maximization score is handled correctly;
40. agent normalization never overwrites raw `docking_score`.

### Diversity

41. top set excludes seeds;
42. top set includes only successful generated molecules;
43. ranking direction is correct;
44. canonical Bemis–Murcko scaffold count is correct;
45. ringless molecules are correctly detected;
46. `--max-ringless-fraction 0.10` behaves correctly; and `--max-ringless-fraction 0.20` behaves correctly;
48. diversity is not repaired by post-hoc substitution of worse molecules;
49. fewer than 100 successful generated molecules is reported as not evaluable.

### Restart

50. latest complete state snapshot can be restored;
51. incomplete iteration is distinguishable from complete iteration;
52. all existing `mols.smi` values populate the duplicate set on restart;
53. successful-docking budget is reconstructed from DB rather than an in-memory counter;
54. agent state/history survives restart.

Use mocked/fake docking for most tests so the test suite does not require expensive real docking.

Add one small integration test using the actual database → preparation/docking adapter only if the environment makes this practical and stable.

---

# 39. Implementation quality

Requirements:

* Python code should be modular and testable.
* Do not create one giant orchestration script.
* Separate deterministic chemistry/database/docking functionality from agent-state/orchestration functionality.
* Use type hints where they improve clarity.
* Validate inputs early.
* Use transactions for related DB updates.
* Do not silently catch scientific/data-integrity errors.
* Log enough detail to debug failures.
* Preserve the specified CReM-opt-compatible `mols` layout wherever possible.
* Before the first experimental run, create the current schema during atomic
  initialization; ordinary restart must require that exact version and must not
  perform automatic schema migrations.
* Do not alter the supplied CReM DB.
* The search policy must run only through the user's interactive Codex/Claude subscription session interacting with the local deterministic tool layer.
* Do not call OpenAI, Anthropic, or other hosted LLM APIs. Do not add LLM SDK/API dependencies, accept API tokens/keys in the CLI or configuration, or read API-credential environment variables.
* The repository must remain usable without any OpenAI/Anthropic API billing account or API credential. Subscription-session authentication remains outside this repository and must not be captured in logs, metadata, snapshots, or environment inventories.
* Sanitize automatically collected and agent-submitted dependency provenance before
  output or persistence. Remove URL user information, query/fragment secrets,
  credential-valued fields, and identifying local paths without removing package
  versions, requested VCS revisions, or exact commit IDs.

---
## CPU and parallelization control

Expose the total CPU allocation through:

```text
--ncpu N
```

Default to the CPUs available to the current process/job, consistent with CReM-opt.

`--ncpu` represents the total CPU resource budget available to the tool. All deterministic parallel operations must respect this limit and must not independently create pools that oversubscribe the allocated CPUs.

### Dynamic CPU allocation for docking

Do not use a fixed number of CPUs per ligand.

Reuse/adapt the existing CReM-opt strategy in which the number of CPUs assigned to each docking calculation depends on the number of molecules actually being docked in the current batch.

Conceptually:

```python
ncpu_per_complex = min(
    max(ncpu // max(n_molecules_to_dock, 1), 1),
    ncpu,
    5,
)

dock_in_parallel = max(ncpu // ncpu_per_complex, 1)

if dock_in_parallel > 1:
    dock_in_parallel += 1
```

Thus:

* small docking batches can receive more CPUs per molecule;
* large batches preferentially run more molecules concurrently;
* each individual complex receives at least 1 CPU;
* CPUs per individual docking calculation are capped at 5, as in CReM-opt;
* total parallelism adapts automatically to the batch size.

For example, with:

```text
--ncpu 20
```

the resource allocation should differ depending on whether the agent submits 2, 5, or 20 molecules for docking rather than always assigning the same CPU count per ligand.

The agent decides **how many molecules to submit for docking, up to `--max-dock-batch`**, but it does not manually manage CPU allocation. CPU scheduling is deterministic infrastructure.

### Docking-backend behavior

Preserve the useful backend-specific resource handling from CReM-opt where applicable.

In particular, inspect the supplied CReM-opt implementation and the current EasyDock backend before implementing this logic, and reuse its tested CPU configuration rather than independently inventing a new scheduler.

For GPU docking backends such as `vina-gpu`, preserve their backend-specific concurrency behavior rather than applying CPU-backend assumptions blindly.

### Other parallel operations

`--ncpu` should also be available to deterministic operations that can benefit from multiprocessing, including where appropriate:

* CReM candidate generation;
* physicochemical calculations;
* PLIF calculations;
* atom-contribution calculations;
* molecular/pose analyses.

However:

* never exceed the overall `--ncpu` allocation;
* close or suspend incompatible worker pools before launching docking, following the approach used in CReM-opt;
* reopen reusable pools afterward when appropriate;
* the agent must not control process-pool sizes directly.

Record `ncpu` in `run_metadata`.

For each docking iteration, also log at least:

```text
n_molecules_to_dock
ncpu_total
ncpu_per_complex
dock_in_parallel
```

so computational-resource usage can be reconstructed during later analysis.

---

# 40. Expected run behavior

Conceptually the optimization should look like:

```text
inspect target + CReM DB
        ↓
agent selects 10 seeds
        ↓
insert seeds into mols
        ↓
dock seeds
        ↓
agent observes successful seed results
        ↓
────────────────────────────────────────
iteration
        ↓
observe DB / poses / history
        ↓
form hypothesis
        ↓
choose parent(s)
        ↓
choose site(s)
        ↓
choose CReM operation(s)
        ↓
query/select CReM fragments
        ↓
generate unlimited transient candidates
        ↓
hard filter
        ↓
deduplicate
        ↓
agent analyzes/ranks
        ↓
select <=20
        ↓
insert selected candidates into mols as PENDING
        ↓
dock
        ↓
update mols as SUCCESS / FAILED
        ↓
optional PLIF / pose / contribution or any other as agent decides analysis
        ↓
evaluate hypothesis
        ↓
update persistent strategy
        ↓
check budget + diversity
────────────────────────────────────────
        ↓
next iteration
```

Continue until:

* 1000 generated molecules have successfully docked;
* or another explicit stop condition occurs.

---

# 41. Final outputs

The primary scientific output is the SQLite database.

It must contain:

* all 10 selected seeds;
* every unique generated molecule submitted for docking;
* successful docking results;
* failed docking attempts;
* poses/mol blocks/raw docking data as available from the existing CReM-opt/EasyDock workflow;
* physicochemical properties;
* parent information;
* agent seed-selection records;
* iteration history;
* hypotheses;
* transformation actions;
* important rejections;
* candidate shortlists if enabled;
* agent-state snapshots;
* reproducibility/run metadata.

At the end, produce a concise run summary containing:

```text
stop reason
number of seed molecules
number of successfully docked seeds
number of generated molecules submitted for docking
number of generated docking failures
number of successfully docked generated molecules
best raw docking score
best optimization score
top-100 distinct Murcko scaffold count
top-100 number/fraction of ringless molecules
whether scaffold requirement was satisfied
whether ringless requirement was satisfied
total iterations
```

Preserve the normal CReM-opt pose and molecule database representation so existing downstream analysis can continue to work.

---

# 42. Important scientific principle

The purpose of this implementation is **not** to create the strongest hand-engineered CReM optimizer possible.

The purpose is to create a reliable experimental environment in which an autonomous scientific agent can decide:

> Given everything I have learned from the molecules already tested, what chemical experiment should I perform next?

CReM and CReM database define the chemically reasonable action space.

The deterministic infrastructure guarantees reproducibility, validity, filtering, uniqueness, docking and data integrity.

The agent determines the search strategy.

Preserve that separation throughout the implementation.

---

# 43. Before coding

Before making implementation changes:

1. inspect the supplied CReM-opt source carefully;
2. identify the minimal reusable DB/docking/filtering helpers;
3. inspect the exact pinned CReM dev API and fragment DB schema;
4. identify how to deterministically apply an agent-selected compatible CReM fragments;
5. inspect the existing EasyDock insert → protonate → dock → update workflow;
6. inspect current duplicate semantics;
7. inspect current seed `parent_id` / `parent_original_id` semantics;
8. inspect current score-direction handling for GNINA and QVina;
9. propose a minimal module/database migration plan;
10. then implement.


When an existing helper already provides the required deterministic behavior correctly, reuse it.


---

# 44. Acceptance criteria

The implementation is complete only when all of the following are true:

* an external Codex/Claude agent can run the complete optimization through deterministic tools without manually editing the DB;
* the agent can autonomously select the 10 CReM-derived seeds;
* the agent can query and explicitly choose compatible CReM fragments;
* all pinned CReM dev generation operations are usable;
* radius is restricted to 3–5;
* multi-step CReM paths work;
* `link` correctly records multi-source genealogy;
* only candidates selected for docking enter `mols`;
* failed docking candidates remain in `mols`;
* `PENDING/SUCCESS/FAILED` states work correctly;
* duplicates are never redocked;
* failed molecules cannot be regenerated as new molecules;
* hard physicochemical limits cannot be bypassed;
* the agent can dock at most 20 candidates per iteration by default;
* only successfully docked generated molecules consume the 1000 budget;
* the run can never exceed that budget;
* raw docking scores remain intact;
* the agent may choose its own normalization strategy;
* the agent can access poses/PLIF/RDKit/MDAnalysis other analyses when desired;
* the search strategy is persistently logged in structured form;
* agent state survives restart;
* stopped runs reject every optimization-state mutation and abort any open iteration;
* post-hoc analyses are explicitly classified and cannot change the final run record;
* the complete CReM path for every docked candidate is reconstructable;
* final top-100 scaffold/ringless metrics are deterministic and reported;
* `--max-ringless-fraction` is configurable with default `0.10`;
* no optimization policy silently controls molecular decisions;
* tests cover the deterministic guarantees above.
