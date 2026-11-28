# Implementation orchestration

Treat the following complete specification as the authoritative project specification.

Do not attempt to implement the entire specification in a single pass.

Act as the lead architect and implementation coordinator. Use specialized sub-agents where appropriate, while maintaining centralized responsibility for architecture, interface consistency, integration, and final validation.

## Phase 1 — Architecture review and implementation planning

First, perform a read-only inspection of the current repository.

Delegate independent investigations to specialized sub-agents:

1. **Architecture and state management:** inspect configuration, execution lifecycle, authoritative state, checkpoints, session rollover, and resume mechanisms.
2. **CReM integration:** inspect the pinned CReM dependency, `get_replacements()` semantics, immutable SQLite compatibility, existing query infrastructure, and resource protection.
3. **Scientific diagnostics:** inspect existing molecular lineage, structural diversity, stagnation, transformation provenance, and search diagnostics.
4. **Agent instructions and tools:** inspect the autonomous contract, seed-selection workflow, tool interfaces, and provider-specific context construction.
5. **Testing and security:** inspect existing test coverage, trusted-service boundaries, sandboxing, concurrency, and regression risks.

All sub-agents must receive the relevant project context and understand the complete scientific objective.

During Phase 1, sub-agents must not modify implementation files.

Consolidate their findings into a single implementation plan.

The plan must identify:

- Existing functionality that can be reused.
- Required changes and their justification.
- Proposed configuration and tool interfaces.
- Authoritative phase-state representation.
- Persistence and recovery semantics.
- Exact transformation-potential counting semantics.
- Dependencies between implementation tasks.
- File ownership and potential editing conflicts.
- Security and performance risks.
- Required unit, integration, and regression tests.
- Acceptance criteria for each implementation phase.
- Any unresolved decisions requiring scientific or architectural clarification.

Save the complete specification and the consolidated implementation plan as project-local Markdown documents to preserve context across sessions and sub-agents.

Propose an implementation sequence that maximizes independent work without sacrificing architectural consistency.

Prefer minimal changes to the existing architecture.

Do not implement functionality before the architecture review and implementation plan have been completed.

Stop after Phase 1 and present the consolidated findings and implementation plan for review.

## Subsequent implementation phases

After approval:

- Implement foundational interfaces before dependent components.
- Delegate independent components to specialized sub-agents.
- Assign explicit file ownership.
- Use isolated Git worktrees where appropriate.
- Avoid concurrent modifications to shared files.
- Require targeted tests for each component.
- Integrate and validate incrementally.
- Maintain a single authoritative implementation plan and progress record.
- Record completed tasks, deviations, unresolved issues, and test results.
- Preserve all existing functionality and security boundaries.
- Perform an independent final review before declaring implementation complete.

The lead agent remains responsible for verifying all sub-agent outputs and must not assume their reports are correct without inspecting the implementation and validation evidence.

The complete scientific and technical specification follows. # CReM-agent: Adaptive Chemical Space Exploration

## 1. Objective

Create a new experimental branch:

`feature/chemical-space-exploration`

Extend the existing CReM-agent with an optional exploration-oriented de novo molecular design strategy.

The scientific hypothesis is that broad exploration of chemical space, followed by targeted local optimization, may improve molecular optimization efficiency under a fixed docking budget.

The new strategy should encourage the agent to identify promising and structurally diverse regions of chemical space before concentrating computational resources on local optimization.

The agent must remain the sole scientific decision-maker.

## 2. General implementation requirements

Before implementation, inspect the current repository, documentation, tests, pinned CReM dependency, and existing configuration, tool API, persistence, and session-recovery mechanisms.

Reuse existing functionality wherever possible.

In particular, inspect:

