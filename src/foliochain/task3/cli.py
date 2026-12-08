"""CLI: ``python -m foliochain.task3 process --month YYYY-MM --workdir DIR [--demo]``.

Runs (or resumes) the monthly graph of one month with a SQLite checkpointer in ``<workdir>/.foliochain/``.
Gate answers are read line by line from stdin, the same from a terminal or a pipe. Exit codes: 0 finished
(approved, rejected or already finished), 2 usage or configuration error, 3 stdin ended at a pending gate,
4 a step failed or the run could not start or continue (the checkpoint database cannot be opened or read,
folio-tools did not start; nothing is deleted and a re-run resumes), 130 Ctrl-C (the checkpoint is kept).

``python -m foliochain.task3 set-aside --month YYYY-MM --workdir DIR`` is the one recovery that needs a decision:
it renames a ``package/`` that does not match the expected package to ``package.set-aside-NNN/`` (nothing is
deleted), so that ``process`` can build the package again. Repeating it is harmless.

``python -m foliochain.task3 ask --workdir DIR --month YYYY-MM ["question"]`` answers questions about a month the
graph has indexed (#10), with the ReAct agent over the month-bound read-only ``folio-tools`` tools: one question, or
an interactive session without one. Exit codes: 0 answered (or the session ended), 2 the month cannot be asked
about (checked in order: the month, the working directory, a corrupt state, no readiness record, another month,
the API key; no model call), 4 the tools or the model failed, 5 the step budget ended the question.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Callable, Sequence
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Any, TextIO

from langchain_core.messages import BaseMessage
from langchain_core.tools import BaseTool
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.types import Command

from foliochain.config import LAUNCHER, MissingApiKeyError
from foliochain.demo import InvalidMonthError, generate_month, parse_month
from foliochain.task3 import agent as a
from foliochain.task3 import classification as c
from foliochain.task3 import graph as g
from foliochain.task3 import prepare as p
from foliochain.task3 import processed
from foliochain.task3 import tools as t
from foliochain.task3.model import LiveAgentModelFactory, LiveModelFactory, ModelFactory
from foliochain.task3.report import build_report, latest_report, write_revision
from foliochain.task3.toolbox import ToolBox, ToolRefused, mcp_toolbox

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_EOF = 3
EXIT_FAILED = 4
EXIT_CAPPED = 5
EXIT_INTERRUPTED = 130
PROG = "python -m foliochain.task3"

ToolBoxFactory = Callable[[Path], AbstractAsyncContextManager[ToolBox]]
AgentToolsFactory = Callable[[Path, str], AbstractAsyncContextManager[list[BaseTool]]]
END_WORDS = ("exit",)


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # one line on stderr and exit code 2
        self.exit(EXIT_USAGE, f"{self.prog}: error: {message}\n")


class _Io:
    def __init__(self, stdin: TextIO, stdout: TextIO, stderr: TextIO) -> None:
        self.stdin, self.stdout, self.stderr = stdin, stdout, stderr

    def say(self, text: str = "") -> None:
        print(text, file=self.stdout, flush=True)

    def error(self, text: str) -> None:
        print(f"{PROG}: error: {text}", file=self.stderr, flush=True)

    def ask(self, prompt: str) -> str | None:
        """One line from stdin without its line end, or ``None`` at EOF."""
        print(prompt, end="", file=self.stdout, flush=True)
        line = self.stdin.readline()
        if line == "":
            self.say()
            return None
        return line.rstrip("\r\n")


def main(
    argv: Sequence[str] | None = None,
    *,
    model_factory: ModelFactory | None = None,
    toolbox_factory: ToolBoxFactory | None = None,
    agent_tools_factory: AgentToolsFactory | None = None,
    generate: p.Generate = generate_month,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    io = _Io(stdin or sys.stdin, stdout or sys.stdout, stderr or sys.stderr)
    parser = _Parser(prog=PROG, description="Task 3: process one accounting month with the LangGraph graph.")
    commands = parser.add_subparsers(dest="command", required=True)
    process = commands.add_parser("process", help="process (or resume) one month")
    process.add_argument("--month", required=True, help="the month as YYYY-MM")
    process.add_argument("--workdir", required=True, type=Path, help="working directory (created if missing)")
    process.add_argument("--demo", action="store_true", help="prepare the fictional demo month if it has no inputs")
    set_aside = commands.add_parser(
        "set-aside", help="keep a package/ that does not match under package.set-aside-NNN/ (nothing is deleted)"
    )
    set_aside.add_argument("--month", required=True, help="the month as YYYY-MM")
    set_aside.add_argument("--workdir", required=True, type=Path, help="the working directory of process")
    ask = commands.add_parser("ask", help="ask the Q&A agent about a processed month (interactive without a question)")
    ask.add_argument("--workdir", required=True, type=Path, help="the working directory of process")
    ask.add_argument("--month", required=True, help="the processed month as YYYY-MM")
    ask.add_argument("question", nargs="?", help="one question; without it an interactive session starts")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:  # argparse already printed the message
        return EXIT_USAGE if exc.code else EXIT_OK
    try:
        parse_month(args.month)
    except InvalidMonthError as exc:
        io.error(str(exc))
        return EXIT_USAGE
    if args.command == "set-aside":
        try:
            return asyncio.run(_set_aside_package(args.month, args.workdir, toolbox_factory or mcp_toolbox, io))
        except KeyboardInterrupt:
            io.error("interrupted (Ctrl-C); run the same command again")
            return EXIT_INTERRUPTED
    if args.command == "ask":
        try:
            return _ask(args.month, args.workdir, args.question, model_factory, agent_tools_factory, io)
        except KeyboardInterrupt:
            io.error("interrupted (Ctrl-C)")
            return EXIT_INTERRUPTED
    factory = model_factory or LiveModelFactory()
    try:
        factory.check()
    except MissingApiKeyError as exc:
        io.error(str(exc))
        return EXIT_USAGE
    try:
        return _process(args.month, args.workdir, args.demo, factory, toolbox_factory or mcp_toolbox, generate, io)
    except KeyboardInterrupt:
        io.error("interrupted (Ctrl-C); the checkpoint is kept, run the same command again to continue")
        return EXIT_INTERRUPTED


def _process(
    month: str,
    workdir_arg: Path,
    demo: bool,
    factory: ModelFactory,
    toolbox_factory: ToolBoxFactory,
    generate: p.Generate,
    io: _Io,
) -> int:
    try:
        workdir_arg.mkdir(parents=True, exist_ok=True)
        workdir = workdir_arg.resolve(strict=True)
        checkpoints = p.checkpoint_db(workdir)
    except (OSError, p.PreparationError) as exc:
        io.error(f"cannot use the working directory {workdir_arg}: {exc}")
        return EXIT_USAGE
    inputs = p.inputs_dir(workdir, month)
    if not inputs.is_dir():
        if inputs.exists() or inputs.is_symlink():
            io.error(f"the input location {month}/ in the working directory is not a folder")
            return EXIT_USAGE
        if not demo:
            io.error(
                f"month {month} has no inputs in {workdir_arg} (expected the folder {month}/ with .eml e-mails); "
                f"use --demo to prepare the fictional demo month: {demo_command(month, workdir)}"
            )
            return EXIT_USAGE
        io.say(f"Preparing the fictional demo month {month} ...")
        try:
            p.prepare_demo_month(workdir, month, generate)
        except Exception as exc:  # any failure of the generator or the rename is exit 4
            io.error(f"demo preparation failed: {exc}; the inputs were not created, run the same command again")
            return EXIT_FAILED
    return asyncio.run(_run_graph(month, workdir, checkpoints, factory, toolbox_factory, io))


class _Stage:
    """What the CLI is doing outside a graph step, named in the error when that fails."""

    def __init__(self) -> None:
        self.name = "opening the checkpoint database"


async def _run_graph(
    month: str, workdir: Path, checkpoints: Path, factory: ModelFactory, toolbox_factory: ToolBoxFactory, io: _Io
) -> int:
    """Run or resume the month; a failure outside a graph step (SQLite, starting folio-tools, reading the checkpoint)
    is exit 4 with the error on stderr. Nothing is deleted or reset: a re-run starts from the same state."""
    stage = _Stage()
    try:
        async with AsyncSqliteSaver.from_conn_string(str(checkpoints)) as saver:
            stage.name = "starting folio-tools"
            async with toolbox_factory(workdir) as tools:
                code = await _drive_graph(month, workdir, saver, tools, factory, io, stage)
                stage.name = "stopping folio-tools"
            stage.name = "closing the checkpoint database"
        return code
    except Exception as exc:  # the CLI's error contract: one message, an exit code, no traceback
        io.error(
            f"{stage.name} failed: {type(exc).__name__}: {exc}. The checkpoint database "
            f"{p.STATE_DIR}/{p.CHECKPOINT_DB} and the working directory were kept as they are; run the same command "
            "again to continue."
        )
        return EXIT_FAILED


async def _drive_graph(
    month: str, workdir: Path, saver: AsyncSqliteSaver, tools: ToolBox, factory: ModelFactory, io: _Io, stage: _Stage
) -> int:
    config = g.thread_config(month)
    reports_dir = workdir / g.month_paths(str(workdir), month)["reports"]
    app = g.build_graph(g.GraphDeps(tools, factory)).compile(checkpointer=saver)
    stage.name = "reading the checkpoint"
    snapshot = await app.aget_state(config)
    payload: Any
    if not snapshot.values or (not snapshot.next and "order" not in snapshot.values):
        stage.name = "checking the inputs of the month"
        missing = await _missing_inputs(tools, month)
        if missing:
            command = demo_command(month, demo_workdir(workdir))
            io.error(
                f"month {month} has no inputs in {workdir}: {missing}. Nothing was changed; --demo never "
                f"fills an existing {month}/ folder. To run the fictional demo month in a separate working "
                f"directory instead (repeating it is harmless), run: {command}"
            )
            return EXIT_USAGE
        payload = g.initial_state(str(workdir), month)  # nothing collected yet: start (again)
    elif not snapshot.next and snapshot.values.get("report"):
        return _finished(io, snapshot.values, reports_dir, workdir, already=True)
    elif not snapshot.next:  # ended without a report: write it now from the checkpointed state
        io.say(f"Month {month} ended without a report; writing the report again ...")
        stage.name = "updating the checkpoint"
        await app.aupdate_state(config, {"report": None}, as_node=g.PACKAGE)  # next step: report
        payload = None
    elif snapshot.interrupts:
        answer = _answer_gate(io, snapshot.interrupts[0].value)
        if answer is None:
            return _eof(io, snapshot.interrupts[0].value)
        payload = Command(resume=answer)
    else:
        io.say(f"Resuming month {month} at step {snapshot.next[0]} ...")
        payload = None
    while True:
        try:
            await app.ainvoke(payload, config, durability="sync")  # every step on disk before the next
        except Exception as exc:  # any step failure: report it, keep the checkpoint, exit 4
            stage.name = "reporting the failed step"
            return await _failed(io, app, config, tools, exc)
        stage.name = "reading the checkpoint"
        snapshot = await app.aget_state(config)
        if snapshot.interrupts:
            question = snapshot.interrupts[0].value
            answer = _answer_gate(io, question)
            if answer is None:
                return _eof(io, question)
            payload = Command(resume=answer)
            continue
        return _finished(io, snapshot.values, reports_dir, workdir, already=False)


async def _missing_inputs(tools: ToolBox, month: str) -> str | None:
    """Why the existing input folder cannot start a run (no ``.eml`` e-mail or no supplier config), checked by tools."""
    try:
        await tools.call(t.SUPPLIERS, month=month)
    except ToolRefused as exc:
        return str(exc)
    pending = [month]
    while pending:  # the folders collection walks; links are not followed, as in collection
        listing = await tools.call(t.LIST_FOLDER, path=pending.pop(), hashes=False)  # metadata only, no file opened
        for entry in listing["entries"]:
            name = f"{listing['path']}/{entry['name']}"
            if entry["type"] == "file" and name.lower().endswith(".eml"):
                return None
            if entry["type"] == "folder":
                pending.append(name)
    return f"the folder {month}/ holds no .eml e-mail"


def demo_workdir(workdir: Path) -> Path:
    """The separate working directory suggested for the demo month when ``workdir`` holds a month without inputs."""
    return workdir.with_name(f"{workdir.name}-demo") if workdir.name else workdir / "foliochain-demo"


def demo_command(month: str, workdir: Path) -> str:
    """The ``process --demo`` command for ``workdir``, through the #2 launcher, quoted for PowerShell 7."""
    quoted = "'" + str(workdir).replace("'", "''") + "'"  # a single-quoted PowerShell string is taken literally
    return f"pwsh {LAUNCHER} uv run {PROG} process --month {month} --workdir {quoted} --demo"


