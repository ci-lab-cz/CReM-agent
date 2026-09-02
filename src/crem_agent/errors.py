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


class QueryTooBroadError(AgentToolError):
    error_code = "QUERY_TOO_BROAD"

    def __init__(self, message: str, *, details: dict):
        super().__init__(message)
        self.details = details
