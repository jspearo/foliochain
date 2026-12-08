"""The row-level SQL check of the Q&A agent's query tool (foliochain#10): monetary columns are never computed in SQL."""

from __future__ import annotations

import pytest

from foliochain.task3.sqlguard import SqlRefused, check_row_level, tokens

ALLOWED = [
    "SELECT * FROM month_documents",
    "SELECT COUNT(*) FROM month_documents",
    "select category, count(*) from month_documents group by category order by 2 desc",
    "SELECT doc_id, corrected_gross, correction_unavailable_reason FROM month_documents "
    "WHERE corrected_gross > 100 ORDER BY corrected_gross DESC LIMIT 3",
    'SELECT t."corrected_gross", t.correction_unavailable_reason FROM month_documents t '
    "WHERE t.corrected_gross IS NULL",
    "SELECT COUNT(*) FROM month_documents WHERE corrected_gross IS NULL",
    "SELECT supplier, stated_gross FROM month_documents WHERE stated_gross BETWEEN '1' AND '9' -- a comment",
    "SELECT doc_id FROM month_documents WHERE supplier IN (SELECT supplier FROM month_documents WHERE counted = 1)",
    "WITH s AS (SELECT supplier FROM month_documents) SELECT COUNT(*) FROM s",
]

MONETARY = [
    "SELECT SUM(corrected_gross) FROM month_documents",
    "SELECT TOTAL(stated_gross) FROM month_documents",
    "SELECT AVG(corrected_vat) FROM month_documents",
    "SELECT MIN(corrected_net), MAX(corrected_net) FROM month_documents",
    "SELECT corrected_gross + 0 FROM month_documents",
    "SELECT 0 + corrected_gross FROM month_documents",
    "SELECT -corrected_gross FROM month_documents",
    "SELECT corrected_gross * 1 FROM month_documents",
    "SELECT corrected_gross || '' FROM month_documents",
    "SELECT CAST(corrected_gross AS REAL) FROM month_documents",
    'SELECT max("CORRECTED_GROSS") FROM month_documents',
    "SELECT max([corrected_gross]) FROM month_documents",
    "SELECT max(`corrected_gross`) FROM month_documents",
    "SELECT sum(/* hidden */ corrected_gross) FROM month_documents",
    "SELECT sum(t.corrected_gross) FROM month_documents t",
    "SELECT SUM(x) FROM (SELECT corrected_gross AS x FROM month_documents)",
    "SELECT SUM(x) FROM (SELECT corrected_gross x FROM month_documents)",
    "WITH t(x) AS (SELECT corrected_gross FROM month_documents) SELECT SUM(x) FROM t",
    "WITH t AS (SELECT corrected_gross FROM month_documents) SELECT corrected_gross FROM t",
    "SELECT SUM(a) FROM (SELECT * FROM month_documents)",
    "SELECT SUM(c) FROM (SELECT 1 c UNION ALL SELECT t.* FROM month_documents t)",
    "SELECT corrected_gross AS x FROM month_documents",
    "SELECT CASE WHEN 1 THEN corrected_gross END FROM month_documents",
    "SELECT supplier FROM month_documents GROUP BY supplier HAVING SUM(corrected_gross) > 1",
    "SELECT SUM(corrected_gross) OVER () FROM month_documents",
    "SELECT COUNT(corrected_gross) FROM month_documents",
    "SELECT printf('%f', corrected_gross) FROM month_documents",
    "SELECT doc_id FROM month_documents WHERE corrected_gross > (SELECT AVG(corrected_gross) FROM month_documents)",
    # Strings and quoted names that look like operators or keywords change neither nesting nor neighbours.
    "SELECT CAST(ROUND(SUM(COALESCE(NULLIF(')', ')'), NULLIF(')', ')'), corrected_gross, '(', '(', '(', '('))) "
    "AS INTEGER) FROM month_documents",
    "SELECT SUM(corrected_gross ')') FROM month_documents",
    'SELECT SUM(corrected_gross ")") FROM month_documents',
    "SELECT SUM(corrected_gross [)]) FROM month_documents",
    "SELECT corrected_gross ',' FROM month_documents",
    "SELECT corrected_gross 'x' FROM month_documents",
    "SELECT ',' corrected_gross FROM month_documents",
]

UNCLASSIFIABLE = [
    "",
    "DELETE FROM documents",
    "PRAGMA table_info(month_documents)",
    "ATTACH DATABASE 'x' AS y",
    "SELECT 'unterminated",
    "SELECT /* unterminated",
    "SELECT ? FROM month_documents",
    "SELECT :month",
    "SELECT (1",
    "SELECT 1)",
    "'SELECT' corrected_gross FROM month_documents",
    "SELECT supplier FROM month_documents ORDER BY supplier COLLATE NOCASE",
    "SELECT doc_id FROM month_documents WHERE corrected_gross > 100 COLLATE BINARY",
]


@pytest.mark.parametrize("sql", ALLOWED)
def test_row_level_statements_are_allowed(sql):
    check_row_level(sql, aggregate_tools="month_totals")


@pytest.mark.parametrize("sql", MONETARY)
def test_monetary_aggregation_or_computation_is_refused_and_names_the_aggregate_tool(sql):
    with pytest.raises(SqlRefused, match="month_totals"):
        check_row_level(sql, aggregate_tools="month_totals")


@pytest.mark.parametrize("sql", UNCLASSIFIABLE)
def test_statements_that_cannot_be_classified_are_refused(sql):
    with pytest.raises(SqlRefused):
        check_row_level(sql, aggregate_tools="month_totals")


def test_tokens_unquote_identifiers_and_skip_comments():
    found = tokens('SELECT "Corrected""Gross" -- x\n, [a b] /* c */ FROM t')
    assert [(t.kind, t.text) for t in found] == [
        ("word", "SELECT"),
        ("name", 'corrected"gross'),
        ("op", ","),
        ("name", "a b"),
        ("word", "FROM"),
        ("word", "T"),
    ]
