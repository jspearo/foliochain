"""The monthly graph against the real folio-tools MCP subprocess, loaded through the #8 loader (foliochain#9).

The filesystem MCP server is never started (the graph does not use it) and ``PATH`` holds no ``npx`` or Node.
"""

from __future__ import annotations

import asyncio
import os

import pytest
from task3_graph_support import MONTH, FakeVisionModel, answer_for, demo_answers, demo_manifest, run_cli

from foliochain.task3 import loader
from foliochain.task3.classification import FIELD_ORDER
from foliochain.task3.toolbox import McpToolBox, mcp_toolbox

OUT = f"output/{MONTH}"


def _no_filesystem_server(*args, **kwargs):
    raise AssertionError("the filesystem MCP server (npx) must not be started")


def test_month_through_the_folio_tools_subprocess(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    empty_bin = tmp_path / "bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))  # no npx, no node; folio-tools runs with sys.executable
    monkeypatch.setattr(loader, "filesystem_connection", _no_filesystem_server)
    manifest = demo_manifest()
    plain = [d for d in manifest.documents if not d.exceptions]
    decided, excluded = plain[0], plain[1]
    answers = demo_answers()
    by_number = {a["document_number"]: s for s, a in answers.items()}
    answers[by_number[decided.invoice_number]] = answer_for(decided, confidence=0.4)
    answers[by_number[excluded.invoice_number]] = "not JSON at all"
    human = answer_for(decided)
    stdin = "classify\n" + "".join(f"{human[name]}\n" for name in FIELD_ORDER) + "exclude\napprove\n"
    workdir = tmp_path / "w"
    code, out, err = run_cli(workdir, FakeVisionModel(answers=answers), stdin, tools=mcp_toolbox)
    assert code == 0, err

    async def inspect():
        async with mcp_toolbox(workdir) as tools:
            assert isinstance(tools, McpToolBox)
            rows = await tools.call(
                "query_index", sql="SELECT * FROM documents ORDER BY source_eml, attachment_position"
            )
            current = await tools.call("query_index", sql="SELECT doc_id FROM current_documents")
            completeness = await tools.call("check_completeness", month=MONTH)
            return rows["rows"], {r["doc_id"] for r in current["rows"]}, completeness

    rows, current, completeness = asyncio.run(inspect())
    assert len(rows) == len({r["doc_id"] for r in rows}) == len(manifest.documents)
    by_number_row = {r["document_number"]: r for r in rows if r["document_number"]}
    human_row = by_number_row[decided.invoice_number]
    assert human_row["decision_source"] == "human" and human_row["counted"] == 1
    assert human_row["path"].startswith(f"{OUT}/filed/")
    excluded_row = next(r for r in rows if r["status"] == "excluded")
    assert excluded_row["counted"] == 0 and excluded_row["path"].startswith(f"{OUT}/_excluded/")
    duplicate_row = next(r for r in rows if r["status"] == "duplicate")
    assert duplicate_row["counted"] == 0 and duplicate_row["path"].startswith(f"{OUT}/_duplicates/")
    assert duplicate_row["duplicate_of"] in current
    assert current == {r["doc_id"] for r in rows if r["counted"]}
    for row in rows:
        assert (workdir / row["path"]).is_file()
    assert completeness["missing"] == sorted({*manifest.missing, excluded.supplier_id}, key=_config_order(manifest))
    assert completeness["duplicates"] == [] and completeness["unclassified"] == []
    assert completeness["not_counted_documents"] == 2

    # A failure right after a move and before the index update, then a retry through the subprocess.
    target_row = by_number_row[plain[2].invoice_number]
    source = workdir / target_row["path"]
    moved_to = f"{OUT}/aside/{source.name}"
    (workdir / moved_to).parent.mkdir(parents=True)
    os.link(source, workdir / moved_to)
    os.unlink(source)  # the file moved; the index still has the old path

    async def retry():
        async with mcp_toolbox(workdir) as tools:
            result = await tools.call("move_document_by_id", doc_id=target_row["doc_id"], target=moved_to)
            after = await tools.call("query_index", sql="SELECT doc_id, path FROM documents")
            return result, after["rows"]

    result, after = asyncio.run(retry())
    assert result["status"] == "completed"
    assert len(after) == len(rows)
    assert {r["doc_id"]: r["path"] for r in after}[target_row["doc_id"]] == moved_to
    for row in after:
        assert (workdir / row["path"]).is_file()


def _config_order(manifest):
    order = [s.id for s in manifest.suppliers]
    return order.index


def test_the_default_suite_needs_no_npx(monkeypatch, tmp_path):
    """The graph's toolbox only starts folio-tools; asking for npx fails loudly if anything tried."""
    monkeypatch.setattr(loader.shutil, "which", lambda name: pytest.fail(f"{name} looked up"))
    monkeypatch.setattr(loader, "filesystem_connection", _no_filesystem_server)

    async def start():
        async with mcp_toolbox(tmp_path) as tools:
            return sorted(tools.tools)

    assert "collect_email_documents" in asyncio.run(start())
