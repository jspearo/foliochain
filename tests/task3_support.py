"""Shared helpers of the Task 3 tests (foliochain#8): fictional working dirs, e-mails and snapshots."""

from __future__ import annotations

import hashlib
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from email.message import EmailMessage
from pathlib import Path

import pytest

from foliochain.demo import generate_month
from foliochain.task3.workspace import INDEX_DB, INDEX_DIR

MONTH = "2026-11"

_OPENED: list[list[str]] = []  # the active recorders of opened paths


def _record_open(event: str, args: tuple) -> None:
    if event == "open" and _OPENED and isinstance(args[0], str | bytes | os.PathLike):
        for opened in _OPENED:
            opened.append(os.fsdecode(args[0]))


sys.addaudithook(_record_open)  # an audit hook cannot be removed; it records only inside opened_files()


@contextmanager
def opened_files() -> Iterator[list[str]]:
    """Every path this process opens inside the block (``open``, ``Path.open``, ``os.open`` and the like)."""
    opened: list[str] = []
    _OPENED.append(opened)
    try:
        yield opened
    finally:
        _OPENED.remove(opened)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def db_file(root: Path) -> Path:
    return root / INDEX_DIR / INDEX_DB


def db_bytes(root: Path) -> bytes:
    return db_file(root).read_bytes()


def snapshot(root: Path) -> dict[str, object]:
    """Every folder, file (with its bytes) and symlink (with its target) under ``root``, symlinks not followed."""
    found: dict[str, object] = {}
    for directory, dirs, files in os.walk(root, followlinks=False):
        for name in dirs + files:
            path = Path(directory, name)
            relative = path.relative_to(root).as_posix()
            if path.is_symlink():
                found[relative] = ("symlink", os.readlink(path))
            elif path.is_dir():
                found[relative] = "dir"
            else:
                found[relative] = path.read_bytes()
    return found


def demo_root(base: Path, *, without_documents: bool = False) -> tuple[Path, object]:
    """A working dir with the generated demo month in ``<root>/2026-11``; optionally only its e-mails."""
    root = base / "root"
    manifest = generate_month(MONTH, root / MONTH)
    if without_documents:
        for path in (root / MONTH / "documents").iterdir():
            path.unlink()
        (root / MONTH / "documents").rmdir()
    return root, manifest


def write(path: Path, data: bytes | str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data.encode() if isinstance(data, str) else data)
    return path


def pdf(label: str) -> bytes:
    """Small fictional document bytes, unique per label (not a real PDF; the tools never parse documents)."""
    return f"%PDF-1.4\n% fictional test document {label}\n%%EOF\n".encode()


def eml(
    *,
    subject: str,
    attachments: list[tuple[str, bytes]],
    message_id: str | None = "<fictional-1@example.invalid>",
    sender: str = "Fiktivny Dodavatel <faktury@dodavatel.example>",
    body: str = "Hello,\nthe invoice is attached.\n",
    date: str = "Mon, 02 Nov 2026 10:00:00 +0100",
) -> bytes:
    message = EmailMessage()
    message["From"] = sender
    message["To"] = "uctaren@ficus-obchod.example"
    message["Subject"] = subject
    message["Date"] = date
    if message_id is not None:
        message["Message-ID"] = message_id
    message.set_content(body)
    for name, data in attachments:
        message.add_attachment(data, maintype="application", subtype="pdf", filename=name)
    return message.as_bytes()


def symlink(link: Path, target: Path) -> None:
    """Create a symlink or skip the test where the OS cannot."""
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"cannot create symlinks here: {exc}")


def expected_config(*ids: str) -> str:
    lines = ["suppliers:"]
    for supplier_id in ids:
        lines += [f"  - id: {supplier_id}", f"    name: Fiktivna firma {supplier_id} s.r.o."]
    return "\n".join(lines) + "\n"
