class AgentToolError(Exception):
    """Base error returned by the deterministic tool layer."""


class ConfigurationError(AgentToolError):
    pass


class InvalidArgumentsError(AgentToolError):
    error_code = "InvalidArguments"


class StateError(AgentToolError):
    pass


class SessionRolloverRequiredError(StateError):
    error_code = "SessionRolloverRequired"


class AgentSessionAuthenticationError(StateError):
    error_code = "AgentSessionAuthentication"


class DuplicateMoleculeError(AgentToolError):
    pass


class BudgetError(AgentToolError):
    pass


class ChemistryError(AgentToolError):
    pass


class DockingBackendError(AgentToolError):
    """Safe, non-retryable report of an unexpected external docking failure."""

    def __init__(self, message: str, *, stage: str, incident_id: str,
                 backend: str | None = None):
        super().__init__(message)
        # Service-private diagnostic context. Deliberately excluded from the
        # structured RPC details returned to the autonomous agent.
        self.backend = backend
        self.details = {
            "stage": stage,
            "retryable": False,
            "incident_id": incident_id,
        }


class QueryTooBroadError(AgentToolError):
    error_code = "QUERY_TOO_BROAD"

    def __init__(self, message: str, *, details: dict):
        super().__init__(message)
        self.details = details
