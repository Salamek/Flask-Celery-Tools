"""Exceptions."""


class OtherInstanceError(Exception):
    """Raised when Celery task is already running, when lock exists and has not timed out."""


class LockLostError(Exception):
    """Raised when an opted-in renewing lock cannot maintain ownership."""
