from crem_agent.service import _resolve_score_direction
from crem_agent.config import RunConfig
from crem_agent.util import dependency_provenance


def test_prolif_is_installed_from_requested_master_commit():
    source = dependency_provenance(("prolif",))["prolif"]
    assert source["vcs_info"]["requested_revision"] == "master"
    assert len(source["vcs_info"]["commit_id"]) == 40


def test_gnina_default_cnn_direction_is_maximize(tmp_path):
    config = tmp_path / "gnina.yml"
    config.write_text("scoring: default\n")
    run = RunConfig(output_db=tmp_path / "x.db", crem_db=__import__('pathlib').Path(__file__).parents[1] / "v2.db",
                    docking_backend="gnina", docking_config=config)
    assert _resolve_score_direction(run) == "maximize"


def test_gnina_vina_affinity_direction_is_minimize(tmp_path):
    config = tmp_path / "gnina.yml"
    config.write_text("scoring: vina\n")
    run = RunConfig(output_db=tmp_path / "x.db", crem_db=__import__('pathlib').Path(__file__).parents[1] / "v2.db",
                    docking_backend="gnina", docking_config=config)
    assert _resolve_score_direction(run) == "minimize"

