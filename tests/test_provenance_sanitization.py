import json

from crem_agent.schema import connect
from crem_agent.service import AgentService
from crem_agent.util import (dependency_provenance, environment_inventory,
                             sanitize_provenance)


_PASSWORD = "fixture-password-keep-out"
_TOKEN = "fixture-token-keep-out"
_LOCAL_PATH = "/home/fixture-user/private-source/project"


class _Distribution:
    version = "1.2.3"
    metadata = {"Name": "fixture-package"}

    def __init__(self, direct_url):
        self.direct_url = direct_url

    def read_text(self, name):
        assert name == "direct_url.json"
        return self.direct_url


def test_sanitize_provenance_removes_credentials_and_local_paths():
    commit = "a" * 40
    value = {
        "url": (
            f"https://fixture-user:{_PASSWORD}@example.org/org/repo.git"
            f"?access_token={_TOKEN}&signature=fixture-signature#private-fragment"
        ),
        "vcs_info": {"vcs": "git", "requested_revision": "master", "commit_id": commit},
        "authorization": f"Bearer {_TOKEN}",
        "clientSecret": _PASSWORD,
        "install_path": _LOCAL_PATH,
        "local_url": "file:///home/fixture-user/private-wheel.whl",
        "scp_url": "fixture-user@example.org:org/repo.git",
    }

    sanitized = sanitize_provenance(value)
    encoded = json.dumps(sanitized, sort_keys=True)

    for secret in (_PASSWORD, _TOKEN, "fixture-signature", "private-fragment",
                   "fixture-user@", _LOCAL_PATH):
        assert secret not in encoded
    assert sanitized["url"] == "https://example.org/org/repo.git?redacted_query=1"
    assert sanitized["authorization"] == "REDACTED"
    assert sanitized["clientSecret"] == "REDACTED"
    assert sanitized["install_path"].startswith("local-path-sha256:")
    assert sanitized["local_url"].startswith("local-file-sha256:")
    assert sanitized["scp_url"] == "ssh://example.org/org/repo.git"
    assert sanitized["vcs_info"] == {
        "vcs": "git", "requested_revision": "master", "commit_id": commit,
    }
    assert sanitize_provenance(sanitized) == sanitized


def test_dependency_collectors_never_retain_malformed_or_credentialed_direct_url(monkeypatch):
    raw = json.dumps({
        "url": f"https://fixture-user:{_PASSWORD}@example.org/repo.git?token={_TOKEN}",
        "vcs_info": {"vcs": "git", "requested_revision": "master", "commit_id": "b" * 40},
    })
    distribution = _Distribution(raw)
    monkeypatch.setattr("crem_agent.util.importlib.metadata.distribution", lambda _name: distribution)
    monkeypatch.setattr("crem_agent.util.importlib.metadata.distributions", lambda: [distribution])

    collected = {
        "dependency": dependency_provenance(("fixture-package",)),
        "inventory": environment_inventory(),
    }
    encoded = json.dumps(collected, sort_keys=True)
    assert _PASSWORD not in encoded and _TOKEN not in encoded and "fixture-user@" not in encoded
    assert "b" * 40 in encoded and "master" in encoded

    malformed = "not-json " + _TOKEN
    distribution.direct_url = malformed
    result = dependency_provenance(("fixture-package",))["fixture-package"]
    assert result == {"unparseable": True}
    assert _TOKEN not in json.dumps(result)


def test_agent_submitted_provenance_is_sanitized_before_database_write(run_db):
    service = AgentService(run_db)
    package = {
        "name": "fixture-package",
        "version": "1.2.3",
        "direct_url": f"https://fixture-user:{_PASSWORD}@example.org/repo?token={_TOKEN}",
    }
    environment = service.record_analysis_environment(
        rationale="credential sanitization regression",
        packages=[package],
        provenance={"source_path": _LOCAL_PATH, "api_token": _TOKEN},
    )
    analysis = service.record_custom_analysis(
        analysis_type="CUSTOM_PROVENANCE_TEST",
        parameters={"cutoff": 4.0},
        result={"contacts": 1},
        provenance={"packages": [package], "authorization": _PASSWORD},
    )

    with connect(run_db, readonly=True) as conn:
        environment_row = conn.execute(
            "SELECT packages_json,provenance_json FROM agent_environment_snapshots "
            "WHERE environment_snapshot_id=?", (environment["environment_snapshot_id"],),
        ).fetchone()
        analysis_row = conn.execute(
            "SELECT provenance_json FROM agent_analyses WHERE analysis_id=?",
            (analysis["analysis_id"],),
        ).fetchone()
    encoded = " ".join([*environment_row, analysis_row[0]])
    assert _PASSWORD not in encoded and _TOKEN not in encoded
    assert "fixture-user@" not in encoded and _LOCAL_PATH not in encoded
    assert "REDACTED" in encoded and "example.org/repo" in encoded
