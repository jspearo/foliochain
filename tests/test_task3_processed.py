"""The processed-month contract of the Q&A agent (foliochain#10): readiness, persisted accounting data, the checks
of ``ask`` before any model call, month isolation, the SQL boundary and counted documents. No network, no API key.
"""

from __future__ import annotations

import asyncio
import re
import sqlite3
from pathlib import Path

import pytest
from task3_agent_support import (
    MONTH,
    OTHER_MONTH,
    SPECIAL,
    FakeAgentModel,
    ask_cli,
    fictional_month,
    fields,
    special_month,
    two_months,
)
from task3_graph_support import FakeVisionModel, run_cli
from task3_support import opened_files, pdf, sha

from foliochain.task3 import accounting as acc
from foliochain.task3 import index as idx
from foliochain.task3 import monthtools as mt
from foliochain.task3 import processed
from foliochain.task3.loader import month_tools_session
from foliochain.task3.tools import FolioTools
from foliochain.task3.workspace import INDEX_DB, INDEX_DIR, ToolInputError

AMOUNT = re.compile(r"-?[0-9]+\.[0-9]{2}")


@pytest.fixture(autouse=True)
def no_api_key(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)


@pytest.fixture(scope="module")
def special(tmp_path_factory) -> tuple[Path, dict[str, str]]:
    workdir = tmp_path_factory.mktemp("special")
    return workdir, special_month(workdir)


@pytest.fixture(scope="module")
def months(tmp_path_factory) -> Path:
    workdir = tmp_path_factory.mktemp("two-months")
    two_months(workdir)
    return workdir


def index_db(workdir: Path) -> Path:
    return workdir / INDEX_DIR / INDEX_DB


def ready_rows(workdir: Path) -> list[tuple]:
    with sqlite3.connect(index_db(workdir)) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'index_ready'").fetchone():
            return []
        return conn.execute("SELECT month, documents, index_schema_version FROM index_ready").fetchall()


def facts(workdir: Path) -> dict[str, dict]:
    with sqlite3.connect(index_db(workdir)) as conn:
        rows = processed.month_facts(conn, MONTH, counted=True) + processed.month_facts(conn, MONTH, counted=False)
    return {row["doc_id"]: row for row in rows}


# Readiness record (producer: the #9 indexing step)


def test_the_readiness_record_exists_once_the_run_passed_indexing(special):
    workdir, ids = special
    assert ready_rows(workdir) == [(MONTH, len(ids), idx.SCHEMA_VERSION)]
    month = processed.open_processed_month(workdir, MONTH)
    assert month.readiness.documents == len(ids) and month.run.status == "paused"
    assert month.run.gate == "packaging_gate"
    assert month.run.notice == (
        "Notice: the run of this month is paused at gate packaging_gate; answers reflect the current index."
    )


def test_no_readiness_record_for_a_run_that_stopped_before_indexing(tmp_path):
    data = pdf("unclear")
    fictional_month(tmp_path, MONTH, {"a.eml": [("a.pdf", data)]}, ("dodavatel-a",))
    model = FakeVisionModel(answers={sha(data): fields(confidence=0.4)})
    code, _, err = run_cli(tmp_path, model, "", demo=False)  # EOF at the unclear gate, before indexing
    assert code == 3 and "unclear_gate" in err
    assert ready_rows(tmp_path) == []
    with pytest.raises(processed.ProcessedMonthError) as raised:
        processed.open_processed_month(tmp_path, MONTH)
    assert raised.value.kind == processed.NOT_READY and "paused at gate unclear_gate" in str(raised.value)


