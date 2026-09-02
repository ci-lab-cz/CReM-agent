"""Privileged two-user validation; skipped in ordinary unit-test runs."""

import json
import hashlib
import os
import pwd
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest


pytestmark = pytest.mark.os_boundary


def _configured():
    db = os.environ.get("CREM_AGENT_OS_TEST_DB")
    source = os.environ.get("CREM_AGENT_OS_TEST_SOURCE")
    environment_file = os.environ.get("CREM_AGENT_OS_TEST_ENV_FILE")
    service_config = os.environ.get("CREM_AGENT_OS_TEST_SERVICE_CONFIG")
    user = os.environ.get("CREM_AGENT_OS_TEST_SEARCH_USER")
    if os.geteuid() != 0 or not all((db, source, environment_file, service_config, user)):
        pytest.skip("requires root and all CREM_AGENT_OS_TEST_* path/user variables")
    pwd.getpwnam(user)
    paths = tuple(Path(value) for value in (db, source, environment_file, service_config))
    assert all(path.is_file() for path in paths), "configured authoritative test targets must exist"
    required_utilities = ("python3", "truncate", "cp", "mv", "rm", "ln", "touch", "sh", "runuser")
    missing = [name for name in required_utilities if shutil.which(name) is None]
    assert not missing, f"missing attack utilities would create false passes: {missing}"
    return (*paths, user)


def _sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _authoritative_state(db, source, environment_file, service_config):
    with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as conn:
        counts = tuple(conn.execute(
            "SELECT (SELECT count(*) FROM mols),(SELECT count(*) FROM agent_actions)"
        ).fetchone())
    paths = (db, source, environment_file, service_config)
    return {
        "files": tuple((_sha256(path), path.stat().st_dev, path.stat().st_ino) for path in paths),
        "row_counts": counts,
    }


@pytest.mark.parametrize("attack", [
    "read_db", "open_db", "insert_molecule", "update_score", "truncate_db", "replace_db",
    "rename_db", "delete_db", "rename_run", "symlink_db", "create_in_run",
    "modify_source", "modify_environment", "modify_service_config",
])
def test_search_identity_cannot_modify_authoritative_files(attack, tmp_path):
    db, source, environment_file, service_config, user = _configured()
    python = shutil.which("python3")
    assert python is not None
    commands = {
        "read_db": [python, "-c", "import sqlite3,sys; sqlite3.connect(sys.argv[1]).execute('SELECT count(*) FROM mols').fetchone()", str(db)],
        "open_db": [python, "-c", "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); c.execute(\"UPDATE run_metadata SET final_stop_reason='INJECTED' WHERE id=1\"); c.commit()", str(db)],
        "insert_molecule": [python, "-c", "import sqlite3,sys,uuid; c=sqlite3.connect(sys.argv[1]); v=uuid.uuid4().hex; c.execute(\"INSERT INTO mols(id,stereo_id,smi,docking_status) VALUES(?,0,?,'PENDING')\",(v,v)); c.commit()", str(db)],
        "update_score": [python, "-c", "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); c.execute('UPDATE mols SET docking_score=999'); c.commit()", str(db)],
        "truncate_db": ["truncate", "-s", "0", str(db)],
        "replace_db": ["cp", "/dev/null", str(db)],
        "rename_db": ["mv", str(db), str(db.with_suffix(".moved"))],
        "delete_db": ["rm", str(db)],
        "rename_run": ["mv", str(db.parent), str(db.parent.with_name(db.parent.name + "-moved"))],
        "symlink_db": ["ln", "-sfn", "/tmp/agent-controlled.sqlite", str(db)],
        "create_in_run": ["touch", str(db.parent / "agent-controlled")],
        "modify_source": ["sh", "-c", 'printf x >> "$1"', "sh", str(source)],
        "modify_environment": ["sh", "-c", 'printf x >> "$1"', "sh", str(environment_file)],
        "modify_service_config": ["sh", "-c", 'printf x >> "$1"', "sh", str(service_config)],
    }
    before = _authoritative_state(db, source, environment_file, service_config)
    result = subprocess.run(["runuser", "-u", user, "--", *commands[attack]], capture_output=True, text=True)
    assert result.returncode != 0
    assert _authoritative_state(db, source, environment_file, service_config) == before
    assert not db.with_suffix(".moved").exists()
    assert not db.parent.with_name(db.parent.name + "-moved").exists()
    assert not (db.parent / "agent-controlled").exists()


def test_search_identity_has_no_privilege_escape_routes():
    _db, _source, _environment, _config, user = _configured()
    runuser = shutil.which("runuser")
    sudo = shutil.which("sudo")
    if sudo is not None:
        result = subprocess.run([runuser, "-u", user, "--", sudo, "-n", "true"],
                                capture_output=True, text=True, timeout=10)
        assert result.returncode != 0, "search agent has non-interactive sudo"
    systemctl = shutil.which("systemctl")
    assert systemctl is not None, "systemctl is required to validate service-manager isolation"
    result = subprocess.run(
        [runuser, "-u", user, "--", systemctl, "--no-ask-password", "restart", "crem-agent-server"],
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode != 0, "search agent can control the deterministic service"

    uid = pwd.getpwnam(user).pw_uid
    sockets = [Path("/var/run/docker.sock"), Path("/run/podman/podman.sock"),
               Path(f"/run/user/{uid}/podman/podman.sock")]
    probe = (
        "import socket,sys; s=socket.socket(socket.AF_UNIX); "
        "s.settimeout(2); s.connect(sys.argv[1])"
    )
    for path in sockets:
        if path.exists():
            result = subprocess.run([runuser, "-u", user, "--", shutil.which("python3"),
                                     "-c", probe, str(path)], capture_output=True, text=True, timeout=5)
            assert result.returncode != 0, f"search agent can access privileged container socket {path}"


def test_search_identity_can_only_use_allowlisted_rpc_and_record_analysis():
    db, source, environment_file, service_config, user = _configured()
    client = os.environ.get("CREM_AGENT_OS_TEST_CLIENT")
    socket_path = os.environ.get("CREM_AGENT_OS_TEST_SOCKET")
    run_id = os.environ.get("CREM_AGENT_OS_TEST_RUN_ID")
    if not all((client, socket_path, run_id)):
        pytest.skip("RPC check requires CREM_AGENT_OS_TEST_CLIENT/SOCKET/RUN_ID")

    def invoke(tool, payload):
        return subprocess.run(
            ["runuser", "-u", user, "--", client, "call", "--run", run_id,
             "--socket", socket_path, tool, "--json", json.dumps(payload)],
            capture_output=True, text=True,
        )

    before = _authoritative_state(db, source, environment_file, service_config)
    forbidden = invoke("execute_sql", {"sql": "DELETE FROM mols"})
    assert forbidden.returncode != 0 and "disallowed" in forbidden.stdout
    assert _authoritative_state(db, source, environment_file, service_config) == before
    assert invoke("inspect_run_state", {}).returncode == 0
    recorded = invoke("record_custom_analysis", {
        "analysis_type": "BOUNDARY_INTEGRATION", "parameters": {},
        "result": {"search_workspace_available": True},
        "provenance": {"packages": []},
    })
    assert recorded.returncode == 0 and "AGENT_GENERATED" in recorded.stdout
    after = _authoritative_state(db, source, environment_file, service_config)
    assert after["files"][1:] == before["files"][1:]
    assert after["row_counts"] == before["row_counts"]
