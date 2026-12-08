"""The deterministic folio steps behind the ``folio-tools`` MCP server, as plain Python.

:class:`FolioTools` holds one working directory; each public method is one tool, returns JSON-serialisable data
(amounts as decimal strings) and raises :class:`~foliochain.task3.workspace.ToolInputError` for a refused call.
List, extract, move and record are mutating; query, completeness and VAT never write anything.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import time
from collections import defaultdict
from datetime import date
from decimal import MAX_EMAX, MIN_EMIN, Decimal, localcontext
from pathlib import Path
from typing import Any

import yaml

from foliochain.demo import InvalidMonthError, parse_month
from foliochain.task1.tools import NET_TO_GROSS, VAT_RATES, calculate_vat
from foliochain.task1.tools import ToolInputError as VatInputError
from foliochain.task3 import index as idx
from foliochain.task3.messages import EmlFolderSource, MessageSource, parse_message, safe_filename
from foliochain.task3.workspace import Skipped, ToolInputError, Workspace, sha256_file

# Names of the tools, defined once; the loader's read-only set is READ_ONLY_TOOLS.
LIST = "list_month_documents"
EXTRACT = "extract_email_attachments"
MOVE = "move_document"
RECORD = "record_document"
COMPLETENESS = "check_completeness"
VAT = "calculate_vat_totals"
QUERY = "query_index"
MUTATING_TOOLS = (LIST, EXTRACT, MOVE, RECORD)
READ_ONLY_TOOLS = (QUERY, COMPLETENESS, VAT)

# Document files in a month folder (#3 renders PDF and JPG; the others are common scan formats).
DOCUMENT_EXTENSIONS = frozenset({".pdf", ".jpg", ".jpeg", ".png", ".tif", ".tiff", ".webp", ".heic"})
# The expected-suppliers config of #3, inside the month folder.
EXPECTED_SUPPLIERS_FILE = "expected-monthly.yaml"

QUERY_ROW_LIMIT = 200
QUERY_TIME_LIMIT = 5.0
CURRENT_LOCATIONS = "current_locations"

_AMOUNT_RE = re.compile(r"-?[0-9]+(\.[0-9]{1,2})?")
_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_MAX_TEXT = 200


def check_month(month: object) -> str:
    try:
        parse_month(month)  # type: ignore[arg-type]
    except InvalidMonthError as exc:
        raise ToolInputError(str(exc)) from None
    return month  # type: ignore[return-value]


def _text(value: object, what: str, *, optional: bool = False) -> str | None:
    if value is None and optional:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > _MAX_TEXT:
        raise ToolInputError(f"{what} must be a non-empty string of at most {_MAX_TEXT} characters")
    return value.strip()


def _amount(value: object, what: str) -> str:
    if not isinstance(value, str) or not _AMOUNT_RE.fullmatch(value):
        raise ToolInputError(f"{what} must be a decimal string with at most two decimals, e.g. '123.45' or '-10.5'")
    return str(Decimal(value).quantize(Decimal("0.01")))


def _iso_date(value: object, what: str) -> str:
    if not isinstance(value, str) or not _DATE_RE.fullmatch(value):
        raise ToolInputError(f"{what} must be a date in the form YYYY-MM-DD")
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise ToolInputError(f"{what} {value!r} is not a valid calendar date") from None


def _valid(workspace: Workspace, path: str, sha256: str) -> bool:
    """A stored location is valid while the file there is inside the root and still hashes to its identity."""
    return workspace.hash_location(path) == sha256


class FolioTools:
    """The tools of one working directory. Each call opens the index anew, so a new instance is a restart."""

    def __init__(self, root: str | os.PathLike[str]) -> None:
        self.workspace = Workspace(root)

    # list_month_documents (mutating)

    def list_month_documents(self, month: str) -> dict[str, Any]:
        month = check_month(month)
        ws = self.workspace
        folder = ws.user_path(month, "month folder")
        resolved = ws.contained(folder)
        if resolved is None or not resolved.is_dir():
            raise ToolInputError(f"month folder {folder}/ does not exist in the working directory")
        skipped = Skipped()
        files = [
            (relative, path)
            for relative, path in ws.walk_files(folder, skipped)
            if Path(relative).suffix.lower() in DOCUMENT_EXTENSIONS
        ]
        documents = []
        with idx.open_writable(ws, create=True) as conn:
            seen = set()
            for relative, path in files:
                digest = sha256_file(path)
                size = path.stat().st_size
                idx.ensure_identity(conn, digest, month, size, relative)
                idx.set_location(conn, relative, digest)
                seen.add(relative)
                documents.append(
                    {
                        "path": relative,
                        "size": size,
                        "extension": Path(relative).suffix.lower().lstrip("."),
                        "sha256": digest,
                        "classified": idx.is_classified(conn, digest),
                    }
                )
            # Stored locations under the folder that the walk did not return (moved there with another extension,
            # deleted, replaced, now a symlink out of the root) are checked one by one.
            prefix = f"{folder}/"
            unseen = [p for p, _ in idx.stored_locations(conn) if p.startswith(prefix) and p not in seen]
            dropped = [p for p in unseen if idx.reconcile_location(conn, ws, p, month) is None]
            by_hash: dict[str, list[str]] = defaultdict(list)
            for doc in documents:
                by_hash[doc["sha256"]].append(doc["path"])
        return {
            "month": month,
            "folder": folder,
            "documents": documents,
            "byte_duplicates": [{"sha256": h, "paths": p} for h, p in sorted(by_hash.items()) if len(p) > 1],
            "dropped_locations": dropped,
            "skipped": skipped.entries,
        }

    # extract_email_attachments (mutating)

    def extract_email_attachments(self, source_folder: str, target_folder: str, month: str) -> dict[str, Any]:
        month = check_month(month)
        ws = self.workspace
        source = ws.user_path(source_folder, "source_folder")
        target = ws.user_path(target_folder, "target_folder")
        source_dir = ws.contained(source)
        if source_dir is None or not source_dir.is_dir():
            raise ToolInputError(f"source folder {source}/ does not exist in the working directory")
        target_dir = ws.contained(target)
        if target_dir is None or (target_dir.exists() and not target_dir.is_dir()):
            raise ToolInputError(f"target folder {target} is not a folder")
        return self.extract_from(EmlFolderSource(ws, source), target, month)

    def extract_from(self, source: MessageSource, target: str, month: str) -> dict[str, Any]:
        """Extract the attachments of every message of ``source`` into the folder ``target`` (already checked)."""
        ws = self.workspace
        messages = []
        with idx.open_writable(ws, create=True) as conn:
            for raw in source.messages():
                parsed = parse_message(raw.data)
                attachments = []
                for attachment in parsed.attachments:
                    digest = _sha256(attachment.data)
                    valid = None
                    for path, _ in idx.stored_locations(conn, digest):
                        if idx.reconcile_location(conn, ws, path, month) == digest and valid is None:
                            valid = path
                    if valid is not None:
                        status, path = "already_indexed", valid
                    else:
                        status, path = "saved", self._save(target, attachment.filename, attachment.data)
                        idx.ensure_identity(conn, digest, month, len(attachment.data), path)
                        idx.set_location(conn, path, digest)
                    idx.add_origin(
                        conn,
                        digest,
                        message_id=parsed.message_id,
                        sender=parsed.sender,
                        subject=parsed.subject,
                        date=parsed.date,
                        attachment_name=attachment.filename,
                    )
                    attachments.append(
                        {
                            "attachment_name": attachment.filename,
                            "path": path,
                            "size": len(attachment.data),
                            "sha256": digest,
                            "status": status,
                        }
                    )
                messages.append(
                    {
                        "source": raw.source,
                        "message_id": parsed.message_id,
                        "from": parsed.sender,
                        "subject": parsed.subject,
                        "date": parsed.date,
                        "attachments": attachments,
                    }
                )
        return {"month": month, "target_folder": target, "messages": messages, "skipped": source.skipped.entries}

    def _save(self, target: str, filename: str, data: bytes) -> str:
        """Write a new file into ``target`` under a safe, unused name and return its relative path."""
        ws = self.workspace
        directory = self._make_folders(target)
        name = safe_filename(filename)
        stem, suffix = (name[: -len(Path(name).suffix)], Path(name).suffix) if Path(name).suffix else (name, "")
        for number in range(10_000):
            candidate = name if number == 0 else f"{stem}-{number}{suffix}"
            path = directory / candidate
            if os.path.lexists(path):
                continue
            relative = candidate if target == "." else f"{target}/{candidate}"
            if ws.contained(relative) != path:
                continue
            try:
                with path.open("xb") as handle:  # never onto an existing file
                    handle.write(data)
            except FileExistsError:
                continue
            return relative
        raise ToolInputError(f"no free file name for {name} in {target}/")

    def _make_folders(self, target: str) -> Path:
        """Create the missing folders of ``target`` one by one, each checked to stay inside the root."""
        ws = self.workspace
        current = ws.root
        relative = ""
        for part in [] if target == "." else target.split("/"):
            relative = f"{relative}/{part}" if relative else part
            if ws.contained(relative) is None:
                raise ToolInputError(f"folder {relative} resolves outside the working directory")
            current = ws.root / relative
            if not current.exists():
                current.mkdir()
            elif not current.is_dir():
                raise ToolInputError(f"{relative} exists and is not a folder")
        return current.resolve()

    # move_document (mutating)

    def move_document(self, source: str, target: str) -> dict[str, Any]:
        ws = self.workspace
        source = ws.user_path(source, "source")
        target = ws.user_path(target, "target")
        list_first = "List or extract the month first, so the index knows the file as it is now."
        with idx.open_writable(ws, create=False) as conn:
            digest = idx.location_hash(conn, source)
            if digest is None:
                raise ToolInputError(f"{source} is not an indexed document location. {list_first}")
            source_path = ws.root / source
            if source_path.is_symlink() or not _valid(ws, source, digest):
                raise ToolInputError(f"{source} is missing or its content changed since it was indexed. {list_first}")
            target_path = ws.root / target
            if os.path.lexists(target_path):
                raise ToolInputError(f"target {target} already exists; choose another path")
            # A stale stored location at the target path (its file is gone) is replaced by the moved file.
            idx.drop_location(conn, target)
            conn.execute("UPDATE locations SET path = ? WHERE path = ?", (target, source))
            created = self._make_target_parents(target)
            try:
                _move_no_clobber(source_path, target_path)
            except OSError as exc:
                _remove_folders(created)
                raise ToolInputError(f"cannot move {source} to {target} ({exc.strerror or 'error'})") from None
            # Anything failing from here on (hashing, a changed file, the commit) puts the file back, so the
            # rolled-back index and the files agree again.
            try:
                moved = sha256_file(target_path)
                if moved != digest:  # changed between the check and the move
                    raise ToolInputError(f"{source} changed while it was being moved. {list_first}")
                conn.execute("COMMIT")
            except BaseException:
                _undo_move(source, target, source_path, target_path, created)
                raise
        return {"old_path": source, "new_path": target, "sha256": moved}

    def _make_target_parents(self, target: str) -> list[Path]:
        """Create the missing parent folders of ``target``; return them, deepest last, for a rollback."""
        ws = self.workspace
        parent = target.rpartition("/")[0]
        created = []
        relative = ""
        try:
            for part in parent.split("/") if parent else []:
                relative = f"{relative}/{part}" if relative else part
                if ws.contained(relative) is None:
                    raise ToolInputError(f"folder {relative} resolves outside the working directory")
                path = ws.root / relative
                if not path.exists():
                    path.mkdir()
                    created.append(path)
                elif not path.is_dir():
                    raise ToolInputError(f"{relative} exists and is not a folder")
        except BaseException:
            _remove_folders(created)
            raise
        return created

    # record_document (mutating, index only)

    def record_document(
        self,
        path: str,
        supplier_id: str,
        document_type: str,
        issue_date: str,
        net: str,
        vat: str,
        gross: str,
        currency: str,
        invoice_number: str | None = None,
        month: str | None = None,
    ) -> dict[str, Any]:
        ws = self.workspace
        path = ws.user_path(path, "path")
        values = {
            "supplier_id": _text(supplier_id, "supplier_id"),
            "document_type": _text(document_type, "document_type"),
            "invoice_number": _text(invoice_number, "invoice_number", optional=True),
            "issue_date": _iso_date(issue_date, "issue_date"),
            "net": _amount(net, "net"),
            "vat": _amount(vat, "vat"),
            "gross": _amount(gross, "gross"),
            "currency": _text(currency, "currency"),
        }
        override = None if month is None else check_month(month)
        with idx.open_writable(ws, create=False) as conn:
            digest = idx.location_hash(conn, path)
            if digest is None:
                raise ToolInputError(f"{path} is not an indexed document location; list or extract its month first")
            if not _valid(ws, path, digest):
                raise ToolInputError(
                    f"{path} is missing or its content changed since the last list; list the month again first"
                )
            conn.execute(
                "UPDATE identities SET classified = 1, supplier_id = :supplier_id, document_type = :document_type, "
                "invoice_number = :invoice_number, issue_date = :issue_date, net = :net, vat = :vat, "
                "gross = :gross, currency = :currency WHERE sha256 = :sha256",
                values | {"sha256": digest},
            )
            if override is not None:
                conn.execute("UPDATE identities SET month = ? WHERE sha256 = ?", (override, digest))
            (current_month,) = conn.execute("SELECT month FROM identities WHERE sha256 = ?", (digest,)).fetchone()
        return {"path": path, "sha256": digest, "month": current_month} | values

    # check_completeness (read-only)

    def check_completeness(self, month: str) -> dict[str, Any]:
        month = check_month(month)
        ws = self.workspace
        with idx.open_read_only(ws) as conn:
            expected = self._expected_suppliers(month)
            rows = conn.execute(
                "SELECT i.sha256, i.classified, i.supplier_id, i.invoice_number, l.path "
                "FROM identities i JOIN locations l ON l.sha256 = i.sha256 WHERE i.month = ? ORDER BY l.path",
                (month,),
            ).fetchall()
        current: dict[str, dict[str, Any]] = {}
        for digest, classified, supplier_id, invoice_number, path in rows:
            if not _valid(ws, path, digest):
                continue  # stale; the next list or extract reconciles it
            entry = current.setdefault(
                digest,
                {"classified": bool(classified), "supplier_id": supplier_id, "invoice": invoice_number, "paths": []},
            )
            entry["paths"].append(path)
        suppliers = {e["supplier_id"] for e in current.values() if e["classified"] and e["supplier_id"]}
        byte_groups = [
            {"kind": "byte", "sha256": digest, "supplier_id": e["supplier_id"], "locations": e["paths"]}
            for digest, e in sorted(current.items())
            if len(e["paths"]) > 1
        ]
        business: dict[tuple[str, str], list[str]] = defaultdict(list)
        for digest, e in sorted(current.items()):
            if e["classified"] and e["supplier_id"] and e["invoice"]:
                business[(e["supplier_id"], e["invoice"])].append(digest)
        business_groups = [
            {
                "kind": "business",
                "supplier_id": supplier_id,
                "invoice_number": invoice,
                "identities": [{"sha256": d, "locations": current[d]["paths"]} for d in digests],
                "locations": sorted(p for d in digests for p in current[d]["paths"]),
            }
            for (supplier_id, invoice), digests in sorted(business.items())
            if len(digests) > 1
        ]
        return {
            "month": month,
            "config": self._config_relative(month),
            "present": [s for s in expected if s in suppliers],
            "missing": [s for s in expected if s not in suppliers],
            "unexpected": sorted(suppliers - set(expected)),
            "unclassified": [
                {"path": p, "sha256": d} for d, e in sorted(current.items()) if not e["classified"] for p in e["paths"]
            ],
            "duplicates": byte_groups + business_groups,
        }

    def _config_relative(self, month: str) -> str:
        return f"{month}/{EXPECTED_SUPPLIERS_FILE}"

    def _expected_suppliers(self, month: str) -> list[str]:
        """The supplier ids of #3's expected-suppliers config, in config order; a tool error names the path."""
        ws = self.workspace
        relative = self._config_relative(month)
        path = ws.internal_path(ws.root / relative, "expected-suppliers config")
        if ws.is_internal(path):
            raise ToolInputError(f"expected-suppliers config {relative} points into the index folder; refusing")
        if not path.is_file():
            raise ToolInputError(f"expected-suppliers config {relative} does not exist")
        malformed = f"expected-suppliers config {relative} is malformed: "
        try:
            data = yaml.safe_load(path.read_bytes())
        except (yaml.YAMLError, OSError, UnicodeDecodeError):
            raise ToolInputError(malformed + "not readable YAML") from None
        if not isinstance(data, dict) or not isinstance(data.get("suppliers"), list):
            raise ToolInputError(malformed + "expected a mapping with a 'suppliers' list")
        ids = []
        for entry in data["suppliers"]:
            supplier_id = entry.get("id") if isinstance(entry, dict) else None
            if not isinstance(supplier_id, str) or not supplier_id.strip():
                raise ToolInputError(malformed + "every supplier needs a non-empty string 'id'")
            if supplier_id in ids:
                raise ToolInputError(malformed + f"supplier id {supplier_id!r} appears twice")
            ids.append(supplier_id)
        return ids

    # calculate_vat_totals (read-only, no files)

    @staticmethod
    def calculate_vat_totals(lines: list[dict[str, Any]]) -> dict[str, Any]:
        if not isinstance(lines, list):
            raise ToolInputError("lines must be a list of {net, rate} objects")
        computed = []
        for number, line in enumerate(lines, start=1):
            if not isinstance(line, dict) or set(line) != {"net", "rate"}:
                raise ToolInputError(f"line {number} must be an object with exactly 'net' and 'rate'")
            try:
                computed.append(calculate_vat(line["net"], line["rate"], NET_TO_GROSS))
            except VatInputError as exc:
                raise ToolInputError(f"line {number}: {exc}") from None
        digits = max((len(c["gross"]) for c in computed), default=1) + len(str(len(computed))) + 10
        zero = Decimal("0.00")
        with localcontext(prec=digits, Emax=MAX_EMAX, Emin=MIN_EMIN):
            total = [zero, zero, zero]
            by_rate: dict[int, list[Decimal]] = {}
            for c in computed:
                values = (Decimal(c["net"]), Decimal(c["vat"]), Decimal(c["gross"]))
                sums = by_rate.setdefault(int(c["rate"]), [zero, zero, zero])
                for i, value in enumerate(values):
                    total[i] += value
                    sums[i] += value

            def as_json(sums: list[Decimal]) -> dict[str, str]:
                return {key: str(value) for key, value in zip(("net", "vat", "gross"), sums, strict=True)}

            return {
                "lines": computed,
                "by_rate": {str(rate): as_json(by_rate[rate]) for rate in sorted(by_rate, reverse=True)},
                "total": as_json(total),
            }

    # query_index (read-only)

    def query_index(self, sql: str) -> dict[str, Any]:
        if not isinstance(sql, str) or not sql.strip():
            raise ToolInputError("sql must be one SELECT statement")
        ws = self.workspace
        with idx.open_read_only(ws) as conn:
            stored = conn.execute(
                "SELECT l.path, l.sha256, i.month FROM locations l JOIN identities i ON i.sha256 = l.sha256"
            ).fetchall()
            conn.execute(f"CREATE TEMP TABLE {CURRENT_LOCATIONS} (path TEXT PRIMARY KEY, sha256 TEXT, month TEXT)")
            conn.executemany(
                f"INSERT INTO temp.{CURRENT_LOCATIONS} VALUES (?, ?, ?)",
                [row for row in stored if _valid(ws, row[0], row[1])],
            )
            conn.execute("PRAGMA query_only = ON")
            conn.set_authorizer(_select_only)
            deadline = time.monotonic() + QUERY_TIME_LIMIT
            conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 10_000)
            try:
                cursor = conn.execute(sql)
                if cursor.description is None:
                    raise ToolInputError("only a SELECT statement that returns rows is allowed")
                columns = [c[0] for c in cursor.description]
                rows = cursor.fetchmany(QUERY_ROW_LIMIT + 1)
            except sqlite3.ProgrammingError as exc:
                if "one statement" in str(exc):
                    raise ToolInputError("exactly one SELECT statement is allowed") from None
                raise ToolInputError(f"query refused: {exc}") from None
            except sqlite3.DatabaseError as exc:
                raise ToolInputError(f"query refused: {exc}") from None
        truncated = len(rows) > QUERY_ROW_LIMIT
        return {
            "columns": columns,
            "rows": [dict(zip(columns, map(_json_value, row), strict=True)) for row in rows[:QUERY_ROW_LIMIT]],
            "row_count": min(len(rows), QUERY_ROW_LIMIT),
            "truncated": truncated,
            "row_limit": QUERY_ROW_LIMIT,
        }