- `src/crem_agent/config.py`
- `src/crem_agent/cli_config.py`
- `src/crem_agent/autonomous.py`
- `src/crem_agent/service.py`
- `src/crem_agent/tool_api.py`
- `src/crem_agent/crem_adapter.py`
- `src/crem_agent/crem_sqlite.py`
- `src/crem_agent/crem_parameters.py`
- `src/crem_agent/search_diagnostics.py`
- `src/crem_agent/seed_queries.py`
- `src/crem_agent/templates/autonomous_contract.md`
- Existing resume, checkpoint, and rollover templates.
- Relevant unit and integration tests.

Requirements:

- Create the new branch from the current development state.
- Inspect the working tree before branching.
- Preserve existing uncommitted user changes.
- Use minimal diffs.
- Avoid unrelated refactoring and formatting.
- Preserve backward compatibility.
- Do not modify the existing docking objective or budget semantics.
- Preserve existing security, sandboxing, database isolation, and recovery mechanisms.
- Do not duplicate functionality already available through existing tools.
- Perform implementation and validation locally. Do not submit HPC jobs.

## 3. Search strategy configuration

Introduce configurable search strategies:

- `original`
- `auto`
- `scheduled`

Suggested configuration:

```yaml
search_strategy:
  mode: auto
```

For scheduled exploration:

```yaml
search_strategy:
  mode: scheduled
  exploration_fraction: 0.8
```

The exact configuration representation should follow the existing configuration architecture.

### Original mode

Maintain the existing scientific workflow and agent instructions.

Old configurations without the new search-strategy settings must retain their original behavior.

Avoid changing the original autonomous contract unnecessarily. Prefer conditional strategy instructions or a separate strategy-specific prompt component.

### Auto mode

This is the preferred experimental mode.

The agent independently decides whether to perform exploration or exploitation.

There must be no predetermined mandatory switching point.

Allow multiple transitions between exploration and exploitation during a run.

### Scheduled mode

Use a configurable fraction of the successful generated-molecule docking budget to determine the recommended phase.

For a budget of 1,000 evaluations and `exploration_fraction: 0.8`:

- First 800 successful generated-molecule evaluations: exploration.
- Remaining 200: exploitation.

Use the existing authoritative docking-budget counter.

Do not use iteration count, generated candidate count, failed docking attempts, or initial seed evaluations to determine progress.

Support fractions from 0 to 1, including:

- 0.0: exploitation-only control.
- 0.2
- 0.5
- 0.8
- 0.9
- 1.0: exploration-only control.

Define and document deterministic rounding for noninteger budget boundaries.

The scheduled phase must be computed from authoritative progress. If an existing batch crosses the phase boundary, preserve docking semantics and update the phase at the next decision point. Record this behavior explicitly.

Do not silently discard, regenerate, or redock candidates at phase transitions.

The scheduled phase determines strategic guidance, not hard chemical restrictions.

### Configuration requirements

Validate strategy names and fractions.

Reject ambiguous or contradictory configuration combinations.

Provide the effective configuration in run metadata and authoritative run inspection.

Ensure strategy settings survive resume and session rollover.

The strategy and transformation-potential functionality should be independently configurable for ablation studies.

## 4. Experimental defaults

Provide an example experimental configuration with:

```yaml
max_successful_dockings: 1000
n_seeds: 10

search_strategy:
  mode: auto
  transformation_potential: true
```

The field names above are illustrative. Integrate them consistently with the existing configuration conventions.

Do not change global defaults in a way that modifies historical runs.

Preserve all existing physicochemical constraints, CReM parameter constraints, docking settings, and termination rules.

## 5. De novo seed selection

Reuse the existing seed-selection workflow:

- `query_seed_fragments`
- `sample_seed_fragments`
- `get_seed_fragment`
- `select_crem_seeds`
- `dock_seeds`

The agent should select 10 starting fragments directly from the configured CReM fragment database.

Do not introduce a separate molecular generation model, an external seed library, or a deterministic seed-selection algorithm.

For the new exploration strategy, instruct the agent to prioritize:

