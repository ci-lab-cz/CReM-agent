class AgentToolError(Exception):
    """Base error returned by the deterministic tool layer."""


class ConfigurationError(AgentToolError):
    pass


class ProviderPermissionError(ConfigurationError):
    error_code = "PROVIDER_PERMISSION_DENIED"

    def __init__(self):
        super().__init__("provider tool permission denied; hold the run for operator review before retrying; scientific state remains resumable")
        self.details = {"retryable": False, "operator_review_required": True}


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


class DatabaseCorruptionError(AgentToolError):
    error_code = "DATABASE_CORRUPT"

    def __init__(self, *, incident_id=None, sqlite_errorname=None):
        import uuid
        import sqlite3
        if not isinstance(sqlite_errorname, str) or sqlite_errorname not in vars(sqlite3):
            sqlite_errorname = None
        super().__init__("run database integrity failed; preserve the run for operator review; do not retry or call stop_run")
        valid_id = isinstance(incident_id, str) and len(incident_id) == 32 and all(c in '0123456789abcdef' for c in incident_id)
        self.details = {"incident_id": incident_id if valid_id else uuid.uuid4().hex,
                        "retryable": False, "operator_review_required": True,
                        "sqlite_errorname": sqlite_errorname}


class DatabasePolicyError(ConfigurationError):
    error_code = "DATABASE_POLICY_REQUIRED"

    def __init__(self):
        super().__init__("legacy WAL run database: stop all processes and use prepare-run-sqlite with a new backup path before resuming")
        self.details = {"retryable": False, "operator_review_required": True}
