"""folio-tools completeness, VAT and query tools (foliochain#8) on small fictional working dirs."""

from __future__ import annotations

import pytest
from task3_support import MONTH, db_bytes, expected_config, pdf, sha, write

from foliochain.task3.tools import QUERY_ROW_LIMIT, FolioTools
from foliochain.task3.workspace import ToolInputError

DOCS = f"{MONTH}/documents"


def record(tools: FolioTools, name: str, supplier_id: str, invoice_number: str | None = None) -> None:
    tools.record_document(
        f"{DOCS}/{name}",
        supplier_id=supplier_id,
        document_type="invoice",
        issue_date="2026-11-05",
        net="10.00",
        vat="2.30",
        gross="12.30",
        currency="EUR",
        invoice_number=invoice_number,
    )


@pytest.fixture
def month(tmp_path):
    """Expected suppliers alpha, beta, gamma; documents of alpha, beta (twice, same bytes) and gamma."""
    root = tmp_path / "root"
    write(root / MONTH / "expected-monthly.yaml", expected_config("alpha", "beta", "gamma"))
    write(root / DOCS / "alpha.pdf", pdf("alpha"))
    write(root / DOCS / "beta.pdf", pdf("beta"))
    write(root / DOCS / "beta-copy.pdf", pdf("beta"))
    write(root / DOCS / "gamma.pdf", pdf("gamma"))
    tools = FolioTools(root)
    tools.list_month_documents(MONTH)
    record(tools, "alpha.pdf", "alpha", "A-1")
    record(tools, "beta.pdf", "beta", "B-1")
    record(tools, "gamma.pdf", "gamma", "G-1")
    return root, tools


# Completeness


def test_all_present_with_a_byte_duplicate(month):
    root, tools = month
    result = tools.check_completeness(MONTH)
    assert result["present"] == ["alpha", "beta", "gamma"]
    assert result["missing"] == result["unexpected"] == result["unclassified"] == []
    assert result["duplicates"] == [
        {
            "kind": "byte",
            "sha256": sha(pdf("beta")),
            "supplier_id": "beta",
            "locations": [f"{DOCS}/beta-copy.pdf", f"{DOCS}/beta.pdf"],
        }
    ]
    assert result["config"] == f"{MONTH}/expected-monthly.yaml"


def test_deleting_the_only_file_makes_a_supplier_missing(month):
    root, tools = month
    (root / DOCS / "alpha.pdf").unlink()
    assert tools.check_completeness(MONTH)["missing"] == ["alpha"]
    tools.list_month_documents(MONTH)
    assert tools.check_completeness(MONTH)["missing"] == ["alpha"]
    rows = tools.query_index("SELECT supplier_id, invoice_number FROM identities WHERE supplier_id = 'alpha'")["rows"]
    assert rows == [{"supplier_id": "alpha", "invoice_number": "A-1"}]


def test_deleting_one_of_two_byte_duplicates_keeps_the_supplier(month):
    root, tools = month
    (root / DOCS / "beta.pdf").unlink()
    result = tools.check_completeness(MONTH)
    assert "beta" in result["present"]
    assert result["duplicates"] == []


def test_replaced_file_no_longer_counts(month):
    root, tools = month
    (root / DOCS / "gamma.pdf").write_bytes(pdf("something else"))
    result = tools.check_completeness(MONTH)
    assert result["missing"] == ["gamma"]


def test_unclassified_and_unexpected(month):
    root, tools = month
    write(root / DOCS / "unknown.pdf", pdf("unknown"))
    write(root / DOCS / "delta.pdf", pdf("delta"))
    tools.list_month_documents(MONTH)
    record(tools, "delta.pdf", "delta", "D-1")
    result = tools.check_completeness(MONTH)
    assert result["unclassified"] == [{"path": f"{DOCS}/unknown.pdf", "sha256": sha(pdf("unknown"))}]
    assert result["unexpected"] == ["delta"]
    assert result["present"] == ["alpha", "beta", "gamma"]


def test_business_duplicates_count_once(month):
    root, tools = month
    write(root / DOCS / "gamma-again.pdf", pdf("gamma resent"))
    tools.list_month_documents(MONTH)
    record(tools, "gamma-again.pdf", "gamma", "G-1")
    result = tools.check_completeness(MONTH)
    assert result["present"] == ["alpha", "beta", "gamma"]
    business = [d for d in result["duplicates"] if d["kind"] == "business"]
    assert business == [
        {
            "kind": "business",
            "supplier_id": "gamma",
            "invoice_number": "G-1",
            "identities": sorted(
                [
                    {"sha256": sha(pdf("gamma")), "locations": [f"{DOCS}/gamma.pdf"]},
                    {"sha256": sha(pdf("gamma resent")), "locations": [f"{DOCS}/gamma-again.pdf"]},
                ],
                key=lambda i: i["sha256"],
            ),
            "locations": [f"{DOCS}/gamma-again.pdf", f"{DOCS}/gamma.pdf"],
        }
    ]
    assert [d["kind"] for d in result["duplicates"]] == ["byte", "business"]