@pytest.mark.parametrize(("answer", "outcome"), [("approve\n", None), ("reject\n", "rejected")])
def test_the_readiness_record_exists_for_finished_runs_with_and_without_a_package(tmp_path, answer, outcome):
    data = pdf("finished")
    fictional_month(tmp_path, MONTH, {"a.eml": [("a.pdf", data)]}, ("dodavatel-a",))
    code, _, err = run_cli(tmp_path, FakeVisionModel(answers={sha(data): fields()}), answer, demo=False)
    assert code == 0, err
    month = processed.open_processed_month(tmp_path, MONTH)
    assert month.readiness.documents == 1 and month.run.status == "finished"
    if outcome is None:
        assert month.run.packaged and month.run.notice is None
    else:
        assert month.run.notice == (
            "Notice: the run of this month is finished without a package (rejected); answers reflect the current index."
        )


def test_indexing_again_replaces_the_accounting_rows_and_keeps_the_documents(special, tmp_path):
    workdir, _ = special
    before = facts(workdir)
    with sqlite3.connect(index_db(workdir)) as conn:
        documents = conn.execute("SELECT * FROM documents ORDER BY doc_id").fetchall()
    import shutil

    copy = tmp_path / "copy"
    shutil.copytree(workdir, copy)
    result = FolioTools(copy).index_month_accounting(MONTH)
    assert result["documents"] == len(before) and result["index_schema_version"] == idx.SCHEMA_VERSION
    assert facts(copy) == before
    with sqlite3.connect(index_db(copy)) as conn:
        assert conn.execute("SELECT * FROM documents ORDER BY doc_id").fetchall() == documents


def test_a_month_counts_as_processed_only_with_a_supported_readiness_record(special, tmp_path):
    import shutil

    workdir, _ = special
    for label, statement, match in (
        ("version", "UPDATE index_ready SET index_schema_version = 99", "unsupported index schema version 99"),
        ("documents", "UPDATE index_ready SET documents = 'many'", "malformed"),
        ("count", "UPDATE index_ready SET documents = documents + 1", "names"),
    ):
        copy = tmp_path / label
        shutil.copytree(workdir, copy)
        with sqlite3.connect(index_db(copy)) as conn:
            conn.execute(statement)
        with pytest.raises(processed.ProcessedMonthError, match=match) as raised:
            processed.open_processed_month(copy, MONTH)
        assert raised.value.kind == processed.CORRUPT


# Persisted accounting data


def test_corrected_amounts_are_all_or_nothing_across_the_special_index(special):
    workdir, ids = special
    rows = facts(workdir)
    assert set(rows) == set(ids.values())
    for row in rows.values():
        corrected = [row["corrected_net"], row["corrected_vat"], row["corrected_gross"]]
        if row["correction_unavailable_reason"] is None:
            assert all(isinstance(v, str) and AMOUNT.fullmatch(v) for v in corrected), row
        else:
            assert corrected == [None, None, None] and not row["discrepancy"], row
            assert row["correction_unavailable_reason"] in acc.CORRECTION_UNAVAILABLE_REASONS
        if row["discrepancy"]:
            assert corrected != [row["stated_net"], row["stated_vat"], row["stated_gross"]]
    with sqlite3.connect(index_db(workdir)) as conn:
        types = conn.execute(
            "SELECT DISTINCT typeof(corrected_net), typeof(corrected_vat), typeof(corrected_gross) FROM accounting"
        ).fetchall()
    assert set(types) <= {("text", "text", "text"), ("null", "null", "null")}  # never a float


def test_the_index_stores_the_counted_status_reasons_and_corrections_of_9(special):
    workdir, ids = special
    rows = facts(workdir)
    original = rows[ids["original"]]
    assert original["counted"] == 1 and original["non_counted_reason"] is None and original["duplicate_of"] is None
    assert (original["month"], original["document_type"], original["category"]) == (
        MONTH,
        "invoice",
        "category-dodavatel-a",
    )
    assert (original["stated_net"], original["stated_vat_rate"], original["stated_vat"]) == ("100.00", "0.23", "23.00")
    assert (original["corrected_net"], original["corrected_vat"], original["corrected_gross"]) == (
        "100.00",
        "23.00",
        "123.00",
    )
    for role in ("hash_duplicate", "number_duplicate"):
        assert rows[ids[role]]["counted"] == 0 and rows[ids[role]]["non_counted_reason"] == "duplicate"
        assert rows[ids[role]]["duplicate_of"] == ids["original"]
    excluded = rows[ids["excluded"]]
    assert excluded["non_counted_reason"] == "excluded_by_human" and excluded["duplicate_of"] is None
    receipt, odd = rows[ids["receipt"]], rows[ids["odd_rate"]]
    assert receipt["correction_unavailable_reason"] == acc.NO_VAT_BREAKDOWN and receipt["stated_gross"] == "15.00"
    assert odd["correction_unavailable_reason"] == acc.UNSUPPORTED_VAT_RATE and odd["stated_vat_rate"] == "0.10"
    assert odd["category"] is None  # dodavatel-c is not an expected supplier


