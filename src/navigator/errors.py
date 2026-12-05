"""Error taxonomy (implementation plan §5.1). Handlers raise these; the worker decides what to do."""


class NavigatorError(Exception):
    """Base class."""


class TransientError(NavigatorError):
    """Worth retrying: timeouts, connection errors, 429, 5xx."""

    def __init__(self, message: str, retry_after_seconds: float | None = None) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


class Unavailable(TransientError):
    """A dependency is down as a whole (payer circuit open, every model route rate-limited). The work
    is parked until `retry_after` without spending one of its retry attempts: an outage isn't the
    message's fault, and a long one must not dead-letter every case that waits on it (plan §8.5)."""

    def __init__(self, message: str, dependency: str, retry_after_seconds: float = 30.0) -> None:
        super().__init__(message, retry_after_seconds)
        self.dependency = dependency

    @property
    def sub_status(self) -> str:
        return {"llm": "llm_quota", "payer": "payer_unavailable"}.get(self.dependency, f"{self.dependency}_unavailable")


class PermanentError(NavigatorError):
    """Retrying won't help: 4xx contract errors, validation failures. Escalate to a human."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class NotFoundError(PermanentError):
    """The referenced resource doesn't exist (HTTP 404/410)."""


class InvariantViolation(NavigatorError):
    """A safety invariant was about to be broken. Fail closed, alert, never auto-recover."""


class CaseBusy(TransientError):
    """Another worker is running this case right now; try again shortly."""
