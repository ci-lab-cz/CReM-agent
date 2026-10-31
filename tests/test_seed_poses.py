import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
from rdkit import Chem
from rdkit.Chem import AllChem

from crem_agent.cli import build_parser, main
from crem_agent.cli_config import parse_run_args
from crem_agent.config import RunConfig
from crem_agent.errors import ConfigurationError
from crem_agent.schema import connect
from crem_agent.service import AgentService, initialize_run


def write_seeds(tmp_path, scores, *, suffix=".sdf", smiles=None, is3d=True):
    path = tmp_path / ("seeds" + suffix)
    blocks = []
    with Chem.SDWriter(str(path)) as writer:
        for index, score in enumerate(scores):
            mol = Chem.AddHs(Chem.MolFromSmiles(smiles or ["CCO", "CCC", "CCN"][index]))
            assert AllChem.EmbedMolecule(mol, randomSeed=42) == 0
            if not is3d:
                AllChem.Compute2DCoords(mol)
            if score is not None:
                mol.SetProp("docking_score", str(score))
            writer.write(mol)
            blocks.append(Chem.MolToMolBlock(mol))
    return path, blocks


def seed_service(run_db, *, no_redock=True, n_seeds=2):
    with connect(run_db) as conn:
        conn.execute("UPDATE run_metadata SET config_json=?,n_seeds=?",
                     (json.dumps({"no_redock": no_redock}), n_seeds))
    return AgentService(run_db)


def test_supplied_seed_scores_and_coordinates_are_reused(run_db, tmp_path, monkeypatch):
    path, blocks = write_seeds(tmp_path, [-7.2, -8.1])
    service = seed_service(run_db)
    assert service.add_user_seeds(path) == ["seed-01", "seed-02"]
    monkeypatch.setattr(service, "_real_docking_adapter", lambda: pytest.fail("must not dock"))
    monkeypatch.setattr(service, "_verify_docking_protocol", lambda: pytest.fail("no docking needed"))
    assert service.dock_seeds()["already_complete"] is True
    with connect(run_db, readonly=True) as conn:
        rows = conn.execute("SELECT docking_status,docking_score,mol_block,pose_available FROM mols ORDER BY id").fetchall()
        assert [(r[0], r[1], r[3]) for r in rows] == [("SUCCESS", -7.2, 1), ("SUCCESS", -8.1, 1)]
        assert [r[2] for r in rows] == blocks
        metrics = [json.loads(r[0]) for r in conn.execute("SELECT metrics_json FROM agent_seed_selection ORDER BY mol_id")]
        assert all(m["score_source"] == "SDF_docking_score" for m in metrics)
    assert service.repo.budget_status()["successful_generated_dockings"] == 0
    assert service.repo.budget_status()["remaining"] == 3


@pytest.mark.parametrize("score", [None, "", "  ", "nan", "inf", "-inf", "bad"])
def test_missing_or_invalid_score_rejects_entire_seed_batch(run_db, tmp_path, score):
    path, _ = write_seeds(tmp_path, [-7.2, score])
    service = seed_service(run_db)
    with pytest.raises(ConfigurationError, match="docking_score.*input record 2"):
        service.add_user_seeds(path)
    assert service._seed_count() == 0


@pytest.mark.parametrize("is3d,smiles", [(False, None), (True, "FC=CF")])
def test_invalid_seed_geometry_or_stereo_fails_before_insertion(run_db, tmp_path, is3d, smiles):
    path, _ = write_seeds(tmp_path, [-5], is3d=is3d, smiles=smiles)
    service = seed_service(run_db)
    with pytest.raises(ConfigurationError):
        service.add_user_seeds(path)
    assert service._seed_count() == 0


@pytest.mark.parametrize("score", [-8.2, None])
def test_regular_seed_import_still_requires_docking(run_db, tmp_path, score):
    path, _ = write_seeds(tmp_path, [score])
    service = seed_service(run_db, no_redock=False)
    service.add_user_seeds(path)
    with connect(run_db, readonly=True) as conn:
        assert tuple(conn.execute("SELECT docking_status,docking_score,mol_block FROM mols").fetchone()) == ("PENDING", None, None)


def test_no_redock_rejects_smiles_and_corrupt_sdf(run_db, tmp_path):
    service = seed_service(run_db)
    for suffix, text in ((".smi", "CCO"), (".sdf", "broken\n$$$$\n")):
        path = tmp_path / ("bad" + suffix)
        path.write_text(text)
        with pytest.raises(ConfigurationError):
            service.add_user_seeds(path)
    assert service._seed_count() == 0