@pytest.mark.parametrize(
    ("stated", "expected"),
    [
        (dict(net="100.00", vat_rate="0.23", vat="23.00", total="123.00"), ("100.00", "23.00", "123.00", None, False)),
        (dict(net="9.50", vat_rate="0.05", vat="0.95", total="10.45"), ("9.50", "0.48", "9.98", None, True)),
        (dict(net="10.00", vat_rate="0.23", vat="2.30", total="12.40"), ("10.00", "2.30", "12.30", None, True)),
        (dict(net=None, vat_rate=None, vat=None, total="15.00"), (None, None, None, acc.NO_VAT_BREAKDOWN, False)),
        (
            dict(net="50.00", vat_rate="0.10", vat="5.00", total="55.00"),
            (None, None, None, acc.UNSUPPORTED_VAT_RATE, False),
        ),  # fmt: skip
        (
            dict(net="50.00", vat_rate="0.235", vat="5.00", total="55.00"),
            (None, None, None, acc.UNSUPPORTED_VAT_RATE, False),
        ),  # fmt: skip
    ],
)
def test_corrections_are_computed_by_code_and_never_estimated(stated, expected):
    result = acc.correct(classified=True, **stated)
    assert (result.net, result.vat, result.gross, result.reason, result.discrepancy) == expected
    assert acc.correct(classified=False, net=None, vat_rate=None, vat=None, total=None).reason == acc.NOT_CLASSIFIED


# The checks of ask, in order, before any model call


def assert_refused(result, *words):
    code, out, err, factory = result
    assert code != 0 and out == ""
    assert err.count("\n") == 1 and "Traceback" not in err, err
    for word in words:
        assert word in err, err
    if hasattr(factory, "created"):
        assert factory.created == 0  # no model was built, so no model call


def test_check_1_an_invalid_month_comes_first(tmp_path):
    assert_refused(ask_cli(tmp_path / "missing", None, "Q", month="2026-13"), "2026-13")
    assert_refused(ask_cli(tmp_path / "missing", None, "Q", month="november"), "YYYY-MM")


def test_check_2_a_missing_workdir_or_one_without_output_of_9(tmp_path):
    assert_refused(ask_cli(tmp_path / "missing", None, "Q"), "does not exist")
    assert_refused(ask_cli(tmp_path, None, "Q"), "no output of the monthly graph", "process")


@pytest.mark.parametrize("damaged", ["checkpoints.sqlite", "index.sqlite3"])
def test_check_3_a_corrupt_run_state_or_index(special, tmp_path, damaged):
    import shutil

    workdir, _ = special
    copy = tmp_path / "copy"
    shutil.copytree(workdir, copy)
    (copy / INDEX_DIR / damaged).write_bytes(b"this is not a SQLite database" * 100)
    assert_refused(ask_cli(copy, None, "Q", month=OTHER_MONTH), "corrupt or unreadable")


def test_check_3_an_unsupported_index_schema_version(special, tmp_path):
    import shutil

    workdir, _ = special
    copy = tmp_path / "copy"
    shutil.copytree(workdir, copy)
    with sqlite3.connect(index_db(copy)) as conn:
        conn.execute("PRAGMA user_version = 99")
    assert_refused(ask_cli(copy, None, "Q"), "schema version 99")


