"""Deterministic fictional demo month: plan, render and write it, or reuse a generated one.

Everything is drawn from ``random.Random`` seeded with a string (hashed with SHA-512, so independent of
``PYTHONHASHSEED``), and nothing reads the clock, the locale or the local timezone.
"""

from __future__ import annotations

import calendar
import hashlib
import random
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from importlib import resources
from pathlib import Path

import yaml

from foliochain.demo.identities import fake_dic, fake_iban, fake_ico
from foliochain.demo.model import (
    DUPLICATE,
    MANIFEST_FILE,
    SCHEMA_VERSION,
    UNEXPECTED_SUPPLIER,
    WRONG_VAT,
    Document,
    Email,
    Manifest,
    Party,
    Supplier,
    Totals,
    load_manifest,
    vat_half_up,
)
from foliochain.demo.render import Attachment, invoice_lines, receipt_lines, render_eml, render_jpg, render_pdf

DEFAULT_MONTH = "2026-11"
DEFAULT_SEED = 1103
EXPECTED_SUPPLIERS_FILE = "expected-monthly.yaml"
EXAMPLE_SUPPLIERS_RESOURCE = "expected-monthly.example.yaml"
CURRENCY = "EUR"
JPG_COUNT = 2

_MONTH_RE = re.compile(r"(20\d\d)-(0[1-9]|1[0-2])")

# The planted wrong VAT is computed with an outdated rate while the invoice states the current one.
_OUTDATED_RATE = {Decimal("0.23"): Decimal("0.20"), Decimal("0.19"): Decimal("0.20"), Decimal("0.05"): Decimal("0.10")}


class DemoMonthError(Exception):
    """The month cannot be generated or reused; nothing was written or deleted."""


class InvalidMonthError(DemoMonthError, ValueError):
    pass


@dataclass(frozen=True)
class _PartySpec:
    id: str
    name: str
    address: str
    email: str
    category: str = ""
    vat_rate: Decimal = Decimal("0.23")
    invoice_prefix: str = ""
    net_min: Decimal = Decimal("0.00")
    net_max: Decimal = Decimal("0.00")

    @property
    def domain(self) -> str:
        return self.email.split("@", 1)[1]

    def party(self) -> Party:
        return Party(
            id=self.id,
            name=self.name,
            address=self.address,
            ico=fake_ico(self.id),
            dic=(dic := fake_dic(self.id)),
            ic_dph=f"SK{dic}",
            iban=fake_iban(self.id),
            email=self.email,
            web=f"https://www.{self.domain}",
        )

    def supplier(self, *, expected: bool) -> Supplier:
        return Supplier(**vars(self.party()), category=self.category, vat_rate=self.vat_rate, expected=expected)


COMPANY = _PartySpec(
    id="company",
    name="Ficus Obchod s.r.o.",
    address="Vymyslena 12, 811 01 Bratislava",
    email="uctaren@ficus-obchod.example",
)

# One of these one-off suppliers (not on the expected list) sends an invoice in every month.
UNEXPECTED_SUPPLIERS = (
    _PartySpec(
        id="unexpected-hardware",
        name="Skrutka a Matica s.r.o.",
        address="Zeleziarska 5, 911 01 Trencin",
        email="predaj@skrutka-matica.example",
        category="office supplies",
        invoice_prefix="SM",
        net_min=Decimal("35.00"),
        net_max=Decimal("240.00"),
    ),
    _PartySpec(
        id="unexpected-print",
        name="Tlaciaren Bodka s.r.o.",
        address="Typograficka 17, 036 01 Martin",
        email="zakazky@tlaciaren-bodka.example",
        category="printing",
        invoice_prefix="TB",
        net_min=Decimal("55.00"),
        net_max=Decimal("180.00"),
    ),
)

# English month names from a fixed table, never from the locale.
_ENGLISH_MONTHS = (
    "",
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)