@pytest.mark.parametrize("flag", ["--no-redock", "--no_redock"])
def test_no_redock_cli_and_yaml(tmp_path, monkeypatch, flag):
    settings = tmp_path / "run.yml"
    settings.write_text("run: test\nworkspace_root: scratch\nstate_root: state\ncrem_db: v2.db\nmodel: sonnet\nno_redock: true\ninput_seeds: poses.sdf\n")
    args = parse_run_args(build_parser(), ["isolated-run", "--config", str(settings)])
    assert args.no_redock is True and args.input_seeds == tmp_path / "poses.sdf"
    captured = []
    monkeypatch.setattr("crem_agent.cli._run_isolated", lambda config: captured.append(config) or {})
    assert main(["isolated-run", "--config", str(settings)]) == 0
    assert captured[0].run_config.no_redock is True
    assert captured[0].input_seeds == tmp_path / "poses.sdf"
    args = build_parser().parse_args(["initialize_run", "--output", "run.sqlite", "--crem-db", "v2.db", flag, "--n-seeds", "2"])
    assert args.no_redock is True and args.n_seeds == 2


def test_no_redock_initialization_and_resume_policy(tmp_path, monkeypatch):
    path, blocks = write_seeds(tmp_path, [-7.2, -8.1])
    crem = tmp_path / "crem.db"
    crem.write_bytes(b"fixture")
    monkeypatch.setattr("crem_agent.service.CReMDatabase", lambda *args, **kwargs:
                        SimpleNamespace(info={"version": 2}, fragment_set="chembl33_sa25_noalerts"))
    config = RunConfig(output_db=tmp_path / "new.sqlite", crem_db=crem, no_redock=True, n_seeds=2)
    result = initialize_run(config, path)
    assert result["seeds"] == 2
    service = AgentService.resume(config.output_db, expected=config)
    assert not service.repo.pending(0)
    with connect(config.output_db, readonly=True) as conn:
        assert [r[0] for r in conn.execute("SELECT mol_block FROM mols ORDER BY id")] == blocks
    with pytest.raises(ConfigurationError, match="no_redock"):
        AgentService.resume(config.output_db, expected=replace(config, no_redock=False))
    with pytest.raises(ConfigurationError, match="n_seeds"):
        AgentService.resume(config.output_db, expected=replace(config, n_seeds=3))


@pytest.mark.parametrize("scores", [None, [-7.2, None], [-7.2, ""]])
def test_no_redock_invalid_input_does_not_publish_run(tmp_path, monkeypatch, scores):
    crem = tmp_path / "crem.db"
    crem.write_bytes(b"fixture")
    monkeypatch.setattr("crem_agent.service.CReMDatabase", lambda *args, **kwargs:
                        SimpleNamespace(info={"version": 2}))
    output = tmp_path / "new.sqlite"
    path = write_seeds(tmp_path, scores)[0] if scores is not None else None
    with pytest.raises(ConfigurationError, match="requires.*(?:input seeds|docking_score)"):
        initialize_run(RunConfig(output_db=output, crem_db=crem, no_redock=True), path)
    assert not output.exists()
    assert not list(tmp_path.glob(".new.sqlite.init-*"))


@pytest.mark.parametrize("backend", ["qvina", "vina", "gnina", "generic", "server"])
def test_supplied_scores_are_backend_independent(run_db, tmp_path, backend):
    seed_service(run_db)
    with connect(run_db) as conn:
        conn.execute("UPDATE run_metadata SET docking_backend=?", (backend,))
    service = AgentService(run_db)
    path, _ = write_seeds(tmp_path, [0])
    assert service.add_user_seeds(path) == ["seed-01"]
    with connect(run_db, readonly=True) as conn:
        assert tuple(conn.execute("SELECT docking_status,docking_score FROM mols").fetchone()) == ("SUCCESS", 0.0)


def test_partial_supplied_seeds_leave_remaining_seeds_for_normal_docking(run_db, tmp_path):
    from conftest import add_seed
    path, blocks = write_seeds(tmp_path, [-7.2])
    service = seed_service(run_db)
    service.add_user_seeds(path)
    add_seed(service.repo, mol_id="seed-02", smiles="CCN", score=None)
    assert service.dock_seeds(fake=True)["successful"] == 1
    with connect(run_db, readonly=True) as conn:
        assert tuple(conn.execute("SELECT docking_score,mol_block FROM mols WHERE id='seed-01'").fetchone()) == (-7.2, blocks[0])


@pytest.mark.parametrize("count", [2, 3, 10])
def test_incomplete_seed_error_uses_configured_count(run_db, count):
    from crem_agent.errors import StateError
    service = seed_service(run_db, n_seeds=count)
    with pytest.raises(StateError, match=f"all {count} seeds must be selected"):
        service.start_iteration()
