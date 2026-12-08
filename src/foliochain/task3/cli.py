"""CLI: ``python -m foliochain.task3 process --month YYYY-MM --workdir DIR [--demo]``.

Runs (or resumes) the monthly graph of one month with a SQLite checkpointer in ``<workdir>/.foliochain/``.
Gate answers are read line by line from stdin, the same from a terminal or a pipe. Exit codes: 0 finished
(approved, rejected or already finished), 2 usage or configuration error, 3 stdin ended at a pending gate,
4 a step failed (a re-run resumes), 130 Ctrl-C (the checkpoint is kept).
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

from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.types import Command

from foliochain.config import MissingApiKeyError
from foliochain.demo import InvalidMonthError, generate_month, parse_month
from foliochain.task3 import classification as c
from foliochain.task3 import graph as g
from foliochain.task3 import prepare as p
from foliochain.task3.model import LiveModelFactory, ModelFactory
from foliochain.task3.report import build_report, latest_report, write_revision
from foliochain.task3.toolbox import ToolBox, mcp_toolbox

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_EOF = 3
EXIT_FAILED = 4
EXIT_INTERRUPTED = 130
PROG = "python -m foliochain.task3"

ToolBoxFactory = Callable[[Path], AbstractAsyncContextManager[ToolBox]]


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
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:  # argparse already printed the message
        return EXIT_USAGE if exc.code else EXIT_OK
    try:
        parse_month(args.month)
    except InvalidMonthError as exc:
        io.error(str(exc))
        return EXIT_USAGE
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
        p.state_dir(workdir)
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
                "use --demo to prepare the fictional demo month"
            )
            return EXIT_USAGE
        io.say(f"Preparing the fictional demo month {month} ...")
        try:
            p.prepare_demo_month(workdir, month, generate)
        except Exception as exc:  # any failure of the generator or the rename is exit 4
            io.error(f"demo preparation failed: {exc}; the inputs were not created, run the same command again")
            return EXIT_FAILED
    return asyncio.run(_run_graph(month, workdir, factory, toolbox_factory, io))


async def _run_graph(month: str, workdir: Path, factory: ModelFactory, toolbox_factory: ToolBoxFactory, io: _Io) -> int:
    checkpoints = p.state_dir(workdir) / p.CHECKPOINT_DB
    config = g.thread_config(month)
    reports_dir = workdir / g.month_paths(str(workdir), month)["reports"]
    async with AsyncSqliteSaver.from_conn_string(str(checkpoints)) as saver:
        async with toolbox_factory(workdir) as tools:
            app = g.build_graph(g.GraphDeps(tools, factory)).compile(checkpointer=saver)
            snapshot = await app.aget_state(config)
            payload: Any
            if not snapshot.values or (not snapshot.next and "order" not in snapshot.values):
                payload = g.initial_state(str(workdir), month)  # nothing collected yet: start (again)
            elif not snapshot.next:
                if not snapshot.values.get("report"):
                    io.error("the checkpoint has no pending step and no report; move .foliochain/ aside to restart")
                    return EXIT_FAILED
                return _finished(io, snapshot.values, reports_dir, workdir, already=True)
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
                    return await _failed(io, app, config, tools, exc)
                snapshot = await app.aget_state(config)
                if snapshot.interrupts:
                    question = snapshot.interrupts[0].value
                    answer = _answer_gate(io, question)
                    if answer is None:
                        return _eof(io, question)
                    payload = Command(resume=answer)
                    continue
                return _finished(io, snapshot.values, reports_dir, workdir, already=False)


def _finished(io: _Io, values: dict[str, Any], reports_dir: Path, workdir: Path, *, already: bool) -> int:
    outcome = values.get("outcome", "completed")
    latest = latest_report(reports_dir)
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