@pytest.mark.parametrize(
    "statement",
    [
        "DROP TABLE accounting",
        "DROP TABLE index_ready",
        "ALTER TABLE documents RENAME COLUMN supplier TO vendor",
        "ALTER TABLE accounting RENAME COLUMN corrected_gross TO gross",
        "ALTER TABLE index_ready RENAME COLUMN indexed_at TO written_at",
    ],
)
def test_check_3_an_index_without_its_read_interface(special, tmp_path, statement):
    import shutil

    workdir, _ = special
    copy = tmp_path / "copy"
    shutil.copytree(workdir, copy)
    with sqlite3.connect(index_db(copy)) as conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute(statement)
    assert_refused(ask_cli(copy, None, "Q"), "corrupt or unreadable", f"schema version {idx.SCHEMA_VERSION}")
    with pytest.raises(ToolInputError, match="corrupt or unreadable"):
        mt.MonthTools(copy, MONTH).month_totals(MONTH)


def test_the_index_stores_no_view(special):
    workdir, _ = special
    with sqlite3.connect(index_db(workdir)) as conn:
        assert conn.execute("SELECT name FROM sqlite_master WHERE type = 'view'").fetchall() == []


def test_check_4_no_readiness_record(tmp_path):
    data = pdf("unclear")
    fictional_month(tmp_path, MONTH, {"a.eml": [("a.pdf", data)]}, ("dodavatel-a",))
    run_cli(tmp_path, FakeVisionModel(answers={sha(data): fields(confidence=0.4)}), "", demo=False)
    assert_refused(ask_cli(tmp_path, None, "Q"), "not indexed yet", "unclear_gate")


def test_check_5_a_readiness_record_of_another_month(special):
    workdir, _ = special
    assert_refused(ask_cli(workdir, None, "Q", month=OTHER_MONTH), f"processed month(s) {MONTH}, not {OTHER_MONTH}")


@pytest.mark.parametrize("value", [None, "", "   "])
def test_check_6_a_missing_empty_or_blank_api_key_only_for_a_real_model(special, monkeypatch, value):
    workdir, _ = special
    if value is not None:
        monkeypatch.setenv("ANTHROPIC_API_KEY", value)
    assert_refused(ask_cli(workdir, None, "Q", factory=None), "ANTHROPIC_API_KEY is not set")
    # The earlier checks come first: without a readiness record the key is never looked at.
    assert_refused(ask_cli(workdir, None, "Q", month=OTHER_MONTH, factory=None), "not 2026-12")


