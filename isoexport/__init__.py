"""isoexport: export batches and manage transactional local ISO workspaces."""

from .core import ExportError, ExportResult, export_batch
from .errors import (
    BatchPathError,
    BatchValidationError,
    RecoveryError,
    SnapshotClosedError,
    WorkspaceError,
)
from .workspace import (
    CommitRequest,
    CommitResult,
    MergeResult,
    Snapshot,
    Workspace,
    commit_image_batch,
    merge_image,
    open_workspace,
)

__all__ = [
    "ExportError",
    "ExportResult",
    "export_batch",
    "Workspace",
    "WorkspaceError",
    "BatchValidationError",
    "BatchPathError",
    "RecoveryError",
    "Snapshot",
    "SnapshotClosedError",
    "CommitRequest",
    "CommitResult",
    "MergeResult",
    "open_workspace",
    "create_workspace",
    "commit_image_batch",
    "merge_image",
    # Domain-specific aliases.
    "BatchWorkspace",
    "IsoWorkspace",
    "ISOImageWorkspace",
    "BatchISOWorkspace",
    "ReadOnlySnapshot",
]

BatchWorkspace = Workspace
IsoWorkspace = Workspace
ISOImageWorkspace = Workspace
BatchISOWorkspace = Workspace
ReadOnlySnapshot = Snapshot
create_workspace = open_workspace
