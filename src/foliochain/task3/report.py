"""Report revisions of a processed month: immutable ``reports/report-NNN.md`` + ``report-NNN.json`` pairs.

Every run that reaches the report node or ends with a step failure writes the next revision (highest number of any
report file + 1, so nothing is ever overwritten). A revision is complete when both files exist and the JSON is
valid; :func:`latest_report` returns the complete revision with the highest number (the Q&A agent #10 uses it).
"""

from __future__ import annotations

import json
import os
import re
import stat
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from foliochain.task3 import tools as t

if TYPE_CHECKING:
    from foliochain.task3.toolbox import ToolBox

REPORT_SCHEMA = "foliochain.task3.report/1"
_REVISION_RE = re.compile(r"report-([0-9]{3,})\.(md|json)")

# Per-document keys of the report JSON, in this order.
DOCUMENT_KEYS = (
    "id",
    "status",
    "counted",
    "new_name",
    "path",
    "duplicate_of",
    "exceptions",
    "source_eml",
    "attachment_position",
    "attachment_name",
    "sha256",
    "media_type",
    "decision_source",
    "unclear_reason",
    "document_type",
    "supplier",
    "document_number",
    "issue_date",
    "net",
    "vat_rate",
    "vat",
    "total",
    "currency",
)


@dataclass(frozen=True)
class ReportRevision:
    number: int
    markdown: Path
    json: Path


