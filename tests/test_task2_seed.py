"""Seed loader for task 2: mapping, expected values, exact amounts, escaping, determinism, freshness.

No database, network or Claude API: the seed is parsed back with a small SQL literal reader.
"""

import dataclasses
import json
import re
from datetime import date
from decimal import Decimal

import pytest

from foliochain.task2 import seed as loader
from foliochain.task2.seed import (
    SEED_FILE,
    TABLES,
    CatalogueEntry,
    DemoMonth,
    SeedError,
    expected_values,
    load_demo,
    render_seed,
    seed_rows,
    sql_literal,
)

TOKEN = re.compile(
    r"\s*(?:"
    r"(?P<date>DATE '(?P<d>\d{4}-\d\d-\d\d)')"
    r"|(?P<str>'(?:[^']|'')*')"
    r"|(?P<empty>ARRAY\[\]::text\[\])"
    r"|(?P<array>ARRAY\[)"
    r"|(?P<close>\])"
    r"|(?P<word>NULL|TRUE|FALSE)"
    r"|(?P<num>-?\d+(?:\.\d+)?)"
    r"|(?P<sep>,)"
    r")",
    re.S,
)


def parse_tuple(text: str, pos: int) -> tuple[list, int]:
    """Read ``(v1, v2, ...)`` starting at ``text[pos] == '('``; strings unescaped, numbers as Decimal."""
    assert text[pos] == "("
    pos += 1
    values: list = []
    stack: list[list] = [values]
    while True:
        while text[pos] in " \n":
            pos += 1
        if text[pos] == ")" and len(stack) == 1:
            return values, pos + 1
        match = TOKEN.match(text, pos)
        assert match, f"unparsable SQL at {text[pos : pos + 40]!r}"
        pos = match.end()
        kind = match.lastgroup
        if kind == "sep":
            continue
        if kind == "date":
            stack[-1].append(date.fromisoformat(match["d"]))
        elif kind == "str":
            stack[-1].append(match["str"][1:-1].replace("''", "'"))
        elif kind == "empty":
            stack[-1].append(())
        elif kind == "array":
            stack.append([])
        elif kind == "close":
            items = tuple(stack.pop())
            stack[-1].append(items)
        elif kind == "word":
            stack[-1].append({"NULL": None, "TRUE": True, "FALSE": False}[match["word"]])
        else:
            stack[-1].append(Decimal(match["num"]))


def parse_seed(text: str) -> dict[str, list[dict]]:
    """Every INSERT of the seed as rows (column name → value)."""
    tables: dict[str, list[dict]] = {}
    for match in re.finditer(r"INSERT INTO (\w+) \(([^)]*)\) VALUES\n", text):
        table, columns = match[1], [c.strip() for c in match[2].split(",")]
        pos, rows = match.end(), []
        while True:
            while text[pos] in " \n":
                pos += 1
            values, pos = parse_tuple(text, pos)
            assert len(values) == len(columns)
            rows.append(dict(zip(columns, values, strict=True)))
            if text[pos] == ";":
                break
            assert text[pos] == ","
            pos += 1
        tables[table] = rows
    return tables


@pytest.fixture(scope="module")
def demo() -> DemoMonth:
    return load_demo()


@pytest.fixture(scope="module")
def parsed(demo) -> dict[str, list[dict]]:
    return parse_seed(render_seed(demo))


def with_extra_catalogue_supplier(demo: DemoMonth) -> DemoMonth:
    """The month plus an expected supplier that the manifest does not describe (and that sent nothing)."""
    ghost = CatalogueEntry(
        id="ghost-supplier",
        name="Duch Dodavatel s.r.o.",
        category="ghost services",
        vat_rate=Decimal("0.23"),
        email="duch@ghost.example",
        address="Neviditelna 1, 811 01 Bratislava",
        invoice_prefix="GH",
        net_min=Decimal("1.00"),
        net_max=Decimal("2.00"),
    )
    manifest = dataclasses.replace(demo.manifest, missing=(*demo.manifest.missing, ghost.id))
    return DemoMonth(manifest, (*demo.catalogue, ghost))


