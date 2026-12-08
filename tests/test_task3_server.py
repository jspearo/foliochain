"""The folio-tools MCP server and the LangChain loader (foliochain#8).

The server runs as a real local stdio subprocess; the filesystem MCP server is only configured and filtered,
never spawned, unless FOLIOCHAIN_TEST_FS_MCP=1 opts into the offline test at the end.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from langchain_core.tools import BaseTool, StructuredTool
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.fastmcp.exceptions import ToolError
from task3_support import MONTH, eml, pdf, snapshot, symlink, write

from foliochain.task3 import loader
from foliochain.task3.loader import (
    FS_PACKAGE,
    FS_READ_ONLY_TOOLS,
    FS_VERSION,
    MissingCommandError,
    filesystem_connection,
    folio_tools_connection,
    load_folio_server_tools,
    load_tools,
    select_tools,
)
from foliochain.task3.server import DESCRIPTIONS, build_server
from foliochain.task3.tools import MUTATING_TOOLS, READ_ONLY_TOOLS

SERVER = [sys.executable, "-m", "foliochain.task3.server"]
FS_WRITE_TOOLS = ("write_file", "edit_file", "append_file", "create_directory", "move_file", "copy_file")
SECRET_BODY = "Fictional body line 7c4e that must never reach a log"


def fake_tool(name: str) -> BaseTool:
    return StructuredTool.from_function(func=lambda: "", name=name, description=f"fake {name}")


# Command line


def test_server_requires_root():
    result = subprocess.run(SERVER, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
    assert result.returncode != 0
    assert "--root" in result.stderr
    assert result.stdout == ""


def test_server_refuses_a_missing_root(tmp_path):
    missing = tmp_path / "nope"
    result = subprocess.run(
        [*SERVER, "--root", str(missing)], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60
    )
    assert result.returncode != 0
    assert "does not exist" in result.stderr
    assert result.stdout == ""


def test_server_writes_nothing_to_stdout_without_a_client(tmp_path):
    result = subprocess.run(
        [*SERVER, "--root", str(tmp_path)], capture_output=True, stdin=subprocess.DEVNULL, timeout=60
    )
    assert result.stdout == b""


# Tool definitions (in process)


def test_tool_definitions(tmp_path):
    tools = {tool.name: tool for tool in asyncio.run(build_server(tmp_path).list_tools())}
    assert set(tools) == set(MUTATING_TOOLS) | set(READ_ONLY_TOOLS)
    for name, tool in tools.items():
        assert tool.description == DESCRIPTIONS[name]
        if name in READ_ONLY_TOOLS:
            assert "Read-only" in tool.description and tool.annotations.readOnlyHint is True
        else:
            assert "Mutating" in tool.description and "Writes" in tool.description
            assert tool.annotations.readOnlyHint is False
    query = tools["query_index"].description
    for word in ("identities(", "locations(path, sha256)", "LAST OBSERVED", "current_locations(", "origins(", "200"):
        assert word in query


def test_refused_call_is_a_tool_error_and_the_server_keeps_working(tmp_path):
    server = build_server(tmp_path)

    async def calls():
        with pytest.raises(ToolError, match="No document index"):
            await server.call_tool("query_index", {"sql": "SELECT 1"})
        with pytest.raises(ToolError, match="must not contain"):
            await server.call_tool("move_document", {"source": "../x", "target": "y"})
        return await server.call_tool("calculate_vat_totals", {"lines": [{"net": "10.00", "rate": 23}]})

    result = asyncio.run(calls())
    structured = result[1] if isinstance(result, tuple) else result
    assert structured["total"] == {"net": "10.00", "vat": "2.30", "gross": "12.30"}


def test_list_folder_hashes_argument_reaches_the_tool(tmp_path):
    write(tmp_path / "docs" / "a.pdf", b"abc")
    server = build_server(tmp_path)

    async def listings():
        plain = await server.call_tool("list_folder", {"path": "docs", "hashes": False})
        hashed = await server.call_tool("list_folder", {"path": "docs"})
        return [result[1] if isinstance(result, tuple) else result for result in (plain, hashed)]

    plain, hashed = asyncio.run(listings())
    assert plain["entries"] == [{"name": "a.pdf", "type": "file", "size": 3}]
    assert "sha256" in hashed["entries"][0]


# A real stdio session


def test_stdio_session_logs_no_message_content(tmp_path):
    root = tmp_path / "root"
    write(
        root / MONTH / "emails" / "x.eml",
        eml(subject="Subject 91ab", body=SECRET_BODY, attachments=[("x.pdf", pdf("x"))]),
    )
    log_path = tmp_path / "stderr.log"

    async def session():
        params = StdioServerParameters(**{k: v for k, v in folio_tools_connection(root).items() if k != "transport"})
        with log_path.open("w") as errlog:
            async with stdio_client(params, errlog=errlog) as (read, write_stream):
                async with ClientSession(read, write_stream) as client:
                    await client.initialize()
                    ok = await client.call_tool(
                        "extract_email_attachments",
                        {"source_folder": f"{MONTH}/emails", "target_folder": f"{MONTH}/inbox", "month": MONTH},
                    )
                    refused = await client.call_tool("query_index", {"sql": "DELETE FROM origins"})
                    return ok, refused

    ok, refused = asyncio.run(session())
    assert not ok.isError
    assert ok.structuredContent["messages"][0]["subject"] == "Subject 91ab"
    assert refused.isError
    log = log_path.read_text()
    assert SECRET_BODY not in log and "Subject 91ab" not in log


def test_loader_loads_folio_tools_over_stdio(tmp_path):
    root = tmp_path / "root"
    write(root / MONTH / "documents" / "a.pdf", pdf("a"))

    async def run():
        tools = await load_folio_server_tools(root)
        by_name = {tool.name: tool for tool in tools}
        listing = await by_name["list_month_documents"].ainvoke({"month": MONTH})
        refused = await by_name["query_index"].ainvoke({"sql": "DROP TABLE identities"})
        return tools, listing, refused

    tools, listing, refused = asyncio.run(run())
    assert all(isinstance(tool, BaseTool) for tool in tools)
    assert sorted(tool.name for tool in tools) == sorted(MUTATING_TOOLS + READ_ONLY_TOOLS)
    assert all(tool.description for tool in tools)
    data = json.loads(listing[0]["text"])
    assert [d["path"] for d in data["documents"]] == [f"{MONTH}/documents/a.pdf"]
    assert "query refused" in str(refused)
    assert (root / ".foliochain" / "index.sqlite3").is_file()


# Loader configuration (no filesystem server is spawned)


def test_filesystem_server_config(tmp_path, monkeypatch):
    monkeypatch.setattr(loader.shutil, "which", lambda name: f"/opt/fake/bin/{name}")
    environ = dict(os.environ)
    connection = filesystem_connection(tmp_path, {"npm_config_offline": "true"})
    assert connection["transport"] == "stdio"
    assert connection["command"] == "/opt/fake/bin/npx"
    args = connection["args"]
    assert f"{FS_PACKAGE}@{FS_VERSION}" in args
    assert FS_VERSION.count(".") == 2 and all(part.isdigit() for part in FS_VERSION.split("."))
    directories = args[args.index("--") + 1 :]
    assert directories == [str(tmp_path.resolve())]
    assert connection["env"] == {"npm_config_offline": "true"}
    assert "env" not in filesystem_connection(tmp_path)
    assert dict(os.environ) == environ  # the extra variables go to the spawned process only


def test_folio_tools_config_uses_the_current_interpreter(tmp_path):
    connection = folio_tools_connection(tmp_path)
    assert connection["command"] == sys.executable
    assert connection["args"] == ["-m", "foliochain.task3.server", "--root", str(tmp_path.resolve())]


def test_missing_npx_is_an_error(tmp_path, monkeypatch):
    monkeypatch.setattr(loader.shutil, "which", lambda name: None)
    with pytest.raises(MissingCommandError, match="'npx' is not on PATH"):
        asyncio.run(load_tools(tmp_path))


def test_allowlists():
    fs_names = sorted(FS_READ_ONLY_TOOLS) + list(FS_WRITE_TOOLS)
    folio = [fake_tool(name) for name in MUTATING_TOOLS + READ_ONLY_TOOLS]
    filesystem = [fake_tool(name) for name in fs_names]

    full = [tool.name for tool in select_tools(folio, filesystem, read_only=False)]
    assert sorted(full) == sorted(MUTATING_TOOLS + READ_ONLY_TOOLS + tuple(FS_READ_ONLY_TOOLS))

    read_only = [tool.name for tool in select_tools(folio, filesystem, read_only=True)]
    assert sorted(read_only) == sorted(
        (
            "query_index",
            "check_completeness",
            "calculate_vat_totals",
            "read_document",
            "list_folder",
            "expected_suppliers",
            *FS_READ_ONLY_TOOLS,
        )
    )
    for name in (*MUTATING_TOOLS, *FS_WRITE_TOOLS):
        assert name not in read_only
    for name in FS_WRITE_TOOLS:
        assert name not in full
    assert set(MUTATING_TOOLS) == {
        "list_month_documents",
        "extract_email_attachments",
        "move_document",
        "record_document",
        "collect_email_documents",
        "move_document_by_id",
        "copy_document_by_id",
        "record_document_entry",
        "write_new_file",
        "rename_folder",
        "index_month_accounting",
    }


def test_select_tools_refuses_unknown_and_duplicate_names():
    with pytest.raises(RuntimeError, match="neither read-only nor mutating"):
        select_tools([fake_tool("delete_everything")], [], read_only=False)
    with pytest.raises(RuntimeError, match="not unique"):
        select_tools([fake_tool("query_index"), fake_tool("query_index")], [], read_only=True)


# Opt-in: the real filesystem server, offline only


def _cached_or_skip(npx: str, probe: Path) -> None:
    """Skip only when the pinned package is not in the local npm cache (it is never downloaded).

    npm reports a cache miss in offline mode as ``code ENOTCACHED``. Any other startup failure (an incompatible
    Node, bad arguments, a crashing server) is a test failure with npm's output, so a regression is not hidden.
    """
    result = subprocess.run(
        [npx, "--yes", f"{FS_PACKAGE}@{FS_VERSION}", "--read-only", "--", str(probe)],
        env={**os.environ, "npm_config_offline": "true"},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode == 0:
        return
    if re.search(r"\bcode ENOTCACHED\b", result.stderr):
        pytest.skip(f"{FS_PACKAGE}@{FS_VERSION} is not in the local npm cache (offline mode)")
    pytest.fail(
        f"{FS_PACKAGE}@{FS_VERSION} failed to start offline (exit {result.returncode})\n"
        f"stdout:\n{result.stdout[-2000:]}\nstderr:\n{result.stderr[-2000:]}"
    )


@pytest.mark.parametrize(
    ("returncode", "stderr", "outcome"),
    [
        (0, "npm warn EBADENGINE Unsupported engine\n", None),
        (1, "npm error code ENOTCACHED\nnpm error request to https://registry.npmjs.org/x failed\n", pytest.skip),
        (1, "npm error code E404\nnpm error 404 Not Found\n", pytest.fail),
        (1, "SyntaxError: Unexpected token\n", pytest.fail),
        (2, "Usage: mcp-server-filesystem [allowed-directory]\n", pytest.fail),
    ],
)
def test_only_a_cache_miss_skips_the_opt_in_test(tmp_path, monkeypatch, returncode, stderr, outcome):
    completed = subprocess.CompletedProcess(args=[], returncode=returncode, stdout="", stderr=stderr)
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: completed)
    if outcome is None:
        _cached_or_skip("npx", tmp_path)
        return
    with pytest.raises(outcome.Exception) as raised:
        _cached_or_skip("npx", tmp_path)
    if outcome is pytest.fail:
        assert stderr.strip() in str(raised.value)


@pytest.mark.skipif(os.environ.get("FOLIOCHAIN_TEST_FS_MCP") != "1", reason="set FOLIOCHAIN_TEST_FS_MCP=1 to run")
def test_filesystem_server_is_confined_and_read_only(tmp_path):
    npx = shutil.which("npx")
    if npx is None:
        pytest.skip("npx is not on PATH")
    _cached_or_skip(npx, tmp_path)
    secret = "sentinel-content-3d9f1b-outside-the-root"
    sentinel = write(tmp_path / "sentinel.txt", secret)
    root = tmp_path / "root"
    write(root / "notes" / "hello.txt", "Fictional note inside the root.\n")
    symlink(root / "notes" / "link.txt", sentinel)
    before = snapshot(root)

    async def run():
        tools = await load_tools(root, read_only=True, filesystem_env={"npm_config_offline": "true"})
        by_name = {tool.name: tool for tool in tools}

        async def call(name, args):
            try:
                return str(await by_name[name].ainvoke(args)), False
            except Exception as exc:  # a raised tool error counts as a refusal
                return str(exc), True

        results = {
            "inside": await call("read_text_file", {"path": str(root / "notes" / "hello.txt")}),
            "absolute": await call("read_text_file", {"path": str(sentinel)}),
            "dotdot": await call("read_text_file", {"path": str(root / ".." / "sentinel.txt")}),
            "symlink": await call("read_text_file", {"path": str(root / "notes" / "link.txt")}),
            "list": await call("list_directory", {"path": str(root / "notes")}),
            "search": await call("search_files", {"path": str(root), "pattern": "**/*"}),
            "tree": await call("directory_tree", {"path": str(root)}),
        }
        return tools, results

    tools, results = asyncio.run(run())
    fs_names = {tool.name for tool in tools} - set(READ_ONLY_TOOLS)
    assert fs_names <= FS_READ_ONLY_TOOLS
    assert {"read_text_file", "list_directory", "search_files"} <= fs_names
    assert not fs_names & set(FS_WRITE_TOOLS)
    text, _ = results["inside"]
    assert "Fictional note inside the root." in text
    for case in ("absolute", "dotdot", "symlink"):
        text, raised = results[case]
        assert raised or "denied" in text.lower() or "error" in text.lower(), (case, text)
        assert secret not in text, case
    for case in ("list", "search", "tree"):
        assert secret not in results[case][0], case
    assert snapshot(root) == before
    assert sentinel.read_text() == secret
