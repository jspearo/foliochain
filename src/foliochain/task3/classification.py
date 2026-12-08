"""Classification of one document: the schema, the unclear rules, the VAT rate representation and file naming.

The model's answer is untrusted text: it is parsed as JSON and validated here; nothing in it decides a path, a
gate or a tool call. File names are built by code from the validated fields, never taken from the model.
"""

from __future__ import annotations

import json
import re
from datetime import date
from decimal import Decimal, InvalidOperation
from importlib import resources
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

# A document whose model confidence is below this goes to the unclear gate.
CONFIDENCE_THRESHOLD = 0.8
SUPPORTED_TYPES = ("invoice", "credit_note", "receipt")
SUPPORTED_MEDIA = {"application/pdf": "pdf", "image/jpeg": "jpg", "image/png": "png"}
# Fields every classified document needs; net, VAT rate and VAT are all present or all null.
REQUIRED_FIELDS = ("document_type", "supplier", "issue_date", "document_number", "total", "currency")
BREAKDOWN_FIELDS = ("net", "vat_rate", "vat")
# The order the CLI asks for fields at the unclear gate (one line each; an empty line is null).
FIELD_ORDER = (
    "document_type",
    "supplier",
    "issue_date",
    "document_number",
    "total",
    "currency",
    "net",
    "vat_rate",
    "vat",
)
PROMPT_FILE = "classify-document.md"
SUPPLIERS_MARKER = "{{EXPECTED_SUPPLIERS}}"

_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_AMOUNT_RE = re.compile(r"-?[0-9]+(\.[0-9]{1,2})?")
_RATE_RE = re.compile(r"0(\.[0-9]{1,4})?")
_CURRENCY_RE = re.compile(r"[A-Z]{3}")
_SLUG_RE = re.compile(r"[^A-Za-z0-9]+")
_JSON_RE = re.compile(r"\{.*\}", re.DOTALL)
_CENT = Decimal("0.01")


