"""Typed manifest of a demo month, and its JSON form.

Amounts and rates are :class:`~decimal.Decimal` in Python and decimal strings in JSON (two decimals for
amounts, e.g. ``"0.23"`` for rates), so no float ever appears. Dates are :class:`datetime.date`; an e-mail's
``date`` is a timezone-aware :class:`datetime.datetime`.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path, PurePosixPath
from typing import Any

SCHEMA_VERSION = 1
MANIFEST_FILE = "manifest.json"
CENT = Decimal("0.01")

DUPLICATE = "duplicate"
WRONG_VAT = "wrong_vat"
UNEXPECTED_SUPPLIER = "unexpected_supplier"
MISSING = "missing"


def vat_half_up(net: Decimal, rate: Decimal) -> Decimal:
    """VAT of ``net`` at ``rate``, rounded half-up to cents."""
    return (net * rate).quantize(CENT, rounding=ROUND_HALF_UP)


def _amount(value: Decimal) -> str:
    return str(value.quantize(CENT))


def _rate(value: Decimal) -> str:
    return str(value)


def _path(value: Any, what: str) -> str:
    """Check that ``value`` is a relative ``/``-separated path that stays inside the month directory."""
    if not isinstance(value, str) or not value:
        raise ValueError(f"{what} must be a non-empty string, not {value!r}")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or any(char in value for char in "\\:\0"):
        raise ValueError(f"{what} must be a relative path inside the month directory, not {value!r}")
    return value


@dataclass(frozen=True)
class Party:
    id: str
    name: str
    address: str
    ico: str
    dic: str
    ic_dph: str
    iban: str
    email: str
    web: str

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "address": self.address,
            "ico": self.ico,
            "dic": self.dic,
            "ic_dph": self.ic_dph,
            "iban": self.iban,
            "email": self.email,
            "web": self.web,
        }

    @staticmethod
    def _fields(data: dict[str, Any]) -> dict[str, Any]:
        keys = ("id", "name", "address", "ico", "dic", "ic_dph", "iban", "email", "web")
        return {key: data[key] for key in keys}

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Party:
        return cls(**cls._fields(data))


@dataclass(frozen=True)
class Supplier(Party):
    category: str
    vat_rate: Decimal
    expected: bool

    def to_json(self) -> dict[str, Any]:
        return super().to_json() | {
            "category": self.category,
            "vat_rate": _rate(self.vat_rate),
            "expected": self.expected,
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Supplier:
        return cls(
            **cls._fields(data),
            category=data["category"],
            vat_rate=Decimal(data["vat_rate"]),
            expected=bool(data["expected"]),
        )


@dataclass(frozen=True)
class Document:
    id: str
    file: str
    format: str
    email: str
    supplier_id: str
    invoice_number: str
    issue_date: date
    delivery_date: date
    due_date: date
    net: Decimal
    vat_rate: Decimal
    vat: Decimal
    gross: Decimal
    currency: str
    exceptions: tuple[str, ...] = ()
    duplicate_of: str | None = None
    expected_vat: Decimal | None = None

    @property
    def correct_vat(self) -> Decimal:
        """VAT as it should be: net × rate, half-up (equals ``vat`` except on ``wrong_vat`` documents)."""
        return vat_half_up(self.net, self.vat_rate)

    def to_json(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": self.id,
            "file": self.file,
            "format": self.format,
            "email": self.email,
            "supplier_id": self.supplier_id,
            "invoice_number": self.invoice_number,
            "issue_date": self.issue_date.isoformat(),
            "delivery_date": self.delivery_date.isoformat(),
            "due_date": self.due_date.isoformat(),
            "net": _amount(self.net),
            "vat_rate": _rate(self.vat_rate),
            "vat": _amount(self.vat),
            "gross": _amount(self.gross),
            "currency": self.currency,
            "exceptions": list(self.exceptions),
            "duplicate_of": self.duplicate_of,
        }
        if self.expected_vat is not None:
            data["expected_vat"] = _amount(self.expected_vat)
        return data

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Document:
        expected_vat = data.get("expected_vat")
        return cls(
            id=data["id"],
            file=_path(data["file"], "document file"),
            format=data["format"],
            email=_path(data["email"], "document email"),
            supplier_id=data["supplier_id"],
            invoice_number=data["invoice_number"],
            issue_date=date.fromisoformat(data["issue_date"]),
            delivery_date=date.fromisoformat(data["delivery_date"]),
            due_date=date.fromisoformat(data["due_date"]),
            net=Decimal(data["net"]),
            vat_rate=Decimal(data["vat_rate"]),
            vat=Decimal(data["vat"]),
            gross=Decimal(data["gross"]),
            currency=data["currency"],
            exceptions=tuple(data["exceptions"]),
            duplicate_of=data["duplicate_of"],
            expected_vat=None if expected_vat is None else Decimal(expected_vat),
        )


@dataclass(frozen=True)
class Email:
    id: str
    file: str
    sender: str
    to: str
    subject: str
    date: datetime
    documents: tuple[str, ...] = ()

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "file": self.file,
            "from": self.sender,
            "to": self.to,
            "subject": self.subject,
            "date": self.date.isoformat(),
            "documents": list(self.documents),
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Email:
        return cls(
            id=data["id"],
            file=_path(data["file"], "email file"),
            sender=data["from"],
            to=data["to"],
            subject=data["subject"],
            date=datetime.fromisoformat(data["date"]),
            documents=tuple(data["documents"]),
        )


@dataclass(frozen=True)
class Sums:
    net: Decimal = Decimal("0.00")
    vat: Decimal = Decimal("0.00")
    gross: Decimal = Decimal("0.00")

    def add(self, net: Decimal, vat: Decimal) -> Sums:
        return Sums(self.net + net, self.vat + vat, self.gross + net + vat)

    def to_json(self) -> dict[str, Any]:
        return {"net": _amount(self.net), "vat": _amount(self.vat), "gross": _amount(self.gross)}

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Sums:
        return cls(Decimal(data["net"]), Decimal(data["vat"]), Decimal(data["gross"]))


@dataclass(frozen=True)
class Totals:
    """Net, VAT and gross over the month, plus the same sums per VAT rate (keyed by rate)."""

    net: Decimal
    vat: Decimal
    gross: Decimal
    by_rate: dict[Decimal, Sums] = field(default_factory=dict)

    @classmethod
    def of(cls, documents: list[Document], *, stated: bool) -> Totals:
        """Sum the documents without duplicates: stated VAT (``stated=True``) or correct half-up VAT."""
        total = Sums()
        by_rate: dict[Decimal, Sums] = {}
        for doc in documents:
            if doc.duplicate_of is not None:
                continue
            vat = doc.vat if stated else doc.correct_vat
            total = total.add(doc.net, vat)
            by_rate[doc.vat_rate] = by_rate.get(doc.vat_rate, Sums()).add(doc.net, vat)
        return cls(total.net, total.vat, total.gross, dict(sorted(by_rate.items())))

    def to_json(self) -> dict[str, Any]:
        return Sums(self.net, self.vat, self.gross).to_json() | {
            "by_rate": {_rate(rate): sums.to_json() for rate, sums in self.by_rate.items()}
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Totals:
        by_rate = {Decimal(rate): Sums.from_json(sums) for rate, sums in data["by_rate"].items()}
        return cls(Decimal(data["net"]), Decimal(data["vat"]), Decimal(data["gross"]), by_rate)


@dataclass(frozen=True)
class Manifest:
    """Ground truth of one demo month. Paths are relative to the month directory, with ``/`` separators."""

    month: str
    seed: int
    schema_version: int
    expected_suppliers_file: str
    company: Party
    suppliers: tuple[Supplier, ...]
    documents: tuple[Document, ...]
    emails: tuple[Email, ...]
    missing: tuple[str, ...]
    totals: Totals
    expected_totals: Totals

    def supplier(self, supplier_id: str) -> Supplier:
        return next(s for s in self.suppliers if s.id == supplier_id)

    def document(self, document_id: str) -> Document:
        return next(d for d in self.documents if d.id == document_id)

    def files(self) -> list[str]:
        """Every file the manifest lists: the expected-suppliers file, documents, their e-mails and all e-mails."""
        listed = [self.expected_suppliers_file, *(d.file for d in self.documents), *(d.email for d in self.documents)]
        return list(dict.fromkeys([*listed, *(e.file for e in self.emails)]))

    def check_references(self) -> None:
        """Raise :class:`ValueError` unless every id and e-mail reference points to an entry of this manifest."""
        supplier_ids = {s.id for s in self.suppliers}
        document_ids = {d.id for d in self.documents}
        emails = {e.file: e for e in self.emails}
        for supplier_id in self.missing:
            if supplier_id not in supplier_ids:
                raise ValueError(f"missing lists unknown supplier {supplier_id!r}")
        for doc in self.documents:
            if doc.supplier_id not in supplier_ids:
                raise ValueError(f"document {doc.id!r} has unknown supplier {doc.supplier_id!r}")
            if doc.duplicate_of is not None and doc.duplicate_of not in document_ids:
                raise ValueError(f"document {doc.id!r} is a duplicate of unknown document {doc.duplicate_of!r}")
            if doc.email not in emails or doc.id not in emails[doc.email].documents:
                raise ValueError(f"document {doc.id!r} is not attached to its e-mail {doc.email!r}")
        for mail in self.emails:
            for document_id in mail.documents:
                if document_id not in document_ids or self.document(document_id).email != mail.file:
                    raise ValueError(f"e-mail {mail.id!r} lists document {document_id!r}, which it does not carry")

    def to_json(self) -> dict[str, Any]:
        return {
            "month": self.month,
            "seed": self.seed,
            "schema_version": self.schema_version,
            "expected_suppliers_file": self.expected_suppliers_file,
            "company": self.company.to_json(),
            "suppliers": [s.to_json() for s in self.suppliers],
            "documents": [d.to_json() for d in self.documents],
            "emails": [e.to_json() for e in self.emails],
            "missing": list(self.missing),
            "totals": self.totals.to_json(),
            "expected_totals": self.expected_totals.to_json(),
        }

    def to_bytes(self) -> bytes:
        """UTF-8 JSON with sorted keys and LF line endings, exactly as written to ``manifest.json``."""
        return (json.dumps(self.to_json(), sort_keys=True, indent=2, ensure_ascii=False) + "\n").encode("utf-8")

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Manifest:
        """Parse and check a manifest; a malformed one raises :class:`ValueError`, :class:`KeyError` or similar."""
        manifest = cls(
            month=data["month"],
            seed=data["seed"],
            schema_version=data["schema_version"],
            expected_suppliers_file=_path(data["expected_suppliers_file"], "expected_suppliers_file"),
            company=Party.from_json(data["company"]),
            suppliers=tuple(Supplier.from_json(s) for s in data["suppliers"]),
            documents=tuple(Document.from_json(d) for d in data["documents"]),
            emails=tuple(Email.from_json(e) for e in data["emails"]),
            missing=tuple(data["missing"]),
            totals=Totals.from_json(data["totals"]),
            expected_totals=Totals.from_json(data["expected_totals"]),
        )
        manifest.check_references()
        return manifest


def load_manifest(directory: str | Path) -> Manifest:
    """Read ``manifest.json`` of a generated month into typed objects."""
    raw = (Path(directory) / MANIFEST_FILE).read_text(encoding="utf-8")
    return Manifest.from_json(json.loads(raw, parse_float=Decimal))
