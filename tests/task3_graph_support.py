"""Helpers of the Task 3 graph tests (foliochain#9): a fake vision model, demo answers and a CLI runner.

The fake model never calls an API: it hashes the attached document and answers from a table. Tests may read the
demo manifest to build that table (the graph itself never does).
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field

from foliochain.demo import build_month, load_manifest
from foliochain.task3 import cli
from foliochain.task3.toolbox import LocalToolBox

MONTH = "2026-11"
CENT = Decimal("0.01")
USAGE = {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120}


class FakeVisionModel(BaseChatModel):
    """Answers by the SHA-256 of the attached document; records every call; can fail at a given call."""

    answers: dict[str, Any] = Field(default_factory=dict)
    default: Any = None
    calls: list[str] = Field(default_factory=list)
    prompts: list[list[BaseMessage]] = Field(default_factory=list)
    fail_at_call: int | None = None
    fail_with: type[BaseException] = RuntimeError

    @property
    def _llm_type(self) -> str:
        return "fake-vision"

    def _generate(self, messages: list[BaseMessage], stop: Any = None, run_manager: Any = None, **kwargs: Any):
        blocks = [b for b in messages[-1].content if isinstance(b, dict) and b.get("type") in ("document", "image")]
        assert len(blocks) == 1, "one document or image block per call"
        digest = hashlib.sha256(base64.b64decode(blocks[0]["source"]["data"])).hexdigest()
        self.calls.append(digest)
        self.prompts.append(list(messages))
        if self.fail_at_call is not None and len(self.calls) == self.fail_at_call:
            raise self.fail_with("injected model failure")
        answer = self.answers.get(digest, self.default)
        text = answer if isinstance(answer, str) else json.dumps(answer)
        message = AIMessage(content=text, usage_metadata=dict(USAGE))
        return ChatResult(generations=[ChatGeneration(message=message)])


class FakeFactory:
    """A model factory that needs no API key."""

    def __init__(self, model: FakeVisionModel) -> None:
        self.model = model
        self.created = 0

    def check(self) -> None:
        pass

    def create(self) -> FakeVisionModel:
        self.created += 1
        return self.model


def demo_answers(month: str = MONTH, confidence: float = 0.95) -> dict[str, dict[str, Any]]:
    """What a perfect model would answer for each demo document, keyed by SHA-256 (from #3's in-memory build)."""
    manifest, files = build_month(month)
    answers = {}
    for doc in manifest.documents:
        answers[hashlib.sha256(files[doc.file]).hexdigest()] = answer_for(doc, confidence)
    return answers


def answer_for(doc: Any, confidence: float = 0.95) -> dict[str, Any]:
    return {
        "document_type": "invoice",
        "supplier": doc.supplier_id,
        "issue_date": doc.issue_date.isoformat(),
        "document_number": doc.invoice_number,
        "net": str(doc.net.quantize(CENT)),
        "vat_rate": str(doc.vat_rate),
        "vat": str(doc.vat.quantize(CENT)),
        "total": str(doc.gross.quantize(CENT)),
        "currency": doc.currency,
        "confidence": confidence,
    }


def demo_manifest(month: str = MONTH):
    return build_month(month)[0]


class FailingToolBox(LocalToolBox):
    """``folio-tools`` in process, failing once at the n-th call of one tool (or when ``when`` matches)."""

    def __init__(self, root: Path, tool: str, at: int = 1, when: Any = None) -> None:
        super().__init__(root)
        self.tool, self.at, self.when, self.count, self.failed = tool, at, when, 0, False

    async def call(self, name: str, **args: Any) -> dict[str, Any]:
        if name == self.tool and not self.failed:
            self.count += 1
            if (self.when is None and self.count == self.at) or (self.when is not None and self.when(args)):
                self.failed = True
                raise RuntimeError(f"injected failure in {name}")
        return await super().call(name, **args)


def toolbox_factory(box_class: Any = LocalToolBox, **kwargs: Any):
    @asynccontextmanager
    async def factory(workdir: Path):
        yield box_class(workdir, **kwargs)

    return factory


def run_cli(
    workdir: Path,
    model: FakeVisionModel,
    stdin: str = "",
    *,
    demo: bool = True,
    month: str = MONTH,
    tools: Any = None,
    generate: Any = None,
) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    argv = ["process", "--month", month, "--workdir", str(workdir)] + (["--demo"] if demo else [])
    kwargs: dict[str, Any] = {}
    if generate is not None:
        kwargs["generate"] = generate
    code = cli.main(
        argv,
        model_factory=FakeFactory(model),
        toolbox_factory=tools or toolbox_factory(),
        stdin=io.StringIO(stdin),
        stdout=out,
        stderr=err,
        **kwargs,
    )
    return code, out.getvalue(), err.getvalue()


def reports_dir(workdir: Path, month: str = MONTH) -> Path:
    return workdir / "output" / month / "reports"


def latest_json(workdir: Path, month: str = MONTH) -> dict[str, Any]:
    from foliochain.task3 import latest_report

    latest = latest_report(reports_dir(workdir, month), workdir=workdir)
    assert latest is not None
    return json.loads(latest.json.read_text())


def comparable(report: dict[str, Any]) -> dict[str, Any]:
    """A report without its timestamp and revision number."""
    return {k: v for k, v in report.items() if k not in ("created_at", "revision")}


def manifest_of(workdir: Path, month: str = MONTH):
    return load_manifest(workdir / month)