class Classification(BaseModel):
    """The fields of one document. Amounts and the rate are ``Decimal``; the rate is a fraction (``0.23``)."""

    model_config = ConfigDict(extra="forbid")

    document_type: str | None = Field(default=None, max_length=40)
    supplier: str | None = Field(default=None, max_length=120)
    issue_date: str | None = None
    document_number: str | None = Field(default=None, max_length=80)
    net: Decimal | None = None
    vat_rate: Decimal | None = None
    vat: Decimal | None = None
    total: Decimal | None = None
    currency: str | None = None
    confidence: float = Field(ge=0.0, le=1.0)

    @field_validator("document_type", "supplier", "document_number", "currency", mode="before")
    @classmethod
    def _blank_is_none(cls, value: Any) -> Any:
        if isinstance(value, str):
            value = " ".join(value.split())
            return value or None
        return value

    @field_validator("issue_date")
    @classmethod
    def _iso_date(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not _DATE_RE.fullmatch(value):
            raise ValueError("issue_date must be YYYY-MM-DD")
        return date.fromisoformat(value).isoformat()

    @field_validator("net", "vat", "total", mode="before")
    @classmethod
    def _amount(cls, value: Any) -> Any:
        if value is None:
            return None
        text = str(value).strip()
        if not _AMOUNT_RE.fullmatch(text):
            raise ValueError("amounts must be decimal numbers with at most two decimals")
        return Decimal(text).quantize(_CENT)

    @field_validator("vat_rate", mode="before")
    @classmethod
    def _rate(cls, value: Any) -> Any:
        if value is None:
            return None
        text = str(value).strip()
        if not _RATE_RE.fullmatch(text):
            raise ValueError("vat_rate must be a fraction such as 0.23")
        return Decimal(text)

    @field_validator("currency")
    @classmethod
    def _currency(cls, value: str | None) -> str | None:
        if value is not None and not _CURRENCY_RE.fullmatch(value):
            raise ValueError("currency must be a three-letter ISO 4217 code such as EUR")
        return value

    def fields(self) -> dict[str, str | None]:
        """The fields as strings for the graph state and the index (no confidence)."""
        data = self.model_dump(exclude={"confidence"})
        return {key: None if value is None else str(value) for key, value in data.items()}


class ClassificationError(ValueError):
    """The answer is not a valid classification; the message is safe to show (it quotes no answer text)."""


def parse_model_answer(text: str) -> Classification:
    """Parse the model's JSON answer (the first ``{...}`` block) into a validated :class:`Classification`."""
    match = _JSON_RE.search(text or "")
    if match is None:
        raise ClassificationError("the model answer contains no JSON object")
    try:
        data = json.loads(match.group(0), parse_float=Decimal)
    except (json.JSONDecodeError, RecursionError):
        raise ClassificationError("the model answer is not valid JSON") from None
    return validate(data)


def validate(data: object) -> Classification:
    if not isinstance(data, dict):
        raise ClassificationError("the classification must be a JSON object")
    try:
        return Classification.model_validate(data)
    except (ValidationError, InvalidOperation, ValueError) as exc:
        fields = []
        if isinstance(exc, ValidationError):
            fields = sorted({".".join(str(p) for p in error["loc"]) or "(object)" for error in exc.errors()})
        raise ClassificationError(f"invalid classification fields: {', '.join(fields) or 'unknown'}") from None


def unclear_reason(result: Classification, *, check_confidence: bool = True) -> str | None:
    """Why a validated classification is unclear, or ``None`` when it can be filed."""
    missing = [name for name in REQUIRED_FIELDS if getattr(result, name) is None]
    if missing:
        return f"missing required fields: {', '.join(missing)}"
    present = [name for name in BREAKDOWN_FIELDS if getattr(result, name) is not None]
    if present and len(present) != len(BREAKDOWN_FIELDS):
        return f"partial VAT breakdown: only {', '.join(present)} present"
    if result.document_type not in SUPPORTED_TYPES:
        return "unsupported document type"
    if check_confidence and result.confidence < CONFIDENCE_THRESHOLD:
        return f"confidence {result.confidence:.2f} is below {CONFIDENCE_THRESHOLD}"
    return None


def human_classification(fields: object) -> Classification:
    """A classification given at the unclear gate: the same schema, confidence 1.0; unclear rules still apply."""
    if not isinstance(fields, dict):
        raise ClassificationError("fields must be an object")
    result = validate({**fields, "confidence": 1.0})
    reason = unclear_reason(result)
    if reason is not None:
        raise ClassificationError(reason)
    return result


def rate_to_percent(rate: str | Decimal) -> int | None:
    """The one conversion between rate representations: a fraction (``0.23``, as in #3) to the whole per cent the
    #8 VAT tool takes (``23``); ``None`` when it is not a whole per cent (the VAT tool cannot check it)."""
    try:
        percent = Decimal(rate) * 100
    except (InvalidOperation, TypeError, ValueError):
        return None
    if percent != percent.to_integral_value():
        return None
    return int(percent)


def slug(value: str, *, lower: bool) -> str:
    """ASCII letters and digits joined by ``-``: no separators, dots or spaces survive."""
    text = _SLUG_RE.sub("-", value).strip("-")[:40].strip("-")
    return (text.lower() if lower else text) or "unknown"


def base_name(fields: dict[str, str | None], media_type: str) -> str:
    """``<issue date>_<supplier>_<type>_<number>.<ext>``, built from validated fields only."""
    parts = (
        fields["issue_date"] or "unknown",
        slug(fields["supplier"] or "", lower=True),
        slug(fields["document_type"] or "", lower=True),
        slug(fields["document_number"] or "", lower=False),
    )
    return f"{'_'.join(parts)}.{SUPPORTED_MEDIA.get(media_type, 'bin')}"


def with_suffix(name: str, number: int) -> str:
    """The ``number``-th name for a clash: ``name`` for 1, ``stem-2.ext`` for 2, and so on."""
    if number == 1:
        return name
    stem, dot, extension = name.rpartition(".")
    return f"{stem}-{number}{dot}{extension}"


def system_prompt(suppliers: list[dict[str, Any]]) -> str:
    """The classify node's system prompt (a package resource) with the expected suppliers filled in."""
    template = resources.files("foliochain.task3").joinpath("prompts", PROMPT_FILE).read_text(encoding="utf-8")
    listing = "\n".join(f"- id: {s['id']} | name: {s.get('name') or s['id']}" for s in suppliers) or "- (none)"
    return template.replace(SUPPLIERS_MARKER, listing)
