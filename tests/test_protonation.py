import json

import pytest

from crem_agent.errors import ConfigurationError
from crem_agent.service import _protonation_config


def test_builtin_protonation_is_supported():
    assert _protonation_config("molgpka")["kind"] == "easydock_builtin"


def test_sif_protonation_is_resolved_and_hashed(tmp_path):
    image = tmp_path / "molgpka.sif"
    image.write_bytes(b"container fixture")
    value = _protonation_config(str(image))
    assert value["program"] == str(image.resolve())
    assert value["kind"] == "apptainer_sif"
    assert len(value["sha256"]) == 64


def test_missing_sif_is_rejected(tmp_path):
    with pytest.raises(ConfigurationError, match="not found"):
        _protonation_config(str(tmp_path / "missing.sif"))