- Structural diversity.
- Distinct scaffolds and ring systems.
- Diverse functional groups and target-binding hypotheses.
- Useful attachment sites.
- Potential for subsequent CReM growing and mutation.
- Transformation potential.
- Plausible complementarity to the target binding pocket.
- A credible path toward molecules satisfying the existing property constraints.

Encourage the selection of relatively small fragments, but do not introduce additional mandatory molecular-size restrictions without justification.

The agent should explicitly consider transformation potential when comparing plausible seed candidates, using bounded queries.

Do not require evaluating the transformation potential of every fragment in the database.

Avoid selecting seeds solely because they have a large number of compatible replacements.

The selected seeds should collectively provide different starting points for chemical-space exploration.

Preserve the existing seed membership validation and seed rationale recording.

Initial seed docking must remain excluded from the successful generated-molecule docking budget.

## 6. Exploration and exploitation instructions

Introduce phase-specific scientific guidance.

All phase-specific instructions must remain soft.

The agent retains the ability to make exceptions when scientifically justified.

### 6.1. Exploration phase

The objective is to discover promising regions of chemical space, not merely to improve the current best docking score.

Encourage the agent to:

1. Explore several structurally distinct molecular families.
2. Use large CReM transformations when chemically appropriate.
3. Perform fragment growing and substantial fragment replacement.
4. Consider scaffold hopping and ring-system modifications when supported by CReM.
5. Use existing multistep transformation paths to traverse chemical space without docking every intermediate.
6. Avoid excessive concentration on one starting fragment, molecular lineage, or scaffold.
7. Revisit earlier molecules if they provide access to underexplored chemical regions.
8. Consider transformation potential when selecting parents.
9. Investigate molecules with moderate docking scores if they provide promising interactions, novel structural features, or productive elaboration opportunities.
10. Balance structural novelty with target-specific chemical reasoning.

Small transformations remain allowed, particularly when they enable subsequent larger transformations.

Do not impose mandatory operation quotas, fingerprint-similarity thresholds, or fixed mutation sizes.

Do not reward arbitrary structural diversity without considering target relevance.

### 6.2. Exploitation phase

The objective is to improve the most promising molecules or molecular families found during exploration.

Encourage the agent to:

1. Increase selection pressure toward favorable docking scores.
2. Prefer smaller, targeted transformations.
3. Preserve promising molecular features when supported by structural evidence.
4. Investigate local structure–activity relationships.
5. Optimize substituents, functional groups, and relevant physicochemical properties.
6. Concentrate evaluations on productive molecular families.
7. Consider transformation potential to identify useful local optimization opportunities.

Reduced structural diversity and concentration on a particularly productive scaffold are acceptable during exploitation.

Do not enforce exploration-oriented diversity requirements with the same intensity during exploitation.

Larger transformations remain allowed when scientifically justified.

## 7. Adaptive phase selection

In `auto` mode, the agent must determine its current phase using authoritative run information.

Relevant evidence includes:

- Remaining docking budget.
- Recent docking-score improvement.
- Best-so-far docking score.
- Scaffold discovery.
- Structural novelty.
- Diversity of explored molecular families.
- Lineage concentration.
- Transformation potential.
- Productivity of recent transformation directions.
- Availability of promising molecular parents.
- Existing target and protein–ligand interaction analyses.

Reuse `get_search_diagnostics` wherever possible.

The agent should generally begin with exploration after seed selection.

Allow transitions in both directions:

```text
EXPLORATION → EXPLOITATION
EXPLOITATION → EXPLORATION
```

A return to exploration may be appropriate when:

- Local optimization stagnates.
- Previously neglected molecular families become promising.
- Current parents provide few useful remaining transformation opportunities.
- A substantially different molecular hypothesis becomes available.
- Sufficient docking budget remains.

As the remaining budget decreases, encourage the agent to consider whether local optimization provides a better expected use of the remaining evaluations.

Do not implement automatic switching based on fixed stagnation thresholds, predefined docking-score values, or weighted heuristic functions.

The infrastructure should provide evidence, record the agent's decision, and maintain consistent state.

