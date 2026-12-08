"""Seed loader: the demo month (read through :mod:`foliochain.demo`) as a text SQL seed for ``task2/db/schema.sql``.

``python -m foliochain.task2.seed write`` writes ``task2/db/seed.sql``, ``check`` fails when the committed file
differs from fresh output, and ``expected`` prints what the database must hold (row counts, totals, the missing
suppliers), derived from the manifest and its expected-supplier catalogue only, never from the seed.

Mapping (also in ``task2/README.md``):

- every document of every manifest collection (:data:`COLLECTIONS`) → one ``documents`` row, duplicates included;
- the suppliers referenced by documents ∪ the catalogue suppliers → one ``suppliers`` row per supplier id;
- every catalogue entry → one ``expected_suppliers`` row.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml

from foliochain.demo import DEFAULT_MONTH, DEFAULT_SEED, Document, Manifest, build_month

REPO_ROOT = Path(__file__).resolve().parents[3]
SEED_FILE = REPO_ROOT / "task2" / "db" / "seed.sql"
CENT = Decimal("0.01")

# Manifest collections whose entries are documents; each becomes rows of the documents table.
COLLECTIONS = ("documents",)

SUPPLIER_COLUMNS = (
    "supplier_id",
    "name",
    "category",
    "default_vat_rate",
    "expected",
    "address",
    "email",
    "web",
    "ico",
    "dic",
    "ic_dph",
    "iban",
)
EXPECTED_SUPPLIER_COLUMNS = ("supplier_id", "position", "invoice_prefix", "net_min", "net_max")
DOCUMENT_COLUMNS = (
    "document_id",
    "source_collection",
    "supplier_id",
    "invoice_number",
    "issue_date",
    "delivery_date",
    "due_date",
    "currency",
    "vat_rate",
    "net",
    "vat_stated",
    "gross_stated",
    "vat_corrected",
    "gross_corrected",
    "format",
    "file",
    "email_file",
    "exceptions",
    "duplicate_of",
)
# Insert order: suppliers first, so that every foreign key points to an existing row.
TABLES = {
    "suppliers": SUPPLIER_COLUMNS,
    "expected_suppliers": EXPECTED_SUPPLIER_COLUMNS,
    "documents": DOCUMENT_COLUMNS,
}


class SeedError(ValueError):
    """The manifest and the catalogue do not fit the schema; nothing was written."""


@dataclass(frozen=True)
class CatalogueEntry:
    """One expected monthly supplier from ``expected-monthly.yaml``."""

    id: str
    name: str
    category: str
    vat_rate: Decimal
    email: str
    address: str
    invoice_prefix: str
    net_min: Decimal
    net_max: Decimal


@dataclass(frozen=True)
class DemoMonth:
    manifest: Manifest
    catalogue: tuple[CatalogueEntry, ...]


class Amount(Decimal):
    """A money amount: rendered with exactly two decimals."""


def parse_catalogue(raw: bytes) -> tuple[CatalogueEntry, ...]:
    """The entries of an ``expected-monthly.yaml`` (rates and amounts are quoted strings, never floats)."""
    data = yaml.safe_load(raw)
    if not isinstance(data, dict) or not isinstance(data.get("suppliers"), list):
        raise SeedError("the expected-supplier catalogue has no 'suppliers' list")
    entries = []
    for item in data["suppliers"]:
        try:
            entries.append(
                CatalogueEntry(
                    id=str(item["id"]),
                    name=str(item["name"]),
                    category=str(item["category"]),
                    vat_rate=Decimal(str(item["vat_rate"])),
                    email=str(item["email"]),
                    address=str(item["address"]),
                    invoice_prefix=str(item["invoice_prefix"]),
                    net_min=Decimal(str(item["net_min"])),
                    net_max=Decimal(str(item["net_max"])),
                )
            )
        except (KeyError, TypeError, ArithmeticError) as exc:
            raise SeedError(f"malformed catalogue entry {item!r}") from exc
    ids = [entry.id for entry in entries]
    if len(set(ids)) != len(ids):
        raise SeedError("the expected-supplier catalogue lists a supplier id more than once")
    return tuple(entries)


def load_demo(month: str = DEFAULT_MONTH, seed: int = DEFAULT_SEED) -> DemoMonth:
    """The demo month in memory, through #3's API: its manifest and its referenced catalogue."""
    manifest, files = build_month(month, seed)
    return DemoMonth(manifest, parse_catalogue(files[manifest.expected_suppliers_file]))


