from pathlib import Path
import hashlib

import pytest

from crem_agent.chemistry import properties
from crem_agent.repository import RunRepository
from crem_agent.schema import connect, migrate
from crem_agent.util import canonical_json, file_identity, utcnow


@pytest.fixture
def run_db(tmp_path):
    path = tmp_path / "run.db"
    migrate(path, utcnow())
    crem_db = (Path(__file__).parents[1] / "v2.db").resolve()
    with connect(path) as conn:
        conn.execute(
            """INSERT INTO run_metadata(id,run_start,tool_git_commit,crem_git_commit,crem_version,crem_db_path,
               crem_db_identity_json,crem_db_schema,crem_set,docking_backend,agent_environment_json,dependency_versions_json,
               random_seed,property_limits_json,radius_min,radius_max,n_seeds,max_successful_dockings,max_dock_batch,
               top_n,min_top_scaffolds,max_ringless_fraction,store_shortlist,ncpu,config_json,session_rollover_every)
               VALUES(1,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (utcnow(), "tool", "bd6d83a3b", "0.3.2.dev20+gbd6d83a3b", str(crem_db),
             canonical_json(file_identity(crem_db)), 2,
             "chembl33_sa25_noalerts", "qvina", "{}", "{}", 42,
             canonical_json({"mw": 450, "rtb": 5, "logp": 4, "tpsa": 120}), 3, 5, 10, 3, 2, 100, 50,
             0.10, 50, 8, canonical_json({"docking_config": None}), 1),
        )
    return path


@pytest.fixture
def repo(run_db):
    return RunRepository(run_db)


def add_seed(repo, mol_id="seed-01", smiles="CCO", score=-5.0):
    repo.insert_seed(mol_id=mol_id, smiles=smiles, props=properties(smiles), rank=int(mol_id[-2:]),
                     provenance="USER_INPUT", rationale="fixture", metrics={})
    if score is not None:
        repo.set_docking_result(mol_id, {"docking_score": score, "mol_block": "pose"})
    return mol_id


def issue_candidate_token(repo, *, parent, source_mol_ids, path, final_smiles, iteration=1):
    with connect(repo.path) as conn:
        ordinal = conn.execute("SELECT COUNT(*) FROM agent_candidate_tokens").fetchone()[0]
        payload = canonical_json({"parent": parent, "sources": source_mol_ids, "path": path,
                                  "final_smiles": final_smiles, "fixture_ordinal": ordinal})
        token = hashlib.sha256(payload.encode()).hexdigest()
        conn.execute(
            """INSERT INTO agent_candidate_tokens(token,iteration_id,primary_parent_mol_id,source_mol_ids_json,
               requested_steps_json,replayed_path_json,candidate_smiles,created_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (token, iteration, parent, canonical_json(source_mol_ids), canonical_json(path), canonical_json(path),
             final_smiles, utcnow()),
        )
    return token


def add_candidate(repo, iteration, smiles, parent="seed-01", hypothesis_id=None):
    path = [{"operation": "grow", "radius": 3, "fragment_id": 1, "fragment_smiles": "C[*:1]",
             "frequency": 1, "parameters": {}, "product_smiles": smiles}]
    source_mol_ids = [parent]
    token = issue_candidate_token(repo, parent=parent, source_mol_ids=source_mol_ids,
                                  path=path, final_smiles=smiles)
    return repo._insert_candidate_action(
        iteration=iteration, hypothesis_id=hypothesis_id, primary_parent_id=parent, source_mol_ids=source_mol_ids,
        final_smiles=smiles, path=path, rationale="fixture", expected_effect="test",
        deterministic_seed=iteration, candidate_token=token,
    )