def parse_month(month: str) -> tuple[int, int]:
    """``"2026-11"`` → ``(2026, 11)``; a year from 2000 to 2099 and a two-digit month 01–12."""
    match = _MONTH_RE.fullmatch(month) if isinstance(month, str) else None
    if match is None:
        raise InvalidMonthError(f"invalid month {month!r}: expected YYYY-MM with year 2000-2099 and month 01-12")
    return int(match[1]), int(match[2])


def example_suppliers_bytes() -> bytes:
    """The packaged ``expected-monthly.example.yaml``."""
    return resources.files("foliochain.demo").joinpath(EXAMPLE_SUPPLIERS_RESOURCE).read_bytes()


def _expected_specs(raw: bytes) -> list[_PartySpec]:
    entries = yaml.safe_load(raw)["suppliers"]
    return [
        _PartySpec(
            id=e["id"],
            name=e["name"],
            address=e["address"],
            email=e["email"],
            category=e["category"],
            vat_rate=Decimal(e["vat_rate"]),
            invoice_prefix=e["invoice_prefix"],
            net_min=Decimal(e["net_min"]),
            net_max=Decimal(e["net_max"]),
        )
        for e in entries
    ]


def _cet_offset(day: date) -> timezone:
    """Slovak civil time: CEST (+02:00) from the last Sunday of March to the last Sunday of October."""

    def last_sunday(month: int) -> date:
        last = date(day.year, month, calendar.monthrange(day.year, month)[1])
        return last - timedelta(days=(last.weekday() + 1) % 7)

    summer = last_sunday(3) <= day < last_sunday(10)
    return timezone(timedelta(hours=2 if summer else 1))


@dataclass
class _Invoice:
    spec: _PartySpec
    number: str
    issue: date
    delivery: date
    due: date
    net: Decimal
    fmt: str = "pdf"
    wrong_vat: bool = False


@dataclass
class _Mail:
    spec: _PartySpec
    sent: datetime
    kind: str  # "invoice", "duplicate" or "newsletter"
    invoices: list[_Invoice] = field(default_factory=list)


class _Planner:
    def __init__(self, month: str, seed: int) -> None:
        self.year, self.mon = parse_month(month)
        self.month = month
        self.rng = random.Random(f"foliochain-demo:{month}:{seed}")
        self.last_day = calendar.monthrange(self.year, self.mon)[1]

    def day(self, number: int) -> date:
        return date(self.year, self.mon, number)

    def invoice(self, spec: _PartySpec) -> _Invoice:
        rng = self.rng
        issue = self.day(rng.randint(1, self.last_day))
        low, high = int(spec.net_min * 100), int(spec.net_max * 100)
        return _Invoice(
            spec=spec,
            number=f"{spec.invoice_prefix}{self.year}{self.mon:02d}{rng.randint(1, 9999):04d}",
            issue=issue,
            delivery=issue - timedelta(days=rng.randint(0, min(issue.day - 1, 6))),
            due=issue + timedelta(days=rng.choice((7, 10, 14, 14, 21, 30))),
            net=Decimal(rng.randint(low, high)) / 100,
        )

    def move_to_month_end(self, invoice: _Invoice) -> None:
        """Issue near the end of the month, so the due date falls into the next month."""
        shift = self.day(self.last_day - self.rng.randint(0, 2)) - invoice.issue
        invoice.issue += shift
        invoice.delivery = max(invoice.delivery + shift, self.day(1))
        invoice.due += shift

    def sent_after(self, earliest: date) -> datetime:
        day = min(self.last_day, earliest.day + self.rng.randint(0, 2))
        naive = datetime(self.year, self.mon, day, self.rng.randint(7, 17), self.rng.randint(0, 59))
        return naive.replace(tzinfo=_cet_offset(naive.date()))

    def resent(self, first: datetime) -> datetime:
        later = first + timedelta(days=self.rng.randint(1, 5))
        return later if later.month == self.mon else first + timedelta(hours=2)

    def plan(self, expected: list[_PartySpec]) -> tuple[list[_Mail], _PartySpec, _PartySpec]:
        rng = self.rng
        missing = rng.choice(expected)
        present = [spec for spec in expected if spec is not missing]
        wrong_vat, duplicated, double, *rest = rng.sample(present, len(present))
        jpg = rest[:JPG_COUNT]
        unexpected = rng.choice(UNEXPECTED_SUPPLIERS)

        mails: list[_Mail] = []
        for spec in [*present, unexpected]:
            invoices = [self.invoice(spec)]
            if spec is double:
                extra = self.invoice(spec)
                extra.number = f"{invoices[0].number[:-4]}{(int(invoices[0].number[-4:]) % 9999) + 1:04d}"
                invoices.append(extra)
            invoices[0].fmt = "jpg" if spec in jpg else "pdf"
            invoices[0].wrong_vat = spec is wrong_vat
            mails.append(_Mail(spec, datetime.min, "invoice", invoices))
        self.move_to_month_end(rng.choice([inv for mail in mails for inv in mail.invoices]))
        for mail in mails:
            mail.sent = self.sent_after(max(inv.issue for inv in mail.invoices))

        original = next(mail for mail in mails if mail.spec is duplicated)
        mails.append(_Mail(duplicated, self.resent(original.sent), "duplicate", [original.invoices[0]]))
        mails.append(_Mail(missing, self.sent_after(self.day(rng.randint(1, self.last_day))), "newsletter"))
        mails.sort(key=lambda m: (m.sent, m.spec.id, m.kind))
        return mails, missing, unexpected