def collection_documents(manifest: Manifest) -> list[tuple[str, Document]]:
    """Every document of every collection, with the name of its collection, in manifest order."""
    return [(name, doc) for name in COLLECTIONS for doc in getattr(manifest, name)]


def expected_values(demo: DemoMonth) -> dict[str, Any]:
    """What the seeded database must hold, derived from the manifest and the catalogue only (not from the seed).

    Row counts: ``documents`` = the number of documents over all collections, duplicates included;
    ``suppliers`` = the number of distinct supplier ids referenced by documents or listed in the catalogue;
    ``expected_suppliers`` = the number of catalogue entries.
    """
    manifest = demo.manifest
    documents = collection_documents(manifest)
    catalogue_ids = {entry.id for entry in demo.catalogue}
    return {
        "month": manifest.month,
        "seed": manifest.seed,
        "row_counts": {
            "suppliers": len({doc.supplier_id for _, doc in documents} | catalogue_ids),
            "expected_suppliers": len(demo.catalogue),
            "documents": len(documents),
        },
        "totals": manifest.totals.to_json(),
        "expected_totals": manifest.expected_totals.to_json(),
        "missing": sorted(manifest.missing),
    }


def _check(demo: DemoMonth) -> None:
    manifest = demo.manifest
    catalogue_ids = {entry.id for entry in demo.catalogue}
    for supplier in manifest.suppliers:
        if supplier.expected != (supplier.id in catalogue_ids):
            raise SeedError(f"supplier {supplier.id!r}: 'expected' does not match the catalogue")
    for supplier_id in manifest.missing:
        if supplier_id not in catalogue_ids:
            raise SeedError(f"missing supplier {supplier_id!r} is not in the catalogue")
    ids = [doc.id for _, doc in collection_documents(manifest)]
    if len(set(ids)) != len(ids):
        raise SeedError("a document id appears more than once across the manifest collections")
    for _, doc in collection_documents(manifest):
        if doc.duplicate_of is not None and doc.duplicate_of not in ids:
            raise SeedError(f"document {doc.id!r} is a duplicate of unknown document {doc.duplicate_of!r}")
        if doc.expected_vat is not None and doc.expected_vat != doc.correct_vat:
            raise SeedError(f"document {doc.id!r}: expected_vat differs from net x rate rounded half-up")


def seed_rows(demo: DemoMonth) -> dict[str, list[tuple[Any, ...]]]:
    """The rows of each table, in insert order, as tuples in the column order of :data:`TABLES`."""
    _check(demo)
    manifest = demo.manifest
    catalogue = {entry.id: entry for entry in demo.catalogue}
    known = {supplier.id: supplier for supplier in manifest.suppliers}
    documents = collection_documents(manifest)

    suppliers = []
    for supplier_id in sorted({doc.supplier_id for _, doc in documents} | catalogue.keys()):
        if supplier_id in known:
            s = known[supplier_id]
            suppliers.append(
                (s.id, s.name, s.category, s.vat_rate, s.expected, s.address, s.email, s.web, s.ico, s.dic)
                + (s.ic_dph, s.iban)
            )
        else:  # an expected supplier the manifest does not describe: what the catalogue says
            c = catalogue[supplier_id]
            suppliers.append((c.id, c.name, c.category, c.vat_rate, True, c.address, c.email) + (None,) * 5)

    expected = [
        (entry.id, position, entry.invoice_prefix, Amount(entry.net_min), Amount(entry.net_max))
        for position, entry in enumerate(demo.catalogue, start=1)
    ]

    rows = []
    for collection, doc in documents:
        corrected = doc.correct_vat
        rows.append(
            (doc.id, collection, doc.supplier_id, doc.invoice_number, doc.issue_date, doc.delivery_date)
            + (doc.due_date, doc.currency, doc.vat_rate, Amount(doc.net), Amount(doc.vat), Amount(doc.gross))
            + (Amount(corrected), Amount(doc.net + corrected), doc.format, doc.file, doc.email)
            + (tuple(doc.exceptions), doc.duplicate_of)
        )
    return {"suppliers": suppliers, "expected_suppliers": expected, "documents": rows}


