# Reference audit

Inspected before implementation:

- CReM-opt `database.py`: EasyDock-compatible table creation, rounded RDKit property definitions, canonical isomeric SMILES, seed lineage update, all-row duplicate pool, and successful-generated count.
- CReM-opt `gencrem.py`: pool suspension around docking, EasyDock protonation/select/dock/update sequence, GPU exception, and dynamic CPU formula.
- CReM-opt `molecules.py`: exact Murcko implementation and the separate special ringless key that this specification disallows for final diversity.
- EasyDock 1.3.1 `database.py`, `run_dock.py`, and docking modules: `mols` fields, same-row updates, protonation queue, pose fields, GNINA score parsing/direction, and backend signatures.
- Installed CReM dev `crem.py`, `db.py`, and `mol_context.py`: schema-v2 set columns, `get_replacements`, exact row-ID `filter_func`, deterministic `seed`, `mutate_mol`, `grow_mol`, `link_mols`, `make_cycle`, and `get_mols_from_replacements`.
- Supplied `v2.db`: `PRAGMA user_version=2`, normalized `envs/frags/frags_h/radiusN` schema, H-capped `frags_h.smi`, requested set present for radii 3, 4, and 5, and descriptor columns on `frags`.

Minimal reused behavior is independently implemented in `crem_agent.chemistry`, `crem_agent.schema`, `crem_agent.docking`, and `crem_agent.repository`. No CReM-opt search-policy module is imported.