def test_the_key_never_appears_in_output_or_errors(special, monkeypatch):
    workdir, _ = special
    sentinel = "sk-ant-SENTINEL-must-never-appear-0123456789"
    monkeypatch.setenv("ANTHROPIC_API_KEY", sentinel)
    built = []

    class LeakyModel(FakeAgentModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            raise RuntimeError(f"401 invalid x-api-key {sentinel}")

    def fake_chat_anthropic(**kwargs):
        built.append(kwargs)
        return LeakyModel()

    import langchain_anthropic

    monkeypatch.setattr(langchain_anthropic, "ChatAnthropic", fake_chat_anthropic)
    code, out, err, _ = ask_cli(workdir, None, "What is the total?", factory=None)
    assert code == 4 and "the model call failed (RuntimeError)" in err
    assert built and built[0]["api_key"] == sentinel  # revealed only to build the client
    assert sentinel not in out and sentinel not in err and "Traceback" not in err


# Tools and month isolation


def test_the_agent_gets_exactly_the_read_only_allowlist_through_the_8_loader(special):
    workdir, _ = special

    async def load():
        async with month_tools_session(workdir, MONTH) as tools:
            return [(tool.name, tool.metadata) for tool in tools]

    tools = asyncio.run(load())
    assert [name for name, _ in tools] == list(mt.AGENT_TOOLS)
    from foliochain.task3.tools import MUTATING_TOOLS, READ_ONLY_TOOLS

    for name, metadata in tools:
        assert metadata["readOnlyHint"] is True and metadata["destructiveHint"] is False
        assert name not in MUTATING_TOOLS and name not in READ_ONLY_TOOLS  # not even #8's whole-index query_index
    model = FakeAgentModel()
    code, _, err, _ = ask_cli(workdir, model, "Q", tools=month_tools_session)
    assert code == 0, err
    assert model.bound == list(mt.AGENT_TOOLS)


def test_no_agent_tool_takes_a_path(special):
    workdir, _ = special
    from foliochain.task3.server import build_server

    served = asyncio.run(build_server(workdir, MONTH).list_tools())
    schemas = {tool.name: set(tool.inputSchema["properties"]) for tool in served if tool.name in mt.AGENT_TOOLS}
    assert schemas == {
        mt.QUERY: {"month", "sql"},
        mt.TOTALS: {"month", "group_by"},
        mt.COMPLETENESS: {"month"},
        mt.NON_COUNTED: {"month"},
    }
    plain = {tool.name for tool in asyncio.run(build_server(workdir).list_tools())}
    assert not plain & set(mt.AGENT_TOOLS)  # only a month-bound server offers them


@pytest.mark.parametrize("name", mt.AGENT_TOOLS)
def test_a_call_with_another_month_is_refused_before_anything_is_read(months, name):
    tools = mt.MonthTools(months, MONTH)
    args = {"sql": "SELECT * FROM month_documents"} if name == mt.QUERY else {}
    with opened_files() as opened:
        with pytest.raises(ToolInputError, match=f"only about month {MONTH}"):
            getattr(tools, name)(month=OTHER_MONTH, **args)
    assert opened == []


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM month_documents",
        f"SELECT * FROM month_documents WHERE month = '{OTHER_MONTH}'",
        "SELECT * FROM month_documents WHERE month <> '2026-11' OR 1 = 1",
    ],
)
def test_sql_sees_only_the_requested_month(months, sql):
    result = mt.MonthTools(months, MONTH).query_month_documents(MONTH, sql)
    assert {row["month"] for row in result["rows"]} <= {MONTH}
    assert all(row["document_number"] != "D-1" for row in result["rows"])
    other = mt.MonthTools(months, OTHER_MONTH).query_month_documents(OTHER_MONTH, "SELECT * FROM month_documents")
    assert [row["document_number"] for row in other["rows"]] == ["D-1"]


@pytest.mark.parametrize(
    "sql",
    [
        "ATTACH DATABASE '.foliochain/index.sqlite3' AS other",
        "SELECT * FROM other.documents",
        "SELECT * FROM temp.month_documents",
        "SELECT * FROM documents WHERE month = '2026-12'",
        "SELECT * FROM document_facts",
        "SELECT * FROM index_ready",
        "DELETE FROM month_documents",
        "UPDATE month_documents SET month = '2026-12'",
        "INSERT INTO month_documents (doc_id) VALUES ('x')",
        "DROP TABLE month_documents",
        "CREATE TABLE x (a)",
        "PRAGMA query_only = OFF",
        "WITH x AS (SELECT 1) DELETE FROM month_documents",
    ],
)
def test_attach_other_schemas_and_writes_are_refused_and_change_nothing(months, sql):
    before = index_db(months).read_bytes()
    with pytest.raises(ToolInputError):
        mt.MonthTools(months, MONTH).query_month_documents(MONTH, sql)
    assert index_db(months).read_bytes() == before
    assert len(mt.MonthTools(months, MONTH).query_month_documents(MONTH, "SELECT * FROM month_documents")["rows"]) == 1


