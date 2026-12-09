"""The processed-month contract of #9 and #10: the run state and the document index of one ``--workdir``, read-only.

This is the one module that reads what the monthly graph (#9) leaves in a working directory for the Q&A agent: the
LangGraph checkpoint (``.foliochain/checkpoints.sqlite``, opened read-only) and the ``folio-tools`` index
(``.foliochain/index.sqlite3``, opened read-only). Both the ``ask`` CLI and the agent's tools use it.

A month counts as **processed** only when its readiness record (table ``index_ready``, written by the indexing step
in the same commit as the accounting rows) exists, is well-formed and has a supported index schema version.
Documents whose corrected amounts are unavailable do not affect readiness.

The per-document facts (:data:`FACT_COLUMNS`) are ``documents`` joined with ``accounting`` here, at read time; the
index stores no view for them. Opening the index checks that every table and column this join and the readiness
record need can be read, so a damaged index fails before any model is built.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

from foliochain.demo import InvalidMonthError, parse_month
from foliochain.task3 import index as idx
from foliochain.task3 import prepare as p
from foliochain.task3.workspace import ToolInputError, Workspace

# Index schema versions whose readiness record and accounting rows the agent understands.
SUPPORTED_INDEX_SCHEMA_VERSIONS = frozenset({3})

# The per-document facts: name and expression over ``documents d JOIN accounting a``, in this order.
_FACTS = (
    ("doc_id", "d.doc_id"),
    ("month", "d.month"),
    ("counted", "d.counted"),
    (
        "non_counted_reason",
        "CASE WHEN d.counted = 1 THEN NULL "
        "WHEN d.duplicate_of IS NOT NULL OR d.status IN ('duplicate', 'duplicating') THEN 'duplicate' "
        "ELSE 'excluded_by_human' END",
    ),
    ("duplicate_of", "d.duplicate_of"),
    ("status", "d.status"),
    ("document_type", "d.document_type"),
    ("category", "a.category"),
    ("supplier", "d.supplier"),
    ("document_number", "d.document_number"),
    ("issue_date", "d.issue_date"),
    ("currency", "d.currency"),
    ("stated_net", "d.net"),
    ("stated_vat_rate", "d.vat_rate"),
    ("stated_vat", "d.vat"),
    ("stated_gross", "d.total"),
    ("corrected_net", "a.corrected_net"),
    ("corrected_vat", "a.corrected_vat"),
    ("corrected_gross", "a.corrected_gross"),
    ("correction_unavailable_reason", "a.correction_unavailable_reason"),
    ("discrepancy", "a.discrepancy"),
    ("attachment_name", "d.attachment_name"),
    ("path", "d.path"),
    ("source_eml", "d.source_eml"),
    ("attachment_position", "d.attachment_position"),
)
FACT_COLUMNS = tuple(name for name, _ in _FACTS)
_FACTS_SQL = (
    f"SELECT {', '.join(f'{expression} AS {name}' for name, expression in _FACTS)} "
    "FROM documents d JOIN accounting a ON a.doc_id = d.doc_id"
)
_READINESS_SQL = "SELECT month, documents, index_schema_version, indexed_at FROM index_ready"

# Why a working directory cannot be asked about a month (the CLI's checks 2 to 5, in this order).
NO_OUTPUT = "no_output"
CORRUPT = "corrupt"
NOT_READY = "not_ready"
OTHER_MONTH = "other_month"


class ProcessedMonthError(RuntimeError):
    """The month cannot be asked about; ``kind`` is one of the constants above, the message is one line."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


@dataclass(frozen=True)
class Readiness:
    month: str
    documents: int
    index_schema_version: int
    indexed_at: str


@dataclass(frozen=True)
class RunState:
    """Where the month's #9 run is: ``finished``, ``paused`` (at ``gate``), ``stopped`` (at ``step``) or ``none``."""

    status: str
    outcome: str | None = None
    gate: str | None = None
    step: str | None = None
    packaged: bool = False

    @property
    def notice(self) -> str | None:
        """A one-line notice when the run is not finished with a package; ``None`` when it is."""
        if self.status == "paused":
            state = f"paused at gate {self.gate}"
        elif self.status == "stopped":
            state = f"stopped at step {self.step} (failed or interrupted)"
        elif self.status == "finished" and not self.packaged:
            state = f"finished without a package ({self.outcome})"
        else:
            return None
        return f"Notice: the run of this month is {state}; answers reflect the current index."


