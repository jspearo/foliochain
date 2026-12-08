"""Corrected amounts of one indexed document, computed by code from the stated fields (never by the model).

The corrected VAT is the shared Slovak VAT implementation of Task 1 (#4), the same one the ``folio-tools`` tool
``calculate_vat_totals`` uses: VAT = net x rate rounded half-up to cents, gross = net + VAT. A document whose
correction cannot be computed gets no corrected amounts at all (no stated value copied in, no zero, no estimate),
only a reason from :data:`CORRECTION_UNAVAILABLE_REASONS`.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from foliochain.task1.tools import NET_TO_GROSS, VAT_RATES, calculate_vat
from foliochain.task1.tools import ToolInputError as VatInputError
from foliochain.task3.classification import rate_to_percent

# Why a document has no corrected amounts.
NO_VAT_BREAKDOWN = "no_vat_breakdown"  # net, rate and VAT are not stated (a receipt with the total only)
UNSUPPORTED_VAT_RATE = "unsupported_vat_rate"  # the stated rate is not a Slovak rate (23, 19, 5, 0 %)
NOT_CLASSIFIED = "not_classified"  # the document has no classification (an excluded document)
INVALID_STATED_AMOUNTS = "invalid_stated_amounts"  # a stated amount is not a decimal with at most two decimals
CORRECTION_UNAVAILABLE_REASONS = (NO_VAT_BREAKDOWN, UNSUPPORTED_VAT_RATE, NOT_CLASSIFIED, INVALID_STATED_AMOUNTS)


@dataclass(frozen=True)
class Correction:
    """Corrected net, VAT and gross (decimal strings) or ``reason``; ``discrepancy`` when they differ from the stated."""

    net: str | None
    vat: str | None
    gross: str | None
    reason: str | None
    discrepancy: bool


def unavailable(reason: str) -> Correction:
    return Correction(None, None, None, reason, False)


def correct(
    *, classified: bool, net: str | None, vat_rate: str | None, vat: str | None, total: str | None
) -> Correction:
    """The correction of one document from its stated net, rate (a fraction), VAT and total."""
    if not classified or total is None:
        return unavailable(NOT_CLASSIFIED)
    if net is None or vat_rate is None or vat is None:
        return unavailable(NO_VAT_BREAKDOWN)
    percent = rate_to_percent(vat_rate)
    if percent is None or percent not in VAT_RATES:
        return unavailable(UNSUPPORTED_VAT_RATE)
    try:
        line = calculate_vat(net, percent, NET_TO_GROSS)
        stated_vat, stated_gross = Decimal(vat), Decimal(total)
    except (VatInputError, InvalidOperation):
        return unavailable(INVALID_STATED_AMOUNTS)  # the index validates these fields; never expected
    discrepancy = Decimal(line["vat"]) != stated_vat or Decimal(line["gross"]) != stated_gross
    return Correction(line["net"], line["vat"], line["gross"], None, discrepancy)