async def _set_aside_package(month: str, workdir_arg: Path, toolbox_factory: ToolBoxFactory, io: _Io) -> int:
    """Rename the month's ``package/`` aside unless the checkpoint says it is the completed package of the run."""
    if not workdir_arg.is_dir():
        io.error(f"the working directory {workdir_arg} does not exist")
        return EXIT_USAGE
    workdir = workdir_arg.resolve(strict=True)
    package = g.month_paths(str(workdir), month)["package"]
    try:
        checkpoints = p.checkpoint_db(workdir, create=False)
    except p.PreparationError as exc:
        io.error(f"cannot use the working directory {workdir_arg}: {exc}")
        return EXIT_USAGE
    if checkpoints.is_file():
        try:
            async with AsyncSqliteSaver.from_conn_string(str(checkpoints)) as saver:
                saved = await saver.aget_tuple(g.thread_config(month))
        except Exception as exc:  # without the checkpoint the completed package cannot be told apart: keep it
            io.error(
                f"reading the checkpoint database {p.STATE_DIR}/{p.CHECKPOINT_DB} failed: {type(exc).__name__}: "
                f"{exc}. Nothing was set aside; {package}/ and the checkpoint database were kept as they are"
            )
            return EXIT_FAILED
        values = saved.checkpoint["channel_values"] if saved else {}
        if (values.get("package") or {}).get("status") == "completed":
            io.error(f"{package}/ is the completed package of month {month}; it is kept where it is")
            return EXIT_USAGE
    try:
        async with toolbox_factory(workdir) as tools:
            moved = await g.set_aside(tools, package)
    except Exception as exc:  # a refused or failed rename changes nothing
        io.error(f"setting {package}/ aside failed: {type(exc).__name__}: {exc}")
        return EXIT_FAILED
    if moved is None:
        io.say(f"There is no {package}/ to set aside; run process to build the package.")
    else:
        io.say(f"{package}/ is kept as {moved}/. Run process again to build the package.")
    return EXIT_OK