def test_expected_counts_follow_the_documented_derivation(demo, parsed):
    manifest = demo.manifest
    values = expected_values(demo)
    duplicates = [d for d in manifest.documents if d.duplicate_of is not None]
    assert duplicates, "the demo month has a planted duplicate"
    referenced = {d.supplier_id for d in manifest.documents}
    catalogue = {entry.id for entry in demo.catalogue}
    assert referenced - catalogue, "the demo month has an unexpected supplier"
    assert catalogue - referenced, "the demo month has an expected supplier without a document"
    assert values["row_counts"] == {
        "documents": len(manifest.documents),  # duplicates included
        "suppliers": len(referenced | catalogue),
        "expected_suppliers": len(demo.catalogue),
    }
    assert {table: len(rows) for table, rows in parsed.items()} == values["row_counts"]


def test_suppliers_only_in_the_catalogue_count_and_get_a_row(demo):
    extended = with_extra_catalogue_supplier(demo)
    before, after = expected_values(demo)["row_counts"], expected_values(extended)["row_counts"]
    assert after == {
        **before,
        "suppliers": before["suppliers"] + 1,
        "expected_suppliers": before["expected_suppliers"] + 1,
    }
    rows = parse_seed(render_seed(extended))
    ghost = next(row for row in rows["suppliers"] if row["supplier_id"] == "ghost-supplier")
    assert ghost["name"] == "Duch Dodavatel s.r.o." and ghost["expected"] is True
    assert ghost["ico"] is None and ghost["iban"] is None
    assert {table: len(r) for table, r in rows.items()} == after
    assert "ghost-supplier" in expected_values(extended)["missing"]


def test_every_document_is_one_row_with_its_collection(demo, parsed):
    rows = {row["document_id"]: row for row in parsed["documents"]}
    assert list(rows) == [doc.id for doc in demo.manifest.documents]
    assert {row["source_collection"] for row in rows.values()} == {"documents"}


def test_amounts_are_exact_and_stated_and_corrected_vat_stay_separate(demo, parsed):
    rows = {row["document_id"]: row for row in parsed["documents"]}
    wrong = [doc for doc in demo.manifest.documents if doc.expected_vat is not None]
    assert wrong, "the demo month has a planted wrong VAT"
    for doc in demo.manifest.documents:
        row = rows[doc.id]
        assert row["net"] == doc.net
        assert row["vat_rate"] == doc.vat_rate
        assert row["vat_stated"] == doc.vat
        assert row["gross_stated"] == doc.gross
        assert row["vat_corrected"] == doc.correct_vat
        assert row["gross_corrected"] == doc.net + doc.correct_vat
        assert (row["issue_date"], row["delivery_date"], row["due_date"]) == (
            doc.issue_date,
            doc.delivery_date,
            doc.due_date,
        )
        assert row["currency"] == doc.currency and row["invoice_number"] == doc.invoice_number
        assert row["exceptions"] == tuple(doc.exceptions)
    for doc in wrong:
        assert rows[doc.id]["vat_stated"] != rows[doc.id]["vat_corrected"]
        assert rows[doc.id]["vat_corrected"] == doc.expected_vat
    for row in parsed["expected_suppliers"]:
        entry = next(e for e in demo.catalogue if e.id == row["supplier_id"])
        assert (row["net_min"], row["net_max"]) == (entry.net_min, entry.net_max)
    amounts = re.findall(r"\b\d+\.\d+\b", render_seed(demo))
    assert amounts and not any("e" in a.lower() for a in amounts)


def test_totals_from_the_rows_equal_the_manifest(demo, parsed):
    """What the DB check computes with SQL, computed here over the parsed seed."""
    values = expected_values(demo)
    originals = [row for row in parsed["documents"] if row["duplicate_of"] is None]
    for key, vat, gross in (
        ("totals", "vat_stated", "gross_stated"),
        ("expected_totals", "vat_corrected", "gross_corrected"),
    ):
        want = values[key]
        assert sum(row["net"] for row in originals) == Decimal(want["net"])
        assert sum(row[vat] for row in originals) == Decimal(want["vat"])
        assert sum(row[gross] for row in originals) == Decimal(want["gross"])
        for rate, sums in want["by_rate"].items():
            at_rate = [row for row in originals if row["vat_rate"] == Decimal(rate)]
            assert sum(row["net"] for row in at_rate) == Decimal(sums["net"])
            assert sum(row[vat] for row in at_rate) == Decimal(sums["vat"])
            assert sum(row[gross] for row in at_rate) == Decimal(sums["gross"])
    assert values["totals"] == demo.manifest.totals.to_json()
    assert values["expected_totals"] == demo.manifest.expected_totals.to_json()