def test_isolation_holds_through_the_mcp_server(months):
    async def calls():
        async with month_tools_session(months, MONTH) as tools:
            by_name = {tool.name: tool for tool in tools}
            refused = await by_name[mt.TOTALS].ainvoke(
                {"name": mt.TOTALS, "args": {"month": OTHER_MONTH}, "id": "1", "type": "tool_call"}
            )
            rows = await by_name[mt.QUERY].ainvoke({"month": MONTH, "sql": "SELECT month FROM month_documents"})
            return refused, rows

    refused, rows = asyncio.run(calls())
    assert refused.status == "error" and "only about month 2026-11" in str(refused.content)
    assert '"month": "2026-12"' not in str(rows) and '"month": "2026-11"' in str(rows)


# SQL query boundary


def query(workdir: Path, sql: str) -> dict:
    return mt.MonthTools(workdir, MONTH).query_month_documents(MONTH, sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM documents",
        "SELECT * FROM main.documents",
        "SELECT doc_id FROM month_documents WHERE doc_id IN (SELECT doc_id FROM documents)",
        "SELECT * FROM (SELECT doc_id FROM documents)",
        "WITH d AS (SELECT doc_id FROM documents) SELECT * FROM d",
        "SELECT * FROM accounting",
        "SELECT * FROM sqlite_master",
        "SELECT * FROM sqlite_schema",
        "SELECT * FROM sqlite_temp_master",
        "SELECT name FROM pragma_table_info('month_documents')",
    ],
)
def test_only_the_counted_view_can_be_read(special, sql):
    workdir, _ = special
    with pytest.raises(ToolInputError, match="refused"):
        query(workdir, sql)


def test_no_statement_returns_a_non_counted_document(special):
    workdir, ids = special
    counted = {ids[role] for role in ("original", "receipt", "odd_rate", "plain")}
    assert {row["doc_id"] for row in query(workdir, "SELECT doc_id FROM month_documents")["rows"]} == counted
    for sql in (
        "SELECT doc_id FROM month_documents WHERE counted = 0",
        "SELECT doc_id FROM month_documents WHERE non_counted_reason IS NOT NULL",
        f"SELECT doc_id FROM month_documents WHERE doc_id = '{ids['excluded']}'",
        f"SELECT doc_id FROM month_documents WHERE duplicate_of = '{ids['original']}'",
    ):
        assert query(workdir, sql)["rows"] == []


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT SUM(corrected_gross) FROM month_documents",
        "SELECT TOTAL(corrected_gross) FROM month_documents",
        "SELECT AVG(corrected_gross) FROM month_documents",
        "SELECT corrected_gross + 0 FROM month_documents",
        # String literals that look like parentheses must not hide the SUM (review of PR #24).
        "SELECT CAST(ROUND(SUM(COALESCE(NULLIF(')', ')'), NULLIF(')', ')'), corrected_gross, '(', '(', '(', '('))) "
        "AS INTEGER) FROM month_documents",
    ],
)
def test_monetary_aggregation_in_sql_points_to_the_aggregate_tool(special, sql):
    workdir, _ = special
    with pytest.raises(ToolInputError, match=mt.TOTALS):
        query(workdir, sql)


def test_count_returns_the_number_of_counted_documents(special):
    workdir, _ = special
    assert query(workdir, "SELECT COUNT(*) AS n FROM month_documents")["rows"] == [{"n": 4}]
    grouped = query(workdir, "SELECT supplier, COUNT(*) AS n FROM month_documents GROUP BY supplier ORDER BY 1")
    assert grouped["rows"] == [
        {"supplier": "dodavatel-a", "n": 1},
        {"supplier": "dodavatel-b", "n": 2},
        {"supplier": "dodavatel-c", "n": 1},
    ]


