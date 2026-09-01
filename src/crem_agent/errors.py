class AgentToolError(Exception):
    """Base error returned by the deterministic tool layer."""


class ConfigurationError(AgentToolError):
    pass


class StateError(AgentToolError):
    pass


class DuplicateMoleculeError(AgentToolError):
    pass


class BudgetError(AgentToolError):
    pass


class ChemistryError(AgentToolError):
    pass

