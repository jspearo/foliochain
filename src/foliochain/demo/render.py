"""Rendering of demo documents: text lines, PDF, photographed-receipt JPG and ``.eml`` bytes.

Every renderer is a pure function of its input, so the same input gives the same bytes: the PDF has no creation
date, ``/Info`` or ``/ID``, the JPG has no EXIF and its noise comes from a seeded generator, and MIME boundaries
are passed in. Text is ASCII only, so the PDF uses the standard Helvetica font and the JPG uses the font bundled
in Pillow; no font file is needed.
"""

from __future__ import annotations

import io
import random
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from email import policy
from email.message import EmailMessage
from email.utils import format_datetime, formataddr

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

from foliochain.demo.model import Document, Party


def rate_label(rate: Decimal) -> str:
    """``Decimal("0.23")`` → ``"23 %"``."""
    return f"{(rate * 100).normalize():f} %"


def money(amount: Decimal) -> str:
    return f"{amount:.2f} EUR"


def _party_ids(party: Party) -> str:
    return f"ICO: {party.ico}   DIC: {party.dic}   IC DPH: {party.ic_dph}"


def invoice_lines(doc: Document, supplier: Party, company: Party, item: str) -> list[str]:
    """Text of a PDF invoice, one entry per line."""
    return [
        f"INVOICE (FAKTURA) {doc.invoice_number}",
        "",
        "Supplier:",
        f"  {supplier.name}",
        f"  {supplier.address}",
        f"  {_party_ids(supplier)}",
        f"  IBAN: {supplier.iban}",
        f"  E-mail: {supplier.email}   Web: {supplier.web}",
        "",
        "Buyer:",
        f"  {company.name}",
        f"  {company.address}",
        f"  {_party_ids(company)}",
        "",
        f"Invoice number: {doc.invoice_number}",
        f"Issue date: {doc.issue_date.isoformat()}",
        f"Delivery date: {doc.delivery_date.isoformat()}",
        f"Due date: {doc.due_date.isoformat()}",
        f"Payment: bank transfer to {supplier.iban}, reference {doc.invoice_number}",
        "",
        f"Item: {item}",
        f"Net amount: {money(doc.net)}",
        f"VAT rate: {rate_label(doc.vat_rate)}",
        f"VAT: {money(doc.vat)}",
        f"Total amount due (gross): {money(doc.gross)}",
        f"Currency: {doc.currency}",
    ]


def receipt_lines(doc: Document, supplier: Party, company: Party, item: str) -> list[str]:
    """Text of a receipt-style invoice that is rendered as a photo (narrow lines)."""
    rule = "-" * 34
    return [
        supplier.name,
        supplier.address,
        f"ICO {supplier.ico}  DIC {supplier.dic}",
        f"IC DPH {supplier.ic_dph}",
        f"IBAN {supplier.iban}",
        supplier.email,
        supplier.web,
        rule,
        "INVOICE - RECEIPT",
        f"No. {doc.invoice_number}",
        f"Issued:    {doc.issue_date.isoformat()}",
        f"Delivered: {doc.delivery_date.isoformat()}",
        f"Due:       {doc.due_date.isoformat()}",
        rule,
        f"Buyer: {company.name}",
        f"ICO {company.ico}  DIC {company.dic}",
        f"IC DPH {company.ic_dph}",
        rule,
        item,
        f"Net        {money(doc.net)}",
        f"VAT {rate_label(doc.vat_rate):<6} {money(doc.vat)}",
        f"TOTAL      {money(doc.gross)}",
        f"Currency   {doc.currency}",
        rule,
        "Thank you for your visit",
    ]


def _pdf_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def render_pdf(lines: Sequence[str]) -> bytes:
    """A one-page A4 PDF with extractable Helvetica text; the first line is the bold title."""
    ops = ["BT", "/F2 14 Tf", "16 TL", "50 790 Td", f"({_pdf_escape(lines[0])}) Tj", "T*", "/F1 10 Tf", "14 TL"]
    ops += [f"({_pdf_escape(line)}) Tj T*" for line in lines[1:]]
    ops.append("ET")
    stream = ("\n".join(ops) + "\n").encode("ascii")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
        b"/Resources << /Font << /F1 4 0 R /F2 5 0 R >> >> /Contents 6 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"endstream",
    ]
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    return bytes(out)


def render_jpg(lines: Sequence[str], key: str) -> bytes:
    """A JPG that looks like a phone photo of a paper receipt: tilted, unevenly lit, slightly noisy and soft."""
    rng = random.Random(f"jpg:{key}")
    font = ImageFont.load_default(size=20)
    line_height, margin = 28, 36
    paper = Image.new("RGB", (540, 2 * margin + line_height * len(lines)), (247, 244, 236))
    draw = ImageDraw.Draw(paper)
    for row, line in enumerate(lines):
        draw.text((margin, margin + row * line_height), line, font=font, fill=(38, 38, 44))

    angle = rng.uniform(-3.0, 3.0)
    mask = Image.new("L", paper.size, 255).rotate(angle, resample=Image.Resampling.BICUBIC, expand=True)
    paper = paper.rotate(angle, resample=Image.Resampling.BICUBIC, expand=True)
    photo = Image.new("RGB", (paper.width + 90, paper.height + 90), (96, 78, 62))
    photo.paste(paper, (45 + rng.randint(-10, 10), 45 + rng.randint(-10, 10)), mask)

    # Light falls from a random side; the crop keeps only the part of the rotated gradient without corners.
    gradient = Image.linear_gradient("L").resize((512, 512))
    light = gradient.rotate(rng.uniform(0, 360), resample=Image.Resampling.BILINEAR).crop((128, 128, 384, 384))
    light = light.resize(photo.size)
    light = light.point(lambda v: 185 + v * 70 // 255)
    photo = ImageChops.multiply(photo, Image.merge("RGB", (light, light, light)))
    noise = Image.frombytes("L", photo.size, rng.randbytes(photo.width * photo.height))
    noise = noise.point(lambda v: v * 22 // 255)
    photo = ImageChops.subtract(photo, Image.merge("RGB", (noise, noise, noise)))
    photo = photo.filter(ImageFilter.GaussianBlur(0.6))

    buffer = io.BytesIO()
    photo.save(buffer, format="JPEG", quality=80)
    return buffer.getvalue()


@dataclass(frozen=True)
class Attachment:
    filename: str
    data: bytes
    content_type: str


def render_eml(
    *,
    sender: Party,
    recipient: Party,
    subject: str,
    sent: datetime,
    message_id: str,
    body: str,
    attachments: Sequence[Attachment],
    boundary: str,
) -> bytes:
    """An ``.eml`` with LF line endings; with attachments it is ``multipart/mixed`` with the given boundary."""
    msg = EmailMessage(policy=policy.default)
    msg["From"] = formataddr((sender.name, sender.email))
    msg["To"] = formataddr((recipient.name, recipient.email))
    msg["Subject"] = subject
    msg["Date"] = format_datetime(sent)
    msg["Message-ID"] = message_id
    msg.set_content(body)
    for attachment in attachments:
        maintype, subtype = attachment.content_type.split("/")
        msg.add_attachment(attachment.data, maintype=maintype, subtype=subtype, filename=attachment.filename)
    if attachments:
        msg.set_boundary(boundary)
    return msg.as_bytes()