@dataclass(frozen=True)
class ProcessedMonth:
    workdir: Path
    month: str
    run: RunState
    readiness: Readiness


def open_processed_month(workdir: str | Path, month: str) -> ProcessedMonth:
    """Check that ``month`` is processed in ``workdir`` and return its run state and readiness record.

    Raises :class:`ProcessedMonthError` in this order: no #9 output, a corrupt or unreadable run state, index or
    readiness record (or an unsupported schema version), no readiness record, a readiness record of another month.
    """
    try:
        parse_month(month)
    except InvalidMonthError as exc:
        raise ProcessedMonthError(CORRUPT, str(exc)) from None
    path = Path(workdir)
    checkpoints = _checkpoint_file(path)
    root = path.resolve()
    run = read_run_state(root, month, checkpoints)
    workspace = Workspace(root)
    try:
        with open_index(workspace) as conn:
            ready = readiness(conn, month)
            others = sorted(record.month for record in all_readiness(conn) if record.month != month)
    except FileNotFoundError:
        ready, others = None, []
    except sqlite3.Error as exc:
        raise ProcessedMonthError(CORRUPT, f"the document index is corrupt or unreadable ({exc})") from None
    if ready is None:
        if run.status == "none" and others:
            raise ProcessedMonthError(
                OTHER_MONTH,
                f"the working directory holds the processed month(s) {', '.join(others)}, not {month}; "
                f"ask about one of them or run process --month {month} first",
            )
        raise ProcessedMonthError(
            NOT_READY,
            f"month {month} is not indexed yet in {path} (no readiness record; the run "
            f"{_run_words(run)}); run process --month {month} until it passes the indexing step",
        )
    return ProcessedMonth(root, month, run, ready)


def _run_words(run: RunState) -> str:
    if run.status == "none":
        return "has not started"
    if run.status == "paused":
        return f"is paused at gate {run.gate}"
    if run.status == "stopped":
        return f"stopped at step {run.step}"
    return f"finished ({run.outcome})"


def _checkpoint_file(workdir: Path) -> Path:
    if not workdir.is_dir():
        raise ProcessedMonthError(NO_OUTPUT, f"the working directory {workdir} does not exist")
    try:
        checkpoints = p.checkpoint_db(workdir.resolve(), create=False)
    except p.PreparationError as exc:
        raise ProcessedMonthError(CORRUPT, f"the run state in {workdir} cannot be read: {exc}") from None
    if not checkpoints.is_file():
        raise ProcessedMonthError(
            NO_OUTPUT,
            f"the working directory {workdir} has no output of the monthly graph "
            f"({p.STATE_DIR}/{p.CHECKPOINT_DB}); run process first, with the same --workdir",
        )
    return checkpoints


def read_run_state(workdir: Path, month: str, checkpoints: Path) -> RunState:
    """The month's run state from the checkpoint database, opened read-only (never created, never upgraded)."""
    from langgraph.checkpoint.sqlite import SqliteSaver

    from foliochain.task3 import graph as g

    try:
        conn = sqlite3.connect(f"file:{quote(str(checkpoints))}?mode=ro", uri=True, check_same_thread=False)
    except sqlite3.Error as exc:
        message = f"the run state {p.STATE_DIR}/{p.CHECKPOINT_DB} cannot be opened: {exc}"
        raise ProcessedMonthError(CORRUPT, message) from None
    try:
        app = g.build_graph(g.GraphDeps(tools=None, model_factory=None)).compile(  # type: ignore[arg-type]
            checkpointer=SqliteSaver(conn)
        )
        snapshot = app.get_state(g.thread_config(month))
    except Exception as exc:  # a damaged database, a foreign file or a checkpoint that does not load
        raise ProcessedMonthError(
            CORRUPT,
            f"the run state {p.STATE_DIR}/{p.CHECKPOINT_DB} is corrupt or unreadable ({type(exc).__name__})",
        ) from None
    finally:
        conn.close()
    values = snapshot.values or {}
    if not values:
        return RunState("none")
    if snapshot.interrupts:
        gate = snapshot.interrupts[0].value.get("gate") if isinstance(snapshot.interrupts[0].value, dict) else None
        return RunState("paused", gate=str(gate))
    if snapshot.next:
        return RunState("stopped", step=snapshot.next[0])
    packaged = (values.get("package") or {}).get("status") == "completed"
    return RunState("finished", outcome=str(values.get("outcome") or "completed"), packaged=packaged)


