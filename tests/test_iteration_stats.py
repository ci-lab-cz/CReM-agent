import pytest

from crem_agent.errors import ConfigurationError
from crem_agent.schema import connect
from crem_agent.service import AgentService
from conftest import add_seed


def test_iteration_statistics_are_incremental_and_validated(run_db, repo):
    add_seed(repo); repo.start_iteration()
    service = AgentService(run_db)
    service.add_iteration_statistics(1, number_generated_candidates=5, number_transformation_steps=2,
                                     number_chemically_valid=4)
    service.add_iteration_statistics(1, number_generated_candidates=2)
    with connect(run_db, readonly=True) as conn:
        row = conn.execute("SELECT * FROM agent_iterations WHERE iteration_id=1").fetchone()
    assert (row["number_generated_candidates"], row["number_transformation_steps"],
            row["number_chemically_valid"], row["number_physchem_failed"], row["duplicate_count"]) == (7, 2, 4, 0, 0)
    with pytest.raises(ConfigurationError):
        service.add_iteration_statistics(1, number_generated=-1)
    with pytest.raises(ConfigurationError):
        service.add_iteration_statistics(1, duplicate_count=1)
    with pytest.raises(ConfigurationError):
        service.add_iteration_statistics(1, number_physchem_failed=1)


def test_record_rejection_is_idempotent_and_authoritative(run_db, repo):
    add_seed(repo); repo.start_iteration()
    first = repo.record_rejection(1, "DUPLICATE", {}, smiles="CCC", event_key="attempt-1")
    repeated = repo.record_rejection(1, "DUPLICATE", {}, smiles="CCC", event_key="attempt-1")
    repo.record_rejection(1, "PHYSICOCHEM_FILTER", {}, smiles="CCCC", event_key="attempt-2")
    with connect(run_db, readonly=True) as conn:
        row = conn.execute("SELECT duplicate_count,number_physchem_failed FROM agent_iterations WHERE iteration_id=1").fetchone()
        events = conn.execute("SELECT COUNT(*) FROM agent_rejections").fetchone()[0]
    assert first == repeated
    assert tuple(row) == (1, 1)
    assert events == 2
