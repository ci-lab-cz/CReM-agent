The provided hydrogenated protein PDB is available read-only at `{{PROTEIN_H_PATH}}` for
custom analysis. Its coordinates are not loaded into provider context automatically; read
or analyze the file only when that supports a stated scientific decision. For typed ProLIF
analysis, call `analyze_interactions` without a `receptor` argument; the service
automatically uses this immutable archived PDB. It is analysis evidence only and cannot
replace the frozen receptor used by authoritative docking.
