"""The deterministic folio steps behind the ``folio-tools`` MCP server, as plain Python.

:class:`FolioTools` holds one working directory; each public method is one tool, returns JSON-serialisable data
(amounts as decimal strings) and raises :class:`~foliochain.task3.workspace.ToolInputError` for a refused call.
List, extract, move and record are mutating; query, completeness and VAT never write anything.

The document tools of the monthly graph (#9) work on rows of the ``documents`` table, keyed by document id:
collect, move/copy by id, record entry, write a new file and rename a folder are mutating; read document, list
folder and expected suppliers are read-only. They never delete a document, never overwrite a file and never
write into a month's input folder (a top-level ``YYYY-MM/``). A repeated call after a partial failure finishes
the operation: a destination that already holds the same content counts as done.
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
import sqlite3
import time
import uuid
from collections import defaultdict
from datetime import UTC, date, datetime
from decimal import MAX_EMAX, MIN_EMIN, Decimal, localcontext
from pathlib import Path
from typing import Any

import yaml

from foliochain.demo import InvalidMonthError, parse_month
from foliochain.task1.tools import NET_TO_GROSS, VAT_RATES, calculate_vat
from foliochain.task1.tools import ToolInputError as VatInputError
from foliochain.task3 import index as idx
from foliochain.task3.accounting import correct
from foliochain.task3.messages import EmlFolderSource, MessageSource, parse_message, safe_filename
from foliochain.task3.workspace import INDEX_DIR, Skipped, ToolInputError, Workspace, sha256_file

# Names of the tools, defined once; the loader's read-only set is READ_ONLY_TOOLS.
LIST = "list_month_documents"
EXTRACT = "extract_email_attachments"
MOVE = "move_document"
RECORD = "record_document"
COMPLETENESS = "check_completeness"
VAT = "calculate_vat_totals"
QUERY = "query_index"
COLLECT = "collect_email_documents"
MOVE_BY_ID = "move_document_by_id"
COPY_BY_ID = "copy_document_by_id"
RECORD_ENTRY = "record_document_entry"
WRITE_FILE = "write_new_file"
RENAME_FOLDER = "rename_folder"
READ_DOCUMENT = "read_document"
LIST_FOLDER = "list_folder"
SUPPLIERS = "expected_suppliers"
INDEX_ACCOUNTING = "index_month_accounting"
MUTATING_TOOLS = (
    LIST,
    EXTRACT,
    MOVE,
    RECORD,
    COLLECT,
    MOVE_BY_ID,
    COPY_BY_ID,
    RECORD_ENTRY,
    WRITE_FILE,
    RENAME_FOLDER,
    INDEX_ACCOUNTING,
)
READ_ONLY_TOOLS = (QUERY, COMPLETENESS, VAT, READ_DOCUMENT, LIST_FOLDER, SUPPLIERS)

# Statuses a document row can be recorded with (the graph's statuses, see the task3 README).
DOCUMENT_STATUSES = frozenset(
    {
        "collected",
        "classified",
        "unclear",
        "decided",
        "excluding",
        "excluded",
        "duplicating",
        "duplicate",
        "filing",
        "filed",
        "recorded",
        "packaged",
    }
)
CLASSIFICATION_FIELDS = (
    "document_type",
    "supplier",
    "document_number",
    "issue_date",
    "net",
    "vat_rate",
    "vat",
    "total",
    "currency",
)
CURRENT_DOCUMENTS = "current_documents"
# Temporary files of write_new_file, inside the index folder.
TEMPORARY_DIR = "tmp"
_INPUT_FOLDER_RE = re.compile(r"[0-9]{4}-[0-9]{2}")
_RATE_RE = re.compile(r"[0-9]+(\.[0-9]{1,4})?")
_DOC_ID_RE = re.compile(r"[0-9a-f]{16}")
# Whether os.rename refuses an existing target (Windows); elsewhere it replaces it, so it is never used to publish.
RENAME_NEVER_REPLACES = os.name == "nt"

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
            documents = idx.month_documents(conn, month)
            if documents:
                return self._document_completeness(month, expected, documents)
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

    def _document_completeness(
        self, month: str, expected: list[str], documents: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """Completeness over the ``documents`` rows of a month (#9): only counted rows whose file is current."""
        ws = self.workspace
        current = [d for d in documents if d["counted"] and ws.hash_location(str(d["path"])) == d["sha256"]]
        classified = [d for d in current if d["classified"] and d["supplier"]]
        suppliers = {str(d["supplier"]) for d in classified}
        by_hash: dict[str, list[dict[str, Any]]] = defaultdict(list)
        by_number: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        for doc in current:
            by_hash[str(doc["sha256"])].append(doc)
        for doc in classified:
            if doc["document_number"]:
                by_number[(str(doc["supplier"]), str(doc["document_number"]))].append(doc)
        duplicates = [
            {"kind": "byte", "sha256": digest, "doc_ids": [d["doc_id"] for d in docs]}
            for digest, docs in sorted(by_hash.items())
            if len(docs) > 1
        ] + [
            {"kind": "business", "supplier": key[0], "document_number": key[1], "doc_ids": [d["doc_id"] for d in docs]}
            for key, docs in sorted(by_number.items())
            if len(docs) > 1
        ]
        return {
            "month": month,
            "config": self._config_relative(month),
            "present": [s for s in expected if s in suppliers],
            "missing": [s for s in expected if s not in suppliers],
            "unexpected": sorted(suppliers - set(expected)),
            "unclassified": [{"doc_id": d["doc_id"], "path": d["path"]} for d in current if not d["classified"]],
            "duplicates": duplicates,
            "counted_documents": len(current),
            "not_counted_documents": len(documents) - len([d for d in documents if d["counted"]]),
        }

    def _config_relative(self, month: str) -> str:
        return f"{month}/{EXPECTED_SUPPLIERS_FILE}"

    def _expected_suppliers(self, month: str) -> list[str]:
        """The supplier ids of #3's expected-suppliers config, in config order; a tool error names the path."""
        return [entry["id"] for entry in self._expected_supplier_entries(month)]

    def _expected_supplier_entries(self, month: str) -> list[dict[str, str | None]]:
        """``{id, name}`` of every supplier in the expected-suppliers config, in config order."""
        return [{"id": entry["id"], "name": entry["name"]} for entry in self._supplier_config(month)]

    def _supplier_config(self, month: str) -> list[dict[str, str | None]]:
        """``{id, name, category}`` of every supplier in the expected-suppliers config, in config order."""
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
        ids: list[str] = []
        entries: list[dict[str, str | None]] = []
        for entry in data["suppliers"]:
            supplier_id = entry.get("id") if isinstance(entry, dict) else None
            if not isinstance(supplier_id, str) or not supplier_id.strip():
                raise ToolInputError(malformed + "every supplier needs a non-empty string 'id'")
            if supplier_id in ids:
                raise ToolInputError(malformed + f"supplier id {supplier_id!r} appears twice")
            ids.append(supplier_id)
            name, category = entry.get("name"), entry.get("category")
            entries.append(
                {
                    "id": supplier_id,
                    "name": name[:_MAX_TEXT] if isinstance(name, str) else None,
                    "category": category[:_MAX_TEXT] if isinstance(category, str) and category.strip() else None,
                }
            )
        return entries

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
            columns = ", ".join(idx.DOCUMENT_COLUMNS)
            if idx.has_documents(conn):
                conn.execute(f"CREATE TEMP TABLE {CURRENT_DOCUMENTS} AS SELECT {columns} FROM documents WHERE 0")
                documents = conn.execute(f"SELECT {columns} FROM documents WHERE counted = 1").fetchall()
            else:  # a V1 index: no documents yet, the temporary table is empty
                conn.execute(f"CREATE TEMP TABLE {CURRENT_DOCUMENTS} ({columns})")
                documents = []
            path_at = idx.DOCUMENT_COLUMNS.index("path")
            sha_at = idx.DOCUMENT_COLUMNS.index("sha256")
            conn.executemany(
                f"INSERT INTO temp.{CURRENT_DOCUMENTS} VALUES ({', '.join('?' * len(idx.DOCUMENT_COLUMNS))})",
                [row for row in documents if _valid(ws, row[path_at], row[sha_at])],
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

    # Documents of the monthly graph (#9)

    def collect_email_documents(self, month: str, source_folder: str, target_folder: str) -> dict[str, Any]:
        """Extract every attachment of the ``.eml`` files under ``source_folder`` into its own folder, one row each.

        Source order: ``.eml`` files sorted by file name (then path), attachments by position in the message.
        """
        month = check_month(month)
        ws = self.workspace
        source = ws.user_path(source_folder, "source_folder")
        target = self._output_path(target_folder, "target_folder")
        source_dir = ws.contained(source)
        if source_dir is None or not source_dir.is_dir():
            raise ToolInputError(f"source folder {source}/ does not exist in the working directory")
        skipped = Skipped()
        emls = [
            (relative, path) for relative, path in ws.walk_files(source, skipped) if relative.lower().endswith(".eml")
        ]
        emls.sort(key=lambda item: (item[0].rsplit("/", 1)[-1], item[0]))
        documents = []
        with idx.open_writable(ws, create=True) as conn:
            for relative, path in emls:
                parsed = parse_message(path.read_bytes())
                for position, attachment in enumerate(parsed.attachments, start=1):
                    digest = _sha256(attachment.data)
                    doc_id = document_id(digest, relative, position)
                    row = idx.document_row(conn, doc_id)
                    if row is None:
                        stored = f"{target}/{doc_id}/{safe_filename(attachment.filename)}"
                        self._write_new(stored, attachment.data)  # the whole path is checked, not only target
                        conn.execute(
                            "INSERT INTO documents (doc_id, month, sha256, source_eml, attachment_position, "
                            "attachment_name, media_type, path) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                            (
                                doc_id,
                                month,
                                digest,
                                relative,
                                position,
                                attachment.filename[:_MAX_TEXT],
                                media_type(attachment.data),
                                stored,
                            ),
                        )
                        row = idx.document_row(conn, doc_id)
                        status = "saved"
                    else:
                        status = "already_collected"
                    assert row is not None
                    documents.append(_document_json(row) | {"collect_status": status})
        return {"month": month, "source_folder": source, "documents": documents, "skipped": skipped.entries}

    def read_document(self, doc_id: str) -> dict[str, Any]:
        """The content of one document (base64) with its media type, checked against its SHA-256."""
        ws = self.workspace
        doc_id = _check_doc_id(doc_id)
        with idx.open_read_only(ws) as conn:
            row = self._row(conn, doc_id)
        resolved = ws.contained(str(row["path"]))
        if resolved is None or not resolved.is_file():
            raise ToolInputError(f"document {doc_id} is missing at {row['path']}")
        data = resolved.read_bytes()
        if _sha256(data) != row["sha256"]:
            raise ToolInputError(f"document {doc_id} at {row['path']} changed since it was collected")
        return _document_json(row) | {"data_base64": base64.b64encode(data).decode("ascii")}

    def move_document_by_id(self, doc_id: str, target: str) -> dict[str, Any]:
        """Move a document to ``target`` and update its indexed path; a repeated call finishes a partial move."""
        ws = self.workspace
        doc_id = _check_doc_id(doc_id)
        target = self._output_path(target, "target")
        with idx.open_writable(ws, create=False) as conn:
            row = self._row(conn, doc_id)
            digest, source = str(row["sha256"]), str(row["path"])
            if source == target:
                if ws.hash_location(target) != digest:
                    raise ToolInputError(f"document {doc_id} is missing at {target} or its content changed")
                return {"doc_id": doc_id, "old_path": source, "new_path": target, "status": "unchanged"}
            source_path, target_path = ws.root / source, ws.root / target
            if self._in_input_folder(source):
                raise ToolInputError(f"document {doc_id} at {source} is inside a month input folder; not moved")
            source_ok = not source_path.is_symlink() and ws.hash_location(source) == digest
            if os.path.lexists(target_path):
                if target_path.is_symlink() or ws.hash_location(target) != digest:
                    raise ToolInputError(f"target {target} already exists with other content; nothing was changed")
                if os.path.realpath(source_path) == os.path.realpath(target_path):
                    status = "unchanged"  # a folder link makes both names one directory entry: unlinking loses it
                else:
                    if source_ok:  # a crash between link and unlink: the move only needs its last step
                        os.unlink(source_path)
                    status = "completed"
            else:
                if not source_ok:
                    raise ToolInputError(f"document {doc_id} is missing at {source} or its content changed")
                self._destination(target)
                if self._publish(source_path, target_path, keep_source=False):  # linked: remove the source
                    os.unlink(source_path)
                status = "moved"
            idx.set_document_path(conn, doc_id, target)
        return {"doc_id": doc_id, "old_path": source, "new_path": target, "status": status}

    def copy_document_by_id(self, doc_id: str, target: str) -> dict[str, Any]:
        """Copy a document to ``target`` (a new file); an existing target is accepted only with the same content."""
        ws = self.workspace
        doc_id = _check_doc_id(doc_id)
        target = self._output_path(target, "target")
        with idx.open_read_only(ws) as conn:
            row = self._row(conn, doc_id)
        digest, source = str(row["sha256"]), str(row["path"])
        target_path = ws.root / target
        if os.path.lexists(target_path):
            if target_path.is_symlink() or ws.hash_location(target) != digest:
                raise ToolInputError(f"target {target} already exists with other content; nothing was changed")
            return {"doc_id": doc_id, "path": target, "sha256": digest, "status": "exists"}
        source_path = ws.contained(source)
        if source_path is None or ws.hash_location(source) != digest:
            raise ToolInputError(f"document {doc_id} is missing at {source} or its content changed")
        self._destination(target)
        self._publish(source_path, target_path, keep_source=True)
        if ws.hash_location(target) != digest:
            raise ToolInputError(f"the copy of {doc_id} at {target} does not match the document")
        return {"doc_id": doc_id, "path": target, "sha256": digest, "status": "copied"}

    def record_document_entry(
        self,
        doc_id: str,
        path: str,
        status: str,
        counted: bool,
        classification: dict[str, Any] | None = None,
        decision_source: str | None = None,
        duplicate_of: str | None = None,
    ) -> dict[str, Any]:
        """Record a document's current path, status, counted flag and classification; repeating it is harmless."""
        ws = self.workspace
        doc_id = _check_doc_id(doc_id)
        path = ws.user_path(path, "path")
        if status not in DOCUMENT_STATUSES:
            raise ToolInputError(f"status must be one of {', '.join(sorted(DOCUMENT_STATUSES))}")
        if not isinstance(counted, bool):
            raise ToolInputError("counted must be true or false")
        if decision_source not in (None, "model", "human"):
            raise ToolInputError("decision_source must be 'model', 'human' or null")
        if duplicate_of is not None:
            duplicate_of = _check_doc_id(duplicate_of)
        values = _classification(classification)
        with idx.open_writable(ws, create=False) as conn:
            row = self._row(conn, doc_id)
            if row["path"] != path:
                raise ToolInputError(f"document {doc_id} is indexed at {row['path']}, not at {path}; move it first")
            if ws.hash_location(path) != row["sha256"]:
                raise ToolInputError(f"document {doc_id} is missing at {path} or its content changed")
            if duplicate_of is not None and idx.document_row(conn, duplicate_of) is None:
                raise ToolInputError(f"duplicate_of {duplicate_of} is not a known document id")
            conn.execute(
                "UPDATE documents SET status = ?, counted = ?, decision_source = ?, duplicate_of = ? WHERE doc_id = ?",
                (status, int(counted), decision_source, duplicate_of, doc_id),
            )
            if values is not None:
                conn.execute(
                    "UPDATE documents SET classified = 1, "
                    + ", ".join(f"{name} = :{name}" for name in CLASSIFICATION_FIELDS)
                    + " WHERE doc_id = :doc_id",
                    values | {"doc_id": doc_id},
                )
            row = self._row(conn, doc_id)
        return _document_json(row)

    def index_month_accounting(self, month: str) -> dict[str, Any]:
        """Compute the accounting rows of a month's documents and write its readiness record (#10), in one commit.

        Category comes from the expected-suppliers config (none for a supplier not in it); corrected amounts,
        the discrepancy flag and the unavailable reason come from :func:`foliochain.task3.accounting.correct`.
        Repeating it replaces the month's accounting rows; documents rows are never changed.
        """
        month = check_month(month)
        categories = {entry["id"]: entry["category"] for entry in self._supplier_config(month)}
        indexed_at = datetime.now(UTC).replace(microsecond=0).isoformat()
        with idx.open_writable(self.workspace, create=False) as conn:
            rows = []
            for doc in idx.month_documents(conn, month):
                correction = correct(
                    classified=bool(doc["classified"]),
                    net=doc["net"],  # type: ignore[arg-type]
                    vat_rate=doc["vat_rate"],  # type: ignore[arg-type]
                    vat=doc["vat"],  # type: ignore[arg-type]
                    total=doc["total"],  # type: ignore[arg-type]
                )
                rows.append(
                    {
                        "doc_id": doc["doc_id"],
                        "month": month,
                        "category": categories.get(str(doc["supplier"])) if doc["supplier"] else None,
                        "corrected_net": correction.net,
                        "corrected_vat": correction.vat,
                        "corrected_gross": correction.gross,
                        "correction_unavailable_reason": correction.reason,
                        "discrepancy": int(correction.discrepancy),
                    }
                )
            idx.replace_month_accounting(conn, month, rows, indexed_at)
        return {
            "month": month,
            "documents": len(rows),
            "index_schema_version": idx.SCHEMA_VERSION,
            "indexed_at": indexed_at,
            "discrepancies": sum(row["discrepancy"] for row in rows),
            "corrections_unavailable": sum(row["correction_unavailable_reason"] is not None for row in rows),
        }

    def write_new_file(self, path: str, content: str) -> dict[str, Any]:
        """Write a new UTF-8 text file; an existing file is accepted only when its content is identical."""
        target = self._output_path(path, "path")
        if not isinstance(content, str):
            raise ToolInputError("content must be a string")
        data = content.encode("utf-8")
        status = self._write_new(target, data)
        return {"path": target, "sha256": _sha256(data), "size": len(data), "status": status}

    def rename_folder(self, source: str, target: str) -> dict[str, Any]:
        """Rename a folder in one step; the target must not exist (nothing is ever replaced)."""
        ws = self.workspace
        source = self._output_path(source, "source")
        target = self._output_path(target, "target")
        source_path, target_path = ws.root / source, ws.root / target
        if source_path.is_symlink() or not source_path.is_dir():
            raise ToolInputError(f"source {source} is not a folder")
        if os.path.lexists(target_path):
            raise ToolInputError(f"target {target} already exists; nothing was changed")
        if self._holds_input_folder(source):
            raise ToolInputError(f"source {source} contains a month input folder, which is never moved")
        self._destination(target)
        os.rename(source_path, target_path)
        return {"old_path": source, "new_path": target}

    def list_folder(self, path: str, hashes: bool = True) -> dict[str, Any]:
        """Files and folders directly in ``path``, files with size and SHA-256; a missing folder lists nothing.

        With ``hashes=False`` no file is opened: files are listed with their size only (metadata, for discovery).
        """
        ws = self.workspace
        folder = ws.user_path(path, "path")
        resolved = ws.contained(folder)
        if resolved is None:
            raise ToolInputError(f"folder {folder} resolves outside the working directory")
        if not resolved.exists():
            return {"path": folder, "exists": False, "entries": []}
        if not resolved.is_dir():
            raise ToolInputError(f"{folder} is not a folder")
        entries = []
        for entry in sorted(os.scandir(resolved), key=lambda e: e.name):
            relative = entry.name if folder == "." else f"{folder}/{entry.name}"
            if entry.is_symlink():  # listed, never followed: a caller comparing contents sees it as unverifiable
                entries.append({"name": entry.name, "type": "link"})
            elif ws.contained(relative) is None:  # the internal index folder
                continue
            elif entry.is_dir(follow_symlinks=False):
                entries.append({"name": entry.name, "type": "folder"})
            elif entry.is_file(follow_symlinks=False):
                file_entry = {"name": entry.name, "type": "file", "size": entry.stat(follow_symlinks=False).st_size}
                if hashes:
                    file_entry["sha256"] = sha256_file(Path(entry.path))
                entries.append(file_entry)
            else:
                entries.append({"name": entry.name, "type": "other"})
        return {"path": folder, "exists": True, "entries": entries}

    def expected_suppliers(self, month: str) -> dict[str, Any]:
        """The expected suppliers of a month (id and name) from its expected-suppliers config."""
        month = check_month(month)
        return {"month": month, "suppliers": self._expected_supplier_entries(month)}

    def _row(self, conn: sqlite3.Connection, doc_id: str) -> dict[str, Any]:
        row = idx.document_row(conn, doc_id)
        if row is None:
            raise ToolInputError(f"{doc_id} is not a known document id; collect the month first")
        return row

    def _output_path(self, value: object, what: str) -> str:
        """A path argument of a writing document tool: checked like any path and never inside a month input folder."""
        relative = self.workspace.user_path(value, what)
        if self._in_input_folder(relative):
            raise ToolInputError(f"{what} {relative} is inside a month input folder, which is never changed")
        if relative == ".":
            raise ToolInputError(f"{what} must not be the working directory itself")
        return relative

    def _in_input_folder(self, relative: str) -> bool:
        """Whether a path is in a month input folder, by name or once links are resolved (an alias of one)."""
        ws = self.workspace
        if _INPUT_FOLDER_RE.fullmatch(relative.split("/", 1)[0]):
            return True
        resolved = (ws.root / relative).resolve()
        if resolved != ws.root and _INPUT_FOLDER_RE.fullmatch(resolved.relative_to(ws.root).parts[0]):
            return True
        inputs = [(ws.root / e.name).resolve() for e in os.scandir(ws.root) if _INPUT_FOLDER_RE.fullmatch(e.name)]
        return any(resolved.is_relative_to(folder) for folder in inputs)

    def _holds_input_folder(self, relative: str) -> bool:
        """Whether a folder contains a month input folder once links are resolved (renaming it would move inputs)."""
        ws = self.workspace
        folder = (ws.root / relative).resolve()
        inputs = [(ws.root / e.name).resolve() for e in os.scandir(ws.root) if _INPUT_FOLDER_RE.fullmatch(e.name)]
        return any(path.is_relative_to(folder) for path in inputs)

    def _write_new(self, target: str, data: bytes) -> str:
        """Create ``target`` with ``data`` in one step (temporary file, then hard link); never onto other content."""
        ws = self.workspace
        target_path = ws.root / target
        if os.path.lexists(target_path):
            if target_path.is_symlink() or ws.hash_location(target) != _sha256(data):
                raise ToolInputError(f"{target} already exists with other content; nothing was changed")
            return "exists"
        self._destination(target)
        temporary = self._temporary_file()
        try:
            with temporary.open("xb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            self._publish(temporary, target_path, keep_source=False)
        finally:
            _discard(temporary)
        return "written"

    def _destination(self, target: str) -> None:
        """Check the complete destination ``target``, create its missing folders and check it again.

        Built paths (``<target>/<doc id>/<name>``) are checked here too, not only the folder argument: a folder
        on the way that is a link into a month input folder is refused before anything is created and after the
        folders exist, so nothing is ever written into the inputs.
        """
        self._check_destination(target)
        self._make_target_parents(target)
        self._check_destination(target)

    def _check_destination(self, target: str) -> None:
        ws = self.workspace
        if self._in_input_folder(target):
            raise ToolInputError(f"{target} is inside a month input folder, which is never changed")
        parent = (ws.root / target).parent.resolve()
        if not ws.is_contained(parent) or ws.is_internal(parent):
            raise ToolInputError(f"the folder of {target} resolves outside the working directory")

    def _publish(self, source: Path, target: Path, *, keep_source: bool) -> bool:
        """Make ``target`` a new, complete file with the content of ``source`` in one step; never onto a file.

        A hard link is atomic and never replaces anything; it returns ``True`` and leaves ``source`` in place.
        Without hard links (FAT, some network shares) only Windows has an atomic rename that never replaces a
        file: ``source`` is renamed (``keep_source=False``) or first copied to a complete temporary file. Elsewhere
        the call is refused before the target exists, so a killed process never leaves a partial file there.
        """
        try:
            os.link(source, target, follow_symlinks=False)
            return True
        except FileExistsError:
            raise ToolInputError(f"{target.name} appeared while it was being written; nothing was changed") from None
        except OSError as exc:
            if not RENAME_NEVER_REPLACES:
                raise ToolInputError(
                    f"cannot create {target.name}: the filesystem of the working directory has no hard links "
                    f"({exc.strerror or 'error'}); nothing was changed. Use a working directory on a filesystem "
                    "with hard links (for example NTFS, ext4 or APFS)"
                ) from None
        if keep_source:
            temporary = self._temporary_file()
            try:
                _copy_to_new_file(source, temporary)
                _rename_new(temporary, target)
            finally:
                _discard(temporary)
        else:
            _rename_new(source, target)
        return False

    def _temporary_file(self) -> Path:
        """A new name in the tool-owned ``.foliochain/tmp/`` (same filesystem as the workdir, so a hard link works).

        Temporaries never sit next to their target: one left by a killed process stays in ``tmp/``, which no tool
        lists or reads, so it can never block a later call (for example the exact-content check of a package).
        """
        ws = self.workspace
        ws.check_index_paths()
        folder = ws.index_dir / TEMPORARY_DIR
        folder.mkdir(parents=True, exist_ok=True)
        if folder.is_symlink() or folder.resolve() != ws.root / INDEX_DIR / TEMPORARY_DIR:
            raise ToolInputError(f"{INDEX_DIR}/{TEMPORARY_DIR}/ must be a folder inside the index folder, not a link")
        return folder / f"{os.getpid()}-{uuid.uuid4().hex}.partial"


_ALLOWED_ACTIONS = frozenset({sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION})
_RECURSIVE = getattr(sqlite3, "SQLITE_RECURSIVE", 33)


def _select_only(action: int, *_: object) -> int:
    """SQLite authorizer: reading and functions only; writes, ATTACH, PRAGMA and DDL are denied."""
    return sqlite3.SQLITE_OK if action in _ALLOWED_ACTIONS or action == _RECURSIVE else sqlite3.SQLITE_DENY


def _json_value(value: object) -> object:
    return value.hex() if isinstance(value, bytes) else value


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def document_id(sha256: str, source_eml: str, position: int) -> str:
    """The stable id of one attachment: SHA-256 of its content, its ``.eml`` (relative path) and its position."""
    return hashlib.sha256(f"{sha256}\n{source_eml}\n{position}".encode()).hexdigest()[:16]


def media_type(data: bytes) -> str | None:
    """The media type from the first bytes (PDF, JPEG, PNG); ``None`` for anything else."""
    if data.startswith(b"%PDF-"):
        return "application/pdf"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    return None


def _check_doc_id(value: object) -> str:
    if not isinstance(value, str) or not _DOC_ID_RE.fullmatch(value):
        raise ToolInputError("doc_id must be a document id (16 lowercase hex characters)")
    return value


def _document_json(row: dict[str, Any]) -> dict[str, Any]:
    data = dict(row)
    data["counted"] = bool(data["counted"])
    data["classified"] = bool(data["classified"])
    return data


def _classification(value: object) -> dict[str, str | None] | None:
    """Check a classification for the index: required text, date and total, optional net, rate and VAT."""
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != set(CLASSIFICATION_FIELDS):
        raise ToolInputError(f"classification must be an object with exactly {', '.join(CLASSIFICATION_FIELDS)}")
    rate = value["vat_rate"]
    if rate is not None and (not isinstance(rate, str) or not _RATE_RE.fullmatch(rate)):
        raise ToolInputError("vat_rate must be a decimal fraction string, e.g. '0.23', or null")
    return {
        "document_type": _text(value["document_type"], "document_type"),
        "supplier": _text(value["supplier"], "supplier"),
        "document_number": _text(value["document_number"], "document_number"),
        "issue_date": _iso_date(value["issue_date"], "issue_date"),
        "net": None if value["net"] is None else _amount(value["net"], "net"),
        "vat_rate": rate,
        "vat": None if value["vat"] is None else _amount(value["vat"], "vat"),
        "total": _amount(value["total"], "total"),
        "currency": _text(value["currency"], "currency"),
    }


def _rename_new(source: Path, target: Path) -> None:
    """Rename a complete file onto a new name; only used where a rename never replaces a file (Windows)."""
    if os.path.lexists(target):
        raise ToolInputError(f"{target.name} appeared while it was being written; nothing was changed")
    try:
        os.rename(source, target)
    except FileExistsError:
        raise ToolInputError(f"{target.name} appeared while it was being written; nothing was changed") from None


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
    """Copy ``source`` into a new file ``target`` (flushed to disk); a partial copy is removed when the copy fails."""
    with source.open("rb") as src:
        dst = target.open("xb")  # FileExistsError before anything is created
        try:
            with dst:
                while chunk := src.read(1 << 20):
                    dst.write(chunk)
                dst.flush()
                os.fsync(dst.fileno())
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
