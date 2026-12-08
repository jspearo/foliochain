"""The SQLite document index of ``folio-tools`` at ``<root>/.foliochain/index.sqlite3``.

A document's identity is the SHA-256 of its content. Month, classification and e-mail origins belong to the
identity; ``locations`` holds the paths where the identity was last observed. Only list and extract create the
index and identities; every other tool opens it read-only or fails when it does not exist.

The monthly graph (#9) adds ``documents``: one row per collected attachment, keyed by a stable document id
derived from the SHA-256, the source ``.eml`` and the attachment position, so byte-identical attachments from
different e-mails keep separate rows. Rows are never merged by SHA-256 or by path; ``counted`` = 0 marks an
excluded or duplicate document that completeness and the Q&A queries (#10) ignore. Only collect creates rows.

For the Q&A agent (#10) the indexing step adds ``accounting`` (one row per document row: the supplier's category and
the corrected amounts, or the reason they are unavailable, computed by code), ``index_ready`` (the readiness record
of a month, written in the same transaction) and the view ``document_facts`` (documents joined with accounting,
with the stated amounts under ``stated_*`` names and the non-counted reason). All three are additive (version 3).
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote

from foliochain.task3.workspace import INDEX_DB, INDEX_DIR, ToolInputError, Workspace

SCHEMA_VERSION = 3

SCHEMA = """
CREATE TABLE IF NOT EXISTS identities (
    sha256 TEXT PRIMARY KEY,
    month TEXT NOT NULL,
    size INTEGER NOT NULL,
    extension TEXT NOT NULL,
    classified INTEGER NOT NULL DEFAULT 0,
    supplier_id TEXT,
    document_type TEXT,
    invoice_number TEXT,
    issue_date TEXT,
    net TEXT,
    vat TEXT,
    gross TEXT,
    currency TEXT
);
CREATE TABLE IF NOT EXISTS locations (
    path TEXT PRIMARY KEY,
    sha256 TEXT NOT NULL REFERENCES identities(sha256)
);
CREATE INDEX IF NOT EXISTS locations_sha256 ON locations(sha256);
CREATE TABLE IF NOT EXISTS origins (
    id INTEGER PRIMARY KEY,
    sha256 TEXT NOT NULL REFERENCES identities(sha256),
    origin_key TEXT NOT NULL,
    message_id TEXT,
    sender TEXT,
    subject TEXT,
    date TEXT,
    attachment_name TEXT NOT NULL,
    UNIQUE (sha256, origin_key)
);
CREATE TABLE IF NOT EXISTS documents (
    doc_id TEXT PRIMARY KEY,
    month TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    source_eml TEXT NOT NULL,
    attachment_position INTEGER NOT NULL,
    attachment_name TEXT NOT NULL,
    media_type TEXT,
    path TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'collected',
    counted INTEGER NOT NULL DEFAULT 1,
    duplicate_of TEXT,
    decision_source TEXT,
    classified INTEGER NOT NULL DEFAULT 0,
    document_type TEXT,
    supplier TEXT,
    document_number TEXT,
    issue_date TEXT,
    net TEXT,
    vat_rate TEXT,
    vat TEXT,
    total TEXT,
    currency TEXT,
    UNIQUE (source_eml, attachment_position)
);
CREATE INDEX IF NOT EXISTS documents_month ON documents(month);
CREATE TABLE IF NOT EXISTS accounting (
    doc_id TEXT PRIMARY KEY REFERENCES documents(doc_id),
    month TEXT NOT NULL,
    category TEXT,
    corrected_net TEXT,
    corrected_vat TEXT,
    corrected_gross TEXT,
    correction_unavailable_reason TEXT,
    discrepancy INTEGER NOT NULL DEFAULT 0,
    CHECK (
        (corrected_net IS NOT NULL AND corrected_vat IS NOT NULL AND corrected_gross IS NOT NULL
            AND correction_unavailable_reason IS NULL)
        OR (corrected_net IS NULL AND corrected_vat IS NULL AND corrected_gross IS NULL
            AND correction_unavailable_reason IS NOT NULL AND discrepancy = 0)
    )
);
CREATE INDEX IF NOT EXISTS accounting_month ON accounting(month);
CREATE TABLE IF NOT EXISTS index_ready (
    month TEXT PRIMARY KEY,
    documents INTEGER NOT NULL,
    index_schema_version INTEGER NOT NULL,
    indexed_at TEXT NOT NULL
);
CREATE VIEW IF NOT EXISTS document_facts AS
SELECT
    d.doc_id, d.month, d.counted,
    CASE
        WHEN d.counted = 1 THEN NULL
        WHEN d.duplicate_of IS NOT NULL OR d.status IN ('duplicate', 'duplicating') THEN 'duplicate'
        ELSE 'excluded_by_human'
    END AS non_counted_reason,
    d.duplicate_of, d.status, d.document_type, a.category, d.supplier, d.document_number, d.issue_date,
    d.currency, d.net AS stated_net, d.vat_rate AS stated_vat_rate, d.vat AS stated_vat, d.total AS stated_gross,
    a.corrected_net, a.corrected_vat, a.corrected_gross, a.correction_unavailable_reason, a.discrepancy,
    d.attachment_name, d.path, d.source_eml, d.attachment_position