@contextmanager
def open_index(workspace: Workspace) -> Iterator[sqlite3.Connection]:
    """The index, read-only. :class:`FileNotFoundError` when there is none or it predates the readiness record
    (version 1 or 2); :class:`ProcessedMonthError` when it is unreadable, corrupt or of a newer schema version."""
    with ExitStack() as stack:
        try:
            if not idx.index_exists(workspace):
                raise FileNotFoundError("no document index")
            conn = stack.enter_context(idx.open_read_only(workspace))
            (version,) = conn.execute("PRAGMA user_version").fetchone()
            conn.execute("SELECT count(*) FROM sqlite_master").fetchone()  # a damaged file fails here
        except (sqlite3.Error, ToolInputError) as exc:
            raise ProcessedMonthError(CORRUPT, f"the document index is corrupt or unreadable ({exc})") from None
        if version > max(SUPPORTED_INDEX_SCHEMA_VERSIONS):
            raise ProcessedMonthError(
                CORRUPT,
                f"the document index has schema version {version}; this agent supports "
                f"{', '.join(map(str, sorted(SUPPORTED_INDEX_SCHEMA_VERSIONS)))}",
            )
        if version not in SUPPORTED_INDEX_SCHEMA_VERSIONS:
            raise FileNotFoundError("the index predates the readiness record")
        try:  # every table and column the readiness record and the facts need (preparing the statement checks them)
            conn.execute(f"{_READINESS_SQL} LIMIT 0").fetchall()
            conn.execute(f"{_FACTS_SQL} LIMIT 0").fetchall()
            conn.execute("SELECT month FROM accounting LIMIT 0").fetchall()
        except sqlite3.Error as exc:
            raise ProcessedMonthError(
                CORRUPT, f"the document index is corrupt or unreadable (schema version {version}: {exc})"
            ) from None
        yield conn


def all_readiness(conn: sqlite3.Connection) -> list[Readiness]:
    rows = conn.execute(f"{_READINESS_SQL} ORDER BY month")
    return [_readiness(conn, row) for row in rows]


def readiness(conn: sqlite3.Connection, month: str) -> Readiness | None:
    """The month's readiness record, or ``None``; a malformed one or an unsupported version is ``CORRUPT``."""
    row = conn.execute(f"{_READINESS_SQL} WHERE month = ?", (month,)).fetchone()
    return None if row is None else _readiness(conn, row)


def _readiness(conn: sqlite3.Connection, row: tuple[Any, ...]) -> Readiness:
    month, documents, version, indexed_at = row
    try:
        parse_month(month)
        well_formed = isinstance(documents, int) and documents >= 0 and isinstance(indexed_at, str)
    except (InvalidMonthError, TypeError):
        well_formed = False
    if not well_formed or not isinstance(version, int):
        raise ProcessedMonthError(CORRUPT, "the readiness record in the document index is malformed")
    if version not in SUPPORTED_INDEX_SCHEMA_VERSIONS:
        raise ProcessedMonthError(
            CORRUPT, f"the readiness record of {month} has the unsupported index schema version {version}"
        )
    (accounted,) = conn.execute("SELECT count(*) FROM accounting WHERE month = ?", (month,)).fetchone()
    if accounted != documents:
        raise ProcessedMonthError(
            CORRUPT, f"the readiness record of {month} names {documents} documents, the index holds {accounted}"
        )
    return Readiness(month, documents, version, indexed_at)


def require_ready(conn: sqlite3.Connection, month: str) -> Readiness:
    """The month's readiness record; a tool error when the month is not processed (for the agent's tools)."""
    try:
        record = readiness(conn, month)
    except ProcessedMonthError as exc:
        raise ToolInputError(str(exc)) from None
    if record is None:
        raise ToolInputError(f"month {month} is not indexed yet (no readiness record)")
    return record


def month_facts(conn: sqlite3.Connection, month: str, *, counted: bool) -> list[dict[str, Any]]:
    """The month's facts (:data:`FACT_COLUMNS`), counted or not counted, in source order."""
    rows = conn.execute(
        f"{_FACTS_SQL} WHERE d.month = ? AND d.counted = ? ORDER BY d.source_eml, d.attachment_position",
        (month, int(counted)),
    )
    return [dict(zip(FACT_COLUMNS, row, strict=True)) for row in rows]
