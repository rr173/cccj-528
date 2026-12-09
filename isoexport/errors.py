"""Errors for transactional ISO workspace operations."""

from .core import ExportError


class WorkspaceError(ExportError):
    """Base class for batch workspace failures."""


class BatchValidationError(WorkspaceError):
    """A batch was rejected before any durable change."""


class BatchPathError(BatchValidationError):
    """A supplied disc path does not identify a supported file."""


class SnapshotClosedError(WorkspaceError):
    """A closed snapshot was used."""


class RecoveryError(WorkspaceError):
    """The persisted workspace cannot be recovered to a complete version."""
