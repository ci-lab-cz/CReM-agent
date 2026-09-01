from crem_agent.schema import connect


def test_easydock_auxiliary_tables_exist(run_db):
    with connect(run_db, readonly=True) as conn:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"setup", "variables", "plif_names", "plif_res"}.issubset(tables)
        assert conn.execute(
            "SELECT value FROM variables WHERE module='database' AND name='raw_format'"
        ).fetchone()[0] == "pdbqt"


def test_standalone_mols_schema_does_not_add_unrequested_crem_opt_extension_columns(run_db):
    not_part_of_this_schema = {
        "rmsd", "plif_sim", "tanimoto", "protected_user_canon_ids", "protected_fragment",
        "protected_contrib_canon_ids", "protected_contrib_ele", "pdbqt_contribution",
        "mol_atom_contribution_map", "mol_fitness", "dead_end",
    }
    with connect(run_db, readonly=True) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(mols)")}
    assert columns.isdisjoint(not_part_of_this_schema)