def _email_text(mail: _Mail, month: str) -> tuple[str, str]:
    name, web = mail.spec.name, f"https://www.{mail.spec.domain}"
    if mail.kind == "newsletter":
        subject = f"{name}: news for {_ENGLISH_MONTHS[int(month[5:])]} {month[:4]}"
        body = (
            "Hello,\n\nthank you for being our customer. This month we have extended\n"
            f"our support hours and updated our price list:\n{web}/prices\n\nThis message contains no invoice.\n\n"
            f"Unsubscribe: {web}/unsubscribe\n\n{name}\n"
        )
        return subject, body
    numbers = [inv.number for inv in mail.invoices]
    if mail.kind == "duplicate":
        subject = f"Invoice {numbers[0]} (sent again)"
        intro = f"we are sending invoice {numbers[0]} again for your records."
    elif len(numbers) > 1:
        subject = f"Invoices {' and '.join(numbers)}"
        intro = f"please find attached invoices {' and '.join(numbers)}."
    else:
        subject = f"Invoice {numbers[0]} - {name}"
        intro = f"please find attached invoice {numbers[0]} for {month}."
    return subject, f"Hello,\n\n{intro}\nPayment details are on the invoice.\n\nKind regards\n{name}\n{web}\n"


def _item(category: str, month: str, extra: bool) -> str:
    year, mon = parse_month(month)
    return f"{category.capitalize()}, {'one-off extra service' if extra else f'{_ENGLISH_MONTHS[mon]} {year}'}"


def document_lines(manifest: Manifest, doc: Document) -> list[str]:
    """The text lines a document is rendered from: receipt lines for a JPG, invoice lines for a PDF."""
    original = doc if doc.duplicate_of is None else manifest.document(doc.duplicate_of)
    email = next(e for e in manifest.emails if e.file == original.email)
    supplier = manifest.supplier(doc.supplier_id)
    item = _item(supplier.category, manifest.month, extra=email.documents.index(original.id) > 0)
    lines = receipt_lines if doc.format == "jpg" else invoice_lines
    return lines(original, supplier, manifest.company, item)