def test_uncorrectable_documents_come_back_with_null_corrections_and_their_reasons(special):
    workdir, _ = special
    result = query(
        workdir,
        "SELECT document_number, stated_net, stated_gross, corrected_net, corrected_vat, corrected_gross, "
        "correction_unavailable_reason, discrepancy FROM month_documents "
        "WHERE correction_unavailable_reason IS NOT NULL ORDER BY document_number",
    )
    assert result["rows"] == [
        {
            "document_number": "C-3",
            "stated_net": "50.00",
            "stated_gross": "55.00",
            "corrected_net": None,
            "corrected_vat": None,
            "corrected_gross": None,
            "correction_unavailable_reason": "unsupported_vat_rate",
            "discrepancy": 0,
        },
        {
            "document_number": "R-5",
            "stated_net": None,
            "stated_gross": "15.00",
            "corrected_net": None,
            "corrected_vat": None,
            "corrected_gross": None,
            "correction_unavailable_reason": "no_vat_breakdown",
            "discrepancy": 0,
        },
    ]
    with pytest.raises(ToolInputError, match="correction_unavailable_reason"):
        query(workdir, "SELECT document_number, corrected_gross FROM month_documents")


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("SELECT document_number FROM month_documents WHERE stated_gross > 100", ["A-1"]),
        ("SELECT document_number FROM month_documents WHERE 100 < stated_gross", ["A-1"]),
        ("SELECT document_number FROM month_documents WHERE stated_gross < 20 ORDER BY stated_gross", ["B-7", "R-5"]),
        ("SELECT document_number FROM month_documents WHERE stated_gross = 15", ["R-5"]),
        ("SELECT document_number FROM month_documents WHERE stated_gross IN (55, 11.9) ORDER BY 1", ["B-7", "C-3"]),
        ("SELECT document_number FROM month_documents WHERE stated_gross BETWEEN 50 AND 200", ["A-1", "C-3"]),
        ("SELECT document_number FROM month_documents ORDER BY stated_gross DESC", ["A-1", "C-3", "R-5", "B-7"]),
        ("SELECT document_number, stated_gross FROM month_documents ORDER BY 2", ["B-7", "R-5", "C-3", "A-1"]),
        (
            "SELECT document_number, correction_unavailable_reason FROM month_documents WHERE corrected_gross > 100",
            ["A-1"],
        ),
        (
            "SELECT document_number, corrected_gross, correction_unavailable_reason FROM month_documents "
            "WHERE corrected_gross IS NOT NULL ORDER BY corrected_gross DESC",
            ["A-1", "B-7"],
        ),
        ("SELECT document_number FROM month_documents WHERE stated_vat_rate > 0.1 ORDER BY 1", ["A-1", "B-7"]),
    ],
)
def test_amounts_and_rates_compare_and_order_as_exact_decimals(special, sql, expected):
    # Stated gross 123.00, 55.00, 15.00 and 11.90: as text "123.00" < "15.00" < "55.00" and "11.90" > "100".
    workdir, _ = special
    assert [row["document_number"] for row in query(workdir, sql)["rows"]] == expected


# Counted and non-counted documents


def test_duplicates_and_exclusions_are_only_in_the_diagnostic_tool(special):
    workdir, ids = special
    tools = mt.MonthTools(workdir, MONTH)
    non_counted = {ids[role] for role in ("hash_duplicate", "number_duplicate", "excluded")}
    totals = tools.month_totals(MONTH, "supplier")
    seen = {d["doc_id"] for d in totals["omitted"] + totals["discrepancies"]}
    for group in totals["groups"]:
        seen |= {d["doc_id"] for d in group["omitted"] + group["discrepancies"]}
    assert not seen & non_counted
    assert totals["counted_documents"] == 4
    assert totals["totals"] == [{"currency": "EUR", "net": "110.00", "vat": "24.90", "gross": "134.90"}]
    group_a = next(g for g in totals["groups"] if g["supplier"] == "dodavatel-a")
    assert group_a["counted_documents"] == 1 and group_a["totals"][0]["gross"] == "123.00"  # the original once
    completeness = tools.month_completeness(MONTH)
    assert completeness["missing"] == ["dodavatel-d"] and completeness["counted_documents"] == 4
    listed = {d["doc_id"]: d for d in tools.list_non_counted_documents(MONTH)["documents"]}
    assert set(listed) == non_counted
    assert listed[ids["hash_duplicate"]] | {"attachment_name": None} == {
        "doc_id": ids["hash_duplicate"],
        "supplier": "dodavatel-a",
        "document_number": "A-1",
        "stated_gross": "123.00",
        "currency": "EUR",
        "reason": "duplicate",
        "duplicate_of": ids["original"],
        "attachment_name": None,
    }
    assert listed[ids["number_duplicate"]]["reason"] == "duplicate"
    assert listed[ids["number_duplicate"]]["duplicate_of"] == ids["original"]
    assert listed[ids["excluded"]]["reason"] == "excluded_by_human" and listed[ids["excluded"]]["duplicate_of"] is None


