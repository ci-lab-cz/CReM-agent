import pytest

from crem_agent.errors import ConfigurationError
from crem_agent.crem_adapter import CReMDatabase


def test_agent_cannot_override_fixed_crem_set(monkeypatch):
    db = object.__new__(CReMDatabase)
    db.path = __import__('pathlib').Path('/tmp/not-used')
    db.fragment_set = 'fixed'
    db.fixed_parameters = {}
    with pytest.raises(ConfigurationError, match="deterministic controls"):
        db._generate(operation='grow', smiles='CC', radius=3, second_smiles=None, replace_ids=None,
                     replace_ids_2=None, parameters={'set_names': 'other'}, filter_func=lambda *x: [])

