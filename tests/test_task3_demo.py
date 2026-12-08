"""folio-tools on the generated demo month (foliochain#8): expected values come from the #3 manifest."""

from __future__ import annotations

from decimal import Decimal

import pytest
from task3_support import MONTH, db_bytes, demo_root, sha, snapshot

from foliochain.demo import build_month
from foliochain.task3.tools import FolioTools
from foliochain.task3.workspace import INDEX_DIR, ToolInputError


def money(amount: Decimal) -> str:
    return f"{amount:.2f}"


def percent(rate: Decimal) -> int:
    return int(rate * 100)


def rel(doc) -> str:
    return f"{MONTH}/{doc.file}"


def record_manifest(tools: FolioTools, manifest, path_of=rel) -> None:
    """Record every manifest document (its printed amounts) through the record tool."""
    for doc in manifest.documents:
        tools.record_document(
            path_of(doc),
            supplier_id=doc.supplier_id,
            document_type="invoice",
            issue_date=doc.issue_date.isoformat(),
            net=money(doc.net),
            vat=money(doc.vat),
            gross=money(doc.gross),
            currency=doc.currency,
            invoice_number=doc.invoice_number,
        )


@pytest.fixture
def indexed(tmp_path):
    """The demo month listed and classified from the manifest."""
    root, manifest = demo_root(tmp_path)
    tools = FolioTools(root)
    listing = tools.list_month_documents(MONTH)
    record_manifest(tools, manifest)
    return root, manifest, tools, listing


@pytest.fixture(scope="module")
def manifest_files():
    return build_month(MONTH)[1]


def test_list_matches_the_manifest(indexed, manifest_files):
    _, manifest, _, listing = indexed
    found = {d["path"]: d for d in listing["documents"]}
    assert set(found) == {rel(doc) for doc in manifest.documents}
    for doc in manifest.documents:
        entry = found[rel(doc)]
        assert entry["sha256"] == sha(manifest_files[doc.file])
        assert entry["size"] == len(manifest_files[doc.file])
        assert entry["extension"] == doc.format
    assert listing["skipped"] == []


def test_extracted_attachments_match_the_manifest(tmp_path, manifest_files):
    root, manifest = demo_root(tmp_path, without_documents=True)
    result = FolioTools(root).extract_email_attachments(f"{MONTH}/emails", f"{MONTH}/documents", MONTH)

    by_source = {m["source"]: m for m in result["messages"]}
    assert set(by_source) == {f"{MONTH}/{e.file}" for e in manifest.emails}
    for mail in manifest.emails:
        message = by_source[f"{MONTH}/{mail.file}"]
        assert message["subject"] == mail.subject
        expected = [sha(manifest_files[manifest.document(d).file]) for d in mail.documents]
        assert [a["sha256"] for a in message["attachments"]] == expected
    attachments = [a for m in result["messages"] for a in m["attachments"]]
    saved = [a for a in attachments if a["status"] == "saved"]
    unique = {sha(manifest_files[d.file]) for d in manifest.documents}
    assert {a["sha256"] for a in saved} == unique
    assert len(saved) == len(unique)
    for entry in saved:
        assert sha((root / entry["path"]).read_bytes()) == entry["sha256"]
    # Every planted duplicate arrives again and is not saved twice.
    duplicates = [d for d in manifest.documents if d.duplicate_of]
    assert duplicates
    assert sum(a["status"] == "already_indexed" for a in attachments) == len(duplicates)


def test_completeness_after_recording_the_manifest(indexed):
    _, manifest, tools, _ = indexed
    result = tools.check_completeness(MONTH)
    assert result["missing"] == list(manifest.missing)
    expected_ids = [s.id for s in manifest.suppliers if s.expected]
    assert sorted(result["present"] + result["missing"]) == sorted(expected_ids)
    assert result["unexpected"] == sorted({s.id for s in manifest.suppliers if not s.expected})
    assert result["unclassified"] == []
    grouped = [set(group["locations"]) for group in result["duplicates"]]
    for doc in manifest.documents:
        if doc.duplicate_of:
            pair = {rel(doc), rel(manifest.document(doc.duplicate_of))}
            assert any(pair <= group for group in grouped), pair


def test_vat_per_document_and_month_totals(indexed):
    _, manifest, tools, _ = indexed
    for doc in manifest.documents:
        line = tools.calculate_vat_totals([{"net": money(doc.net), "rate": percent(doc.vat_rate)}])["lines"][0]
        assert Decimal(line["vat"]) == (doc.expected_vat if doc.expected_vat is not None else doc.vat)

    unique = [d for d in manifest.documents if d.duplicate_of is None]
    result = tools.calculate_vat_totals([{"net": money(d.net), "rate": percent(d.vat_rate)} for d in unique])
    expected = manifest.expected_totals
    assert result["total"] == {"net": str(expected.net), "vat": str(expected.vat), "gross": str(expected.gross)}
    assert {int(r) for r in result["by_rate"]} == {percent(r) for r in expected.by_rate}
    for rate, sums in expected.by_rate.items():
        assert result["by_rate"][str(percent(rate))] == sums.to_json()
    # The planted wrong VAT makes the printed totals differ; the tool matches expected_totals, not totals.
    assert manifest.totals.vat != expected.vat


def test_query_returns_the_recorded_rows(indexed):
    _, manifest, tools, _ = indexed
    rows = tools.query_index(
        "SELECT supplier_id, invoice_number, net, vat FROM identities WHERE classified = 1 AND month = '2026-11'"
    )["rows"]
    expected = {(d.supplier_id, d.invoice_number, money(d.net), money(d.vat)) for d in manifest.documents}
    assert {(r["supplier_id"], r["invoice_number"], r["net"], r["vat"]) for r in rows} == expected


def test_current_locations_match_the_list(indexed):
    _, _, tools, listing = indexed
    rows = tools.query_index(f"SELECT path, sha256 FROM current_locations WHERE month = '{MONTH}' ORDER BY path")
    assert [(r["path"], r["sha256"]) for r in rows["rows"]] == sorted(
        (d["path"], d["sha256"]) for d in listing["documents"]
    )


def test_read_only_tools_change_nothing(indexed):
    root, _, tools, _ = indexed
    before = snapshot(root)
    assert f"{INDEX_DIR}/index.sqlite3" in before

    tools.query_index("SELECT * FROM identities")
    tools.query_index("SELECT * FROM current_locations")
    tools.check_completeness(MONTH)
    tools.calculate_vat_totals([{"net": "10.00", "rate": 23}])
    for call in (
        lambda: tools.query_index("DELETE FROM identities"),
        lambda: tools.query_index("INSERT INTO current_locations VALUES ('a', 'b', 'c')"),
        lambda: tools.query_index("PRAGMA journal_mode = WAL"),
        lambda: tools.check_completeness("2026-10"),  # no month folder, so no config
        lambda: tools.check_completeness("not-a-month"),
        lambda: tools.calculate_vat_totals([{"net": "1.234", "rate": 23}]),
    ):
        with pytest.raises(ToolInputError):
            call()

    assert snapshot(root) == before


def test_query_is_byte_identical_on_the_demo_index(indexed):
    root, _, tools, _ = indexed
    before = db_bytes(root)
    tools.query_index("SELECT count(*) AS n FROM origins")
    assert db_bytes(root) == before
