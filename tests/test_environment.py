import json

from crem_agent.service import AgentService
from crem_agent.schema import connect


def test_environment_snapshot_is_immutable_and_has_vcs_provenance(run_db):
    service = AgentService(run_db)
    result = service.record_environment_snapshot("Added analysis package for a stated hypothesis")
    with connect(run_db, readonly=True) as conn:
        row = conn.execute(
            "SELECT * FROM agent_environment_snapshots WHERE environment_snapshot_id=?",
            (result["environment_snapshot_id"],),
        ).fetchone()
    packages = json.loads(row["packages_json"])
    prolif = next(item for item in packages if item["name"].lower() == "prolif")
    assert prolif["direct_url"]["vcs_info"]["requested_revision"] == "master"
    assert row["environment_kind"] == "SERVICE"
    assert json.loads(row["provenance_json"])["authoritative_scope"] == "deterministic_service"
    assert result["compatibility_alias"] == "record_service_environment_snapshot"


def test_analysis_environment_is_agent_submitted_provenance(run_db):
    service = AgentService(run_db)
    result = service.record_analysis_environment(
        rationale="Analysis environment used for clustering",
        packages=[{"name": "scikit-learn", "version": "1.7.0"}],
        provenance={"lockfile_sha256": "a" * 64, "captured_by": "search-agent"},
    )
    with connect(run_db, readonly=True) as conn:
        row = conn.execute(
            "SELECT * FROM agent_environment_snapshots WHERE environment_snapshot_id=?",
            (result["environment_snapshot_id"],),
        ).fetchone()
    assert row["environment_kind"] == "ANALYSIS"
    assert json.loads(row["packages_json"])[0]["name"] == "scikit-learn"
    assert json.loads(row["provenance_json"])["captured_by"] == "search-agent"
