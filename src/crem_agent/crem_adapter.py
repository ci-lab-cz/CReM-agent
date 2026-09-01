from __future__ import annotations

import sqlite3
from pathlib import Path

from crem import crem
from crem.db import get_db_info
from rdkit import Chem

from .chemistry import canonical_smiles, mol_from_smiles, properties, select_stereoisomer
from .errors import ChemistryError, ConfigurationError

OPERATIONS = ("mutate", "grow", "link", "make_cycle")


def _quote_identifier(value: str) -> str:
    if not value or not value.replace("_", "").isalnum():
        raise ConfigurationError(f"unsafe SQLite identifier: {value!r}")
    return '"' + value + '"'


class CReMDatabase:
    def __init__(self, path: Path | str, fragment_set: str, radius_min: int = 3, radius_max: int = 5):
        self.path = Path(path).resolve()
        self.fragment_set = fragment_set
        self.radius_min = radius_min
        self.radius_max = radius_max
        self.info = get_db_info(self.path)
        self.validate()

    def validate(self) -> None:
        if self.info["version"] != 2:
            raise ConfigurationError(f"only CReM schema v2 is supported, got {self.info['version']}")
        for radius in range(self.radius_min, self.radius_max + 1):
            table = f"radius{radius}"
            if table not in self.info["radius_tables"]:
                raise ConfigurationError(f"CReM DB has no {table}")
            if self.fragment_set not in self.info["radius_tables"][table]:
                raise ConfigurationError(f"fragment set {self.fragment_set!r} is unavailable in {table}")

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(f"file:{self.path.as_posix()}?mode=ro", uri=True, timeout=90)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        return conn

    def inspect(self) -> dict:
        return {**self.info, "selected_set": self.fragment_set,
                "allowed_radii": list(range(self.radius_min, self.radius_max + 1)),
                "operations": list(OPERATIONS)}

    def seed_fragments(self, *, limit: int = 50, offset: int = 0, min_frequency: int = 1) -> list[dict]:
        """Return valid H-capped molecules belonging to the selected set.

        `frags_h.smi` is CReM v2's supported H-replaced/capped representation; raw
        attachment-point `frags.core_smi` is retained only as provenance.
        """
        if not 1 <= limit <= 500:
            raise ConfigurationError("limit must be between 1 and 500")
        if offset < 0:
            raise ConfigurationError("offset must be non-negative")
        set_col = _quote_identifier(self.fragment_set)
        with self._connect() as conn:
            # A global GROUP BY across the multi-billion-row radius tables takes
            # minutes. Deterministically page eligible rowids from every allowed
            # radius, then union/deduplicate the capped molecules in memory.
            scan = max((offset + limit) * 2, 100)
            while True:
                by_radius = []
                for radius in range(self.radius_min, self.radius_max + 1):
                    by_radius.append([dict(row) for row in conn.execute(
                        f"""SELECT r.rowid AS membership_row_id,{radius} AS membership_radius,
                                   f.core_smi_id AS fragment_id,f.core_smi,h.smi AS capped_smiles,
                                   r.{set_col} AS frequency,f.mw,f.logp,f.rtb,f.tpsa,f.fcsp3
                            FROM radius{radius} r JOIN frags f ON f.core_smi_id=r.core_smi_id
                            JOIN frags_h h ON h.core_smi_h_id=f.core_smi_h_id
                            WHERE r.{set_col}>=? ORDER BY r.rowid LIMIT ?""",
                        (min_frequency, scan),
                    )])
                output = []
                seen = set()
                # Round-robin ordering exposes every radius from the first page and
                # remains stable when a later page requires a deeper scan.
                for position in range(max((len(rows) for rows in by_radius), default=0)):
                    for rows in by_radius:
                        if position >= len(rows):
                            continue
                        row = rows[position]
                        try:
                            smi = canonical_smiles(row["capped_smiles"])
                            props = properties(smi)
                        except ChemistryError:
                            continue
                        if smi in seen:
                            continue
                        seen.add(smi)
                        output.append({**row, "capped_smiles": smi, "properties": props.to_dict()})
                        if len(output) == offset + limit:
                            return output[offset:offset + limit]
                if all(len(rows) < scan for rows in by_radius):
                    return output[offset:offset + limit]
                scan *= 2

    def inspect_fragment(self, fragment_id: int, radius: int | None = None) -> dict:
        radii = [radius] if radius is not None else list(range(self.radius_min, self.radius_max + 1))
        for r in radii:
            self._validate_radius(r)
        set_col = _quote_identifier(self.fragment_set)
        with self._connect() as conn:
            frag = conn.execute(
                """SELECT f.*,h.smi AS capped_smiles FROM frags f LEFT JOIN frags_h h
                   ON h.core_smi_h_id=f.core_smi_h_id WHERE f.core_smi_id=?""", (fragment_id,)
            ).fetchone()
            if frag is None:
                raise ConfigurationError(f"unknown fragment ID: {fragment_id}")
            memberships = {}
            for r in radii:
                membership_rows = [dict(x) for x in conn.execute(
                    f"""SELECT x.rowid AS row_id,e.env,x.core_num_atoms,x.dist2,x.{set_col} AS frequency
                        FROM radius{r} x JOIN envs e ON e.env_id=x.env_id
                        WHERE x.core_smi_id=? AND x.{set_col}>0 ORDER BY x.rowid LIMIT 101""", (fragment_id,)
                )]
                memberships[str(r)] = membership_rows[:100]
                memberships[f"{r}_truncated"] = len(membership_rows) > 100
                memberships[f"{r}_returned"] = min(len(membership_rows), 100)
            return {**dict(frag), "selected_set": self.fragment_set, "memberships": memberships}

    def inspect_atoms(self, smiles: str) -> dict:
        """Expose stable molecular topology so the agent can propose CReM atom sets."""
        mol = mol_from_smiles(smiles)
        atoms = []
        for atom in mol.GetAtoms():
            atoms.append({
                "atom_id": atom.GetIdx(), "element": atom.GetSymbol(), "atomic_number": atom.GetAtomicNum(),
                "formal_charge": atom.GetFormalCharge(), "aromatic": atom.GetIsAromatic(),
                "in_ring": atom.IsInRing(), "degree": atom.GetDegree(), "total_hydrogens": atom.GetTotalNumHs(),
                "neighbors": sorted(x.GetIdx() for x in atom.GetNeighbors()),
            })
        bonds = [{"begin_atom_id": bond.GetBeginAtomIdx(), "end_atom_id": bond.GetEndAtomIdx(),
                  "order": str(bond.GetBondType()), "aromatic": bond.GetIsAromatic(),
                  "in_ring": bond.IsInRing()} for bond in mol.GetBonds()]
        return {"input_smiles": smiles, "canonical_smiles": canonical_smiles(mol),
                "atom_id_basis": "parsed input_smiles; reuse that exact SMILES with these atom IDs",
                "atoms": atoms, "bonds": bonds}

    def compatible_fragments(
        self,
        *,
        operation: str,
        smiles: str,
        radius: int,
        second_smiles: str | None = None,
        replace_ids: list[int] | None = None,
        replace_ids_2: list[int] | None = None,
        parameters: dict | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict:
        self._validate_operation(operation, radius, second_smiles)
        self._require_agent_site(operation, replace_ids, replace_ids_2)
        if not 1 <= limit <= 500 or offset < 0:
            raise ConfigurationError("limit must be 1..500 and offset must be non-negative")
        compatible: set[int] = set()

        def collect(row_ids, cursor, query_radius):
            compatible.update(int(x) for x in row_ids)
            return []

        generator = self._generate(
            operation=operation, smiles=smiles, second_smiles=second_smiles, radius=radius,
            replace_ids=replace_ids, replace_ids_2=replace_ids_2, parameters=parameters or {}, filter_func=collect,
        )
        list(generator)  # callback collects CReM-authorized rows; no products are constructed.
        selected = sorted(compatible)[offset:offset + limit]
        records = self._radius_records(radius, selected)
        return {"total_compatible": len(compatible), "offset": offset, "limit": limit, "fragments": records}

    def apply(
        self,
        *,
        operation: str,
        smiles: str,
        radius: int,
        fragment_row_id: int,
        second_smiles: str | None = None,
        replace_ids: list[int] | None = None,
        replace_ids_2: list[int] | None = None,
        protected_ids: list[int] | None = None,
        protected_ids_2: list[int] | None = None,
        parameters: dict | None = None,
        max_products: int = 100,
        offset: int = 0,
    ) -> dict:
        self._validate_operation(operation, radius, second_smiles)
        self._require_agent_site(operation, replace_ids, replace_ids_2)
        if not 1 <= max_products <= 1000 or offset < 0:
            raise ConfigurationError("max_products must be 1..1000 and offset must be non-negative")
        record = self._radius_records(radius, [fragment_row_id])
        if not record:
            raise ConfigurationError(f"fragment row {fragment_row_id} is not a member of {self.fragment_set} at radius {radius}")

        def exact(row_ids, cursor, query_radius):
            return [fragment_row_id] if fragment_row_id in row_ids else []

        output = []
        examined = 0
        truncated = False
        for item in self._generate(
            operation=operation, smiles=smiles, second_smiles=second_smiles, radius=radius,
            replace_ids=replace_ids, replace_ids_2=replace_ids_2, protected_ids=protected_ids,
            protected_ids_2=protected_ids_2, parameters=parameters or {}, filter_func=exact,
        ):
            # return_rxn + return_rxn_freq makes every CReM operation yield [smi, rxn, freq].
            product, reaction, frequency = item
            if examined < offset:
                examined += 1
                continue
            if len(output) == max_products:
                truncated = True
                break
            examined += 1
            output.append({
                "product_smiles": canonical_smiles(product), "reaction": reaction, "frequency": frequency,
                "fragment_row_id": fragment_row_id, "fragment_id": record[0]["fragment_id"],
                "fragment_smiles": record[0]["fragment_smiles"], "radius": radius, "operation": operation,
            })
        if not output and examined == 0:
            raise ChemistryError("selected fragment is not compatible with the requested CReM operation/site")
        return {"products": output, "offset": offset, "limit": max_products, "returned": len(output),
                "truncated": truncated, "next_offset": offset + len(output) if truncated else None}

    def apply_path(self, initial_smiles: str, steps: list[dict], source_smiles: dict[str, str] | None = None) -> list[dict]:
        current = canonical_smiles(initial_smiles)
        seen = {current}
        path = []
        for index, raw in enumerate(steps, 1):
            step = dict(raw)
            second = step.get("second_smiles")
            if second is None and step.get("second_source_id"):
                if not source_smiles or step["second_source_id"] not in source_smiles:
                    raise ConfigurationError(f"missing second source molecule for path step {index}")
                second = source_smiles[step["second_source_id"]]
            result = self.apply(
                operation=step["operation"], smiles=current, second_smiles=second, radius=int(step["radius"]),
                fragment_row_id=int(step["fragment_row_id"]), replace_ids=step.get("replace_ids"),
                replace_ids_2=step.get("replace_ids_2"), protected_ids=step.get("protected_ids"),
                protected_ids_2=step.get("protected_ids_2"), parameters=step.get("parameters"),
                max_products=int(step.get("max_products", 100)), offset=int(step.get("product_offset", 0)),
            )
            products = result["products"]
            multiple_possible = len(products) > 1 or result["truncated"] or result["offset"] > 0
            if multiple_possible and "product_index" not in step:
                raise ConfigurationError(f"path step {index} returned multiple products; agent must specify product_index")
            choice = int(step.get("product_index", 0))
            if choice < 0 or choice >= len(products):
                raise ConfigurationError(f"product_index {choice} is invalid at path step {index}")
            selected = dict(products[choice])
            crem_product = selected["product_smiles"]
            current = select_stereoisomer(crem_product, step.get("stereoisomer_smiles"))
            selected["crem_product_smiles"] = crem_product
            selected["product_smiles"] = current
            mol_from_smiles(current)  # intermediates must be chemically valid, but need not pass hard limits.
            if current in seen:
                raise ChemistryError(f"transient path cycle detected at step {index}")
            seen.add(current)
            path.append({**step, **selected, "enumerated_products": len(products),
                         "products_truncated": result["truncated"], "product_offset": result["offset"],
                         "site": {"replace_ids": step.get("replace_ids"), "replace_ids_2": step.get("replace_ids_2")}})
        return path

    def _radius_records(self, radius: int, row_ids: list[int]) -> list[dict]:
        if not row_ids:
            return []
        set_col = _quote_identifier(self.fragment_set)
        placeholders = ",".join("?" for _ in row_ids)
        with self._connect() as conn:
            rows = conn.execute(
                f"""SELECT r.rowid AS fragment_row_id,r.core_smi_id AS fragment_id,f.core_smi AS fragment_smiles,
                           h.smi AS capped_smiles,e.env,r.core_num_atoms,r.dist2,r.{set_col} AS frequency,
                           f.mw,f.logp,f.rtb,f.tpsa,f.fcsp3
                    FROM radius{radius} r JOIN envs e ON e.env_id=r.env_id
                    JOIN frags f ON f.core_smi_id=r.core_smi_id LEFT JOIN frags_h h ON h.core_smi_h_id=f.core_smi_h_id
                    WHERE r.rowid IN ({placeholders}) AND r.{set_col}>0 ORDER BY r.rowid""", row_ids
            )
            return [dict(x) for x in rows]

    def _generate(self, *, operation: str, smiles: str, radius: int, second_smiles: str | None,
                  replace_ids, replace_ids_2, protected_ids=None, protected_ids_2=None, parameters: dict, filter_func):
        controlled = {
            "db_name", "radius", "set_names", "ncores", "filter_func", "sample_func", "seed",
            "return_rxn", "return_rxn_freq", "return_mol", "replace_ids", "replace_ids_1",
            "replace_ids_2", "protected_ids", "protected_ids_1", "protected_ids_2",
            "max_replacements",
        }
        forbidden = sorted(controlled.intersection(parameters))
        if forbidden:
            raise ConfigurationError(f"CReM parameters cannot override deterministic controls: {forbidden}")
        mol = mol_from_smiles(smiles)
        parameters = dict(parameters)
        min_freq = parameters.pop("min_freq", 0)
        common = dict(db_name=str(self.path), radius=radius, min_freq=min_freq, set_names=self.fragment_set,
                      return_rxn=True, return_rxn_freq=True, ncores=1, seed=0xF00D,
                      filter_func=filter_func, **parameters)
        if operation == "mutate":
            return crem.mutate_mol(mol, replace_ids=replace_ids, protected_ids=protected_ids, **common)
        if operation == "grow":
            return crem.grow_mol(mol, replace_ids=replace_ids, protected_ids=protected_ids, **common)
        if operation == "link":
            return crem.link_mols(mol, mol_from_smiles(second_smiles), replace_ids_1=replace_ids,
                                  replace_ids_2=replace_ids_2, protected_ids_1=protected_ids,
                                  protected_ids_2=protected_ids_2, **common)
        return crem.make_cycle(mol, replace_ids=replace_ids, protected_ids=protected_ids, **common)

    def _validate_radius(self, radius: int) -> None:
        if not self.radius_min <= radius <= self.radius_max:
            raise ConfigurationError(f"radius must be in {self.radius_min}..{self.radius_max}; no fallback is performed")

    def _validate_operation(self, operation: str, radius: int, second_smiles: str | None) -> None:
        self._validate_radius(radius)
        if operation not in OPERATIONS:
            raise ConfigurationError(f"operation must be one of {OPERATIONS}")
        if operation == "link" and not second_smiles:
            raise ConfigurationError("link requires second_smiles")
        if operation != "link" and second_smiles is not None:
            raise ConfigurationError(f"{operation} does not accept second_smiles")

    @staticmethod
    def _require_agent_site(operation: str, replace_ids, replace_ids_2) -> None:
        if not replace_ids:
            raise ConfigurationError(f"{operation} requires explicit agent-selected replace_ids")
        if operation == "link" and not replace_ids_2:
            raise ConfigurationError("link requires explicit agent-selected replace_ids_2")
