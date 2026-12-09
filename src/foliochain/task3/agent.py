"""The Q&A agent of Task 3 (#10): a LangChain ReAct agent on Claude over the month-bound ``folio-tools`` tools.

:func:`build_agent` uses ``langchain.agents.create_agent`` (LangChain 1.x; ``langgraph.prebuilt.create_react_agent``
is deprecated) with an injected chat model, the allowlisted tools and two middlewares: :class:`StepBudget` (at most
:data:`TOOL_CALL_BUDGET` tool calls per question, every call of a batch counted, an oversized batch runs no call)
and a tool error handler that returns any tool failure to the model as an error tool message. A LangGraph
recursion limit is an extra safeguard; hitting it ends the question like the budget.

:func:`ask` runs one question with the in-memory session history and returns the answer text with the tool calls
behind it, built from the agent's messages (never from the model's text).
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from importlib import resources
from typing import Any

from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware, AgentState, ToolErrorMiddleware, hook_config
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.tools import BaseTool, ToolException
from langgraph.errors import GraphRecursionError

from foliochain.task3.workspace import ToolInputError

TOOL_CALL_BUDGET = 10
# Each tool round is a model step, the budget check and a tool step; the limit leaves room for the final answer.
RECURSION_LIMIT = 3 * TOOL_CALL_BUDGET + 10
BUDGET_MESSAGE_NAME = "step_budget"
CAP_MESSAGE = (
    f"Stopped: answering this question needs more than {TOOL_CALL_BUDGET} tool calls (the step budget per "
    "question), so it has no answer. Ask a narrower question."
)
PROMPT_FILE = "answer-month.md"
MONTH_MARKER = "{{MONTH}}"
SUMMARY_LENGTH = 300

_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def system_prompt(month: str) -> str:
    template = resources.files("foliochain.task3").joinpath("prompts", PROMPT_FILE).read_text(encoding="utf-8")
    return template.replace(MONTH_MARKER, month)


def _since_question(messages: Sequence[BaseMessage]) -> list[BaseMessage]:
    """The messages after the latest human message: the current question's run."""
    for position in range(len(messages) - 1, -1, -1):
        if isinstance(messages[position], HumanMessage):
            return list(messages[position + 1 :])
    return list(messages)


class StepBudget(AgentMiddleware):
    """At most ``budget`` tool calls per question; a batch that does not fit runs none of its calls.

    The count is taken from the messages since the question, so every question of a session starts afresh.
    """

    def __init__(self, budget: int = TOOL_CALL_BUDGET) -> None:
        super().__init__()
        self.budget = budget

    @hook_config(can_jump_to=["end"])
    def after_model(self, state: AgentState, runtime: Any) -> dict[str, Any] | None:
        run = _since_question(state["messages"])
        if not run or not isinstance(run[-1], AIMessage) or not run[-1].tool_calls:
            return None
        used = sum(len(m.tool_calls) for m in run[:-1] if isinstance(m, AIMessage))
        if used + len(run[-1].tool_calls) <= self.budget:
            return None
        skipped = [
            ToolMessage(
                content=f"Not run: the step budget of {self.budget} tool calls for this question is used up.",
                tool_call_id=call["id"],
                name=call["name"],
                status="error",
            )
            for call in run[-1].tool_calls
        ]
        return {"messages": [*skipped, AIMessage(content=CAP_MESSAGE, name=BUDGET_MESSAGE_NAME)], "jump_to": "end"}

    @hook_config(can_jump_to=["end"])
    async def aafter_model(self, state: AgentState, runtime: Any) -> dict[str, Any] | None:
        return self.after_model(state, runtime)


def _tool_error(exc: Exception, request: Any) -> str:
    """Any tool failure goes back to the model; a refusal keeps its (safe) message, anything else only its type."""
    name = request.tool_call.get("name")
    if isinstance(exc, ToolException | ToolInputError):
        return f"Tool {name} refused the call: {exc}"
    return f"Tool {name} failed ({type(exc).__name__}); nothing was changed."


def build_agent(model: BaseChatModel, tools: Sequence[BaseTool], month: str) -> Any:
    """The compiled ReAct agent: ``model`` with exactly ``tools`` bound, the month's system prompt and the budget."""
    return create_agent(
        model,
        tools=list(tools),
        system_prompt=system_prompt(month),
        middleware=[StepBudget(), ToolErrorMiddleware(on_error=_tool_error)],
        name="foliochain-ask",
    )


@dataclass(frozen=True)
class ToolUse:
    name: str
    args: dict[str, Any]
    summary: str
    error: bool