_ALLOWED_ACTIONS = frozenset({sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION})
_RECURSIVE = getattr(sqlite3, "SQLITE_RECURSIVE", 33)


def _select_only(action: int, *_: object) -> int:
    """SQLite authorizer: reading and functions only; writes, ATTACH, PRAGMA and DDL are denied."""
    return sqlite3.SQLITE_OK if action in _ALLOWED_ACTIONS or action == _RECURSIVE else sqlite3.SQLITE_DENY


def _json_value(value: object) -> object:
    return value.hex() if isinstance(value, bytes) else value


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _move_no_clobber(source: Path, target: Path) -> None:
    """Move a file without ever replacing an existing target (hard link, then unlink the source).

    If the move fails, the target this call created is removed again and the source is left as it was.
    """
    try:
        os.link(source, target, follow_symlinks=False)
    except FileExistsError:
        raise
    except OSError:  # no hard links here (another filesystem, FAT): copy into a new file instead
        _copy_to_new_file(source, target)
    try:
        os.unlink(source)
    except BaseException:
        _discard(target)
        raise


def _copy_to_new_file(source: Path, target: Path) -> None:
    """Copy ``source`` into a new file ``target``; a partial copy is removed when the copy fails."""
    with source.open("rb") as src:
        dst = target.open("xb")  # FileExistsError before anything is created
        try:
            with dst:
                while chunk := src.read(1 << 20):
                    dst.write(chunk)
        except BaseException:
            _discard(target)
            raise


def _discard(created: Path) -> None:
    """Remove a file this tool created moments ago (a hard link or a copy, never the only copy of a document)."""
    try:
        os.unlink(created)
    except OSError:
        pass


def _undo_move(source: str, target: str, source_path: Path, target_path: Path, created: list[Path]) -> None:
    """Put a moved file back at its source and remove the folders the move created."""
    try:
        _move_no_clobber(target_path, source_path)
    except OSError as exc:
        raise ToolInputError(
            f"the move of {source} failed and the file could not be put back ({exc.strerror or 'error'}); "
            f"it is now at {target} and the index was not changed. List the month again."
        ) from None
    _remove_folders(created)


def _remove_folders(created: list[Path]) -> None:
    for folder in reversed(created):
        try:
            folder.rmdir()
        except OSError:
            pass


__all__ = ["FolioTools", "MUTATING_TOOLS", "READ_ONLY_TOOLS", "VAT_RATES"]