def render_document(manifest: Manifest, doc: Document) -> bytes:
    """The bytes of a document file; a duplicate renders exactly as its first copy."""
    original_id = doc.id if doc.duplicate_of is None else doc.duplicate_of
    lines = document_lines(manifest, doc)
    if doc.format == "jpg":
        return render_jpg(lines, f"{manifest.month}:{manifest.seed}:{original_id}")
    return render_pdf(lines)


def build_month(month: str, seed: int = DEFAULT_SEED) -> tuple[Manifest, dict[str, bytes]]:
    """Plan and render a month in memory: the manifest and every file (relative path → bytes)."""
    planner = _Planner(month, seed)
    expected_raw = example_suppliers_bytes()
    expected = _expected_specs(expected_raw)
    mails, missing, unexpected = planner.plan(expected)
    company = COMPANY.party()
    suppliers = [spec.supplier(expected=True) for spec in expected]
    suppliers.append(unexpected.supplier(expected=False))

    documents: list[Document] = []
    emails: list[tuple[Email, _Mail, str]] = []
    first_copy: dict[int, Document] = {}
    for mail_number, mail in enumerate(mails, start=1):
        mail_id = f"email-{mail_number:02d}"
        mail_file = f"emails/{mail_id}-{mail.spec.id}.eml"
        doc_ids: list[str] = []
        for invoice in mail.invoices:
            doc_id = f"doc-{len(documents) + 1:02d}"
            rate = invoice.spec.vat_rate
            correct = vat_half_up(invoice.net, rate)
            vat = vat_half_up(invoice.net, _OUTDATED_RATE[rate]) if invoice.wrong_vat else correct
            if invoice.wrong_vat and vat == correct:
                raise AssertionError(f"planted wrong VAT equals the correct VAT on {invoice.number}")
            original = first_copy.get(id(invoice))
            if original is not None:
                exceptions = [DUPLICATE]
            else:
                exceptions = [WRONG_VAT] if invoice.wrong_vat else []
                if invoice.spec is unexpected:
                    exceptions.append(UNEXPECTED_SUPPLIER)
            doc = Document(
                id=doc_id,
                file=f"documents/{doc_id}-{invoice.spec.id}.{invoice.fmt}",
                format=invoice.fmt,
                email=mail_file,
                supplier_id=invoice.spec.id,
                invoice_number=invoice.number,
                issue_date=invoice.issue,
                delivery_date=invoice.delivery,
                due_date=invoice.due,
                net=invoice.net,
                vat_rate=rate,
                vat=vat,
                gross=invoice.net + vat,
                currency=CURRENCY,
                exceptions=tuple(exceptions),
                duplicate_of=None if original is None else original.id,
                expected_vat=correct if invoice.wrong_vat else None,
            )
            first_copy.setdefault(id(invoice), doc)
            documents.append(doc)
            doc_ids.append(doc_id)
        subject, body = _email_text(mail, month)
        email = Email(mail_id, mail_file, mail.spec.email, company.email, subject, mail.sent, tuple(doc_ids))
        emails.append((email, mail, body))

    manifest = Manifest(
        month=month,
        seed=seed,
        schema_version=SCHEMA_VERSION,
        expected_suppliers_file=EXPECTED_SUPPLIERS_FILE,
        company=company,
        suppliers=tuple(suppliers),
        documents=tuple(documents),
        emails=tuple(email for email, _, _ in emails),
        missing=(missing.id,),
        totals=Totals.of(documents, stated=True),
        expected_totals=Totals.of(documents, stated=False),
    )

    files: dict[str, bytes] = {EXPECTED_SUPPLIERS_FILE: expected_raw}
    for doc in documents:
        files[doc.file] = (
            files[manifest.document(doc.duplicate_of).file] if doc.duplicate_of else render_document(manifest, doc)
        )
    for email, mail, body in emails:
        token = hashlib.sha256(f"{month}:{seed}:{email.id}".encode()).hexdigest()[:16]
        attachments = []
        for doc in map(manifest.document, email.documents):
            kind, content_type = ("photo", "image/jpeg") if doc.format == "jpg" else ("invoice", "application/pdf")
            attachments.append(Attachment(f"{kind}-{doc.invoice_number}.{doc.format}", files[doc.file], content_type))
        files[email.file] = render_eml(
            sender=mail.spec.party(),
            recipient=company,
            subject=email.subject,
            sent=email.date,
            message_id=f"<{month}.{email.id}.{token}@mail.{mail.spec.domain}>",
            body=body,
            attachments=attachments,
            boundary=f"=_foliochain_{token}",
        )
    files[MANIFEST_FILE] = manifest.to_bytes()
    return manifest, files


