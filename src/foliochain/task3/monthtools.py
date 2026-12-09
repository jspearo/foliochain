"""The read-only ``folio-tools`` tools of the Q&A agent (#10), bound to one processed month.

:class:`MonthTools` holds the working directory and the one month the agent may answer about. Every tool takes
``month`` and refuses any other month before it reads anything; none takes a path. They read the index only through
:mod:`foliochain.task3.processed` and only after the month's readiness record is found:

- :data:`QUERY`: one row-level SQL ``SELECT`` over :data:`VIEW`, an in-memory copy of the month's **counted**
  documents (no other table, schema or month exists for the statement; monetary aggregation is refused);
- :data:`TOTALS`: the only source of monetary totals: corrected amounts of counted documents summed as ``Decimal``,
  partial (``complete: false``, with the omitted documents) when a counted document has no correction;
- :data:`COMPLETENESS`: expected suppliers present and missing, over counted documents (the #8 completeness check);
- :data:`NON_COUNTED`: the diagnostic list of duplicates and human-excluded documents, never part of a total.
"""

from __future__ import annotations

import os
import sqlite3
import time
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any

from foliochain.task3 import index as idx
from foliochain.task3 import processed, sqlguard
from foliochain.task3.tools import QUERY_ROW_LIMIT, QUERY_TIME_LIMIT, FolioTools, check_month
from foliochain.task3.workspace import ToolInputError, Workspace

QUERY = "query_month_documents"
TOTALS = "month_totals"
COMPLETENESS = "month_completeness"
NON_COUNTED = "list_non_counted_documents"
AGENT_TOOLS = (QUERY, TOTALS, COMPLETENESS, NON_COUNTED)

VIEW = "month_documents"
GROUP_BY = ("supplier", "category", "document_type", "vat_rate")
CORRECTED_COLUMNS = ("corrected_net", "corrected_vat", "corrected_gross")
_INTEGER_COLUMNS = frozenset({"counted", "discrepancy", "attachment_position"})
# Stored as exact decimal strings; the query tool compares and orders them by value (collation DECIMAL), not as text.
DECIMAL_COLUMNS = sqlguard.MONEY_COLUMNS | {"stated_vat_rate"}
_AMOUNT_KEYS = ("net", "vat", "gross")


class MonthTools:
    """The agent's tools for ``month`` in the working directory ``root``."""

    def __init__(self, root: str | os.PathLike[str], month: str) -> None:
        self.workspace = Workspace(root)
        self.month = check_month(month)
        self.folio = FolioTools(self.workspace.root)

    def _check(self, month: object) -> str:
        """The bound month, or a tool error for any other value (checked before anything is read)."""
        if month != self.month:
            raise ToolInputError(
                f"this session answers only about month {self.month}; the month {str(month)[:20]!r} is refused"
            )
        return self.month

    def _facts(self, *, counted: bool) -> list[dict[str, Any]]:
        try:
            with processed.open_index(self.workspace) as conn:
                processed.require_ready(conn, self.month)
                return processed.month_facts(conn, self.month, counted=counted)
        except FileNotFoundError:
            raise ToolInputError(f"month {self.month} is not indexed yet (no readiness record)") from None
        except processed.ProcessedMonthError as exc:
            raise ToolInputError(str(exc)) from None

    # query_month_documents

    def query_month_documents(self, month: str, sql: str) -> dict[str, Any]:
        month = self._check(month)
        if not isinstance(sql, str) or not sql.strip():
            raise ToolInputError(f"sql must be one SELECT statement over {VIEW}")
        try:
            sqlguard.check_row_level(sql, aggregate_tools=TOTALS)
        except sqlguard.SqlRefused as exc:
            raise ToolInputError(f"query refused: {exc}") from None
        rows = self._facts(counted=True)
        conn = sqlite3.connect(":memory:", isolation_level=None)
        try:
            columns = ", ".join(f"{name} {_column_type(name)}" for name in idx.FACT_COLUMNS)
            conn.create_collation("DECIMAL", _decimal_order)
            conn.execute(f"CREATE TABLE {VIEW} ({columns})")
            conn.executemany(
                f"INSERT INTO {VIEW} VALUES ({', '.join('?' * len(idx.FACT_COLUMNS))})",
                [tuple(row[name] for name in idx.FACT_COLUMNS) for row in rows],
            )
            conn.execute("PRAGMA query_only = ON")
            conn.set_authorizer(_only_the_view)
            deadline = time.monotonic() + QUERY_TIME_LIMIT
            conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 10_000)
            try:
                cursor = conn.execute(sql)
                if cursor.description is None:
                    raise ToolInputError("only a SELECT statement that returns rows is allowed")
                names = [c[0] for c in cursor.description]
                found = cursor.fetchmany(QUERY_ROW_LIMIT + 1)
            except sqlite3.ProgrammingError as exc:
                if "one statement" in str(exc):
                    raise ToolInputError("exactly one SELECT statement is allowed") from None
                raise ToolInputError(f"query refused: {exc}") from None
            except sqlite3.DatabaseError as exc:
                raise ToolInputError(f"query refused: {exc} (the only relation is {VIEW})") from None
        finally:
            conn.close()
        folded = [name.casefold() for name in names]
        if any(name in CORRECTED_COLUMNS for name in folded) and "correction_unavailable_reason" not in folded:
            raise ToolInputError(
                "select correction_unavailable_reason together with corrected amounts (a null corrected amount "
                "is only meaningful with its reason)"
            )
        for value in (v for row in found for v in row):
            if isinstance(value, float):  # a stored amount is text; a float can only come from computation
                raise ToolInputError(f"query refused: the result holds a computed number; use {TOTALS} for totals")
        return {
            "month": month,
            "relation": VIEW,
            "columns": names,
            "rows": [dict(zip(names, row, strict=True)) for row in found[:QUERY_ROW_LIMIT]],
            "row_count": min(len(found), QUERY_ROW_LIMIT),
            "truncated": len(found) > QUERY_ROW_LIMIT,
            "row_limit": QUERY_ROW_LIMIT,
        }

    # month_totals

    def month_totals(self, month: str, group_by: str | None = None) -> dict[str, Any]:
        month = self._check(month)
        if group_by is not None and group_by not in GROUP_BY:
            raise ToolInputError(f"group_by must be one of {', '.join(GROUP_BY)} or null")
        documents = self._facts(counted=True)
        result: dict[str, Any] = {
            "month": month,
            "basis": "corrected amounts (net x rate, half-up) of the counted documents; duplicates and excluded "
            "documents are never included",
            "group_by": group_by,
        } | _summary(documents)
        if group_by is not None:
            column = "stated_vat_rate" if group_by == "vat_rate" else group_by
            groups: dict[str | None, list[dict[str, Any]]] = {}
            for doc in documents:
                groups.setdefault(doc[column], []).append(doc)
            result["groups"] = [
                {group_by: key} | _summary(docs)
                for key, docs in sorted(groups.items(), key=lambda item: (item[0] is None, str(item[0])))
            ]
        return result

    # month_completeness

    def month_completeness(self, month: str) -> dict[str, Any]:
        month = self._check(month)
        self._facts(counted=True)  # the readiness check
        expected = self.folio.expected_suppliers(month)["suppliers"]
        result = self.folio.check_completeness(month)
        return {
            "month": month,
            "expected_suppliers": expected,
            "present": result["present"],
            "missing": result["missing"],
            "unexpected": result["unexpected"],
            "counted_documents": result.get("counted_documents"),
            "basis": "counted documents only (duplicates and excluded documents do not make a supplier present)",
        }

    # list_non_counted_documents

    def list_non_counted_documents(self, month: str) -> dict[str, Any]:
        month = self._check(month)
        return {
            "month": month,
            "diagnostic_only": True,
            "note": "these documents are not counted; their amounts are never part of any total",
            "documents": [
                {
                    "doc_id": doc["doc_id"],
                    "supplier": doc["supplier"],
                    "document_number": doc["document_number"],
                    "stated_gross": doc["stated_gross"],
                    "currency": doc["currency"],
                    "reason": doc["non_counted_reason"],
                    "duplicate_of": doc["duplicate_of"] if doc["non_counted_reason"] == "duplicate" else None,
                    "attachment_name": doc["attachment_name"],
                }
                for doc in self._facts(counted=False)
            ],
        }


