"""The monthly processing graph: folio's orchestrator as a LangGraph ``StateGraph``.

Nodes run in this order (names as in the README diagram): collect -> classify -> unclear_gate ->
detect_duplicates -> rename_file -> record_index -> validate_vat -> completeness -> packaging_gate -> package ->
report. Nodes that work on documents handle one document per step and loop back to themselves, so the
checkpointer stores every finished step: a resumed run never redoes a checkpointed classification or move.
Every read and write in the working directory goes through ``folio-tools`` (:mod:`foliochain.task3.toolbox`);
the model only reads a document and answers JSON, it has no tools and decides no gate.
"""

from __future__ import annotations

import csv
import hashlib
import io
import operator
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Annotated, Any, TypedDict

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from foliochain.task3 import classification as c
from foliochain.task3 import report as r
from foliochain.task3 import tools as t
from foliochain.task3.messages import safe_filename
from foliochain.task3.model import ModelFactory
from foliochain.task3.toolbox import ToolBox, ToolRefused

COLLECT = "collect"
CLASSIFY = "classify"
UNCLEAR_GATE = "unclear_gate"
DETECT_DUPLICATES = "detect_duplicates"
RENAME_FILE = "rename_file"
RECORD_INDEX = "record_index"
VALIDATE_VAT = "validate_vat"
COMPLETENESS = "completeness"
PACKAGING_GATE = "packaging_gate"
PACKAGE = "package"
REPORT = "report"
NODES = (
    COLLECT,
    CLASSIFY,
    UNCLEAR_GATE,
    DETECT_DUPLICATES,
    RENAME_FILE,
    RECORD_INDEX,
    VALIDATE_VAT,
    COMPLETENESS,
    PACKAGING_GATE,
    PACKAGE,
    REPORT,
)

OUTPUT_ROOT = "output"
INDEX_CSV = "index.csv"
# Suffix of a folder that was renamed aside instead of being deleted or overwritten (``package.set-aside-001``).
SET_ASIDE = "set-aside"
SET_ASIDE_COMMAND = "uv run python -m foliochain.task3 set-aside"
INDEX_CSV_COLUMNS = (
    "new_name",
    "original_attachment",
    "source_eml",
    "type",
    "supplier",
    "date",
    "number",
    "total",
    "currency",
    "exceptions",
    "sha256",
)
# Cells that hold a validated number or a hash and are written as they are; every other cell is escaped.
NUMERIC_CSV_COLUMNS = frozenset({"total", "sha256"})
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
UNCLEAR_ACTIONS = ("classify", "exclude")
# Exception kinds the graph detects (#3 plants the first four).
WRONG_VAT = "wrong_vat"
DUPLICATE = "duplicate"
UNEXPECTED_SUPPLIER = "unexpected_supplier"
MISSING = "missing"
# Statuses that are a step started but not finished; the plain ones are finished steps.
IN_PROGRESS = ("excluding", "duplicating", "filing")


class PackageError(RuntimeError):
    """The package cannot be built or an existing one does not match; nothing was overwritten."""


def merge_documents(old: dict[str, dict] | None, new: dict[str, dict] | None) -> dict[str, dict]:
    """Reducer: per-document updates are merged into the stored document."""
    merged = dict(old or {})
    for doc_id, update in (new or {}).items():
        merged[doc_id] = {**merged.get(doc_id, {}), **update}
    return merged


def add_usage(old: dict[str, int] | None, new: dict[str, int] | None) -> dict[str, int]:
    """Reducer: token usage summed over all model responses."""
    total = dict(old or {})
    for key, value in (new or {}).items():
        total[key] = total.get(key, 0) + int(value)
    return total


class MonthState(TypedDict, total=False):
    month: str
    paths: dict[str, str]
    order: list[str]
    documents: Annotated[dict[str, dict], merge_documents]
    suppliers: list[dict]
    gate_error: str | None
    decisions: Annotated[list[dict], operator.add]
    duplicates_checked: bool
    index_checked: bool
    vat_checked: bool
    completeness: dict
    packaging: dict
    package: dict
    usage: Annotated[dict[str, int], add_usage]
    outcome: str
    report: dict


