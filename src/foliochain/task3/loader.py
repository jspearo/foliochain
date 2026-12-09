"""Load ``folio-tools`` and a read-only subset of the official filesystem MCP server as LangChain tools.

Both servers run over stdio and are confined to the same working directory. The filesystem server only
contributes the tools in :data:`FS_READ_ONLY_TOOLS`; every change to the working directory goes through
``folio-tools``. With ``read_only=True`` only :data:`~foliochain.task3.tools.READ_ONLY_TOOLS` of ``folio-tools``
are returned as well, so the Q&A agent (#10) cannot change the index or any file.
"""

from __future__ import annotations

import os
import shutil
import sys
from collections.abc import AsyncIterator, Iterable, Mapping
from contextlib import asynccontextmanager
from pathlib import Path

from langchain_core.tools import BaseTool
from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain_mcp_adapters.sessions import StdioConnection
from langchain_mcp_adapters.tools import load_mcp_tools

from foliochain.task3.monthtools import AGENT_TOOLS
from foliochain.task3.server import SERVER_NAME
from foliochain.task3.tools import MUTATING_TOOLS, READ_ONLY_TOOLS

FS_SERVER_NAME = "filesystem"
FS_PACKAGE = "@modelcontextprotocol/server-filesystem"
FS_VERSION = "2.4.2"
NPX = "npx"

# Read, list, search and info tools of the filesystem server; its write_file, edit_file, append_file,
# create_directory, move_file and copy_file are never returned.
FS_READ_ONLY_TOOLS = frozenset(
    {
        "read_file",
        "read_text_file",
        "read_media_file",
        "read_multiple_files",
        "list_directory",
        "list_directory_with_sizes",
        "directory_tree",
        "search_files",
        "get_file_info",
        "list_allowed_directories",
    }
)


class MissingCommandError(FileNotFoundError):
    """A command needed to start an MCP server is not on ``PATH``."""


def _root(working_dir: str | os.PathLike[str]) -> Path:
    root = Path(working_dir).resolve(strict=True)
    if not root.is_dir():
        raise NotADirectoryError(f"working directory {working_dir} is not a directory")
    return root


def folio_tools_connection(working_dir: str | os.PathLike[str]) -> StdioConnection:
    """``folio-tools`` started with the current Python interpreter."""
    return {
        "transport": "stdio",
        "command": sys.executable,
        "args": ["-m", "foliochain.task3.server", "--root", str(_root(working_dir))],
    }


def month_tools_connection(working_dir: str | os.PathLike[str], month: str) -> StdioConnection:
    """``folio-tools`` with the Q&A agent's tools bound to ``month`` (#10)."""
    connection = folio_tools_connection(working_dir)
    connection["args"] = [*connection["args"], "--month", month]
    return connection


def filesystem_connection(
    working_dir: str | os.PathLike[str], extra_env: Mapping[str, str] | None = None
) -> StdioConnection:
    """The official filesystem server at the pinned version, with the working dir as its only allowed directory.

    It is also started with ``--read-only`` (defence in depth: the server then does not even register its write
    tools). ``extra_env`` is added to the spawned process only, e.g. ``{"npm_config_offline": "true"}``.
    """
    npx = shutil.which(NPX)
    if npx is None:
        raise MissingCommandError(f"'{NPX}' is not on PATH; it is needed to start {FS_PACKAGE}@{FS_VERSION}")
    connection: StdioConnection = {
        "transport": "stdio",
        "command": npx,
        "args": ["--yes", f"{FS_PACKAGE}@{FS_VERSION}", "--read-only", "--", str(_root(working_dir))],
    }
    if extra_env:
        connection["env"] = dict(extra_env)
    return connection


