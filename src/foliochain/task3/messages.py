"""E-mail messages as a source of attachments, separate from where the messages come from.

:class:`MessageSource` yields raw messages; :class:`EmlFolderSource` reads ``.eml`` files from a folder inside
the working directory. A read-only IMAP source can implement the same interface later. :func:`parse_message`
turns raw bytes into headers and attachments. Message content is untrusted data: it is only ever returned in
named fields and never interpreted.
"""

from __future__ import annotations

import email
import re
from collections.abc import Iterator
from dataclasses import dataclass
from email import policy
from email.message import EmailMessage
from typing import Protocol

from foliochain.task3.workspace import Skipped, Workspace

_UNSAFE_NAME_CHARS = re.compile(r"[^A-Za-z0-9._ +-]")
_MAX_NAME = 120
DEFAULT_ATTACHMENT_NAME = "attachment"


@dataclass(frozen=True)
class RawMessage:
    """One message from a source: where it came from (for the report) and its bytes."""

    source: str
    data: bytes


class MessageSource(Protocol):
    """Anything that yields raw e-mail messages without changing them (a folder of ``.eml`` files, IMAP later)."""

    skipped: Skipped

    def messages(self) -> Iterator[RawMessage]: ...


class EmlFolderSource:
    """The ``.eml`` files under a folder of the working directory, in path order."""

    def __init__(self, workspace: Workspace, folder: str) -> None:
        self.workspace = workspace
        self.folder = folder
        self.skipped = Skipped()

    def messages(self) -> Iterator[RawMessage]:
        for relative, resolved in self.workspace.walk_files(self.folder, self.skipped):
            if relative.lower().endswith(".eml"):
                yield RawMessage(relative, resolved.read_bytes())


@dataclass(frozen=True)
class Attachment:
    filename: str
    data: bytes


@dataclass(frozen=True)
class ParsedMessage:
    message_id: str | None
    sender: str | None
    subject: str | None
    date: str | None
    attachments: tuple[Attachment, ...]


def _header(message: EmailMessage, name: str) -> str | None:
    try:
        value = message.get(name)
    except (ValueError, TypeError, IndexError):  # a malformed header must not stop the whole extraction
        return None
    if value is None:
        return None
    text = " ".join(str(value).split())
    return text or None


def _attachment_parts(part: EmailMessage) -> Iterator[EmailMessage]:
    """The leaf attachments of a part, also inside nested multipart containers (e.g. ``multipart/signed`` around
    ``multipart/mixed``); the body parts each container picks (text, html, alternative, related) are left out."""
    for child in part.iter_attachments():
        if child.get_content_maintype() == "multipart":
            yield from _attachment_parts(child)
        elif not child.is_multipart():
            yield child


def parse_message(data: bytes) -> ParsedMessage:
    """Headers (Message-ID, From, Subject, Date as found) and the attachments of one message."""
    message = email.message_from_bytes(data, policy=policy.default)
    assert isinstance(message, EmailMessage)
    attachments = []
    for part in _attachment_parts(message):
        payload = part.get_payload(decode=True)
        if not isinstance(payload, bytes):
            continue
        attachments.append(Attachment(part.get_filename() or DEFAULT_ATTACHMENT_NAME, payload))
    return ParsedMessage(
        message_id=_header(message, "Message-ID"),
        sender=_header(message, "From"),
        subject=_header(message, "Subject"),
        date=_header(message, "Date"),
        attachments=tuple(attachments),
    )


def safe_filename(name: str) -> str:
    """An attachment file name that stays in its target folder.

    Directory parts (``/`` or ``\\``) and a drive prefix are stripped, leading dots are removed (so no ``..``
    and no hidden files), characters outside a small ASCII set become ``_`` and the name is shortened.
    """
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    base = base.rsplit(":", 1)[-1]
    base = _UNSAFE_NAME_CHARS.sub("_", base).strip(" .")
    base = base.lstrip(".")
    if len(base) > _MAX_NAME:
        stem, dot, suffix = base.rpartition(".")
        base = (stem[: _MAX_NAME - len(suffix) - 1] + dot + suffix) if dot and len(suffix) <= 10 else base[:_MAX_NAME]
    return base or DEFAULT_ATTACHMENT_NAME