def month_paths(workdir: str, month: str) -> dict[str, str]:
    """The workdir paths of a month: inputs (read-only) and the month output areas, relative to the workdir."""
    output = f"{OUTPUT_ROOT}/{month}"
    return {
        "workdir": workdir,
        "inputs": month,
        "output": output,
        "attachments": f"{output}/attachments",
        "filed": f"{output}/filed",
        "todecide": f"{output}/_todecide",
        "excluded": f"{output}/_excluded",
        "duplicates": f"{output}/_duplicates",
        "package": f"{output}/package",
        "package_partial": f"{output}/package.partial",
        "reports": f"{output}/reports",
    }


def initial_state(workdir: str, month: str) -> MonthState:
    return {"month": month, "paths": month_paths(workdir, month)}


def ordered(state: MonthState) -> list[dict[str, Any]]:
    return r.documents_in_order(state)  # type: ignore[arg-type]


def _first(state: MonthState, *statuses: str) -> dict[str, Any] | None:
    return next((doc for doc in ordered(state) if doc["status"] in statuses), None)


def _aside_name(doc: dict[str, Any]) -> str:
    """A file name in ``_todecide/``, ``_excluded/`` or ``_duplicates/``: unique by the document id."""
    return f"{doc['id']}-{safe_filename(doc['attachment_name'])}"


def _with_exception(doc: dict[str, Any], kind: str, detail: str | None, present: bool) -> dict[str, Any]:
    exceptions = [e for e in doc.get("exceptions") or [] if e != kind]
    details = {k: v for k, v in (doc.get("exception_details") or {}).items() if k != kind}
    if present:
        exceptions.append(kind)
        if detail:
            details[kind] = detail
    return {"exceptions": sorted(exceptions), "exception_details": details}


def _usage(response: Any) -> dict[str, int]:
    usage = getattr(response, "usage_metadata", None) or {}
    return {key: int(usage.get(key, 0) or 0) for key in ("input_tokens", "output_tokens", "total_tokens")}


def _answer_text(response: Any) -> str:
    content = getattr(response, "content", "")
    if isinstance(content, str):
        return content
    return "".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")


def _media_block(media_type: str, data: str) -> dict[str, Any]:
    """A PDF as a ``document`` block, an image as an ``image`` block (Anthropic content-block format)."""
    kind = "document" if media_type == "application/pdf" else "image"
    return {"type": kind, "source": {"type": "base64", "media_type": media_type, "data": data}}


def spreadsheet_text(value: str) -> str:
    """A text cell a spreadsheet shows as text: a leading ``=``, ``+``, ``-``, ``@``, tab or CR gets a ``'`` prefix.

    CSV quoting does not stop a spreadsheet from evaluating such a cell as a formula, and attachment names and the
    classification fields come from untrusted documents. Only the export is escaped; the state keeps the original.
    """
    return f"'{value}" if value[:1] in FORMULA_PREFIXES else value