def _is_empty_or_missing(out: Path) -> bool:
    return not out.exists() or (out.is_dir() and not any(out.iterdir()))


def generate_month(month: str, out_dir: str | Path, seed: int = DEFAULT_SEED) -> Manifest:
    """Write the month into ``out_dir``, which must be empty or not exist, and return its manifest."""
    parse_month(month)
    out = Path(out_dir)
    if not _is_empty_or_missing(out):
        raise DemoMonthError(f"output directory {out} is not empty; use a new or empty directory")
    manifest, files = build_month(month, seed)
    for relative, data in files.items():
        path = out / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return manifest


def ensure_month_status(month: str, out_dir: str | Path, seed: int = DEFAULT_SEED) -> tuple[Manifest, bool]:
    """Like :func:`ensure_month`, plus whether the month was generated (``True``) or reused (``False``)."""
    parse_month(month)
    out = Path(out_dir)
    if _is_empty_or_missing(out):
        return generate_month(month, out, seed), True
    if not (out / MANIFEST_FILE).is_file():
        raise DemoMonthError(f"output directory {out} is not empty and has no {MANIFEST_FILE}; use a new directory")
    try:
        manifest = load_manifest(out)
    except (ValueError, KeyError, TypeError, AttributeError, ArithmeticError) as exc:
        raise DemoMonthError(f"{out / MANIFEST_FILE} is not a readable demo manifest ({exc!r})") from exc
    found = (manifest.month, manifest.seed, manifest.schema_version)
    if found != (month, seed, SCHEMA_VERSION):
        raise DemoMonthError(
            f"{out} holds month {found[0]} with seed {found[1]} and schema {found[2]}, "
            f"not month {month} with seed {seed} and schema {SCHEMA_VERSION}; use another directory"
        )
    absent = [name for name in manifest.files() if not (out / name).is_file()]
    if absent:
        raise DemoMonthError(
            f"{out} is an incomplete demo month: {len(absent)} listed file(s) missing ({absent[0]}, ...)"
        )
    return manifest, False


def ensure_month(month: str, out_dir: str | Path, seed: int = DEFAULT_SEED) -> Manifest:
    """Reuse a complete month with the same month, seed and schema, generate into an empty directory, else raise.

    A reused month is not rewritten. In the error case (:class:`DemoMonthError`) nothing is written or deleted.
    """
    return ensure_month_status(month, out_dir, seed)[0]


def planted_exceptions(manifest: Manifest) -> list[str]:
    """One human-readable line per planted exception."""
    lines = [
        f"missing: expected supplier {sid} ({manifest.supplier(sid).name}) sent no invoice" for sid in manifest.missing
    ]
    for doc in manifest.documents:
        name = manifest.supplier(doc.supplier_id).name
        for exception in doc.exceptions:
            if exception == DUPLICATE:
                detail = f"is a second copy of {doc.duplicate_of} (invoice {doc.invoice_number} from {name})"
            elif exception == WRONG_VAT:
                detail = f"states VAT {doc.vat}, expected {doc.expected_vat} (invoice {doc.invoice_number})"
            else:
                detail = f"comes from {name}, which is not an expected supplier (invoice {doc.invoice_number})"
            lines.append(f"{exception}: {doc.id} {detail}")
    return lines