### Phase decision recording

Reuse existing agent-state, iteration-state, and checkpoint mechanisms wherever feasible.

For each optimization decision cycle, record:

- Active phase.
- Strategy mode.
- Whether the phase changed.
- Reason for maintaining or changing the phase.
- Relevant diagnostic evidence.
- Successful docking evaluations consumed.
- Remaining docking budget.

The phase decision should be recorded before the associated molecular search actions, using a suitable existing structured state mechanism or a minimal extension.

Do not rely solely on retrospective classification or provider transcripts.

Avoid introducing a separate scientific-policy database.

Ensure the selected phase survives session rollover, context recovery, process restart, and run resume.

The agent should reconsider its phase at appropriate decision points, particularly after receiving new docking results.

## 8. Transformation potential

Add a read-only scientific tool:

`get_transformation_potential`

The objective is to provide the agent with information about the available molecular transformation space before generating complete candidate molecules.

### 8.1. CReM API

Use the public `get_replacements()` API from the pinned CReM version.

The current repository pins CReM to commit:

`bd6d83a3b`

Inspect the exact installed API and iterator semantics before implementation.

Do not introduce a dependency upgrade unless strictly necessary and explicitly reported.

Importantly, route this functionality through the existing immutable CReM compatibility layer in `crem_sqlite.py`.

Do not bypass the current sealed database validation or immutable SQLite connection mechanism by importing an unrestricted upstream implementation directly.

### 8.2. Input

Support analysis of:

- An existing molecule.
- A potential starting fragment represented by a valid SMILES.
- A bounded collection of molecules, if this fits the existing tool architecture.

Support relevant operation parameters, radii, and optional site restrictions.

All requests must respect:

- Configured fragment database.
- Configured fragment set.
- Allowed radii.
- Fixed CReM parameters.
- Existing parameter validation.

Use the same chemical preparation and atom-identity conventions as the existing CReM adapter.

Do not introduce inconsistent hydrogen or atom-index handling.

### 8.3. Counting semantics

Determine and explicitly document what one yielded `get_replacements()` item represents.

Distinguish, where the API supports it:

- Number of compatible replacement records.
- Number of compatible modification sites.
- Number of site–replacement combinations.
- Counts under different growth or mutation parameter ranges.

Do not describe these counts as the number of unique valid final molecules.

Different replacements or sites may generate identical products.

Some resulting molecules may fail physicochemical constraints.

Do not generate final molecules as part of the initial transformation-potential implementation.

Do not claim to measure effective branching factor, unique scaffold count, or unexplored-product count unless those quantities are actually calculated.

Initially prioritize growth and mutation.

Investigate whether the pinned API can faithfully support `link` and `make_cycle`. Do not invent counts for unsupported operations. Report limitations explicitly.

### 8.4. Output

Return a compact structured result containing, as applicable:

- Molecule identity.
- Heavy atom count.
- Operation.
- Radius.
- Effective operation parameters.
- Compatible replacement count.
- Compatible site count, if available.
- Completion status.
- Truncation or timeout status.
- Counting semantics.

Illustrative response:

```json
{
  "smiles": "...",
  "heavy_atoms": 10,
  "results": [
    {
      "operation": "grow",
      "radius": 3,
      "parameters": {},
      "replacement_count": 2500,
      "complete": true
    },
    {
      "operation": "mutate",
      "radius": 3,
      "parameters": {},
      "replacement_count": 4200,
      "complete": true
    }
  ]
}
```

The values and exact field names are illustrative.

Counts obtained under different parameter constraints are not necessarily directly comparable. Always report the effective parameters.

Do not count overlapping categories twice when reporting aggregate values.

### 8.5. Resource protection

Inspect the performance characteristics of `get_replacements()`.

Reuse existing query-worker isolation, timeout protection, memory limits, and bounded-response conventions where appropriate.

Requirements:

- Do not materialize unnecessarily large replacement collections.
- Do not assemble final molecules.
- Do not return thousands of replacement records to the agent.
- Do not perform unbounded queries over large batches of molecules.
- Do not consume docking budget.
- Do not alter molecular or docking state.
- Do not modify the fragment database.
- Do not interfere with concurrent readers.
- Preserve existing trusted-service boundaries.

If counting stops after reaching a limit, clearly identify the result as incomplete and report an observed count or lower bound, not an exact total.

If a query times out before any reliable count can be obtained, report that limitation.

Never fabricate an estimate.

Consider caching identical requests only if it is justified by measured query cost.

Any cache must account for molecule identity, database identity, fragment set, operation, radius, effective parameters, site restrictions, and counting mode.

Do not introduce a persistent cache or schema change unless necessary.

### 8.6. Scientific use

Provide strategy instructions explaining how transformation potential should influence selection.

During exploration:

- Give substantial consideration to transformation potential.
- Prefer productive starting points that provide access to multiple plausible structural modifications.
- Do not reject potentially productive small molecules solely because their current absolute docking score is weak.
- Avoid overinterpreting large replacement counts.

During exploitation:

- Use transformation potential mainly to identify available local optimization opportunities.
- Continue prioritizing docking quality and chemically justified modifications.

The agent should retain authority over parent selection.

Do not implement mandatory ranking, fixed weights, or deterministic selection based on replacement counts.

## 9. Small-fragment docking-score interpretation

Instruct the agent that small fragments may receive less favorable absolute docking scores than larger molecules simply because they can establish fewer interactions.

A weak absolute docking score alone should not be sufficient to discard a small fragment during exploration.

Consider jointly:

- Docking score.
- Heavy atom count.
- Target-binding hypothesis.
- Available attachment sites.
- Transformation potential.
- Structural diversity.
- Potential for productive elaboration.

Optionally provide a size-normalized docking-score diagnostic using heavy atom count, if scientifically meaningful for the selected scoring function.

For conventional negative, minimized docking scores:

```text
size_normalized_docking_score = -docking_score / heavy_atom_count
```

Do not present this metric as experimentally measured ligand efficiency.

Do not apply the formula blindly to scoring functions with different directions or interpretations.

This metric must remain diagnostic and must not replace the optimization objective.

## 10. Chemical-space exploration diagnostics

Extend existing `get_search_diagnostics` functionality minimally.

First inspect which metrics are already available.

Reuse existing molecular lineage, scaffold discovery, stagnation, and improvement diagnostics.

Add only missing metrics needed to evaluate the new strategy:

- Parent–child fingerprint Tanimoto similarity.
- Parent–child scaffold change.
- Heavy atom count change.
- Number of changed atoms, when reliable transformation provenance is available.
- Structural novelty relative to previously evaluated molecules.
- Phase-specific evaluation counts.
- Phase-specific docking-score improvement.
- Phase-specific scaffold discovery.
- Phase-specific lineage concentration.

For multi-parent or multistep transformations, document precisely which endpoints are compared.

Distinguish primary-parent comparisons from comparisons involving additional source molecules.

Do not infer atom-level changes from net heavy atom count.

Use consistent fingerprint parameters and document them.

Reuse existing molecular similarity utilities if available.

Keep diagnostic responses bounded and avoid repeatedly executing expensive all-pairs comparisons.

Clearly distinguish missing or unavailable evidence from zero values.

Where possible, report compact summaries suitable for autonomous agent decisions.

Do not add a new clustering, quality-diversity archive, or island architecture at this stage.

## 11. Scientific telemetry and reproducibility

The new strategy must allow retrospective analysis of whether the agent actually behaved differently during exploration and exploitation.

Preserve sufficient structured information to analyze:

- Initial seed identities and selection rationale.
- Strategy configuration.
- Phase history.
- Phase-transition reasons.
- Parent selection.
- CReM operations and parameters.
- Transformation scale.
- Transformation-potential queries and relevant results.
- Molecular novelty.
- Docking-score trajectories.
- Docking evaluations allocated to different phases.
- Provider and inference usage, where already available.