def test_every_duplicate_of_resolves_to_a_document(parsed):
    ids = {row["document_id"] for row in parsed["documents"]}
    duplicates = [row for row in parsed["documents"] if row["duplicate_of"] is not None]
    assert duplicates
    for row in duplicates:
        assert row["duplicate_of"] in ids and row["duplicate_of"] != row["document_id"]


def test_every_expected_supplier_and_every_document_supplier_has_a_row(demo, parsed):
    suppliers = {row["supplier_id"] for row in parsed["suppliers"]}
    assert len(suppliers) == len(parsed["suppliers"])
    assert {entry.id for entry in demo.catalogue} <= suppliers
    assert set(demo.manifest.missing) <= suppliers
    assert {row["supplier_id"] for row in parsed["expected_suppliers"]} == {entry.id for entry in demo.catalogue}
    assert {row["supplier_id"] for row in parsed["documents"]} <= suppliers


def test_missing_suppliers_from_the_rows_equal_the_manifest(demo, parsed):
    with_documents = {row["supplier_id"] for row in parsed["documents"]}
    missing = {row["supplier_id"] for row in parsed["expected_suppliers"]} - with_documents
    assert missing == set(expected_values(demo)["missing"]) == set(demo.manifest.missing)


@pytest.mark.parametrize(
    "value",
    [
        "O'Brien",
        "''",
        "back\\slash",
        "semi; DROP TABLE documents; --",
        'double "quotes"',
        "\u017dilina \u20ac",  # Z with caron and the euro sign, escaped (no diacritics in the repo)
        "line\nbreak",
        "$$x$$",
    ],
)
def test_text_is_escaped(value):
    literal = sql_literal(value)
    assert literal.startswith("'") and literal.endswith("'")
    assert "'" not in literal[1:-1].replace("''", "")
    values, _ = parse_tuple(f"({literal})", 0)
    assert values == [value]


def test_special_characters_in_the_manifest_reach_the_seed_escaped(demo):
    supplier = demo.manifest.suppliers[0]
    odd = dataclasses.replace(supplier, name="Kava 'U Mosta'; -- \\ \"s.r.o.\"")
    manifest = dataclasses.replace(demo.manifest, suppliers=(odd, *demo.manifest.suppliers[1:]))
    rows = parse_seed(render_seed(DemoMonth(manifest, demo.catalogue)))
    assert next(r for r in rows["suppliers"] if r["supplier_id"] == supplier.id)["name"] == odd.name


def test_values_postgres_cannot_store_are_rejected():
    with pytest.raises(SeedError):
        sql_literal("nul\0byte")
    with pytest.raises(SeedError):
        sql_literal(Decimal("NaN"))
    with pytest.raises(SeedError):
        sql_literal(1.5)


def test_inconsistent_input_is_rejected(demo):
    entries = (*demo.catalogue, demo.catalogue[0])
    with pytest.raises(SeedError, match="more than once"):
        loader.parse_catalogue(
            json.dumps(
                {"suppliers": [dataclasses.asdict(e) | {"vat_rate": "0.23"} for e in entries]}, default=str
            ).encode()
        )
    orphan = dataclasses.replace(demo.manifest, missing=("not-in-catalogue",))
    with pytest.raises(SeedError, match="not in the catalogue"):
        seed_rows(DemoMonth(orphan, demo.catalogue))


def test_two_runs_give_identical_output():
    assert render_seed(load_demo()).encode() == render_seed(load_demo()).encode()


def test_the_committed_seed_equals_freshly_generated_output(demo):
    assert SEED_FILE.read_bytes() == render_seed(demo).encode("utf-8"), (
        "task2/db/seed.sql is stale; run: uv run python -m foliochain.task2.seed write"
    )


def test_the_seed_inserts_every_table_in_one_transaction(demo):
    text = render_seed(demo)
    assert text.count("BEGIN;") == 1 and text.rstrip().endswith("COMMIT;")
    assert re.findall(r"INSERT INTO (\w+)", text) == list(TABLES)
    assert "\r" not in text


def test_cli_check_and_expected(capsys):
    assert loader.main(["check"]) == 0
    capsys.readouterr()
    assert loader.main(["expected"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["row_counts"] == expected_values(load_demo())["row_counts"]
    assert report["missing"] == sorted(load_demo().manifest.missing)


def test_cli_check_fails_on_a_stale_seed(tmp_path, capsys):
    stale = tmp_path / "seed.sql"
    stale.write_text("-- stale\n")
    assert loader.main(["check", "--out", str(stale)]) == 1
    assert "not the fresh seed" in capsys.readouterr().err