def _only_the_view(action: int, arg1: object, arg2: object, database: object, *_: object) -> int:
    """SQLite authorizer: SELECT, functions and reading :data:`VIEW` in ``main``; everything else is denied."""
    if action == sqlite3.SQLITE_READ:
        return sqlite3.SQLITE_OK if arg1 == VIEW and database in ("main", None) else sqlite3.SQLITE_DENY
    if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_FUNCTION, getattr(sqlite3, "SQLITE_RECURSIVE", 33)):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _column_type(name: str) -> str:
    if name in _INTEGER_COLUMNS:
        return "INTEGER"
    return "TEXT COLLATE DECIMAL" if name in DECIMAL_COLUMNS else "TEXT"


def _decimal_key(text: str) -> tuple[int, Decimal, str]:
    """Decimal strings by exact value, before anything else (in text order), so the order is total."""
    try:
        value = Decimal(text)
    except InvalidOperation:
        return (1, Decimal(0), text)
    return (0, value, "") if value.is_finite() else (1, Decimal(0), text)


def _decimal_order(left: str, right: str) -> int:
    """SQLite collation DECIMAL: ``'9.98' < '100' < '799.50'`` and ``'100' = '100.00'``."""
    a, b = _decimal_key(left), _decimal_key(right)
    return (a > b) - (a < b)


def _amounts(doc: dict[str, Any], prefix: str) -> dict[str, str | None]:
    return {key: doc[f"{prefix}_{key}"] for key in _AMOUNT_KEYS}


def _summary(documents: list[dict[str, Any]]) -> dict[str, Any]:
    """Totals of corrected amounts per currency, the omitted documents and the discrepancies; never a bare total."""
    included = [doc for doc in documents if doc["correction_unavailable_reason"] is None]
    omitted = [doc for doc in documents if doc["correction_unavailable_reason"] is not None]
    sums: dict[str, list[Decimal]] = {}
    with localcontext(prec=60):
        for doc in included:
            values = sums.setdefault(str(doc["currency"]), [Decimal("0.00")] * 3)
            for position, key in enumerate(_AMOUNT_KEYS):
                values[position] += Decimal(doc[f"corrected_{key}"])
    return {
        "complete": not omitted,
        "counted_documents": len(documents),
        "included_documents": len(included),
        "totals": [
            {"currency": currency} | {key: str(value) for key, value in zip(_AMOUNT_KEYS, values, strict=True)}
            for currency, values in sorted(sums.items())
        ],
        "omitted": [
            {
                "doc_id": doc["doc_id"],
                "supplier": doc["supplier"],
                "document_number": doc["document_number"],
                "stated_gross": doc["stated_gross"],
                "correction_unavailable_reason": doc["correction_unavailable_reason"],
            }
            for doc in omitted
        ],
        "discrepancies": [
            {
                "doc_id": doc["doc_id"],
                "supplier": doc["supplier"],
                "document_number": doc["document_number"],
                "discrepancy": True,
                "stated": _amounts(doc, "stated"),
                "corrected": _amounts(doc, "corrected"),
            }
            for doc in included
            if doc["discrepancy"]
        ],
    }
