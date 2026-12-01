from app.clients.exceptions import BaseAuthenticationError, BaseClientError, BaseRateLimitError


class ZoomError(BaseClientError):
    pass


class ZoomAuthenticationError(ZoomError, BaseAuthenticationError):
    pass


class ZoomRateLimitError(ZoomError, BaseRateLimitError):
    pass


class ZoomNotFoundError(ZoomError):
    pass


class ZoomMeetingInProgressError(ZoomError):
    """Zoom code 3002: a meeting in progress cannot be deleted, and right after "end" it still counts as one."""


class ZoomBudgetExceededError(ZoomError):
    """The caller's deadline passed before a Dashboard request: the rest is read on its next pass."""
