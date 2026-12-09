"""Convenient facade for the transactional batch workspace API.

The implementation lives in :mod:`isoexport.workspace`; this module provides
a stable, domain-oriented import path for callers and tests.
"""

from __future__ import annotations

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

BatchWorkspace = Workspace
ISOBatchWorkspace = Workspace
BatchISOImage = Workspace
BatchCommitter = Workspace
BatchManager = Workspace
ReadOnlySnapshot = Snapshot
VersionSnapshot = Snapshot

commit_batch = commit_image_batch
open_batch_workspace = open_workspace
create_batch_workspace = open_workspace
merge_workspace = merge_image

__all__ = [
    "Workspace",
    "BatchWorkspace",
    "ISOBatchWorkspace",
    "BatchISOImage",
    "BatchCommitter",
    "BatchManager",
    "Snapshot",
    "ReadOnlySnapshot",
    "VersionSnapshot",
    "CommitRequest",
    "CommitResult",
    "MergeResult",
    "WorkspaceError",
    "BatchValidationError",
    "BatchPathError",
    "RecoveryError",
    "SnapshotClosedError",
    "open_workspace",
    "open_batch_workspace",
    "create_batch_workspace",
    "commit_image_batch",
    "commit_batch",
    "merge_image",
    "merge_workspace",
]
