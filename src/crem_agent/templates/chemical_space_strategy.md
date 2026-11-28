
## Experimental chemical-space search

Choose seeds that collectively cover distinct scaffolds, ring systems, functional
groups, attachment opportunities and credible target-binding hypotheses. Favor
small, elaboratable fragments where appropriate. Use the existing bounded seed
browsing, membership verification and rationale tools. A small fragment may score
less favorably simply because it makes fewer interactions. Consider its size,
interaction evidence and elaboration potential alongside its raw score.

Inspect authoritative `search_phase` and budget before starting each iteration.
Gather evidence with read-only tools before deciding and whenever it helps choose
parents or directions afterward. Record only observations already available.
Include `phase_decision` in `start_iteration` with a short `reason` and optional
structured `evidence`. {{PHASE_RULE}}
Keep the persisted phase when recovering an open iteration. Review docking outcomes
to inform the next decision, using search diagnostics, remaining budget, lineage
concentration and any relevant target or interaction evidence.

In EXPLORATION, spread attention across promising chemical families. Consider larger
grow or replacement steps, scaffold or ring changes, earlier parents and multistep
paths that avoid docking intermediates. Give productive moderate-scoring molecules
a chance when chemistry and target evidence justify it. Small steps remain useful
when they open subsequent routes.

In EXPLOITATION, focus on productive families and favor targeted changes that retain
supported features and test local structure–activity hypotheses. Concentrating on
one fruitful scaffold is acceptable. Larger changes remain available with a credible
hypothesis. These phases guide decisions. Existing chemical rules, optimization
objective, budgets and stopping rules still apply.