def _ask(
    month: str,
    workdir: Path,
    question: str | None,
    model_factory: ModelFactory | None,
    tools_factory: AgentToolsFactory | None,
    io: _Io,
) -> int:
    """Check that the month can be asked about (no model call before that), then answer or run a session."""
    try:
        month_data = processed.open_processed_month(workdir, month)
    except processed.ProcessedMonthError as exc:
        io.error(str(exc))
        return EXIT_USAGE
    if question is not None and not question.strip():
        io.error("the question is empty; omit it to start an interactive session")
        return EXIT_USAGE
    factory = model_factory or LiveAgentModelFactory()
    try:
        factory.check()
    except MissingApiKeyError as exc:
        io.error(str(exc))
        return EXIT_USAGE
    if month_data.run.notice:
        io.say(month_data.run.notice)
    if tools_factory is None:
        from foliochain.task3.loader import month_tools_session as tools_factory  # starts the folio-tools server
    return asyncio.run(_ask_session(month_data, question, factory, tools_factory, io))


async def _ask_session(
    month_data: processed.ProcessedMonth,
    question: str | None,
    factory: ModelFactory,
    tools_factory: AgentToolsFactory,
    io: _Io,
) -> int:
    try:
        async with tools_factory(month_data.workdir, month_data.month) as tools:
            agent = a.build_agent(factory.create(), tools, month_data.month)
            if question is not None:
                answer = await _answer(agent, [], question, io)
                if answer is None:
                    return EXIT_FAILED
                return EXIT_CAPPED if answer.capped else EXIT_OK
            io.say(f"Questions about {month_data.month}; an empty line, exit or EOF ends the session.")
            history: list[BaseMessage] = []
            while True:
                line = io.ask("> ")
                if line is None or not line.strip() or line.strip().casefold() in END_WORDS:
                    return EXIT_OK
                answer = await _answer(agent, history, line.strip(), io)
                if answer is not None:
                    history = answer.history
    except Exception as exc:  # starting or talking to folio-tools failed: one line, no traceback
        io.error(f"the agent's tools failed ({type(exc).__name__}); nothing was changed")
        return EXIT_FAILED


