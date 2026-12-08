"""Helpers of the Task 3 Q&A agent tests (foliochain#10): a scripted fake chat model, in-process month tools and
fictional processed months built with the #9 graph and its fake vision model. Nothing calls an API or the network.
"""

from __future__ import annotations

import io
import itertools
import json
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import StructuredTool, ToolException
from pydantic import Field
from task3_graph_support import FakeFactory, FakeVisionModel, run_cli
from task3_support import eml, expected_config, pdf, sha, write

from foliochain.task3 import cli
from foliochain.task3 import monthtools as mt
from foliochain.task3.server import AGENT_DESCRIPTIONS
from foliochain.task3.workspace import ToolInputError

MONTH = "2026-11"
OTHER_MONTH = "2026-12"
_ids = itertools.count(1)

Step = AIMessage | Callable[[list[BaseMessage]], AIMessage]


def tool_call(name: str, **args: Any) -> dict[str, Any]:
    return {"name": name, "args": args, "id": f"call-{next(_ids)}", "type": "tool_call"}


def calls(*items: dict[str, Any]) -> AIMessage:
    """One model response that asks for these tool calls."""
    return AIMessage(content="", tool_calls=list(items))


def last_tool_results(messages: list[BaseMessage]) -> list[ToolMessage]:
    """The tool messages after the latest AI message with tool calls."""
    found: list[ToolMessage] = []
    for message in reversed(messages):
        if isinstance(message, ToolMessage):
            found.append(message)
        elif isinstance(message, AIMessage):
            break
    return list(reversed(found))


def result_json(message: ToolMessage) -> dict[str, Any]:
    content = message.content
    if isinstance(content, list):
        content = "".join(b.get("text", "") for b in content if isinstance(b, dict))
    return json.loads(content)


class FakeAgentModel(BaseChatModel):
    """Answers from a script: each step is an ``AIMessage`` or a function of the messages so far.

    After the script it repeats ``then`` (a step) if set, else answers ``"done"``. Records the bound tool names and
    every prompt it got.
    """

    script: list[Any] = Field(default_factory=list)
    then: Any = None
    bound: list[str] = Field(default_factory=list)
    prompts: list[list[BaseMessage]] = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "fake-agent"

    def bind_tools(self, tools: Any, **kwargs: Any) -> FakeAgentModel:
        self.bound = [tool.name if hasattr(tool, "name") else tool["name"] for tool in tools]
        return self

    def _generate(self, messages: list[BaseMessage], stop: Any = None, run_manager: Any = None, **kwargs: Any):
        self.prompts.append(list(messages))
        step = self.script.pop(0) if self.script else self.then
        if step is None:
            step = AIMessage(content="done")
        message = step(list(messages)) if callable(step) else step
        if message.tool_calls:  # every call gets a fresh id, so a repeated step stays valid
            message = message.model_copy(
                update={"tool_calls": [c | {"id": f"call-{next(_ids)}"} for c in message.tool_calls]}
            )
        return ChatResult(generations=[ChatGeneration(message=message)])


def local_tools(workdir: Path, month: str, *, fail: str | None = None, counter: list[str] | None = None):
    """The agent's tools in process: :class:`MonthTools` methods as LangChain tools (a refusal is a ToolException).

    ``fail`` names a tool that raises ``RuntimeError``; ``counter`` collects the name of every executed call.
    """
    month_tools = mt.MonthTools(workdir, month)

    def make(name: str) -> StructuredTool:
        method = getattr(month_tools, name)

        def run(**kwargs: Any) -> str:
            if counter is not None:
                counter.append(name)
            if name == fail:
                raise RuntimeError("injected tool failure")
            try:
                return json.dumps(method(**kwargs))
            except ToolInputError as exc:
                raise ToolException(str(exc)) from None

        return StructuredTool.from_function(
            run, name=name, description=AGENT_DESCRIPTIONS[name], args_schema=_SCHEMAS[name], handle_tool_error=False
        )

    return [make(name) for name in mt.AGENT_TOOLS]


_SCHEMAS = {
    mt.QUERY: {
        "type": "object",
        "properties": {"month": {"type": "string"}, "sql": {"type": "string"}},
        "required": ["month", "sql"],
    },
    mt.TOTALS: {
        "type": "object",
        "properties": {"month": {"type": "string"}, "group_by": {"type": ["string", "null"]}},
        "required": ["month"],
    },
    mt.COMPLETENESS: {"type": "object", "properties": {"month": {"type": "string"}}, "required": ["month"]},
    mt.NON_COUNTED: {"type": "object", "properties": {"month": {"type": "string"}}, "required": ["month"]},
}


def local_tools_factory(**kwargs: Any):
    @asynccontextmanager
    async def factory(workdir: Path, month: str):
        yield local_tools(workdir, month, **kwargs)

    return factory


class CountingFactory(FakeFactory):
    """A model factory that needs no key and counts ``create`` (no model is built before the checks pass)."""


