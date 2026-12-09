"""The expected answers in task2/langflow/README.md, recomputed from #3's generator with its default seed.

The month is generated into a temporary directory (nothing generated is committed). Money uses the totals stated
on the invoices, and the planted duplicate is counted once, as the README says.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

import pytest

from foliochain.demo import DEFAULT_MONTH, DEFAULT_SEED, generate_month, load_manifest
from foliochain.task2.seed import REPO_ROOT

README = REPO_ROOT / "task2" / "langflow" / "README.md"


@pytest.fixture(scope="module")
def month(tmp_path_factory):
    directory = tmp_path_factory.mktemp("month")
    generate_month(DEFAULT_MONTH, directory, DEFAULT_SEED)
    return load_manifest(directory)


@pytest.fixture(scope="module")
def answers(month):
    counted = [d for d in month.documents if d.duplicate_of is None]
    duplicates = [d for d in month.documents if d.duplicate_of is not None]
    assert len(duplicates) == 1, "the README describes exactly one planted duplicate"
    duplicate = duplicates[0]
    rent = [d for d in counted if month.supplier(d.supplier_id).category == "rent"]
    assert len(rent) == 1, "the README asks about the one rent invoice"
    net = sum((d.net for d in counted), Decimal("0"))
    share = (rent[0].net / net * 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    assert {d.currency for d in month.documents} == {"EUR"}
    return {
        "total gross": f"**{sum((d.gross for d in counted), Decimal('0')):.2f} EUR** over **{len(counted)}** invoices",
        "VAT at 23 %": f"**{sum((d.vat for d in counted if d.vat_rate == Decimal('0.23')), Decimal('0')):.2f} EUR**",
        "missing supplier": " and ".join(f"**{month.supplier(s).name}**" for s in month.missing),
        "duplicate": (
            f"**{duplicate.invoice_number}** from **{month.supplier(duplicate.supplier_id).name}**, "
            f"{duplicate.gross:.2f} EUR gross, counted once"
        ),
        "rent share": f"**{share} %** ({rent[0].net:.2f} of {net:.2f} EUR net)",
    }


@pytest.mark.parametrize("what", ["total gross", "VAT at 23 %", "missing supplier", "duplicate", "rent share"])
def test_the_readme_states_the_recomputed_answer(answers, what):
    assert answers[what] in README.read_text(encoding="utf-8"), f"{what}: expected {answers[what]!r} in the README"


def test_the_readme_states_the_month_seed_and_money_convention():
    text = README.read_text(encoding="utf-8")
    assert f"month {DEFAULT_MONTH}" in text and f"default seed {DEFAULT_SEED}" in " ".join(text.split())
    assert "totals stated on the invoices" in text and "counted once" in text
