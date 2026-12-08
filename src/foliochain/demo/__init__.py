"""Deterministic fictional demo month: invoices (PDF, JPG), the ``.eml`` e-mails that carry them, the expected
suppliers and a ``manifest.json`` with the ground truth, including planted exceptions.

Tasks call :func:`ensure_month` (or :func:`generate_month`) and read the result with :func:`load_manifest`;
``python -m foliochain.demo`` is only a developer convenience.
"""

from foliochain.demo.generator import (
    DEFAULT_MONTH,
    DEFAULT_SEED,
    DemoMonthError,
    InvalidMonthError,
    build_month,
    document_lines,
    ensure_month,
    ensure_month_status,
    generate_month,
    parse_month,
    planted_exceptions,
    render_document,
)
from foliochain.demo.model import (
    SCHEMA_VERSION,
    Document,
    Email,
    Manifest,
    Party,
    Sums,
    Supplier,
    Totals,
    load_manifest,
)

__all__ = [
    "DEFAULT_MONTH",
    "DEFAULT_SEED",
    "SCHEMA_VERSION",
    "DemoMonthError",
    "Document",
    "Email",
    "InvalidMonthError",
    "Manifest",
    "Party",
    "Sums",
    "Supplier",
    "Totals",
    "build_month",
    "document_lines",
    "ensure_month",
    "ensure_month_status",
    "generate_month",
    "load_manifest",
    "parse_month",
    "planted_exceptions",
    "render_document",
]
