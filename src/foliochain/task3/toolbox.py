"""How graph code calls ``folio-tools``: one ``await toolbox.call(name, **args)`` returning the tool's JSON result.

:func:`mcp_toolbox` is the real one: the ``folio-tools`` MCP server as a subprocess, loaded through the #8
loader over one stdio session. :class:`LocalToolBox` calls the same tool methods in process (for tests); it
round-trips results through JSON so both return the same data. A refused call raises :class:`ToolRefused`.
Only graph code calls tools; none are bound to the model.
"""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, Protocol

from langchain_core.tools import BaseTool, ToolException

from foliochain.task3.tools import FolioTools
from foliochain.task3.workspace import ToolInputError


class ToolRefused(RuntimeError):
    """A tool refused the call or failed; the message comes from the tool."""


class ToolBox(Protocol):
    async def call(self, name: str, **args: Any) -> dict[str, Any]: ...


class LocalToolBox:
    """``folio-tools`` in process, for tests: the same methods the MCP server wraps."""

    def __init__(self, root: str | os.PathLike[str]) -> None:
        self.folio = FolioTools(root)

    async def call(self, name: str, **args: Any) -> dict[str, Any]:
        try:
            result = getattr(self.folio, name)(**args)
        except ToolInputError as exc:
            raise ToolRefused(f"{name}: {exc}") from None
        return json.loads(json.dumps(result))


class McpToolBox:
    """LangChain tools loaded from the ``folio-tools`` MCP server."""

    def __init__(self, tools: list[BaseTool]) -> None:
        self.tools = {tool.name: tool for tool in tools}

    async def call(self, name: str, **args: Any) -> dict[str, Any]:
        try:
            content = await self.tools[name].ainvoke(args)
        except ToolException as exc:
            raise ToolRefused(f"{name}: {exc}") from None
        return _json_result(name, content)


def _json_result(name: str, content: object) -> dict[str, Any]:
    if isinstance(content, list):
        texts = [block["text"] for block in content if isinstance(block, dict) and block.get("type") == "text"]
        content = "".join(texts)
    if not isinstance(content, str):
        raise ToolRefused(f"{name}: unexpected result type {type(content).__name__}")
    try:
        data = json.loads(content)
    except json.JSONDecodeError:
        raise ToolRefused(f"{name}: the result is not JSON") from None
    if not isinstance(data, dict):
        raise ToolRefused(f"{name}: the result is not a JSON object")
    return data


@asynccontextmanager
async def mcp_toolbox(workdir: str | os.PathLike[str]) -> AsyncIterator[ToolBox]:
    """The real toolbox: one ``folio-tools`` subprocess for the whole run, confined to ``workdir``."""
    from foliochain.task3.loader import folio_tools_session  # not at import time: the server imports this package

    async with folio_tools_session(workdir) as tools:
        yield McpToolBox(tools)


@asynccontextmanager
async def local_toolbox(workdir: str | os.PathLike[str]) -> AsyncIterator[ToolBox]:
    yield LocalToolBox(workdir)
