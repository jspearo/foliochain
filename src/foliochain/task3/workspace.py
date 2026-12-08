"""Confinement of every filesystem access of ``folio-tools`` to one working directory (the root).

Paths that come from a tool call are checked with :meth:`Workspace.user_path`; paths the server builds itself
(the index, the expected-suppliers config) with :meth:`Workspace.internal_path`; entries found while walking a
folder and stored locations are checked with :meth:`Workspace.contained` and skipped when they leave the root.
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

INDEX_DIR = ".foliochain"
INDEX_DB = "index.sqlite3"
# SQLite creates these next to the DB; they are checked like the DB, so a planted symlink cannot redirect a write.
DB_SIDE_FILES = ("-journal", "-wal", "-shm")

_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_HASH_CHUNK = 1 << 20


class ToolInputError(ValueError):
    """A tool call was refused; the message is safe to return to the model."""


@dataclass
class Skipped:
    """Entries left out of a folder walk, each with a reason."""

    entries: list[dict[str, str]] = field(default_factory=list)

    def add(self, path: str, reason: str) -> None:
        self.entries.append({"path": path, "reason": reason})


class Workspace:
    """The working directory all tools are confined to."""

    def __init__(self, root: str | os.PathLike[str]) -> None:
        resolved = Path(root).resolve(strict=True)
        if not resolved.is_dir():
            raise NotADirectoryError(f"working directory {root} is not a directory")
        self.root = resolved
        self.index_dir = resolved / INDEX_DIR
        self.db_path = self.index_dir / INDEX_DB

    # Checks

    def is_contained(self, resolved: Path) -> bool:
        return resolved == self.root or resolved.is_relative_to(self.root)

    def is_internal(self, resolved: Path) -> bool:
        return resolved == self.index_dir or resolved.is_relative_to(self.index_dir)

    def contained(self, relative: str) -> Path | None:
        """The resolved path of a relative path, or ``None`` when it leaves the root or enters the index folder."""
        resolved = (self.root / relative).resolve()
        if not self.is_contained(resolved) or self.is_internal(resolved):
            return None
        return resolved

    def user_path(self, value: object, what: str = "path") -> str:
        """Check a path argument of a tool call and return it normalised (``/``-separated, relative to the root).

        Refused: a non-string or empty value, an absolute path (POSIX, Windows drive or UNC), a backslash, a NUL,
        a ``..`` part, a path into the index folder and a path that resolves outside the root (also via symlink).
        """
        if not isinstance(value, str) or not value.strip():
            raise ToolInputError(f"{what} must be a non-empty path relative to the working directory")
        if "\0" in value or "\\" in value:
            raise ToolInputError(f"{what} must use '/' separators and contain no NUL or backslash")
        if value.startswith("/") or _DRIVE_RE.match(value):
            raise ToolInputError(f"{what} must be relative to the working directory, not absolute")
        parts = [part for part in PurePosixPath(value).parts if part != "."]
        if ".." in parts:
            raise ToolInputError(f"{what} must not contain '..'")
        relative = "/".join(parts) or "."
        if parts and parts[0].casefold() == INDEX_DIR:
            raise ToolInputError(f"{what} must not point into the internal {INDEX_DIR}/ folder")
        resolved = (self.root / relative).resolve()
        if not self.is_contained(resolved):
            raise ToolInputError(f"{what} resolves outside the working directory")
        if self.is_internal(resolved):
            raise ToolInputError(f"{what} must not point into the internal {INDEX_DIR}/ folder")
        return relative

    def internal_path(self, path: Path, what: str) -> Path:
        """Check a path the server builds itself: it must resolve inside the root, else a tool error."""
        resolved = path.resolve()
        if not self.is_contained(resolved):
            raise ToolInputError(f"{what} {self.display(path)} resolves outside the working directory; refusing")
        return resolved

    def check_index_paths(self) -> None:
        """Refuse an index folder or DB file (or SQLite side file) that resolves outside the root."""
        self.internal_path(self.index_dir, "index folder")
        db = self.internal_path(self.db_path, "index database")
        if not db.is_relative_to(self.root / INDEX_DIR):
            raise ToolInputError(f"index database {self.display(self.db_path)} resolves outside the index folder")
        for suffix in DB_SIDE_FILES:
            self.internal_path(self.db_path.with_name(INDEX_DB + suffix), "index side file")

    def display(self, path: Path) -> str:
        """A path relative to the root, for messages (never the absolute path)."""
        try:
            return path.relative_to(self.root).as_posix()
        except ValueError:
            return path.name

    # Files

    def hash_location(self, relative: str) -> str | None:
        """SHA-256 of the file at a stored location, or ``None`` when it is missing, not a file or leaves the root."""
        resolved = self.contained(relative)
        if resolved is None or not resolved.is_file():
            return None
        try:
            return sha256_file(resolved)
        except OSError:
            return None

    def walk_files(self, folder: str, skipped: Skipped) -> list[tuple[str, Path]]:
        """Every regular file under ``folder`` (relative), sorted, as ``(relative path, resolved path)``.

        Entries that resolve outside the root or into the index folder are skipped and reported; symlinked folders
        are not followed.
        """
        start = self.contained(folder)
        if start is None:
            raise ToolInputError(f"folder {folder} resolves outside the working directory")
        found: list[tuple[str, Path]] = []
        pending = [(folder, start)]
        while pending:
            relative_dir, directory = pending.pop()
            try:
                entries = sorted(os.scandir(directory), key=lambda e: e.name)
            except OSError:
                skipped.add(relative_dir, "folder cannot be read")
                continue
            for entry in entries:
                relative = entry.name if relative_dir == "." else f"{relative_dir}/{entry.name}"
                resolved = Path(entry.path).resolve()
                if not self.is_contained(resolved):
                    skipped.add(relative, "resolves outside the working directory")
                elif self.is_internal(resolved):
                    skipped.add(relative, f"points into the internal {INDEX_DIR}/ folder")
                elif entry.is_dir(follow_symlinks=False):
                    pending.append((relative, resolved))
                elif entry.is_symlink() and resolved.is_dir():
                    skipped.add(relative, "symlinked folder is not followed")
                elif resolved.is_file():
                    found.append((relative, resolved))
        return sorted(found)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(_HASH_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()