def ask_cli(
    workdir: Path | str,
    model: FakeAgentModel | None = None,
    *args: str,
    month: str = MONTH,
    stdin: str = "",
    tools: Any = None,
    factory: Any = "fake",
) -> tuple[int, str, str, Any]:
    out, err = io.StringIO(), io.StringIO()
    if factory == "fake":
        factory = CountingFactory(model or FakeAgentModel())
    code = cli.main(
        ["ask", "--workdir", str(workdir), "--month", month, *args],
        model_factory=factory,
        agent_tools_factory=tools or local_tools_factory(),
        stdin=io.StringIO(stdin),
        stdout=out,
        stderr=err,
    )
    return code, out.getvalue(), err.getvalue(), factory


# Fictional processed months


def fields(supplier="dodavatel-a", number="A-1", net="100.00", rate="0.23", vat="23.00", total="123.00", **extra):
    data = {
        "document_type": "invoice",
        "supplier": supplier,
        "issue_date": "2026-11-02",
        "document_number": number,
        "net": net,
        "vat_rate": rate,
        "vat": vat,
        "total": total,
        "currency": "EUR",
        "confidence": 0.95,
    }
    return data | extra


def fictional_month(workdir: Path, month: str, emails: dict[str, list[tuple[str, bytes]]], suppliers) -> None:
    """A month folder with an expected-suppliers config (with categories) and the given e-mails."""
    lines = expected_config(*suppliers).splitlines()
    config = []
    for line in lines:
        config.append(line)
        if line.startswith("  - id: "):
            config.append(f"    category: category-{line.split(': ', 1)[1]}")
    write(workdir / month / "expected-monthly.yaml", "\n".join(config) + "\n")
    for name, attachments in emails.items():
        write(
            workdir / month / "emails" / name,
            eml(subject=f"Invoice {name}", attachments=attachments, message_id=f"<{month}-{name}@example.invalid>"),
        )


# The special month: every rule of the counted and correction contract in one fictional month.
SPECIAL = {
    "original": (pdf("special-original"), fields()),
    "hash_duplicate": (None, None),  # the original's bytes in another e-mail
    "number_duplicate": (pdf("special-number-duplicate"), fields(number=" a-1 ")),
    "excluded": (pdf("special-excluded"), fields(supplier="dodavatel-b", number="X-9", confidence=0.5)),
    "receipt": (
        pdf("special-receipt"),
        fields(supplier="dodavatel-b", number="R-5", document_type="receipt", net=None, rate=None, vat=None,
               total="15.00"),
    ),  # fmt: skip
    "odd_rate": (pdf("special-odd-rate"), fields(supplier="dodavatel-c", number="C-3", net="50.00", rate="0.10",
                                                 vat="5.00", total="55.00")),  # fmt: skip
    "plain": (pdf("special-plain"), fields(supplier="dodavatel-b", number="B-7", net="10.00", rate="0.19",
                                           vat="1.90", total="11.90")),  # fmt: skip
}
SPECIAL_SUPPLIERS = ("dodavatel-a", "dodavatel-b", "dodavatel-d")


def special_month(workdir: Path, stdin: str = "exclude\n") -> dict[str, str]:
    """Process the special month up to the packaging gate (the excluded document excluded at the unclear gate).

    Returns the doc ids by role. Counted: original, receipt (no VAT breakdown), odd_rate (10 %), plain.
    """
    original = SPECIAL["original"][0]
    emails = {
        "a.eml": [("inv-a.pdf", original)],
        "b.eml": [("copy.pdf", original)],
        "c.eml": [("scan.pdf", SPECIAL["number_duplicate"][0])],
        "d.eml": [("excluded.pdf", SPECIAL["excluded"][0])],
        "e.eml": [("receipt.pdf", SPECIAL["receipt"][0])],
        "f.eml": [("odd-rate.pdf", SPECIAL["odd_rate"][0])],
        "g.eml": [("inv-b.pdf", SPECIAL["plain"][0])],
    }
    fictional_month(workdir, MONTH, emails, SPECIAL_SUPPLIERS)
    answers = {sha(data): answer for data, answer in SPECIAL.values() if data is not None}
    code, _, err = run_cli(workdir, FakeVisionModel(answers=answers), stdin, demo=False)
    assert code == 3 and "packaging_gate" in err, err
    from foliochain.task3.tools import document_id

    def doc(eml_name: str) -> str:
        source = f"{MONTH}/emails/{eml_name}"
        data = next(a for a in emails[eml_name])[1]
        return document_id(sha(data), source, 1)

    roles = ("original", "hash_duplicate", "number_duplicate", "excluded", "receipt", "odd_rate", "plain")
    return dict(zip(roles, (doc(name) for name in emails), strict=True))


def two_months(workdir: Path) -> None:
    """Two small processed months in one working directory, both past indexing (paused at the packaging gate)."""
    for month, number, label in ((MONTH, "N-1", "november"), (OTHER_MONTH, "D-1", "december")):
        data = pdf(f"two-months-{label}")
        fictional_month(workdir, month, {"a.eml": [("inv.pdf", data)]}, ("dodavatel-a",))
        answer = fields(number=number, issue_date=f"{month}-03")
        code, _, err = run_cli(workdir, FakeVisionModel(answers={sha(data): answer}), "", demo=False, month=month)
        assert code == 3, err