def select_tools(folio: Iterable[BaseTool], filesystem: Iterable[BaseTool], *, read_only: bool) -> list[BaseTool]:
    """``folio-tools`` (all, or the read-only allowlist) plus the filesystem read-only allowlist; names unique."""
    folio = list(folio)
    unknown = sorted(tool.name for tool in folio if tool.name not in (*READ_ONLY_TOOLS, *MUTATING_TOOLS))
    if unknown:
        raise RuntimeError(f"{SERVER_NAME} offers tools that are neither read-only nor mutating: {unknown}")
    selected = [tool for tool in folio if not read_only or tool.name in READ_ONLY_TOOLS]
    selected += [tool for tool in filesystem if tool.name in FS_READ_ONLY_TOOLS]
    names = [tool.name for tool in selected]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        raise RuntimeError(f"tool names are not unique: {duplicates}")
    return selected


async def load_folio_server_tools(working_dir: str | os.PathLike[str]) -> list[BaseTool]:
    """Only the ``folio-tools`` server's tools (all of them), without the filesystem server."""
    client = MultiServerMCPClient({SERVER_NAME: folio_tools_connection(working_dir)})
    return await client.get_tools(server_name=SERVER_NAME)


@asynccontextmanager
async def folio_tools_session(working_dir: str | os.PathLike[str]) -> AsyncIterator[list[BaseTool]]:
    """All ``folio-tools`` tools over one stdio session that stays open for the whole block (one server process).

    The monthly graph (#9) uses this: a refused call raises ``ToolException`` instead of returning an error text.
    """
    client = MultiServerMCPClient({SERVER_NAME: folio_tools_connection(working_dir)})
    async with client.session(SERVER_NAME) as session:
        yield await load_mcp_tools(session, server_name=SERVER_NAME, handle_tool_errors=False)


async def load_tools(
    working_dir: str | os.PathLike[str],
    *,
    read_only: bool = False,
    filesystem_env: Mapping[str, str] | None = None,
) -> list[BaseTool]:
    """LangChain tools of ``folio-tools`` and the read-only filesystem tools, all confined to ``working_dir``.

    ``read_only=True`` returns only the read-only ``folio-tools`` and the filesystem read-only tools. Raises
    :class:`MissingCommandError` when ``npx`` is not on ``PATH``.
    """
    client = MultiServerMCPClient(
        {
            SERVER_NAME: folio_tools_connection(working_dir),
            FS_SERVER_NAME: filesystem_connection(working_dir, filesystem_env),
        }
    )
    folio = await client.get_tools(server_name=SERVER_NAME)
    filesystem = await client.get_tools(server_name=FS_SERVER_NAME)
    return select_tools(folio, filesystem, read_only=read_only)


def select_agent_tools(folio: Iterable[BaseTool]) -> list[BaseTool]:
    """Exactly the Q&A agent's allowlist :data:`~foliochain.task3.monthtools.AGENT_TOOLS`, in that order.

    Every other ``folio-tools`` tool (the mutating ones, ``query_index`` over the whole index, ``read_document``,
    ``list_folder``, ...) is left out; a missing allowlisted tool is an error.
    """
    by_name = {tool.name: tool for tool in folio}
    missing = [name for name in AGENT_TOOLS if name not in by_name]
    if missing:
        raise RuntimeError(f"{SERVER_NAME} does not offer the agent tools {missing}")
    return [by_name[name] for name in AGENT_TOOLS]


@asynccontextmanager
async def month_tools_session(working_dir: str | os.PathLike[str], month: str) -> AsyncIterator[list[BaseTool]]:
    """The Q&A agent's allowlisted tools for ``month`` over one ``folio-tools`` stdio session (#10).

    A refused call (another month, a refused SQL statement) comes back to the model as a tool message with
    ``status="error"``; the agent run does not stop.
    """
    client = MultiServerMCPClient({SERVER_NAME: month_tools_connection(working_dir, month)})
    async with client.session(SERVER_NAME) as session:
        yield select_agent_tools(await load_mcp_tools(session, server_name=SERVER_NAME, handle_tool_errors=True))