def test_an_exclusion_persisted_after_indexing_shows_up_at_once(special, tmp_path):
    import shutil

    workdir, ids = special
    copy = tmp_path / "copy"
    shutil.copytree(workdir, copy)
    folio = FolioTools(copy)
    row = facts(copy)[ids["plain"]]
    folio.record_document_entry(ids["plain"], row["path"], "excluded", False, decision_source="human")
    tools = mt.MonthTools(copy, MONTH)
    assert tools.month_totals(MONTH)["totals"][0]["gross"] == "123.00"
    assert ids["plain"] in {d["doc_id"] for d in tools.list_non_counted_documents(MONTH)["documents"]}
    assert query(copy, "SELECT COUNT(*) AS n FROM month_documents")["rows"] == [{"n": 3}]


# Totals and unavailable corrections


def test_a_total_with_uncorrectable_documents_is_partial_and_lists_them(special):
    workdir, ids = special
    totals = mt.MonthTools(workdir, MONTH).month_totals(MONTH)
    assert totals["complete"] is False and totals["included_documents"] == 2
    assert totals["totals"] == [{"currency": "EUR", "net": "110.00", "vat": "24.90", "gross": "134.90"}]
    assert totals["omitted"] == [
        {
            "doc_id": ids["receipt"],
            "supplier": "dodavatel-b",
            "document_number": "R-5",
            "stated_gross": "15.00",
            "correction_unavailable_reason": "no_vat_breakdown",
        },
        {
            "doc_id": ids["odd_rate"],
            "supplier": "dodavatel-c",
            "document_number": "C-3",
            "stated_gross": "55.00",
            "correction_unavailable_reason": "unsupported_vat_rate",
        },
    ]
    # Neither stated amount is in the total: 123.00 + 11.90 = 134.90, not 204.90 or 149.90.
    assert SPECIAL["receipt"][1]["total"] == "15.00" and SPECIAL["odd_rate"][1]["total"] == "55.00"
    groups = {g["supplier"]: g for g in mt.MonthTools(workdir, MONTH).month_totals(MONTH, "supplier")["groups"]}
    assert groups["dodavatel-a"]["complete"] is True and groups["dodavatel-a"]["omitted"] == []
    assert groups["dodavatel-c"]["complete"] is False and groups["dodavatel-c"]["totals"] == []


def test_group_by_is_checked(special):
    workdir, _ = special
    with pytest.raises(ToolInputError, match="group_by"):
        mt.MonthTools(workdir, MONTH).month_totals(MONTH, "path")


def test_the_agent_loader_refuses_a_server_without_the_allowlisted_tools():
    from langchain_core.tools import StructuredTool

    from foliochain.task3.loader import select_agent_tools

    def tool(name: str) -> StructuredTool:
        return StructuredTool.from_function(lambda: "", name=name, description=name)

    extra = [tool(name) for name in ("move_document_by_id", "query_index", *mt.AGENT_TOOLS)]
    assert [t.name for t in select_agent_tools(extra)] == list(mt.AGENT_TOOLS)
    with pytest.raises(RuntimeError, match="does not offer the agent tools"):
        select_agent_tools([tool(mt.QUERY)])


def test_the_server_refuses_an_invalid_month(tmp_path, capsys):
    from foliochain.task3.server import main

    assert main(["--root", str(tmp_path), "--month", "2026-13"]) == 2
    assert "--month" in capsys.readouterr().err