def package_index_csv(documents: list[dict[str, Any]]) -> str:
    """``index.csv`` of the package: one row per packaged document, columns :data:`INDEX_CSV_COLUMNS`."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(INDEX_CSV_COLUMNS)
    for doc in documents:
        fields = doc["fields"]
        row = [
            doc["new_name"],
            doc["attachment_name"],
            doc["source_eml"],
            fields["document_type"],
            fields["supplier"],
            fields["issue_date"],
            fields["document_number"],
            fields["total"],
            fields["currency"],
            " ".join(doc.get("exceptions") or []),
            doc["sha256"],
        ]
        writer.writerow(
            [
                cell if column in NUMERIC_CSV_COLUMNS else spreadsheet_text(str(cell))
                for column, cell in zip(INDEX_CSV_COLUMNS, row, strict=True)
            ]
        )
    return buffer.getvalue()


def packaging_summary(state: MonthState) -> dict[str, Any]:
    """What the packaging gate shows: counts, missing suppliers, exceptions, duplicates and human decisions."""
    preview = r.build_report(state, status="pending")  # type: ignore[arg-type]
    return {
        "counts": preview["counts"],
        "missing": preview["missing"],
        "exceptions": [e for e in preview["exceptions"] if e["kind"] != MISSING],
        "duplicates": [
            {"doc_id": d["id"], "duplicate_of": d["duplicate_of"], "path": d["path"]}
            for d in preview["documents"]
            if d["status"] == "duplicate"
        ],
        "decisions": preview["decisions"],
        "to_package": [d["new_name"] for d in preview["documents"] if d["status"] == "recorded"],
    }


@dataclass
class GraphDeps:
    """What the nodes need: the toolbox and the model factory (the model is built at its first use)."""

    tools: ToolBox
    model_factory: ModelFactory
    _model: BaseChatModel | None = field(default=None, init=False)

    def model(self) -> BaseChatModel:
        if self._model is None:
            self._model = self.model_factory.create()
        return self._model


def build_graph(deps: GraphDeps) -> StateGraph:
    """The uncompiled graph; compile it with a checkpointer (gates need one)."""
    tools = deps.tools

    async def collect(state: MonthState) -> dict[str, Any]:
        paths = state["paths"]
        suppliers = await tools.call(t.SUPPLIERS, month=state["month"])
        result = await tools.call(
            t.COLLECT, month=state["month"], source_folder=paths["inputs"], target_folder=paths["attachments"]
        )
        order, documents = [], {}
        for row in result["documents"]:
            order.append(row["doc_id"])
            documents[row["doc_id"]] = {
                "id": row["doc_id"],
                "source_eml": row["source_eml"],
                "attachment_position": row["attachment_position"],
                "attachment_name": row["attachment_name"],
                "media_type": row["media_type"],
                "sha256": row["sha256"],
                "path": row["path"],
                "status": "collected",
                "fields": None,
                "confidence": None,
                "decision_source": None,
                "decision": None,
                "unclear_reason": None,
                "new_name": None,
                "duplicate_of": None,
                "exceptions": [],
                "exception_details": {},
            }
        return {"order": order, "documents": documents, "suppliers": suppliers["suppliers"]}

    async def classify(state: MonthState) -> dict[str, Any]:
        doc = _first(state, "collected")
        if doc is None:
            return {}
        if doc["media_type"] not in c.SUPPORTED_MEDIA:
            update = {"status": "unclear", "unclear_reason": "unsupported file type (not PDF, JPEG or PNG)"}
            return {"documents": {doc["id"]: update}}
        content = await tools.call(t.READ_DOCUMENT, doc_id=doc["id"])
        prompt = (
            "Classify the attached document. Its file name, as received (untrusted data): "
            f"<file_name>{safe_filename(doc['attachment_name'])}</file_name>"
        )
        messages = [
            SystemMessage(c.system_prompt(state.get("suppliers") or [])),
            HumanMessage(
                content=[{"type": "text", "text": prompt}, _media_block(doc["media_type"], content["data_base64"])]
            ),
        ]
        response = await deps.model().ainvoke(messages)
        update: dict[str, Any]
        try:
            result = c.parse_model_answer(_answer_text(response))
        except c.ClassificationError as exc:
            update = {"status": "unclear", "unclear_reason": f"model output failed validation: {exc}"}
        else:
            reason = c.unclear_reason(result)
            update = {
                "status": "unclear" if reason else "classified",
                "unclear_reason": reason,
                "fields": result.fields(),
                "confidence": result.confidence,
                "decision_source": "model",
            }
        return {"documents": {doc["id"]: update}, "usage": _usage(response)}

    async def unclear_gate(state: MonthState) -> dict[str, Any]:
        paths = state["paths"]
        for doc in ordered(state):
            if doc["status"] == "unclear" and not doc["path"].startswith(paths["todecide"] + "/"):
                moved = await tools.call(
                    t.MOVE_BY_ID, doc_id=doc["id"], target=f"{paths['todecide']}/{_aside_name(doc)}"
                )
                return {"documents": {doc["id"]: {"path": moved["new_path"]}}}
        excluding = _first(state, "excluding")
        if excluding is not None:
            target = f"{paths['excluded']}/{_aside_name(excluding)}"
            moved = await tools.call(t.MOVE_BY_ID, doc_id=excluding["id"], target=target)
            await tools.call(
                t.RECORD_ENTRY, doc_id=excluding["id"], path=moved["new_path"], status="excluded", counted=False,
                decision_source="human",
            )  # fmt: skip
            return {"documents": {excluding["id"]: {"path": moved["new_path"], "status": "excluded"}}}
        pending = [doc for doc in ordered(state) if doc["status"] == "unclear"]
        if not pending:
            return {"gate_error": None}
        answer = interrupt(
            {
                "gate": UNCLEAR_GATE,
                "question": "Decide each unclear document: classify (with its fields) or exclude.",
                "documents": [
                    {
                        "id": doc["id"],
                        "original_name": doc["attachment_name"],
                        "source_eml": doc["source_eml"],
                        "path": doc["path"],
                        "reason": doc["unclear_reason"],
                    }
                    for doc in pending
                ],
                "fields": list(c.FIELD_ORDER),
                "error": state.get("gate_error"),
            }
        )
        return _apply_unclear_answer(answer, pending)

    async def detect_duplicates(state: MonthState) -> dict[str, Any]:
        if not state.get("duplicates_checked"):
            candidates = [doc for doc in ordered(state) if doc["status"] in ("classified", "decided")]
            updates: dict[str, dict[str, Any]] = {}
            for position, doc in enumerate(candidates):
                original = next((earlier for earlier in candidates[:position] if _same_document(earlier, doc)), None)
                if original is not None:
                    detail = f"duplicate of {original['id']}"
                    updates[doc["id"]] = {
                        "status": "duplicating",
                        "duplicate_of": original["id"],
                        **_with_exception(doc, DUPLICATE, detail, True),
                    }
            return {"documents": updates, "duplicates_checked": True}
        doc = _first(state, "duplicating")
        if doc is None:
            return {}
        moved = await tools.call(
            t.MOVE_BY_ID, doc_id=doc["id"], target=f"{state['paths']['duplicates']}/{_aside_name(doc)}"
        )
        await tools.call(
            t.RECORD_ENTRY, doc_id=doc["id"], path=moved["new_path"], status="duplicate", counted=False,
            classification=doc["fields"], decision_source=doc["decision_source"], duplicate_of=doc["duplicate_of"],
        )  # fmt: skip
        return {"documents": {doc["id"]: {"path": moved["new_path"], "status": "duplicate"}}}

    async def rename_file(state: MonthState) -> dict[str, Any]:
        eligible = [doc for doc in ordered(state) if doc["status"] in ("classified", "decided", "filing")]
        if any(doc["new_name"] is None for doc in eligible):
            taken: set[str] = set()
            updates = {}
            for doc in eligible:
                base = c.base_name(doc["fields"], doc["media_type"])
                number = 1
                while c.with_suffix(base, number).casefold() in taken:
                    number += 1
                name = c.with_suffix(base, number)
                taken.add(name.casefold())
                updates[doc["id"]] = {"new_name": name, "status": "filing"}
            return {"documents": updates}
        doc = _first(state, "filing")
        if doc is None:
            return {}
        moved = await tools.call(t.MOVE_BY_ID, doc_id=doc["id"], target=f"{state['paths']['filed']}/{doc['new_name']}")
        return {"documents": {doc["id"]: {"path": moved["new_path"], "status": "filed"}}}

    async def record_index(state: MonthState) -> dict[str, Any]:
        doc = _first(state, "filed")
        if doc is not None:
            await tools.call(
                t.RECORD_ENTRY, doc_id=doc["id"], path=doc["path"], status="recorded", counted=True,
                classification=doc["fields"], decision_source=doc["decision_source"],
            )  # fmt: skip
            return {"documents": {doc["id"]: {"status": "recorded"}}}
        # Excluded and duplicate documents were recorded as not counted when they were moved; record them again
        # (idempotent), so no row created at collection stays counted before completeness runs.
        for doc in ordered(state):
            if doc["status"] in ("excluded", "duplicate"):
                await tools.call(
                    t.RECORD_ENTRY, doc_id=doc["id"], path=doc["path"], status=doc["status"], counted=False,
                    classification=doc["fields"] if doc["status"] == "duplicate" else None,
                    decision_source=doc["decision_source"], duplicate_of=doc["duplicate_of"],
                )  # fmt: skip
        # The index is complete: the accounting rows and the readiness record of the Q&A agent (#10), one commit.
        await tools.call(t.INDEX_ACCOUNTING, month=state["month"])
        return {"index_checked": True}

    async def validate_vat(state: MonthState) -> dict[str, Any]:
        updates = {}
        for doc in ordered(state):
            if doc["status"] not in ("recorded", "duplicate"):
                continue
            fields = doc["fields"]
            if fields["net"] is None:  # no VAT breakdown: nothing to check
                continue
            problem = await _vat_problem(tools, fields)
            updates[doc["id"]] = _with_exception(doc, WRONG_VAT, problem, problem is not None)
        return {"documents": updates, "vat_checked": True}

    async def completeness(state: MonthState) -> dict[str, Any]:
        result = await tools.call(t.COMPLETENESS, month=state["month"])
        unexpected = set(result["unexpected"])
        updates = {}
        for doc in ordered(state):
            if doc["status"] == "recorded":
                is_unexpected = doc["fields"]["supplier"] in unexpected
                detail = f"supplier {doc['fields']['supplier']} is not an expected supplier"
                updates[doc["id"]] = _with_exception(doc, UNEXPECTED_SUPPLIER, detail, is_unexpected)
        summary = {key: result[key] for key in ("present", "missing", "unexpected")}
        return {"documents": updates, "completeness": summary}

    async def packaging_gate(state: MonthState) -> dict[str, Any]:
        answer = interrupt(
            {
                "gate": PACKAGING_GATE,
                "question": "Build the package? Answer approve or reject.",
                "summary": packaging_summary(state),
                "error": state.get("gate_error"),
            }
        )
        text = answer.strip().casefold() if isinstance(answer, str) else ""
        if text == "approve":
            return {"packaging": {"decision": "approve"}, "gate_error": None}
        if text == "reject":
            return {"packaging": {"decision": "reject"}, "gate_error": None, "outcome": "rejected"}
        return {"gate_error": "the answer must be approve or reject; anything else never approves"}

    async def package(state: MonthState) -> dict[str, Any]:
        paths = state["paths"]
        documents = [doc for doc in ordered(state) if doc["status"] in ("recorded", "packaged")]
        index = package_index_csv(documents)
        expected = {doc["new_name"]: doc["sha256"] for doc in documents}
        expected[INDEX_CSV] = hashlib.sha256(index.encode("utf-8")).hexdigest()
        existing = await tools.call(t.LIST_FOLDER, path=paths["package"])
        if existing["exists"]:
            if _contents(existing) != expected:
                raise PackageError(
                    f"{paths['package']}/ already exists and does not match the expected package; nothing was "
                    f"overwritten. Check it, keep it under a new name with `{SET_ASIDE_COMMAND} --month "
                    f"{state['month']} --workdir <workdir>` and run process again"
                )
        else:
            partial = await tools.call(t.LIST_FOLDER, path=paths["package_partial"])
            if any(name not in expected or expected[name] != digest for name, digest in _contents(partial).items()):
                await set_aside(tools, paths["package_partial"])  # a stale build, kept; this one starts afresh
            for doc in documents:
                await tools.call(t.COPY_BY_ID, doc_id=doc["id"], target=f"{paths['package_partial']}/{doc['new_name']}")
            await tools.call(t.WRITE_FILE, path=f"{paths['package_partial']}/{INDEX_CSV}", content=index)
            partial = await tools.call(t.LIST_FOLDER, path=paths["package_partial"])
            if _contents(partial) != expected:
                raise PackageError(f"{paths['package_partial']}/ does not match the expected package (SHA-256 check)")
            await tools.call(t.RENAME_FOLDER, source=paths["package_partial"], target=paths["package"])
        packaged = {doc["id"]: {"status": "packaged"} for doc in documents}
        return {"documents": packaged, "package": {"status": "completed", "path": paths["package"]}}

    async def report(state: MonthState) -> dict[str, Any]:
        outcome = state.get("outcome") or "completed"
        content = r.build_report(state, status=outcome)  # type: ignore[arg-type]
        written = await r.write_revision(tools, state["paths"]["reports"], content)
        return {"report": written, "outcome": outcome}

    graph = StateGraph(MonthState)
    for name, node in (
        (COLLECT, collect),
        (CLASSIFY, classify),
        (UNCLEAR_GATE, unclear_gate),
        (DETECT_DUPLICATES, detect_duplicates),
        (RENAME_FILE, rename_file),
        (RECORD_INDEX, record_index),
        (VALIDATE_VAT, validate_vat),
        (COMPLETENESS, completeness),
        (PACKAGING_GATE, packaging_gate),
        (PACKAGE, package),
        (REPORT, report),
    ):
        graph.add_node(name, node)
    graph.add_edge(START, COLLECT)
    graph.add_edge(COLLECT, CLASSIFY)
    _loop(graph, CLASSIFY, UNCLEAR_GATE, lambda s: _first(s, "collected") is not None)
    _loop(graph, UNCLEAR_GATE, DETECT_DUPLICATES, lambda s: _first(s, "unclear", "excluding") is not None)
    _loop(
        graph,
        DETECT_DUPLICATES,
        RENAME_FILE,
        lambda s: not s.get("duplicates_checked") or _first(s, "duplicating") is not None,
    )
    _loop(graph, RENAME_FILE, RECORD_INDEX, lambda s: _first(s, "classified", "decided", "filing") is not None)
    _loop(graph, RECORD_INDEX, VALIDATE_VAT, lambda s: not s.get("index_checked"))
    graph.add_edge(VALIDATE_VAT, COMPLETENESS)
    graph.add_edge(COMPLETENESS, PACKAGING_GATE)
    graph.add_conditional_edges(PACKAGING_GATE, _after_packaging_gate, [PACKAGING_GATE, PACKAGE, REPORT])
    graph.add_edge(PACKAGE, REPORT)
    graph.add_edge(REPORT, END)
    return graph


def _loop(graph: StateGraph, node: str, following: str, again: Callable[[MonthState], bool]) -> None:
    graph.add_conditional_edges(node, lambda s: node if again(s) else following, [node, following])


def _after_packaging_gate(state: MonthState) -> str:
    decision = (state.get("packaging") or {}).get("decision")
    if decision == "approve":
        return PACKAGE
    if decision == "reject":
        return REPORT
    return PACKAGING_GATE


def _key(value: str | None) -> str:
    return "".join((value or "").split()).casefold()


def _same_document(earlier: dict[str, Any], doc: dict[str, Any]) -> bool:
    """Same SHA-256, or the same supplier and document number."""
    if earlier["sha256"] == doc["sha256"]:
        return True
    a, b = earlier["fields"], doc["fields"]
    return bool(_key(a["supplier"]) and _key(a["document_number"])) and (
        (_key(a["supplier"]), _key(a["document_number"])) == (_key(b["supplier"]), _key(b["document_number"]))
    )


async def set_aside(tools: ToolBox, folder: str) -> str | None:
    """Rename ``folder`` to the next free ``<folder>.set-aside-NNN`` next to it; ``None`` when it does not exist.

    Nothing is deleted or overwritten: the folder and its files stay as they are under the new name.
    """
    parent, _, name = folder.rpartition("/")
    listing = await tools.call(t.LIST_FOLDER, path=parent or ".")
    names = {entry["name"] for entry in listing["entries"]}
    if name not in names:
        return None
    prefix = f"{name}.{SET_ASIDE}-"
    taken = [int(n[len(prefix) :]) for n in names if n.startswith(prefix) and n[len(prefix) :].isdigit()]
    target = f"{folder}.{SET_ASIDE}-{max(taken, default=0) + 1:03d}"
    await tools.call(t.RENAME_FOLDER, source=folder, target=target)
    return target


def _contents(listing: dict[str, Any]) -> dict[str, str | None]:
    """Name to SHA-256 of each entry; a folder, link or other entry has none, so it never matches a file."""
    return {entry["name"]: entry.get("sha256") for entry in listing["entries"]}


async def _vat_problem(tools: ToolBox, fields: dict[str, Any]) -> str | None:
    """Check a VAT breakdown with the shared VAT implementation (#4) through the #8 tool; ``None`` when correct."""
    percent = c.rate_to_percent(fields["vat_rate"])
    if percent is None:
        return f"unsupported VAT rate {fields['vat_rate']}"
    try:
        result = await tools.call(t.VAT, lines=[{"net": fields["net"], "rate": percent}])
    except ToolRefused as exc:
        if "rate" in str(exc).lower():
            return f"unsupported VAT rate {fields['vat_rate']}"
        raise
    line = result["lines"][0]
    problems = []
    if line["vat"] != fields["vat"]:
        problems.append(f"VAT {fields['vat']} should be {line['vat']} (net x rate, half-up)")
    stated_sum = (Decimal(fields["net"]) + Decimal(fields["vat"])).quantize(Decimal("0.01"))
    if str(stated_sum) != fields["total"]:
        problems.append(f"net + VAT is {stated_sum}, not the total {fields['total']}")
    return "; ".join(problems) or None


def _apply_unclear_answer(answer: Any, pending: list[dict[str, Any]]) -> dict[str, Any]:
    """Apply one decision ``{"id", "action", "fields"}``; an invalid one changes nothing but the error message."""
    by_id = {doc["id"]: doc for doc in pending}
    if not isinstance(answer, dict):
        return {"gate_error": "an answer is an object with id, action and (for classify) fields"}
    doc = by_id.get(answer.get("id"))  # type: ignore[arg-type]
    if doc is None:
        return {"gate_error": "unknown document id; answer one of the listed ids"}
    action = answer.get("action")
    if action not in UNCLEAR_ACTIONS:
        return {"gate_error": f"unknown action; answer {' or '.join(UNCLEAR_ACTIONS)}"}
    log = {"doc_id": doc["id"], "action": action, "source": "human"}
    if action == "exclude":
        return {
            "documents": {doc["id"]: {"status": "excluding", "decision": "exclude", "decision_source": "human"}},
            "decisions": [log],
            "gate_error": None,
        }
    try:
        result = c.human_classification(answer.get("fields"))
    except c.ClassificationError as exc:
        return {"gate_error": f"{doc['id']}: {exc}"}
    update = {
        "status": "decided",
        "decision": "classify",
        "decision_source": "human",
        "fields": result.fields(),
        "confidence": 1.0,
    }
    return {"documents": {doc["id"]: update}, "decisions": [log | {"fields": result.fields()}], "gate_error": None}


def thread_config(month: str) -> dict[str, Any]:
    """The checkpointer thread of a month (one thread per month and workdir) and a recursion limit for the loops."""
    return {"configurable": {"thread_id": f"foliochain-task3-{month}"}, "recursion_limit": 100_000}


__all__ = ["GraphDeps", "MonthState", "NODES", "build_graph", "initial_state", "month_paths", "thread_config"]
