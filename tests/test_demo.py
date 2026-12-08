"""Demo month generator (foliochain#3): determinism, ground truth, rendering, e-mails, CLI and ensure."""

from __future__ import annotations

import email
import io
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from email import policy
from email.utils import parseaddr, parsedate_to_datetime
from pathlib import Path

import pypdf
import pytest

from foliochain.demo import (
    DEFAULT_SEED,
    DemoMonthError,
    build_month,
    document_lines,
    ensure_month,
    ensure_month_status,
    generate_month,
    load_manifest,
    render_document,
)
from foliochain.demo.__main__ import main
from foliochain.demo.generator import example_suppliers_bytes
from foliochain.demo.identities import dic_is_valid, iban_is_valid, ico_check_digit, ico_is_valid
from foliochain.demo.render import money, rate_label

MONTH = "2026-11"
RATES = {Decimal("0.23"), Decimal("0.19"), Decimal("0.05")}
AMOUNT = re.compile(r"\d+\.\d\d")
ADDRESS = re.compile(r"[\w.+-]+@([\w-]+(?:\.[\w-]+)+)")
URL = re.compile(r"https?://([\w.-]+)")


@pytest.fixture(scope="module")
def month_dir(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("demo") / MONTH
    generate_month(MONTH, out)
    return out


@pytest.fixture(scope="module")
def manifest(month_dir):
    return load_manifest(month_dir)


def tree(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def snapshot(root: Path) -> dict[str, tuple[bytes | None, int]]:
    """Every file and directory under ``root`` with its content and modification time."""
    return {
        p.relative_to(root).as_posix(): (p.read_bytes() if p.is_file() else None, p.stat().st_mtime_ns)
        for p in root.rglob("*")
    }


def half_up(net: Decimal, rate: Decimal) -> Decimal:
    return (net * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def parse_eml(path: Path) -> email.message.EmailMessage:
    return email.message_from_bytes(path.read_bytes(), policy=policy.default)


# Determinism


def test_same_month_and_seed_give_byte_identical_files(month_dir, tmp_path):
    files = tree(month_dir)
    _, in_memory = build_month(MONTH, DEFAULT_SEED)
    assert files == in_memory
    generate_month(MONTH, tmp_path / "again")
    assert tree(tmp_path / "again") == files


def test_output_ignores_hash_seed_timezone_and_locale(month_dir, tmp_path):
    env = os.environ | {"PYTHONHASHSEED": "12345", "TZ": "Pacific/Kiritimati", "LC_ALL": "C", "LANG": "C"}
    out = tmp_path / "other-env"
    cmd = [sys.executable, "-m", "foliochain.demo", "--month", MONTH, "--out", str(out)]
    subprocess.run(cmd, env=env, check=True, capture_output=True)
    assert tree(out) == tree(month_dir)


def test_no_random_or_time_dependent_bytes(month_dir, manifest):
    for doc in manifest.documents:
        data = (month_dir / doc.file).read_bytes()
        if doc.format == "pdf":
            for marker in (b"/CreationDate", b"/ModDate", b"/ID", b"/Info", b"/Producer"):
                assert marker not in data, (doc.file, marker)
        else:
            assert b"Exif" not in data
    for mail in manifest.emails:
        raw = (month_dir / mail.file).read_bytes()
        if mail.documents:
            assert b'boundary="=_foliochain_' in raw
        assert b"\r\n" not in raw


def test_another_seed_gives_another_month(manifest):
    other, _ = build_month(MONTH, DEFAULT_SEED + 1)
    assert other.to_bytes() != manifest.to_bytes()
    ours = {(d.supplier_id, d.net, d.issue_date) for d in manifest.documents}
    theirs = {(d.supplier_id, d.net, d.issue_date) for d in other.documents}
    assert ours != theirs


# Documents and totals


def test_each_document_is_consistent(manifest):
    year, mon = 2026, 11
    for doc in manifest.documents:
        assert doc.vat_rate in RATES
        assert doc.currency == "EUR"
        assert doc.gross == doc.net + doc.vat
        if "wrong_vat" in doc.exceptions:
            assert doc.vat != half_up(doc.net, doc.vat_rate)
            assert doc.expected_vat == half_up(doc.net, doc.vat_rate)
        else:
            assert doc.vat == half_up(doc.net, doc.vat_rate)
            assert doc.expected_vat is None
        for day in (doc.issue_date, doc.delivery_date):
            assert (day.year, day.month) == (year, mon)
        assert doc.delivery_date <= doc.issue_date
        assert 7 <= (doc.due_date - doc.issue_date).days <= 30


def sums(documents, vat_of):
    total = [Decimal(0)] * 3
    by_rate: dict[Decimal, list[Decimal]] = {}
    for doc in documents:
        vat = vat_of(doc)
        for bucket in (total, by_rate.setdefault(doc.vat_rate, [Decimal(0)] * 3)):
            bucket[0] += doc.net
            bucket[1] += vat
            bucket[2] += doc.net + vat
    return total, by_rate


def assert_totals(totals, expected):
    total, by_rate = expected
    assert [totals.net, totals.vat, totals.gross] == total
    assert {rate: [s.net, s.vat, s.gross] for rate, s in totals.by_rate.items()} == by_rate


def test_totals_and_expected_totals(manifest):
    unique = [d for d in manifest.documents if d.duplicate_of is None]
    assert len(unique) < len(manifest.documents)
    assert_totals(manifest.totals, sums(unique, lambda d: d.vat))
    assert_totals(manifest.expected_totals, sums(unique, lambda d: half_up(d.net, d.vat_rate)))
    error = sum(d.vat - d.expected_vat for d in unique if "wrong_vat" in d.exceptions)
    assert error != 0
    assert manifest.totals.vat - manifest.expected_totals.vat == error
    assert manifest.totals.gross - manifest.expected_totals.gross == error
    assert manifest.totals.net == manifest.expected_totals.net


def test_planted_exceptions(manifest):
    expected_ids = {s.id for s in manifest.suppliers if s.expected}
    by_exception: dict[str, list] = {}
    for doc in manifest.documents:
        for exception in doc.exceptions:
            by_exception.setdefault(exception, []).append(doc)
    assert set(by_exception) == {"duplicate", "wrong_vat", "unexpected_supplier"}

    assert manifest.missing and set(manifest.missing) <= expected_ids
    invoiced = {d.supplier_id for d in manifest.documents}
    assert not invoiced & set(manifest.missing)
    assert expected_ids - set(manifest.missing) <= invoiced

    for dup in by_exception["duplicate"]:
        first = manifest.document(dup.duplicate_of)
        assert dup.exceptions == ("duplicate",)
        assert (first.supplier_id, first.invoice_number) == (dup.supplier_id, dup.invoice_number)
        assert first.duplicate_of is None and first.exceptions == ()
        assert first.file != dup.file and first.email != dup.email

    for doc in by_exception["wrong_vat"]:
        assert doc.expected_vat is not None and doc.vat != doc.expected_vat

    for doc in by_exception["unexpected_supplier"]:
        assert not manifest.supplier(doc.supplier_id).expected

    flagged = {d.id for docs in by_exception.values() for d in docs}
    for doc in manifest.documents:
        if doc.id not in flagged:
            assert doc.exceptions == () and doc.duplicate_of is None
        assert (doc.duplicate_of is not None) == ("duplicate" in doc.exceptions)
        assert (doc.expected_vat is not None) == ("wrong_vat" in doc.exceptions)
        assert manifest.supplier(doc.supplier_id).expected == ("unexpected_supplier" not in doc.exceptions)


def visible_values(manifest, doc) -> list[str]:
    supplier, company = manifest.supplier(doc.supplier_id), manifest.company
    party = [supplier.name, supplier.address, supplier.ico, supplier.dic, supplier.ic_dph, supplier.iban]
    return [
        *party,
        supplier.email,
        company.name,
        company.ico,
        company.dic,
        company.ic_dph,
        doc.invoice_number,
        doc.issue_date.isoformat(),
        doc.delivery_date.isoformat(),
        doc.due_date.isoformat(),
        money(doc.net),
        rate_label(doc.vat_rate),
        money(doc.vat),
        money(doc.gross),
    ]


def test_pdf_text_contains_every_manifest_value(month_dir, manifest):
    pdfs = [d for d in manifest.documents if d.format == "pdf"]
    assert len(pdfs) > len(manifest.documents) / 2
    for doc in pdfs:
        text = pypdf.PdfReader(month_dir / doc.file).pages[0].extract_text()
        for value in visible_values(manifest, doc):
            assert value in text, (doc.id, value)
        assert text.isascii()


def test_jpgs_are_rendered_from_the_manifest_values(month_dir, manifest):
    from PIL import Image

    jpgs = [d for d in manifest.documents if d.format == "jpg"]
    assert len(jpgs) >= 2
    for doc in jpgs:
        lines = document_lines(manifest, doc)
        text = "\n".join(lines)
        assert text.isascii()
        for value in visible_values(manifest, doc):
            assert value in text, (doc.id, value)
        data = (month_dir / doc.file).read_bytes()
        assert render_document(manifest, doc) == data
        with Image.open(io.BytesIO(data)) as image:
            assert image.format == "JPEG" and image.width >= 500 and image.height >= 700


def test_files_expected_suppliers_and_size(month_dir, manifest):
    for name in manifest.files():
        assert (month_dir / name).is_file(), name
    assert (month_dir / manifest.expected_suppliers_file).read_bytes() == example_suppliers_bytes()
    listed = {*manifest.files(), "manifest.json"}
    assert set(tree(month_dir)) == listed
    assert sum(len(b) for b in tree(month_dir).values()) < 5 * 1024 * 1024


def test_expected_suppliers_file():
    import yaml

    entries = yaml.safe_load(example_suppliers_bytes())["suppliers"]
    assert 8 <= len(entries) <= 12
    assert len({e["id"] for e in entries}) == len(entries)
    for entry in entries:
        assert {"id", "name", "category", "vat_rate", "email"} <= set(entry)
        assert Decimal(entry["vat_rate"]) in RATES


def test_emails_carry_every_document(month_dir, manifest):
    company = manifest.company
    attached: list[str] = []
    for mail in manifest.emails:
        msg = parse_eml(month_dir / mail.file)
        supplier = next(s for s in manifest.suppliers if s.email == mail.sender)
        assert parseaddr(msg["From"])[1] == supplier.email
        assert parseaddr(msg["To"])[1] == company.email == mail.to
        assert msg["Subject"] == mail.subject
        sent = parsedate_to_datetime(msg["Date"])
        assert sent == mail.date and (sent.year, sent.month) == (2026, 11)
        assert re.fullmatch(r"<[\w.-]+@[\w.-]+\.example>", msg["Message-ID"])
        parts = list(msg.iter_attachments())
        assert len(parts) == len(mail.documents)
        for part, doc_id in zip(parts, mail.documents, strict=True):
            doc = manifest.document(doc_id)
            assert doc.email == mail.file and doc.supplier_id == supplier.id
            assert part.get_content() == (month_dir / doc.file).read_bytes()
            assert part.get_content_type() == ("application/pdf" if doc.format == "pdf" else "image/jpeg")
            assert sent.date() >= doc.issue_date
        attached += mail.documents
    assert sorted(attached) == sorted(d.id for d in manifest.documents)
    assert max(len(m.documents) for m in manifest.emails) >= 2
    assert min(len(m.documents) for m in manifest.emails) == 0


def test_fictional_identities(month_dir, manifest):
    parties = [manifest.company, *manifest.suppliers]
    assert len({p.id for p in parties}) == len(parties)
    for party in parties:
        assert re.fullmatch(r"\d{8}", party.ico) and not ico_is_valid(party.ico)
        assert int(party.ico[7]) != ico_check_digit(party.ico[:7])
        assert re.fullmatch(r"20\d{8}", party.dic) and not dic_is_valid(party.dic)
        assert party.ic_dph == f"SK{party.dic}"
        assert re.fullmatch(r"SK\d{22}", party.iban) and not iban_is_valid(party.iban)
        assert party.name.isascii() and party.address
    assert manifest.company.name.endswith("s.r.o.")

    texts = [(month_dir / "manifest.json").read_text()]
    texts += [(month_dir / m.file).read_text() for m in manifest.emails]
    texts += ["\n".join(document_lines(manifest, d)) for d in manifest.documents]
    domains = [d for text in texts for d in ADDRESS.findall(text) + URL.findall(text)]
    assert domains
    for domain in domains:
        assert domain.endswith(".example"), domain


def test_check_functions_accept_valid_identifiers():
    # Sanity checks on the validators themselves, with well-known checksum examples (no real party data).
    assert ico_is_valid("00000019")
    assert dic_is_valid("2000000002")
    assert iban_is_valid("GB82WEST12345698765432")


def test_manifest_json_format(month_dir, manifest):
    raw = (month_dir / "manifest.json").read_bytes()
    assert b"\r" not in raw and raw.endswith(b"\n")

    def no_float(value):
        raise AssertionError(f"float in manifest: {value}")

    data = json.loads(raw, parse_float=no_float)
    assert raw.decode() == json.dumps(data, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
    assert set(data) == {
        "month",
        "seed",
        "schema_version",
        "expected_suppliers_file",
        "company",
        "suppliers",
        "documents",
        "emails",
        "missing",
        "totals",
        "expected_totals",
    }
    for doc in data["documents"]:
        for key in ("net", "vat", "gross", *(["expected_vat"] if "expected_vat" in doc else [])):
            assert AMOUNT.fullmatch(doc[key])
        assert doc["vat_rate"] in {"0.23", "0.19", "0.05"}
    for key in ("totals", "expected_totals"):
        sums_ = [data[key], *data[key]["by_rate"].values()]
        assert all(AMOUNT.fullmatch(s[k]) for s in sums_ for k in ("net", "vat", "gross"))


def test_loader_round_trips(month_dir, manifest):
    assert manifest.to_bytes() == (month_dir / "manifest.json").read_bytes()
    doc = manifest.documents[0]
    assert isinstance(doc.net, Decimal) and isinstance(doc.vat_rate, Decimal)
    assert type(doc.issue_date) is date
    assert isinstance(manifest.emails[0].date, datetime)
    assert isinstance(manifest.totals.gross, Decimal)


@pytest.mark.parametrize("month", ["2026-02", "2028-02", "2026-12"])
def test_dates_at_month_boundaries(month):
    manifest, _ = build_month(month)
    year, mon = int(month[:4]), int(month[5:])
    last = (date(year + mon // 12, mon % 12 + 1, 1) - timedelta(days=1)).day
    for doc in manifest.documents:
        for day in (doc.issue_date, doc.delivery_date):
            assert date(year, mon, 1) <= day <= date(year, mon, last)
        assert doc.delivery_date <= doc.issue_date
        assert 7 <= (doc.due_date - doc.issue_date).days <= 30
    for mail in manifest.emails:
        assert (mail.date.year, mail.date.month) == (year, mon)
    if month == "2028-02":
        assert last == 29
    if month == "2026-12":
        assert any((d.due_date.year, d.due_date.month) == (2027, 1) for d in manifest.documents)


# CLI and ensure


@pytest.mark.parametrize("month", ["2026-00", "2026-13", "2026-1", "1999-12", "abc", "2100-01"])
def test_cli_rejects_invalid_month(month, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(["--month", month]) != 0
    assert main(["--month", month, "--out", str(tmp_path / "out")]) != 0
    err = capsys.readouterr().err.splitlines()
    assert len(err) == 2 and all("invalid month" in line for line in err)
    assert list(tmp_path.iterdir()) == []


def test_cli_rejects_non_matching_directory(month_dir, tmp_path, capsys):
    other = tmp_path / "other"
    other.mkdir()
    (other / "notes.txt").write_text("keep me\n")
    shutil.copytree(month_dir, tmp_path / "copy")
    cases = [
        ["--out", str(other)],
        ["--out", str(tmp_path / "copy"), "--seed", str(DEFAULT_SEED + 1)],
        ["--out", str(tmp_path / "copy"), "--month", "2026-10"],
    ]
    before = snapshot(tmp_path)
    for argv in cases:
        assert main(argv) == 1
        err = capsys.readouterr().err
        assert err.count("\n") == 1 and "error" in err
    assert snapshot(tmp_path) == before


def test_cli_generates_then_reuses(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(["--month", MONTH]) == 0
    first = capsys.readouterr().out
    out = Path("data", "demo", MONTH)
    manifest = load_manifest(out)
    assert f"Generated demo month {MONTH}" in first and str(out) in first
    assert f"{len(manifest.documents)} documents, {len(manifest.emails)} e-mails" in first
    for exception in ("missing:", "duplicate:", "wrong_vat:", "unexpected_supplier:"):
        assert exception in first
    assert main(["--month", MONTH]) == 0
    assert capsys.readouterr().out.startswith(f"Reused demo month {MONTH}")


def test_ensure_reuses_without_rewriting(month_dir, manifest, tmp_path):
    copy = tmp_path / "copy"
    shutil.copytree(month_dir, copy)
    before = snapshot(copy)
    reused, generated = ensure_month_status(MONTH, copy)
    assert not generated and reused == manifest
    assert snapshot(copy) == before


def test_ensure_generates_into_empty_directory(tmp_path):
    (tmp_path / "empty").mkdir()
    manifest = ensure_month(MONTH, tmp_path / "empty")
    assert load_manifest(tmp_path / "empty") == manifest


def test_ensure_refuses_incomplete_month(month_dir, tmp_path):
    copy = tmp_path / "copy"
    shutil.copytree(month_dir, copy)
    (copy / "expected-monthly.yaml").unlink()
    before = snapshot(copy)
    with pytest.raises(DemoMonthError, match="incomplete"):
        ensure_month(MONTH, copy)
    assert snapshot(copy) == before


def _set(path: tuple, value):
    def edit(data):
        target = data
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value
        return data

    return edit


MALFORMED_MANIFESTS = {
    "suppliers file null": _set(("expected_suppliers_file",), None),
    "suppliers file number": _set(("expected_suppliers_file",), 42),
    "suppliers file absolute": _set(("expected_suppliers_file",), "/etc/hostname"),
    "suppliers file outside": _set(("expected_suppliers_file",), "../expected-monthly.yaml"),
    "document file null": _set(("documents", 0, "file"), None),
    "document email absent": _set(("documents", 0, "email"), "emails/no-such-email.eml"),
    "document email of another e-mail": _set(("documents", 0, "email"), "emails/email-02-rent.eml"),
    "email file list": _set(("emails", 0, "file"), ["emails/x.eml"]),
    "email unknown document": _set(("emails", 0, "documents"), ["doc-99"]),
    "unknown supplier": _set(("documents", 0, "supplier_id"), "nobody"),
    "unknown missing supplier": _set(("missing",), ["nobody"]),
    "unknown duplicate": _set(("documents", 0, "duplicate_of"), "doc-99"),
    "not an object": lambda data: [data],
}


@pytest.mark.parametrize("case", MALFORMED_MANIFESTS)
def test_ensure_and_cli_refuse_malformed_manifest(case, month_dir, tmp_path, capsys):
    copy = tmp_path / "copy"
    shutil.copytree(month_dir, copy)
    data = MALFORMED_MANIFESTS[case](json.loads((copy / "manifest.json").read_text(encoding="utf-8")))
    (copy / "manifest.json").write_text(json.dumps(data, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    before = snapshot(tmp_path)
    with pytest.raises(DemoMonthError, match="not a readable demo manifest"):
        ensure_month(MONTH, copy)
    assert main(["--out", str(copy)]) == 1
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "not a readable demo manifest" in err
    assert snapshot(tmp_path) == before


def test_manifest_files_include_document_emails(manifest):
    files = manifest.files()
    assert len(files) == len(set(files))
    assert {d.email for d in manifest.documents} <= set(files)


def test_generate_refuses_non_empty_directory(tmp_path):
    (tmp_path / "x.txt").write_text("x\n")
    with pytest.raises(DemoMonthError):
        generate_month(MONTH, tmp_path)
    assert [p.name for p in tmp_path.iterdir()] == ["x.txt"]


def test_default_output_is_git_ignored():
    root = Path(__file__).resolve().parents[1]
    if shutil.which("git") is None or not (root / ".git").exists():
        pytest.skip("not a git checkout")
    target = f"data/demo/{MONTH}/manifest.json"
    assert subprocess.run(["git", "check-ignore", "-q", target], cwd=root).returncode == 0