Reuse existing telemetry and scientific records.

Do not store unnecessarily large replacement lists or duplicate provider transcripts.

The instrumentation should support comparisons between:

- Original CReM-agent.
- Adaptive exploration/exploitation.
- Fixed exploration/exploitation splits.
- Transformation-potential-enabled runs.
- Transformation-potential-disabled runs.

## 12. Explicit exclusions

Do not implement:

- Reinforcement learning.
- Surrogate models.
- New docking scoring functions.
- Multi-objective reward functions.
- Mandatory protein–ligand interaction constraints.
- Deterministic parent-selection algorithms.
- Mandatory diversity quotas for the new strategy.
- MAP-Elites or other quality-diversity algorithms.
- A new island-based search architecture.
- A separate molecular archive.
- External generative models for seed generation.
- Broad database-schema redesign.
- Unrelated provider changes.
- Unrelated fixes or refactoring.

Report unrelated issues separately without fixing them unless they prevent correct implementation of the requested functionality.

## 13. Testing

Add targeted unit and integration tests.

### Configuration

Test:

- Original mode.
- Auto mode.
- Scheduled mode.
- Valid exploration fractions.
- Fractions 0 and 1.
- Invalid values and incompatible configurations.
- Existing configuration compatibility.
- Configuration serialization and resume.

### Strategy and phase tracking

Test:

- Correct scheduled phases at budget boundaries.
- Successful generated-molecule evaluations as the progress counter.
- Exclusion of seed docking, failures, and duplicates from phase progress.
- Batches crossing phase boundaries.
- Agent-controlled phase transitions in auto mode.
- Multiple phase transitions within one run.
- Phase persistence during checkpointing, resume, and session rollover.
- Absence of automatic scientific-policy decisions in auto mode.
- Preservation of existing behavior in original mode.

### Transformation potential

Test:

- Correct counting semantics against a small controlled CReM database.
- Different radii and operation parameters.
- Existing parameter restrictions.
- Valid and invalid molecules.
- Growth and mutation.
- Site restrictions, if supported.
- Zero compatible replacements.
- Complete counts.
- Truncated counts.
- Timeouts and memory protection.
- Bounded outputs.
- Immutable database access.
- Concurrent read-only access.
- Absence of final-molecule generation.
- No docking-budget consumption.
- No unintended authoritative state mutation.

### Diagnostics

Test:

- Molecular similarity.
- Scaffold changes.
- Heavy atom count changes.
- Multistep paths.
- Multi-parent transformations.
- Missing provenance.
- Phase-specific statistics.
- Response-size limits.

### Regression testing

Run relevant existing tests followed by the full available test suite.

Preserve all existing security, docking, candidate-token, context-recovery, and database-isolation behavior.

Run `git diff --check`.

Report skipped tests and environmental limitations.

## 14. Local validation

Perform a small end-to-end local validation using available fixtures, a controlled fragment database, and the existing test docking backend.

Demonstrate:

1. Agent-selected seed initialization or its existing controlled test equivalent.
2. Exploration-phase guidance.
3. Transformation-potential queries.
4. Molecular generation and docking.
5. Phase recording.
6. Transition to exploitation.
7. Continued optimization.
8. Correct budget accounting.
9. Recovery or resume without loss of phase information.

Where a suitable real local CReM database and docking configuration are available, perform an additional bounded real-data smoke test.

Benchmark transformation-potential query performance on representative small fragments and larger molecules.

Compare the new `get_replacements()` counting approach with the existing compatible-fragment counting mechanism where the quantities are comparable.

Do not treat mocked docking or scripted agent tests as scientific validation.

Do not claim that the adaptive strategy improves molecular optimization until controlled real experiments demonstrate that.

Do not launch full 1,000-evaluation campaigns automatically.

## 15. Documentation

Update the relevant README and documentation with:

- Scientific motivation.
- Available strategy modes.
- Example configurations.
- Exploration and exploitation behavior.
- Adaptive phase selection.
- Scheduled phase-boundary semantics.
- Transformation-potential tool usage.
- Exact counting semantics.
- Computational limitations.
- Diagnostic metrics.
- Reproducibility considerations.
- Example local execution commands.
- Instructions for subsequent controlled experiments.

Clearly distinguish implemented functionality from future research directions.

## 16. Final implementation report

Provide:

1. Branch name and starting revision.
2. Summary of implemented functionality.
3. List of changed files and their purposes.
4. Exact configuration options.
5. Transformation-potential tool interface and counting semantics.
6. Phase-state persistence mechanism.
7. Test results.
8. Local validation results.
9. Performance measurements, where available.
10. Remaining limitations and unresolved issues.
11. Commands for reproducing validation and running future experiments.
12. Any deviations from this specification and their justification.

Do not claim successful validation for tests or experiments that were not executed.

The final result should be a locally validated experimental implementation ready for subsequent controlled molecular optimization experiments. . Где я бы настоял на промежуточном контроле
Не нужно вручную согласовывать каждый небольшой этап. Достаточно трёх контрольных точек:
Milestone	Что проверяем
M1 — Architecture approved	Интерфейсы, план реализации, отсутствие дублирования
M2 — Components implemented	Корректность отдельных компонентов и тестов
M3 — Integrated implementation	Полный workflow, security, regression tests, локальная валидация. ready?

## Project records and approval scope

Keep these three documents together in this directory:

- `SPECIFICATION.md` records the agreed requirements.
- `IMPLEMENTATION_PLAN.md` records architecture decisions, interfaces, ownership and dependencies.
- `PROGRESS.md` records completed work, test evidence, deviations and open issues across sessions.

Current authorization covers Phase 1 only. Stop after the architecture review and plan, and obtain approval before implementing functionality.

## M1 approval and clarifications

M1 is approved. Implement components and run targeted local validation through M2, then stop for review. M3 requires separate approval.

Approved: one phase decision per iteration, atomic frozen budget and phase state, agent-controlled auto phases in both directions, scheduled decimal floor with all crossing work attributed to its producing iteration, and soft guidance. Report requested split, realized allocation, and overshoot. Read-only evidence gathering is available before and after a decision, including during seeding and between iterations.

The potential toggle is independent of phase mode. V1 counts pinned grow/mutate replacement occurrences and omits unreliable unique-site or changed-atom counts. Compare counts under matching effective parameters, radius, set, site scope, and counting conditions. A truncated count is an observed lower bound, and equal truncation is not equality. Keep selection scientific and agent-controlled. No persistent cache or size-normalized scoring in V1. Choose resource limits with local measurement.

Record every executed potential query in compact bounded operator telemetry, with query ID returned or otherwise exposed, run/session, open iteration/phase when applicable, input identity/SMILES, operation/radius, effective parameters/site scope, database/set identity, result or failure, bounds, elapsed time and timestamp. Report retention or recording gaps explicitly. Keep backend observations distinct from agent interpretation. Store no replacements, redundant transcripts or scientific-state writes for this telemetry.

Use Morgan bits (radius 3, 2048, no chirality). Novelty is a retrospective snapshot metric against eligible seeds and earlier generation groups, with deterministic bounded references and explicit coverage. Subset estimates are upper bounds. Missing comparators yield null.

## M2 approval and M3 scope

M2 implementation `633ec34` and validation `51140a8` were approved. M3
covers local integrated verification, targeted review fixes, soft adaptive
guidance, and operator/experiment documentation. Validate all five
strategy/tool combinations and preserve original behavior and scientific
autonomy. Exercise wider bounded real-database queries, the operator-journal
lifecycle and authorization, both kinds of rollover, restart and budget
attribution. Attempt a small real-provider smoke when local prerequisites allow.
Report scientific efficacy as unestablished. Stop after M3. No HPC jobs or full
optimization campaigns are in scope.