@dataclass
class Answer:
    text: str
    tools: list[ToolUse]
    capped: bool
    history: list[BaseMessage] = field(default_factory=list)


async def ask(agent: Any, history: Sequence[BaseMessage], question: str) -> Answer:
    """Answer one question; the returned history (in memory only) carries the session to the next question."""
    messages: list[BaseMessage] = [*history, HumanMessage(content=question)]
    last: list[BaseMessage] = messages
    try:
        async for values in agent.astream(
            {"messages": messages}, config={"recursion_limit": RECURSION_LIMIT}, stream_mode="values"
        ):
            last = values["messages"]
    except GraphRecursionError:
        run = _since_question(last)
        cap = AIMessage(content=CAP_MESSAGE, name=BUDGET_MESSAGE_NAME)
        return Answer(CAP_MESSAGE, tool_uses(run), True, [*messages, cap])
    run = _since_question(last)
    final = next((m for m in reversed(run) if isinstance(m, AIMessage) and not m.tool_calls), None)
    capped = final is not None and final.name == BUDGET_MESSAGE_NAME
    text = message_text(final) if final is not None else ""
    return Answer(text or "(no answer)", tool_uses(run), capped, list(last))


def message_text(message: BaseMessage) -> str:
    content = message.content
    if isinstance(content, str):
        return content
    return "".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")


def tool_uses(run: Sequence[BaseMessage]) -> list[ToolUse]:
    """Each tool call of the run with its arguments and a short summary of its tool message, in call order."""
    results = {m.tool_call_id: m for m in run if isinstance(m, ToolMessage)}
    uses = []
    for message in run:
        if not isinstance(message, AIMessage):
            continue
        for call in message.tool_calls:
            result = results.get(call["id"])
            if result is None:
                uses.append(ToolUse(call["name"], dict(call["args"]), "no result", True))
                continue
            error = result.status == "error"
            uses.append(ToolUse(call["name"], dict(call["args"]), summarize(message_text(result), error), error))
    return uses


def summarize(content: str, error: bool) -> str:
    """One line about a tool result: the key facts of the known result shapes, else compact JSON, shortened."""
    if error:
        return _short(f"error: {content}")
    try:
        data = json.loads(content)
    except json.JSONDecodeError:
        return _short(content)
    if not isinstance(data, dict):
        return _short(json.dumps(data, ensure_ascii=True, separators=(",", ":")))
    parts = []
    if "rows" in data:
        parts.append(f"{data.get('row_count')} row(s)" + (" (truncated)" if data.get("truncated") else ""))
        parts.append(json.dumps(data["rows"][:3], ensure_ascii=True, separators=(",", ":")))
    elif "totals" in data:
        parts.append(f"complete={str(data.get('complete')).lower()}")
        parts += [f"{t['currency']} net {t['net']} vat {t['vat']} gross {t['gross']}" for t in data["totals"]]
        if data.get("omitted"):
            omitted = ", ".join(f"{o['supplier']} {o['document_number']}" for o in data["omitted"])
            parts.append(f"omitted: {omitted}")
        if data.get("discrepancies"):
            parts.append(f"discrepancies: {', '.join(d['document_number'] for d in data['discrepancies'])}")
        if data.get("groups"):
            key = data.get("group_by")
            parts.append(f"{len(data['groups'])} groups by {key}")
    elif "missing" in data:
        parts.append(f"present {len(data.get('present') or [])}, missing {data['missing']}")
        parts.append(f"unexpected {data.get('unexpected')}")
    elif "documents" in data:
        docs = data["documents"]
        listed = ", ".join(f"{d.get('supplier')} {d.get('document_number')} ({d.get('reason')})" for d in docs)
        parts.append(f"{len(docs)} non-counted: {listed}" if docs else "0 non-counted documents")
    else:
        parts.append(json.dumps(data, ensure_ascii=True, separators=(",", ":")))
    return _short("; ".join(parts))


def _short(text: str) -> str:
    """One printable line of at most :data:`SUMMARY_LENGTH` characters (untrusted text never moves the cursor)."""
    line = " ".join(_CONTROL_RE.sub(" ", text).split())
    return line if len(line) <= SUMMARY_LENGTH else line[: SUMMARY_LENGTH - 3] + "..."


def printable(text: str) -> str:
    """Text for the terminal: control characters (escape sequences from untrusted content) become spaces."""
    return _CONTROL_RE.sub(" ", text.replace("\r\n", "\n")).replace("\t", " ")
