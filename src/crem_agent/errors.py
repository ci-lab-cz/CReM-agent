class AgentToolError(Exception):
    """Base error returned by the deterministic tool layer."""


class ConfigurationError(AgentToolError):
    pass


class ImmutableProtocolDriftError(ConfigurationError):
    """A frozen run input, protocol, or deterministic source changed under a live run.

    This is an operator-side integrity failure, not chemistry feedback: the agent is
    forbidden to touch these files and cannot remediate it. It is reported with a
    distinct non-retryable category so the agent stops instead of investigating.
    """

    error_code = "IMMUTABLE_PROTOCOL_DRIFT"

    def __init__(self, message: str, *, component: str, incident_id: str):
        super().__init__(message)
        self.component = component
        self.details = {
            "component": component,
            "retryable": False,
            "incident_id": incident_id,
        }


class InvalidArgumentsError(AgentToolError):
    error_code = "InvalidArguments"


class StateError(AgentToolError):
    pass


class HardContextRefusalError(StateError):
    """The local runner refused an oversized request before provider execution."""

    error_code = "HARD_CONTEXT_REFUSAL"

    def __init__(self, message: str, *, details: dict):
        super().__init__(message)
        self.details = details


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


class LocalProviderError(AgentToolError):
    """Safe classification of failures from an operator-managed local LLM server."""

    error_code = "LocalProviderError"

    def __init__(self, message: str, *, category: str, details: dict | None = None):
        super().__init__(message)
        self.details = {
            "category": category,
            "retryable": category in {"UNAVAILABLE", "TIMEOUT", "SERVER_ERROR"},
            **(details or {}),
        }
