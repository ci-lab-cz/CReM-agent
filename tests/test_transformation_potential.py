import json
import multiprocessing
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from crem_agent import crem_adapter
from crem_agent.crem_adapter import CReMDatabase, _compatible_query_worker, crem
from crem_agent.errors import ChemistryError, ConfigurationError


@pytest.fixture
def potential_db(tmp_path):
    path = tmp_path / "potential ?#.db"
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            PRAGMA user_version=2;
            CREATE TABLE frags_h(core_smi_h_id INTEGER PRIMARY KEY, smi TEXT);
            CREATE TABLE frags(core_smi_id INTEGER PRIMARY KEY, core_smi TEXT,
                core_smi_h_id INTEGER, mw REAL, logp REAL, rtb INTEGER,
                tpsa REAL, fcsp3 REAL);
            CREATE TABLE envs(env_id INTEGER PRIMARY KEY, env TEXT);
            INSERT INTO frags_h VALUES(1,'C'),(2,'CC'),(3,'CO');
            INSERT INTO frags VALUES(1,'C[*:1]',1,16,0,0,0,1),
                (2,'CC[*:1]',2,30,0,0,0,1),(3,'O[*:1]',3,32,0,0,20,0);
            INSERT INTO envs VALUES(1,'O-C-C-[*:1]'),(2,'C-C-O-[*:1]'),
                (3,'O-C-[*:1]'),(4,'C-C-[*:1]'),(5,'O-C-[*:1]');
            CREATE TABLE radius3(env_id INTEGER, core_smi_id INTEGER,
                core_num_atoms INTEGER, dist2 INTEGER, test_set INTEGER, other_set INTEGER);
            INSERT INTO radius3 VALUES(1,1,1,0,3,0),(2,1,1,0,4,0),(2,2,2,0,8,0),
                (3,1,1,0,10,0),(3,3,1,0,6,0),(4,3,1,0,0,10);
            CREATE TABLE radius4 AS SELECT * FROM radius3 WHERE 0;
        """)
    return path


def test_grow_counts_occurrences_exactly_and_honors_sites_parameters_and_radius(potential_db):
    db = CReMDatabase(potential_db, "test_set", 3, 4)
    result = db.transformation_potential("grow", "CCO", 3)
    assert result["occurrence_count"] == 3  # methyl in two contexts, ethyl in one
    assert result["complete"] and not result["truncated"]
    assert result["heavy_atoms"] == 3
    assert result["limits"]["memory_limit_enforced"]
    assert db.transformation_potential("grow", "CCO", 3, replace_ids=[0])["occurrence_count"] == 1
    assert db.transformation_potential("grow", "CCO", 3, replace_ids=[2])["occurrence_count"] == 2
    assert db.transformation_potential("grow", "CCO", 4)["occurrence_count"] == 0
    assert db.transformation_potential("grow", "CCO", 3, parameters={
        "min_freq": 4, "mw": {"range": [15, 18]},
    })["occurrence_count"] == 1


def test_mutate_excludes_equal_source_core_and_other_set(potential_db):
    db = CReMDatabase(potential_db, "test_set", 3, 4)
    result = db.transformation_potential("mutate", "CCO", 3,
        parameters={"min_size": 1, "max_size": 1, "min_inc": 0, "max_inc": 0})
    assert result["complete"] and result["occurrence_count"] == 1
    assert result["effective_parameters"]["replace_cycles"] == "partial_exo"
    assert not result["geometry_filter_applied"]
    assert result["occurrence_count"] != db.compatible_fragments(
        operation="mutate", smiles="CCO", radius=3, replace_ids=[0],
        parameters={"min_size": 1, "max_size": 1, "min_inc": 0, "max_inc": 0},
    )["total_compatible"]


def test_exact_cap_and_truncation_without_assembly(potential_db, monkeypatch):
    db = CReMDatabase(potential_db, "test_set", 3, 4)
    def unexpected(*args, **kwargs):
        pytest.fail("a count must not assemble products")
    monkeypatch.setattr(crem, "mutate_mol", unexpected)
    monkeypatch.setattr(crem, "grow_mol", unexpected)
    monkeypatch.setattr(crem, "get_mols_from_replacements", unexpected)
    opts = dict(operation="grow", smiles="CCO", radius=3, replace_ids=None,
                effective=db._potential_parameters("grow", None))
    assert db._count_transformation_potential(**opts, cap=3)["complete"]
    limited = db._count_transformation_potential(**opts, cap=2)
    assert limited["status"] == "truncated"
    assert limited["occurrence_count"] == 2 and not limited["complete"]


@pytest.mark.parametrize("options, error", [
    ({"operation": "link"}, ConfigurationError),
    ({"radius": True}, ConfigurationError),
    ({"replace_ids": [True]}, ConfigurationError),
    ({"replace_ids": [0, 0]}, ConfigurationError),
    ({"replace_ids": [99]}, ConfigurationError),
    ({"smiles": "not a molecule"}, ChemistryError),
    ({"parameters": {"return_frag_smi_only": True}}, ConfigurationError),
    ({"parameters": {"min_atoms": 1}}, ConfigurationError),
])
def test_invalid_and_fixed_options(potential_db, options, error):
    db = CReMDatabase(potential_db, "test_set", 3, 4,
                     fixed_parameters={"grow": {"min_atoms": 2}})
    with pytest.raises(error):
        db.transformation_potential(**({"operation": "grow", "smiles": "CCO", "radius": 3} | options))


def test_concurrent_immutable_counts_and_deadline(potential_db):
    db = CReMDatabase(potential_db, "test_set", 3, 4)
    before = potential_db.stat()
    with sqlite3.connect(potential_db) as writer:
        writer.execute("BEGIN EXCLUSIVE")
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(lambda _: db.transformation_potential("grow", "CCO", 3), range(3)))
        writer.rollback()
    assert [r["occurrence_count"] for r in results] == [3, 3, 3]
    after = potential_db.stat()
    assert (before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns)
    assert not Path(str(potential_db) + "-journal").exists()
    urgent = CReMDatabase(potential_db, "test_set", 3, 4, compatible_query_timeout_seconds=0.001)
    result = urgent.transformation_potential("grow", "CCO", 3)
    assert result["status"] == "timeout" and result["occurrence_count"] is None
    assert not result["complete"]


def test_worker_reports_a_memory_limit_without_fabricating_a_count(potential_db, monkeypatch):
    import multiprocessing

    def out_of_memory(self, **kwargs):
        raise MemoryError
    monkeypatch.setattr(CReMDatabase, "_count_transformation_potential", out_of_memory)
    monkeypatch.setattr("crem_agent.crem_adapter._set_address_space_limit", lambda _: True)
    receive, send = multiprocessing.Pipe(duplex=False)
    try:
        _compatible_query_worker(send, {
            "path": str(potential_db), "fragment_set": "test_set", "radius_min": 3, "radius_max": 4,
            "memory_mb": 1024, "timeout_seconds": 1, "potential": {},
        })
        assert receive.recv() == {"kind": "limited", "termination_reason": "memory_limit"}
    finally:
        receive.close()
        send.close()


@pytest.fixture
def potential_process(monkeypatch):
    """Control process exit, signals and pipe messages without OS timing races."""
    attempts = []

    def configure(*, exit_on=None, answer=None, poll_error=None, cleanup_error=None,
                  start_error=None, fail_before_start=False):
        class Process:
            alive = False
            pid = None
            exitcode = None

            def start(self):
                attempts.append("start")
                if fail_before_start:
                    raise start_error
                self.pid = 1
                self.alive = True
                if start_error is not None:
                    raise start_error

            def is_alive(self):
                return self.alive

            def join(self, timeout):
                attempts.append(("join", timeout))
                if exit_on == "join" and timeout == 0.05:
                    self.alive = False

            def terminate(self):
                attempts.append("terminate")
                if cleanup_error is not None:
                    raise cleanup_error
                if exit_on == "terminate":
                    self.alive = False

            def kill(self):
                attempts.append("kill")
                if exit_on == "kill":
                    self.alive = False

            def close(self):
                assert not self.alive

        def poll(timeout):
            assert 0 <= timeout <= 15
            if poll_error is not None:
                raise poll_error
            return answer is not None

        process = Process()
        receive = SimpleNamespace(poll=poll, recv=lambda: answer, close=lambda: None)
        send = SimpleNamespace(close=lambda: None)
        ctx = SimpleNamespace(Pipe=lambda **_: (receive, send), Process=lambda **_: process)
        monkeypatch.setattr(crem_adapter.multiprocessing, "get_context", lambda _: ctx)
        return process

    monkeypatch.setattr(crem_adapter, "_UNREAPED_POTENTIAL_WORKERS", [])
    return configure, attempts


@pytest.mark.parametrize("exit_on, answer, expected, attempts", [
    ("join", {"kind": "result", "result": {"status": "complete", "complete": True,
                                          "occurrence_count": 0}}, "complete", []),
    ("terminate", None, "timeout", ["terminate", ("join", 2)]),
    ("kill", None, "timeout", ["terminate", ("join", 2), "kill", ("join", 2)]),
    ("join", {"kind": "limited", "termination_reason": "memory_limit"}, "resource_limit", []),
])
def test_potential_cleanup_keeps_result_after_worker_stops(
        potential_db, potential_process, exit_on, answer, expected, attempts):
    configure, observed = potential_process
    configure(exit_on=exit_on, answer=answer)
    db = CReMDatabase(potential_db, "test_set", 3, 4)
    result = db.transformation_potential("grow", "CCO", 3)
    assert result["status"] == expected
    assert result["occurrence_count"] == (0 if expected == "complete" else None)
    assert observed == ["start", ("join", 0.05), *attempts]


@pytest.mark.parametrize("answer", [
    None,
    {"kind": "result", "result": {"status": "complete", "complete": True, "occurrence_count": 8}},
])
def test_stuck_potential_worker_fails_and_blocks_further_launches(
        potential_db, potential_process, answer, caplog):
    configure, attempts = potential_process
    stuck = configure(answer=answer)
    db = CReMDatabase(potential_db, "test_set", 3, 4)
    failed = db.transformation_potential("grow", "CCO", 3)
    assert failed["status"] == "worker_cleanup_failed"
    assert failed["occurrence_count"] is None
    assert not failed["complete"] and not failed["truncated"]
    assert "cleanup failed" in caplog.text
    assert attempts == ["start", ("join", 0.05), "terminate", ("join", 2), "kill", ("join", 2)]

    configure(exit_on="terminate")
    reopened = CReMDatabase(potential_db, "test_set", 3, 4)
    blocked = reopened.transformation_potential("grow", "CCO", 3)
    assert blocked["status"] == "worker_cleanup_failed" and blocked["occurrence_count"] is None
    assert attempts.count("start") == 1

    stuck.alive = False
    assert reopened.transformation_potential("grow", "CCO", 3)["status"] == "timeout"
    assert ("join", 0) in attempts
    assert attempts.count("start") == 2


def test_interrupted_potential_query_preserves_interrupt_and_blocks_launch(
        potential_db, potential_process, caplog):
    configure, attempts = potential_process
    configure(poll_error=KeyboardInterrupt())
    db = CReMDatabase(potential_db, "test_set", 3, 4)
    with pytest.raises(KeyboardInterrupt):
        db.transformation_potential("grow", "CCO", 3)
    assert "cleanup failed" in caplog.text
    configure()
    assert db.transformation_potential("grow", "CCO", 3)["status"] == "worker_cleanup_failed"
    assert attempts.count("start") == 1


def test_interrupt_during_potential_cleanup_blocks_launch(
        potential_db, potential_process, caplog):
    configure, attempts = potential_process
    configure(cleanup_error=KeyboardInterrupt())
    db = CReMDatabase(potential_db, "test_set", 3, 4)
    with pytest.raises(KeyboardInterrupt):
        db.transformation_potential("grow", "CCO", 3)
    assert "cleanup failed" in caplog.text
    configure()
    assert db.transformation_potential("grow", "CCO", 3)["status"] == "worker_cleanup_failed"
    assert attempts == ["start", ("join", 0.05), "terminate"]


def test_potential_worker_cleanup_failure_is_journaled_without_scientific_changes(
        tmp_path, potential_db, potential_process):
    from crem_agent.config import RunConfig
    from crem_agent.service import AgentService, initialize_run

    config = RunConfig(output_db=tmp_path / "run.sqlite", crem_db=potential_db, crem_set="test_set",
                       radius_min=3, radius_max=4,
                       search_strategy={"mode": "original", "transformation_potential": True})
    initialize_run(config)
    service = AgentService.resume(config.output_db, config)
    configure, _ = potential_process
    configure()
    before = config.output_db.read_bytes()
    result = service.get_transformation_potential("grow", 3, smiles="CCO")
    assert result["status"] == "worker_cleanup_failed" and result["occurrence_count"] is None
    journal = config.output_db.with_name(config.output_db.name + ".transformation-potential.jsonl")
    started, finished = map(json.loads, journal.read_text().splitlines())
    assert started["query_id"] == finished["query_id"] == result["query_id"]
    assert finished["status"] == "worker_cleanup_failed"
    assert finished["occurrence_count"] is None and not finished["complete"]
    assert config.output_db.read_bytes() == before


def test_potential_start_failure_before_child_exists(potential_process):
    configure, attempts = potential_process
    failure = OSError("injected pre-start failure")
    configure(start_error=failure, fail_before_start=True)
    with pytest.raises(OSError) as caught:
        crem_adapter._run_potential_worker({}, deadline=time.monotonic() + 10)
    assert caught.value is failure
    assert attempts == ["start"]
    assert not crem_adapter._UNREAPED_POTENTIAL_WORKERS


def test_potential_interrupt_after_real_worker_start(monkeypatch):
    real_context = multiprocessing.get_context("spawn")
    worker = real_context.Process(target=time.sleep, args=(30,), daemon=True)
    real_start = type(worker).start
    interruption = KeyboardInterrupt("injected after real start")
    child_ids = []

    def interrupt_started_process(process):
        real_start(process)
        assert process.is_alive()
        child_ids.append(process.pid)
        raise interruption

    monkeypatch.setattr(type(worker), "start", interrupt_started_process)
    monkeypatch.setattr(crem_adapter, "_UNREAPED_POTENTIAL_WORKERS", [])
    context = SimpleNamespace(Pipe=real_context.Pipe, Process=lambda **_: worker)
    monkeypatch.setattr(crem_adapter.multiprocessing, "get_context", lambda _: context)
    try:
        with pytest.raises(KeyboardInterrupt) as caught:
            crem_adapter._run_potential_worker({}, deadline=time.monotonic() + 10)
        assert caught.value is interruption
        assert len(child_ids) == 1
        assert not any(child.pid in child_ids for child in multiprocessing.active_children())
        assert not crem_adapter._UNREAPED_POTENTIAL_WORKERS
    finally:
        # The pre-fix path leaks this process. Reap it even if a regression exits
        # the test early, and tolerate a handle the fixed path already closed.
        try:
            if worker.is_alive():
                worker.kill()
            worker.join(5)
            assert not worker.is_alive()
            worker.close()
        except ValueError:
            pass


def test_potential_interrupt_after_start_retains_worker_on_failed_cleanup(potential_process):
    configure, attempts = potential_process
    interruption = KeyboardInterrupt("injected after start")
    stuck = configure(start_error=interruption)
    with pytest.raises(KeyboardInterrupt) as caught:
        crem_adapter._run_potential_worker({}, deadline=time.monotonic() + 10)
    assert caught.value is interruption
    assert crem_adapter._UNREAPED_POTENTIAL_WORKERS == [stuck]
    assert attempts == ["start", ("join", 0.05), "terminate", ("join", 2), "kill", ("join", 2)]
    configure(exit_on="terminate")
    blocked = crem_adapter._run_potential_worker({}, deadline=time.monotonic() + 10)
    assert blocked["termination_reason"] == "worker_cleanup_failed"
    assert attempts.count("start") == 1
    stuck.alive = False
    assert crem_adapter._run_potential_worker({}, deadline=time.monotonic() + 10)["termination_reason"] == "timeout"
    assert attempts.count("start") == 2
    assert not crem_adapter._UNREAPED_POTENTIAL_WORKERS


@pytest.mark.parametrize("cleanup", ["success", "failure", "interrupt"])
def test_potential_admission_waits_for_cleanup_publication(potential_process, monkeypatch, cleanup):
    configure, attempts = potential_process
    first = configure(exit_on="terminate")
    first_context = crem_adapter.multiprocessing.get_context("spawn")
    configure(exit_on="terminate")
    second_context = crem_adapter.multiprocessing.get_context("spawn")

    at_cleanup = threading.Event()
    attempting_admission = threading.Event()
    real_lock = threading.Lock()
    real_stop = crem_adapter._stop_query_worker
    second_acquired = []

    def is_second():
        return threading.current_thread().name.startswith("potential-second")

    class ObservedLock:
        def __enter__(self):
            if is_second() and not second_acquired:
                acquired = real_lock.acquire(blocking=False)
                second_acquired.append(acquired)
                attempting_admission.set()
                if acquired:
                    return
            assert real_lock.acquire(timeout=5)

        def __exit__(self, *_):
            real_lock.release()

    def stop(process):
        if process is first:
            at_cleanup.set()
            assert attempting_admission.wait(5)
            if cleanup == "interrupt":
                raise KeyboardInterrupt("injected during cleanup")
            if cleanup == "failure":
                return False
        return real_stop(process)

    monkeypatch.setattr(crem_adapter, "_POTENTIAL_WORKER_LOCK", ObservedLock())
    monkeypatch.setattr(crem_adapter, "_stop_query_worker", stop)
    monkeypatch.setattr(crem_adapter.multiprocessing, "get_context",
                        lambda _: second_context if is_second() else first_context)

    def run():
        return crem_adapter._run_potential_worker({}, deadline=time.monotonic() + 10)["termination_reason"]

    with (ThreadPoolExecutor(max_workers=1, thread_name_prefix="potential-first") as first_pool,
          ThreadPoolExecutor(max_workers=1, thread_name_prefix="potential-second") as second_pool):
        first_result = first_pool.submit(run)
        try:
            assert at_cleanup.wait(5)
            second_result = second_pool.submit(run)
            expected = "timeout" if cleanup == "success" else "worker_cleanup_failed"
            if cleanup == "interrupt":
                with pytest.raises(KeyboardInterrupt, match="during cleanup"):
                    first_result.result(timeout=5)
            else:
                assert first_result.result(timeout=5) == expected
            assert second_result.result(timeout=5) == expected
        finally:
            attempting_admission.set()
    assert second_acquired == [False]
    assert attempts.count("start") == (2 if cleanup == "success" else 1)
    if cleanup != "success":
        assert crem_adapter._UNREAPED_POTENTIAL_WORKERS == [first]
        first.alive = False
        configure(exit_on="terminate")
        assert run() == "timeout"
        assert not crem_adapter._UNREAPED_POTENTIAL_WORKERS


def test_potential_workers_can_wait_for_results_concurrently(potential_process, monkeypatch):
    configure, attempts = potential_process
    configure(exit_on="terminate")
    first = crem_adapter.multiprocessing.get_context("spawn")
    configure(exit_on="terminate")
    second = crem_adapter.multiprocessing.get_context("spawn")
    at_poll = threading.Barrier(2)

    def context_for_request(_):
        context = first if threading.current_thread().name.endswith("_0") else second
        receive, _send = context.Pipe()

        def wait_together(_timeout):
            at_poll.wait(timeout=5)
            return False

        receive.poll = wait_together
        return context

    monkeypatch.setattr(crem_adapter.multiprocessing, "get_context", context_for_request)

    def run():
        return crem_adapter._run_potential_worker({}, deadline=time.monotonic() + 10)["termination_reason"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        first_result, second_result = pool.submit(run), pool.submit(run)
        try:
            assert first_result.result(timeout=5) == second_result.result(timeout=5) == "timeout"
        finally:
            at_poll.abort()
    assert attempts.count("start") == 2
    assert not crem_adapter._UNREAPED_POTENTIAL_WORKERS


def test_expired_potential_request_does_not_start_worker(potential_process, monkeypatch):
    configure, attempts = potential_process
    configure(exit_on="terminate")
    clock = SimpleNamespace(now=0.0)

    class DelayedLock:
        def __enter__(self):
            clock.now = 2.0

        def __exit__(self, *args):
            pass

    monkeypatch.setattr(crem_adapter, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(crem_adapter, "_POTENTIAL_WORKER_LOCK", DelayedLock())
    result = crem_adapter._run_potential_worker({}, deadline=1.0)
    assert result["termination_reason"] == "timeout"
    assert attempts == []


def test_interrupt_before_cleanup_lock_retains_worker(potential_process, monkeypatch):
    configure, attempts = potential_process
    worker = configure()
    interruption = KeyboardInterrupt("before cleanup lock")

    class InterruptedLock:
        acquisitions = 0

        def __enter__(self):
            self.acquisitions += 1
            if self.acquisitions == 2:
                raise interruption

        def __exit__(self, *args):
            pass

    monkeypatch.setattr(crem_adapter, "_POTENTIAL_WORKER_LOCK", InterruptedLock())
    with pytest.raises(KeyboardInterrupt) as caught:
        crem_adapter._run_potential_worker({}, deadline=time.monotonic() + 10)
    assert caught.value is interruption
    assert crem_adapter._UNREAPED_POTENTIAL_WORKERS == [worker]
    configure(exit_on="terminate")
    result = crem_adapter._run_potential_worker({}, deadline=time.monotonic() + 10)
    assert result["termination_reason"] == "worker_cleanup_failed"
    assert attempts.count("start") == 1


def test_pipe_close_error_does_not_skip_potential_cleanup(potential_process):
    configure, attempts = potential_process
    worker = configure(exit_on="terminate")
    receive, _ = crem_adapter.multiprocessing.get_context("spawn").Pipe()

    def fail_close():
        raise OSError("injected receive close failure")

    receive.close = fail_close
    with pytest.raises(OSError, match="receive close failure"):
        crem_adapter._run_potential_worker({}, deadline=time.monotonic() + 10)
    assert not worker.is_alive()
    assert attempts == ["start", ("join", 0.05), "terminate", ("join", 2)]