async def _answer(agent: Any, history: list[BaseMessage], question: str, io: _Io) -> a.Answer | None:
    """Ask one question and print the answer and the tools used; ``None`` when the model call failed."""
    try:
        answer = await a.ask(agent, history, question)
    except Exception as exc:  # the message may quote the request; only the type is printed
        io.error(f"the model call failed ({type(exc).__name__}); nothing was changed")
        return None
    if answer.capped:
        io.error(a.CAP_MESSAGE)
    else:
        io.say(a.printable(answer.text))
    io.say("")
    io.say("Tools used:" if answer.tools else "Tools used: none")
    for number, use in enumerate(answer.tools, start=1):
        arguments = json.dumps(use.args, ensure_ascii=True, sort_keys=True)
        io.say(a.printable(f"  {number}. {use.name} {arguments} -> {use.summary}"))
    return answer


def _finished(io: _Io, values: dict[str, Any], reports_dir: Path, workdir: Path, *, already: bool) -> int:
    outcome = values.get("outcome", "completed")
    latest = latest_report(reports_dir, workdir=workdir)
    where = latest.markdown.relative_to(workdir).as_posix() if latest else "(no complete report found)"
    if already:
        io.say(f"Month {values.get('month')} is already finished ({outcome}). Latest report: {where}")
    else:
        io.say(f"Month {values.get('month')} finished: {outcome}. Report: {where}")
    return EXIT_OK