def test_other_months_do_not_count(month):
    root, tools = month
    write(root / "2026-12" / "expected-monthly.yaml", expected_config("alpha"))
    write(root / "2026-12" / "alpha.pdf", pdf("alpha"))  # same content: identity stays in 2026-11
    tools.list_month_documents("2026-12")
    assert tools.check_completeness("2026-12")["missing"] == ["alpha"]


@pytest.mark.parametrize(
    "content",
    ["suppliers: [unclosed\n", "suppliers: 5\n", "- just a list\n", "suppliers:\n  - name: No id\n", ""],
)
def test_malformed_config_is_an_error_naming_the_path(month, content):
    root, tools = month
    (root / MONTH / "expected-monthly.yaml").write_text(content)
    with pytest.raises(ToolInputError, match=f"{MONTH}/expected-monthly.yaml is malformed"):
        tools.check_completeness(MONTH)


def test_missing_config_is_an_error_naming_the_path(month):
    root, tools = month
    (root / MONTH / "expected-monthly.yaml").unlink()
    with pytest.raises(ToolInputError, match=f"{MONTH}/expected-monthly.yaml does not exist"):
        tools.check_completeness(MONTH)


def test_completeness_leaves_the_db_unchanged(month):
    root, tools = month
    (root / DOCS / "alpha.pdf").unlink()  # a stale location is left for the next list to reconcile
    db = db_bytes(root)
    tools.check_completeness(MONTH)
    assert db_bytes(root) == db


# VAT


def vat_lines(*lines: tuple[str, int]) -> dict:
    return FolioTools.calculate_vat_totals([{"net": net, "rate": rate} for net, rate in lines])


@pytest.mark.parametrize(
    ("net", "rate", "vat", "gross"),
    [
        ("0.10", 5, "0.01", "0.11"),  # 0.005 rounds half-up
        ("-0.10", 5, "-0.01", "-0.11"),  # away from zero for credit notes
        ("0.30", 5, "0.02", "0.32"),  # 0.015
        ("100.00", 23, "23.00", "123.00"),
        ("19.99", 19, "3.80", "23.79"),
        ("5", 0, "0.00", "5.00"),
    ],
)
def test_vat_line_rounding(net, rate, vat, gross):
    line = vat_lines((net, rate))["lines"][0]
    assert (line["vat"], line["gross"]) == (vat, gross)


def test_vat_totals_sum_the_rounded_lines():
    result = vat_lines(("0.10", 5), ("0.10", 5), ("0.10", 5), ("10.00", 23))
    # Each line VAT is 0.01; rounding the summed net (0.30 x 5 %) would give 0.02 instead of 0.03.
    assert result["by_rate"]["5"] == {"net": "0.30", "vat": "0.03", "gross": "0.33"}
    assert result["by_rate"]["23"] == {"net": "10.00", "vat": "2.30", "gross": "12.30"}
    assert result["total"] == {"net": "10.30", "vat": "2.33", "gross": "12.63"}
    assert list(result["by_rate"]) == ["23", "5"]


def test_vat_empty_list():
    assert vat_lines() == {"lines": [], "by_rate": {}, "total": {"net": "0.00", "vat": "0.00", "gross": "0.00"}}


@pytest.mark.parametrize("net", ["1.234", "NaN", "Infinity", "-Infinity", "1e2", "", " ", "abc", "1,50", " 1.00"])
def test_vat_refuses_invalid_nets(net):
    with pytest.raises(ToolInputError, match="line 2"):
        vat_lines(("1.00", 23), (net, 23))


@pytest.mark.parametrize("rate", [7, 20, -23, "23", 23.0, True])
def test_vat_refuses_unsupported_rates(rate):
    with pytest.raises(ToolInputError, match="line 1"):
        FolioTools.calculate_vat_totals([{"net": "1.00", "rate": rate}])


# Query


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM identities",
        "UPDATE identities SET month = '2000-01'",
        "DROP TABLE locations",
        "ATTACH DATABASE 'other.db' AS other",
        "INSERT INTO current_locations VALUES ('x', 'y', 'z')",
        "DELETE FROM current_locations",
        "PRAGMA user_version = 7",
        "PRAGMA journal_mode = WAL",
        "CREATE TABLE t (a)",
        "WITH x AS (SELECT 1) DELETE FROM identities",
        "SELECT 1; SELECT 2",
        "SELECT 1; DELETE FROM identities",
        "VACUUM",
        "",
    ],
)
def test_query_refuses_anything_but_one_select(month, sql):
    root, tools = month
    db = db_bytes(root)
    with pytest.raises(ToolInputError):
        tools.query_index(sql)
    assert db_bytes(root) == db
    assert not (root / "other.db").exists()
    assert tools.query_index("SELECT count(*) AS n FROM identities")["rows"] == [{"n": 3}]


def test_query_truncates_at_the_row_limit(month):
    root, tools = month
    db = db_bytes(root)
    result = tools.query_index(
        "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 500) SELECT i FROM n"
    )
    assert result["truncated"] is True
    assert result["row_count"] == QUERY_ROW_LIMIT == len(result["rows"])
    assert result["rows"][0] == {"i": 1}
    small = tools.query_index("SELECT path FROM locations ORDER BY path")
    assert small["truncated"] is False and small["row_count"] == 4
    assert db_bytes(root) == db
