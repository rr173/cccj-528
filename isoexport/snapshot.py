"""Read-only snapshot public type."""

from .workspace import Snapshot, ISOViewFile, FileStream

ReadOnlySnapshot = Snapshot
VersionSnapshot = Snapshot

__all__ = ["Snapshot", "ReadOnlySnapshot", "VersionSnapshot", "ISOViewFile", "FileStream"]
