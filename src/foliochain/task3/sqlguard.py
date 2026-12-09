"""Static check of the agent's SQL: monetary columns are row-level only, never aggregated or computed in SQL.

The check works on SQLite tokens (comments skipped, quoted identifiers unquoted, case folded) and is deliberately
conservative: whatever it cannot classify with certainty is refused. A monetary column (:data:`MONEY_COLUMNS`) may
only appear at the top level of the statement (outside every parenthesis, so never inside a function call such as
``SUM``, ``TOTAL``, ``AVG``, ``MIN``, ``MAX``, ``CAST`` or ``COUNT``, a subquery or a CTE) and only between tokens
that select, compare or order a plain column (``SELECT``, ``,``, ``FROM``, ``WHERE``, comparisons, ``ORDER BY``,
...), so arithmetic, ``CASE``, ``||`` and aliases are refused. Nesting and neighbours are read from keywords and
operators only, never from the text of a string or a quoted name (a string ``')'`` closes nothing). Inside
parentheses a ``*`` is only allowed as ``COUNT(*)``: a ``SELECT *`` there would hand monetary columns to an outer
query under other names. Non-monetary aggregates such as ``COUNT(*)`` or ``GROUP BY category`` stay allowed.
``COLLATE`` is refused: the query tool compares and orders amounts and VAT rates as exact decimals, and an explicit
collation would turn that off.

Which tables the statement may read is not decided here: the query tool runs it on an in-memory copy of one view,
with an authorizer that allows nothing else.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

MONEY_COLUMNS = frozenset(
    {"stated_net", "stated_vat", "stated_gross", "corrected_net", "corrected_vat", "corrected_gross"}
)

# Tokens allowed right before and right after a monetary column (upper-case keywords and operators; "<end>" is the
# end of the statement, never a token).
_BEFORE = frozenset(
    {"SELECT", "DISTINCT", "ALL", ",", "WHERE", "AND", "OR", "NOT", "BY", "ON", "HAVING", "IS", "IN", "LIKE", "GLOB"}
    | {"BETWEEN", "=", "==", "!=", "<>", "<", "<=", ">", ">="}
)
_AFTER = frozenset(
    {",", "FROM", "WHERE", "AND", "OR", "NOT", "IS", "ISNULL", "NOTNULL", "IN", "BETWEEN", "LIKE", "GLOB"}
    | {"ASC", "DESC", "NULLS", "LIMIT", "ORDER", "GROUP", "HAVING", "UNION", "EXCEPT", "INTERSECT", ";", "<end>"}
    | {"=", "==", "!=", "<>", "<", "<=", ">", ">="}
)
_FIRST = frozenset({"SELECT", "WITH", "VALUES"})

_TOKEN_RE = re.compile(
    r"""
    (?P<space>\s+)
  | (?P<line_comment>--[^\n]*)
  | (?P<block_comment>/\*.*?\*/)
  | (?P<open_comment>/\*)
  | (?P<string>'(?:[^']|'')*')
  | (?P<quoted>"(?:[^"]|"")*"|\[[^\]]*\]|`(?:[^`]|``)*`)
  | (?P<word>[A-Za-z_][A-Za-z0-9_$]*)
  | (?P<number>(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?|0[xX][0-9A-Fa-f]+)
  | (?P<param>[?:@$][A-Za-z0-9_]*)
  | (?P<op>\|\||<<|>>|<=|>=|==|!=|<>|->>|->|[-+*/%&|~<>=(),.;])
    """,
    re.VERBOSE | re.DOTALL,
)


class SqlRefused(ValueError):
    """The statement is refused; the message is safe to return to the model."""


@dataclass(frozen=True)
class _Token:
    kind: str  # word, name (quoted identifier), string, number, op
    text: str  # keywords and operators upper-case, names lower-case

    @property
    def is_name(self) -> bool:
        return self.kind in ("word", "name", "string")

    @property
    def symbol(self) -> str | None:
        """The keyword or operator this token is, ``None`` for a quoted name, a string or a number.

        Structure (nesting, neighbours) is read only from symbols: a string ``')'`` never closes a parenthesis.
        """
        return self.text if self.kind in ("word", "op") else None


def tokens(sql: str) -> list[_Token]:
    """The SQLite tokens of ``sql`` without whitespace and comments; anything unrecognised is refused."""
    found: list[_Token] = []
    position = 0
    while position < len(sql):
        match = _TOKEN_RE.match(sql, position)
        if match is None:
            raise SqlRefused("the statement contains text that cannot be parsed (an unterminated string or comment?)")
        position = match.end()
        kind = match.lastgroup
        text = match.group()
        if kind in ("space", "line_comment", "block_comment"):
            continue
        if kind == "open_comment":
            raise SqlRefused("the statement has an unterminated comment")
        if kind == "param":
            raise SqlRefused("parameters are not allowed; write the values into the statement")
        if kind == "quoted":
            found.append(_Token("name", text[1:-1].replace(text[0] * 2, text[0]).casefold()))
        elif kind == "string":
            found.append(_Token("string", text[1:-1].replace("''", "'").casefold()))
        elif kind == "word":
            found.append(_Token("word", text.upper()))
        else:
            found.append(_Token(kind or "op", text.upper()))
    return found


def _names(items: list[_Token]) -> list[tuple[int, int, str]]:
    """``(first, last, name)`` of each name; a qualified ``a.b.c`` is one name ``c`` from ``a`` to ``c``."""
    result = []
    index = 0
    while index < len(items):
        if items[index].is_name:
            first = index
            while index + 2 < len(items) and items[index + 1].symbol == "." and items[index + 2].is_name:
                index += 2
            result.append((first, index, items[index].text.casefold()))
        index += 1
    return result


def check_row_level(sql: str, *, aggregate_tools: str) -> None:
    """Refuse a statement that aggregates or computes over a monetary column, or that cannot be classified."""
    items = tokens(sql)
    if not items or items[0].symbol not in _FIRST:
        raise SqlRefused("only one SELECT statement is allowed")
    refused = (
        "monetary columns ({columns}) are row-level only in SQL: select, compare or order them as plain columns at "
        "the top level of the statement. Aggregation or computation over them (SUM, TOTAL, AVG, MIN, MAX, COUNT of "
        "a monetary column, arithmetic, CAST, CASE, aliases, subqueries, CTEs) is refused; use {tools} for every "
        "total"
    ).format(columns=", ".join(sorted(MONEY_COLUMNS)), tools=aggregate_tools)
    depths = []  # the parenthesis depth of each token
    depth = 0
    for position, token in enumerate(items):
        if token.symbol == "COLLATE":
            raise SqlRefused(
                "COLLATE is not allowed: amounts and VAT rates compare and order as exact decimals, other columns "
                "as text"
            )
        if token.symbol == ")":
            depth -= 1
            if depth < 0:
                raise SqlRefused("unbalanced parentheses")
        depths.append(depth)
        if token.symbol == "(":
            depth += 1
        elif token.symbol == "*" and depth > 0:
            neighbours = [items[i].symbol if 0 <= i < len(items) else None for i in (position - 2, position - 1)]
            following = items[position + 1].symbol if position + 1 < len(items) else None
            if neighbours != ["COUNT", "("] or following != ")":
                raise SqlRefused(f"inside parentheses '*' is only allowed as COUNT(*); {refused}")
    if depth != 0:
        raise SqlRefused("unbalanced parentheses")
    for first, last, name in _names(items):
        if name not in MONEY_COLUMNS:
            continue
        before = items[first - 1].symbol if first > 0 else None
        after = items[last + 1].symbol if last + 1 < len(items) else "<end>"
        if depths[first] > 0 or before not in _BEFORE or after not in _AFTER:
            raise SqlRefused(refused)