FROM documents d JOIN accounting a ON a.doc_id = d.doc_id;
"""

# The columns of ``document_facts``, in this order.
FACT_COLUMNS = (
    "doc_id",
    "month",
    "counted",
    "non_counted_reason",
    "duplicate_of",
    "status",
    "document_type",
    "category",
    "supplier",
    "document_number",
    "issue_date",
    "currency",
    "stated_net",
    "stated_vat_rate",
    "stated_vat",
    "stated_gross",
    "corrected_net",
    "corrected_vat",
    "corrected_gross",
    "correction_unavailable_reason",
    "discrepancy",
    "attachment_name",
    "path",
    "source_eml",
    "attachment_position",
)
ACCOUNTING_COLUMNS = (
    "doc_id",
    "month",
    "category",
    "corrected_net",
    "corrected_vat",
    "corrected_gross",
    "correction_unavailable_reason",
    "discrepancy",
)

DOCUMENT_COLUMNS = (
    "doc_id",
    "month",
    "sha256",
    "source_eml",
    "attachment_position",
    "attachment_name",
    "media_type",
    "path",
    "status",
    "counted",
    "duplicate_of",
    "decision_source",
    "classified",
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

NO_INDEX = (
    f"No document index exists yet in this working directory ({INDEX_DIR}/{INDEX_DB}). "
    "List a month's documents or extract e-mail attachments first; those tools create the index."
)


def index_exists(workspace: Workspace) -> bool:
    """Whether the index DB exists; refuses an index folder or DB that resolves outside the root."""
    workspace.check_index_paths()
    return workspace.db_path.is_file()


@contextmanager
def open_writable(workspace: Workspace, *, create: bool) -> Iterator[sqlite3.Connection]:
    """A read-write connection in one transaction, committed on success and rolled back on error.

    With ``create`` the index folder and DB are created when missing (list and extract only); without it a
    missing index is the "no index yet" tool error and nothing is created.
    """
    if not index_exists(workspace):
        if not create:
            raise ToolInputError(NO_INDEX)
        workspace.index_dir.mkdir(exist_ok=True)
        workspace.check_index_paths()
    conn = sqlite3.connect(workspace.db_path, isolation_level=None)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA temp_store = MEMORY")
        conn.execute("BEGIN IMMEDIATE")
        for statement in SCHEMA.split(";"):
            if statement.strip():
                conn.execute(statement)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        yield conn
        if conn.in_transaction:  # a caller may commit itself (move commits before it reports success)
            conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


@contextmanager
def open_read_only(workspace: Workspace) -> Iterator[sqlite3.Connection]:
    """A connection that cannot write the DB file (``mode=ro``); a missing index is the "no index yet" error."""
    if not index_exists(workspace):
        raise ToolInputError(NO_INDEX)
    uri = f"file:{quote(str(workspace.db_path))}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, isolation_level=None)
    try:
        conn.execute("PRAGMA temp_store = MEMORY")
        yield conn
    finally:
        conn.close()


# Writes (list, extract, move, record)


def ensure_identity(conn: sqlite3.Connection, sha256: str, month: str, size: int, path: str) -> bool:
    """Create the identity if it is new (with this month); return whether it was created."""
    extension = Path(path).suffix.lower().lstrip(".")
    cursor = conn.execute(
        "INSERT OR IGNORE INTO identities (sha256, month, size, extension) VALUES (?, ?, ?, ?)",
        (sha256, month, size, extension),
    )
    return cursor.rowcount == 1


def set_location(conn: sqlite3.Connection, path: str, sha256: str) -> None:
    """Point ``path`` at ``sha256``; a previous identity at that path loses the location and keeps its data."""
    conn.execute(
        "INSERT INTO locations (path, sha256) VALUES (?, ?) ON CONFLICT(path) DO UPDATE SET sha256 = excluded.sha256",
        (path, sha256),
    )


def drop_location(conn: sqlite3.Connection, path: str) -> None:
    conn.execute("DELETE FROM locations WHERE path = ?", (path,))


def stored_locations(conn: sqlite3.Connection, sha256: str | None = None) -> list[tuple[str, str]]:
    """``(path, sha256)`` of every stored location, or of one identity, sorted by path."""
    if sha256 is None:
        rows = conn.execute("SELECT path, sha256 FROM locations ORDER BY path")
    else:
        rows = conn.execute("SELECT path, sha256 FROM locations WHERE sha256 = ? ORDER BY path", (sha256,))
    return [(path, digest) for path, digest in rows]


def location_hash(conn: sqlite3.Connection, path: str) -> str | None:
    row = conn.execute("SELECT sha256 FROM locations WHERE path = ?", (path,)).fetchone()
    return None if row is None else row[0]


def is_classified(conn: sqlite3.Connection, sha256: str) -> bool:
    row = conn.execute("SELECT classified FROM identities WHERE sha256 = ?", (sha256,)).fetchone()
    return bool(row and row[0])


def reconcile_location(conn: sqlite3.Connection, workspace: Workspace, path: str, month: str) -> str | None:
    """Bring one stored location up to date with the disk (list and extract only).

    A missing file (or one that now leaves the root) drops the location; replaced content moves the location to
    the identity of the new content, created with ``month`` if needed. Returns the current hash or ``None``.
    """
    current = workspace.hash_location(path)
    if current is None:
        drop_location(conn, path)
        return None
    if current != location_hash(conn, path):
        resolved = workspace.contained(path)
        ensure_identity(conn, current, month, resolved.stat().st_size if resolved else 0, path)
        set_location(conn, path, current)
    return current


def add_origin(
    conn: sqlite3.Connection,
    sha256: str,
    *,
    message_id: str | None,
    sender: str | None,
    subject: str | None,
    date: str | None,
    attachment_name: str,
) -> bool:
    """Append an e-mail origin unless the same one is stored; return whether it was added."""
    if message_id:
        key = json.dumps(["message-id", message_id, attachment_name])
    else:
        key = json.dumps(["headers", sender, subject, date, attachment_name])
    cursor = conn.execute(
        "INSERT OR IGNORE INTO origins (sha256, origin_key, message_id, sender, subject, date, attachment_name) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (sha256, key, message_id, sender, subject, date, attachment_name),
    )
    return cursor.rowcount == 1


# Documents (one row per collected attachment, #9)


def has_documents(conn: sqlite3.Connection) -> bool:
    """Whether the index has the ``documents`` table: a V1 index (before #9) does not until a write upgrades it.

    Read-only connections never upgrade the schema, so every reader of ``documents`` checks this first.
    """
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'documents'").fetchone()
    return row is not None


def document_row(conn: sqlite3.Connection, doc_id: str) -> dict[str, object] | None:
    if not has_documents(conn):
        return None
    row = conn.execute(f"SELECT {', '.join(DOCUMENT_COLUMNS)} FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
    return None if row is None else dict(zip(DOCUMENT_COLUMNS, row, strict=True))


def month_documents(conn: sqlite3.Connection, month: str) -> list[dict[str, object]]:
    if not has_documents(conn):
        return []
    rows = conn.execute(
        f"SELECT {', '.join(DOCUMENT_COLUMNS)} FROM documents WHERE month = ? ORDER BY source_eml, attachment_position",
        (month,),
    )
    return [dict(zip(DOCUMENT_COLUMNS, row, strict=True)) for row in rows]


def set_document_path(conn: sqlite3.Connection, doc_id: str, path: str) -> None:
    conn.execute("UPDATE documents SET path = ? WHERE doc_id = ?", (path, doc_id))


def replace_month_accounting(
    conn: sqlite3.Connection, month: str, rows: list[dict[str, object]], indexed_at: str
) -> None:
    """Replace the month's accounting rows and write its readiness record, in the caller's transaction."""
    conn.execute("DELETE FROM accounting WHERE month = ?", (month,))
    conn.executemany(
        f"INSERT INTO accounting ({', '.join(ACCOUNTING_COLUMNS)}) "
        f"VALUES ({', '.join(':' + name for name in ACCOUNTING_COLUMNS)})",
        rows,
    )
    conn.execute(
        "INSERT INTO index_ready (month, documents, index_schema_version, indexed_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(month) DO UPDATE SET documents = excluded.documents, "
        "index_schema_version = excluded.index_schema_version, indexed_at = excluded.indexed_at",
        (month, len(rows), SCHEMA_VERSION, indexed_at),
    )