def latest_report(reports_dir: str | Path, *, workdir: str | Path) -> ReportRevision | None:
    """The complete revision with the highest number in ``reports_dir``, or ``None``; incomplete ones are skipped.

    The reports folder is confined to ``workdir`` and links are never followed: ``None`` when the folder, or any
    folder between ``workdir`` and it, is a link or resolves outside ``workdir``; a report file that is a link or not
    a regular file makes its revision incomplete. A planted ``report-999.json`` link is therefore never opened.
    """
    folder = _confined_folder(Path(reports_dir), Path(workdir))
    if folder is None:
        return None
    try:
        names = [entry.name for entry in os.scandir(folder)]
    except OSError:
        return None
    numbers = {int(match[1]) for name in names if (match := _REVISION_RE.fullmatch(name))}
    for number in sorted(numbers, reverse=True):
        markdown, data = folder / f"report-{number:03d}.md", folder / f"report-{number:03d}.json"
        if not _regular_file(markdown, folder):
            continue
        try:
            json.loads(_read_regular_file(data, folder).decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        return ReportRevision(number, markdown, data)
    return None


def _confined_folder(reports_dir: Path, workdir: Path) -> Path | None:
    """``reports_dir`` as a real folder inside ``workdir`` with no link on the way, or ``None``."""
    try:
        root = workdir.resolve(strict=True)
    except OSError:
        return None
    if reports_dir.is_absolute():
        for base in (workdir, root):
            if reports_dir.is_relative_to(base):
                relative = reports_dir.relative_to(base)
                break
        else:
            return None
    else:
        relative = reports_dir
    if any(part in ("", ".", "..") for part in relative.parts) or relative.anchor:
        return None
    current = root
    for part in relative.parts:
        current = current / part
        if current.is_symlink() or current.is_junction() or not current.is_dir():
            return None
    return current if current.resolve() == current else None


def _regular_file(path: Path, folder: Path) -> bool:
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and path.resolve() == folder / path.name


def _read_regular_file(path: Path, folder: Path) -> bytes:
    """The bytes of a regular file directly in ``folder``; a link is refused, also one planted after the check."""
    if not _regular_file(path, folder):
        raise OSError(f"{path.name} is not a regular file")
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    with os.fdopen(descriptor, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise OSError(f"{path.name} is not a regular file")
        return handle.read()


def next_revision(names: list[str]) -> int:
    """One more than the highest revision number among ``names`` (complete or not), starting at 1."""
    numbers = [int(match[1]) for name in names if (match := _REVISION_RE.fullmatch(name))]
    return max(numbers, default=0) + 1


def documents_in_order(state: dict[str, Any]) -> list[dict[str, Any]]:
    documents = state.get("documents") or {}
    return [documents[doc_id] for doc_id in state.get("order") or [] if doc_id in documents]


def build_report(
    state: dict[str, Any],
    *,
    status: str,
    failed_step: str | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    """The report content (without revision and timestamp) from the graph state; paths relative to the workdir."""
    documents = documents_in_order(state)
    package = state.get("package") or {}
    if package.get("status") == "completed":
        package_info = {"status": "completed", "path": package["path"]}
    elif status == "failed" and failed_step == "package":
        package_info = {"status": "failed", "path": None}
    elif (state.get("packaging") or {}).get("decision") == "reject":
        package_info = {"status": "rejected", "path": None}
    else:
        package_info = {"status": "not_created", "path": None}
    completeness = state.get("completeness") or {}
    exceptions = [
        {"doc_id": doc["id"], "kind": kind, "detail": (doc.get("exception_details") or {}).get(kind)}
        for doc in documents
        for kind in doc.get("exceptions") or []
    ]
    exceptions += [
        {"doc_id": None, "kind": "missing", "detail": supplier} for supplier in completeness.get("missing", [])
    ]
    usage = state.get("usage") or {}
    return {
        "schema": REPORT_SCHEMA,
        "month": state.get("month"),
        "run": {"status": status, "failed_step": failed_step, "error": error},
        "counts": dict(sorted(Counter(doc["status"] for doc in documents).items())),
        "documents": [_document(doc) for doc in documents],
        "missing": list(completeness.get("missing", [])),
        "unexpected_suppliers": list(completeness.get("unexpected", [])),
        "completeness_checked": bool(completeness),
        "exceptions": exceptions,
        "decisions": list(state.get("decisions") or []),
        "packaging_decision": (state.get("packaging") or {}).get("decision"),
        "package": package_info,
        "usage": {key: int(usage.get(key, 0)) for key in ("input_tokens", "output_tokens", "total_tokens")},
    }


def _document(doc: dict[str, Any]) -> dict[str, Any]:
    fields = doc.get("fields") or {}
    data = {key: doc.get(key) for key in DOCUMENT_KEYS}
    for key in ("document_type", "supplier", "document_number", "issue_date", "net", "vat_rate", "vat", "total"):
        data[key] = fields.get(key)
    data["currency"] = fields.get("currency")
    data["counted"] = doc.get("status") not in ("excluded", "excluding", "duplicate", "duplicating")
    data["exceptions"] = list(doc.get("exceptions") or [])
    return data


def render_markdown(report: dict[str, Any]) -> str:
    run = report["run"]
    lines = [
        f"# foliochain month report {report['month']}, revision {report['revision']:03d}",
        "",
        f"- Created: {report['created_at']}",
        f"- Run status: **{run['status']}**",
    ]
    if run["status"] == "failed":
        lines.append(f"- Failed step: `{run['failed_step']}`; error: {run['error']}")
    package = report["package"]
    lines.append(f"- Package: {package['status']}" + (f" (`{package['path']}`)" if package["path"] else ""))
    usage = report["usage"]
    lines.append(
        f"- Model tokens: {usage['input_tokens']} in, {usage['output_tokens']} out, {usage['total_tokens']} total"
    )
    lines += ["", "## Counts per status", ""]
    lines += [f"- {status}: {count}" for status, count in report["counts"].items()] or ["- (no documents)"]
    lines += [
        "",
        "## Documents",
        "",
        "| id | status | new name | path | duplicate of | exceptions |",
        "|---|---|---|---|---|---|",
    ]
    for doc in report["documents"]:
        lines.append(
            f"| {doc['id']} | {doc['status']} | {_cell(doc['new_name'])} | {_cell(doc['path'])} | "
            f"{_cell(doc['duplicate_of'])} | {_cell(', '.join(doc['exceptions']))} |"
        )
    lines += ["", "## Missing expected suppliers", ""]
    lines += [f"- {supplier}" for supplier in report["missing"]] or ["- none"]
    if not report["completeness_checked"]:
        lines[-1] = "- not checked in this run"
    lines += ["", "## Exceptions", ""]
    lines += [
        f"- {e['kind']}: {e['doc_id'] or '-'}" + (f" ({_cell(e['detail'])})" if e["detail"] else "")
        for e in report["exceptions"]
    ] or ["- none"]
    lines += ["", "## Human decisions", ""]
    lines += [f"- {d['doc_id']}: {d['action']}" for d in report["decisions"]] or ["- none"]
    if report["packaging_decision"]:
        lines.append(f"- packaging: {report['packaging_decision']}")
    return "\n".join(lines) + "\n"


def _cell(value: object) -> str:
    if value is None or value == "":
        return "-"
    return str(value).replace("|", "/").replace("\n", " ")


async def write_revision(tools: ToolBox, reports_dir: str, report: dict[str, Any]) -> dict[str, Any]:
    """Write the next revision through ``folio-tools`` (Markdown first, the JSON last marks it complete)."""
    listing = await tools.call(t.LIST_FOLDER, path=reports_dir)
    number = next_revision([entry["name"] for entry in listing["entries"]])
    created = datetime.now(UTC).replace(microsecond=0).isoformat()
    full = {"revision": number, "created_at": created} | report
    markdown_path = f"{reports_dir}/report-{number:03d}.md"
    json_path = f"{reports_dir}/report-{number:03d}.json"
    await tools.call(t.WRITE_FILE, path=markdown_path, content=render_markdown(full))
    await tools.call(t.WRITE_FILE, path=json_path, content=json.dumps(full, indent=2, ensure_ascii=True) + "\n")
    return {"revision": number, "markdown": markdown_path, "json": json_path}