def sql_literal(value: Any) -> str:
    """A Postgres literal for a seed value (with ``standard_conforming_strings`` on, as the seed sets)."""
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, Amount):
        if not value.is_finite():
            raise SeedError("an amount is not a finite number")
        return format(Decimal(value).quantize(CENT), "f")
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise SeedError("a rate is not a finite number")
        return format(value, "f")
    if isinstance(value, int):
        return str(value)
    if isinstance(value, date):
        return f"DATE '{value.isoformat()}'"
    if isinstance(value, tuple):
        if not value:
            return "ARRAY[]::text[]"
        return "ARRAY[" + ", ".join(sql_literal(item) for item in value) + "]"
    if isinstance(value, str):
        if "\0" in value:
            raise SeedError("a text value contains a NUL character, which Postgres cannot store")
        return "'" + value.replace("'", "''") + "'"
    raise SeedError(f"no SQL literal for {type(value).__name__}")


def render_seed(demo: DemoMonth) -> str:
    """The seed file: one transaction with one multi-row INSERT per table, LF line endings."""
    rows = seed_rows(demo)
    manifest = demo.manifest
    lines = [
        f"-- Fictional demo month {manifest.month} (seed {manifest.seed}) for task2/db/schema.sql.",
        "-- Generated by: uv run python -m foliochain.task2.seed write",
        "-- Do not edit by hand: a test checks that this file equals freshly generated output.",
        "SET client_encoding = 'UTF8';",
        "SET standard_conforming_strings = on;",
        "BEGIN;",
    ]
    for table, columns in TABLES.items():
        lines.append("")
        lines.append(f"INSERT INTO {table} ({', '.join(columns)}) VALUES")
        values = ["    (" + ", ".join(sql_literal(value) for value in row) + ")" for row in rows[table]]
        lines.append(",\n".join(values) + ";")
    lines += ["", "COMMIT;", ""]
    return "\n".join(lines)


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # one line instead of usage + message
        self.exit(2, f"{self.prog}: error: {message}\n")


def main(argv: Sequence[str] | None = None) -> int:
    parser = _Parser(prog="python -m foliochain.task2.seed", description="Task 2 seed loader.")
    parser.add_argument(
        "action",
        choices=("write", "check", "expected"),
        help="write the seed, check the committed seed against fresh output, or print the expected database values",
    )
    parser.add_argument("--month", default=DEFAULT_MONTH, help=f"YYYY-MM (default {DEFAULT_MONTH})")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help=f"generator seed (default {DEFAULT_SEED})")
    parser.add_argument("--out", type=Path, default=SEED_FILE, help="seed file (default task2/db/seed.sql)")
    args = parser.parse_args(argv)

    try:
        demo = load_demo(args.month, args.seed)
        if args.action == "expected":
            print(json.dumps(expected_values(demo), indent=2, sort_keys=True))
            return 0
        text = render_seed(demo).encode("utf-8")
    except Exception as exc:  # noqa: BLE001 - one-line message for any generator or seed error
        print(f"{parser.prog}: error: {exc}", file=sys.stderr)
        return 1

    if args.action == "write":
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_bytes(text)
        print(f"Wrote {args.out} ({len(text)} bytes)")
        return 0
    if not args.out.is_file() or args.out.read_bytes() != text:
        print(f"{args.out} is not the fresh seed; run: uv run python -m foliochain.task2.seed write", file=sys.stderr)
        return 1
    print(f"{args.out} equals freshly generated output")
    return 0


if __name__ == "__main__":
    sys.exit(main())