def _eof(io: _Io, question: dict[str, Any]) -> int:
    io.error(
        f"stdin ended while the {question.get('gate')} gate is pending: {question.get('question')} "
        "The checkpoint and the decisions so far are kept; run the same command again to answer."
    )
    return EXIT_EOF


async def _failed(io: _Io, app: Any, config: dict[str, Any], tools: ToolBox, exc: BaseException) -> int:
    snapshot = await app.aget_state(config)
    step = snapshot.next[0] if snapshot.next else "unknown"
    error = f"{type(exc).__name__}: {exc}"
    io.error(f"step {step} failed: {error}")
    values = snapshot.values or {}
    try:
        report = build_report(values, status="failed", failed_step=step, error=error)
        written = await write_revision(tools, values["paths"]["reports"], report)
    except Exception as report_exc:  # the report itself could not be written; earlier revisions stay untouched
        io.error(f"writing the failure report failed: {type(report_exc).__name__}: {report_exc}")
    else:
        io.say(f"Failure report: {written['markdown']}")
    io.say("Run the same command again to resume at the failed step.")
    return EXIT_FAILED


def _answer_gate(io: _Io, question: dict[str, Any]) -> Any:
    """Read one answer for the pending gate; ``None`` at EOF."""
    if question.get("error"):
        io.say(f"Invalid answer: {question['error']}")
    if question.get("gate") == g.UNCLEAR_GATE:
        return _answer_unclear(io, question)
    return _answer_packaging(io, question)


def _answer_unclear(io: _Io, question: dict[str, Any]) -> dict[str, Any] | None:
    documents = question["documents"]
    io.say(f"\nUnclear documents ({len(documents)} to decide):")
    for doc in documents:
        io.say(f"  {doc['id']}  {doc['original_name']} from {doc['source_eml']}: {doc['reason']}")
    doc = documents[0]
    io.say(f"\nDocument {doc['id']} ({doc['original_name']}), now at {doc['path']}")
    action = io.ask("Action (classify or exclude): ")
    if action is None:
        return None
    action = action.strip().casefold()
    answer: dict[str, Any] = {"id": doc["id"], "action": action}
    if action == "classify":
        io.say("One line per field; an empty line means none (net, vat_rate and vat are all set or all empty).")
        hints = {
            "document_type": f" ({', '.join(c.SUPPORTED_TYPES)})",
            "issue_date": " (YYYY-MM-DD)",
            "vat_rate": " (fraction, e.g. 0.23)",
            "currency": " (e.g. EUR)",
        }
        fields: dict[str, str | None] = {}
        for name in question.get("fields") or c.FIELD_ORDER:
            line = io.ask(f"  {name}{hints.get(name, '')}: ")
            if line is None:
                return None
            fields[name] = line.strip() or None
        answer["fields"] = fields
    return answer


def _answer_packaging(io: _Io, question: dict[str, Any]) -> str | None:
    summary = question["summary"]
    io.say("\nPackaging gate. Summary:")
    io.say(json.dumps(summary, indent=2, ensure_ascii=True))
    return io.ask("Build the package? Type approve or reject: ")


if __name__ == "__main__":
    sys.exit(main())
