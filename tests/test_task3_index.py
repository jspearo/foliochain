"""folio-tools index lifecycle (foliochain#8): initialisation, identity, origins, moves, stale locations."""

from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest
from task3_support import MONTH, db_bytes, demo_root, eml, expected_config, pdf, sha, snapshot, write

from foliochain.task3 import tools as tools_module
from foliochain.task3.tools import FolioTools
from foliochain.task3.workspace import INDEX_DIR, ToolInputError

RECORD = {
    "supplier_id": "alpha",
    "document_type": "invoice",
    "issue_date": "2026-11-03",
    "net": "100.00",
    "vat": "23.00",
    "gross": "123.00",
    "currency": "EUR",
}


def record(tools: FolioTools, path: str, **overrides) -> dict:
    return tools.record_document(path, **(RECORD | overrides))


def query(tools: FolioTools, sql: str) -> list[dict]:
    return tools.query_index(sql)["rows"]


def statuses(result: dict) -> list[str]:
    return [a["status"] for m in result["messages"] for a in m["attachments"]]


@pytest.fixture
def mail_root(tmp_path):
    """A month with two e-mails carrying one fictional invoice each and no documents yet."""
    root = tmp_path / "root"
    emails = root / MONTH / "emails"
    write(emails / "a.eml", eml(subject="Invoice A-1", message_id="<a@x.example>", attachments=[("a.pdf", pdf("A"))]))
    write(emails / "b.eml", eml(subject="Invoice B-1", message_id="<b@x.example>", attachments=[("b.pdf", pdf("B"))]))
    write(root / MONTH / "expected-monthly.yaml", expected_config("alpha", "beta"))
    return root


def extract(tools: FolioTools) -> dict:
    return tools.extract_email_attachments(f"{MONTH}/emails", f"{MONTH}/inbox", MONTH)


# Initialisation


def test_fresh_root_has_no_index_and_read_tools_create_nothing(tmp_path):
    root, _ = demo_root(tmp_path)
    tools = FolioTools(root)
    before = snapshot(root)
    path = f"{MONTH}/documents/doc-01-trade-journal.pdf"
    calls = [
        lambda: tools.query_index("SELECT 1"),
        lambda: tools.check_completeness(MONTH),
        lambda: tools.move_document(path, f"{MONTH}/moved.pdf"),
        lambda: record(tools, path),
    ]
    for call in calls:
        with pytest.raises(ToolInputError, match="No document index exists yet"):
            call()
    assert not (root / INDEX_DIR).exists()
    assert snapshot(root) == before

    tools.list_month_documents(MONTH)
    assert (root / INDEX_DIR / "index.sqlite3").is_file()


def test_month_is_set_on_first_index_and_only_record_changes_it(mail_root):
    tools = FolioTools(mail_root)
    extract(tools)
    write(mail_root / "2026-12" / "copy.pdf", pdf("A"))
    tools.list_month_documents("2026-12")
    assert query(tools, f"SELECT month FROM identities WHERE sha256 = '{sha(pdf('A'))}'") == [{"month": MONTH}]
    record(tools, f"{MONTH}/inbox/a.pdf", month="2026-12")
    tools.list_month_documents(MONTH)
    assert query(tools, f"SELECT month FROM identities WHERE sha256 = '{sha(pdf('A'))}'") == [{"month": "2026-12"}]


# Lifecycle


def test_lifecycle_extract_record_move_restart(mail_root):
    tools = FolioTools(mail_root)
    first = extract(tools)
    assert statuses(first) == ["saved", "saved"]
    record(tools, f"{MONTH}/inbox/a.pdf", invoice_number="A-1")
    record(tools, f"{MONTH}/inbox/b.pdf", supplier_id="beta", invoice_number="B-1")
    moved = tools.move_document(f"{MONTH}/inbox/a.pdf", f"{MONTH}/sorted/alpha/A-1.pdf")
    assert moved == {
        "old_path": f"{MONTH}/inbox/a.pdf",
        "new_path": f"{MONTH}/sorted/alpha/A-1.pdf",
        "sha256": sha(pdf("A")),
    }

    identities_sql = "SELECT * FROM identities ORDER BY sha256"
    origins_sql = "SELECT * FROM origins ORDER BY id"
    before = {
        "identities": query(tools, identities_sql),
        "origins": query(tools, origins_sql),
        "current": query(tools, "SELECT * FROM current_locations ORDER BY path"),
        "completeness": tools.check_completeness(MONTH),
    }
    files_before = {k: v for k, v in snapshot(mail_root).items() if not k.startswith(INDEX_DIR)}

    restarted = FolioTools(mail_root)  # a new instance opens the index anew, like a restarted server
    again = extract(restarted)
    assert statuses(again) == ["already_indexed", "already_indexed"]
    assert again["messages"][0]["attachments"][0]["path"] == f"{MONTH}/sorted/alpha/A-1.pdf"
    listing = restarted.list_month_documents(MONTH)

    assert {k: v for k, v in snapshot(mail_root).items() if not k.startswith(INDEX_DIR)} == files_before
    assert [d["path"] for d in listing["documents"] if d["sha256"] == sha(pdf("A"))] == [
        f"{MONTH}/sorted/alpha/A-1.pdf"
    ]
    assert query(restarted, f"SELECT path FROM locations WHERE sha256 = '{sha(pdf('A'))}'") == [
        {"path": f"{MONTH}/sorted/alpha/A-1.pdf"}
    ]
    assert query(restarted, identities_sql) == before["identities"]
    assert query(restarted, origins_sql) == before["origins"]
    assert query(restarted, "SELECT * FROM current_locations ORDER BY path") == before["current"]
    assert restarted.check_completeness(MONTH) == before["completeness"]


def test_write_policy_of_extract_and_move(tmp_path):
    root, _ = demo_root(tmp_path)
    write(root / MONTH / "mail" / "x.eml", eml(subject="X", attachments=[("x.pdf", pdf("X"))]))
    tools = FolioTools(root)
    tools.list_month_documents(MONTH)
    before = snapshot(root)

    result = tools.extract_email_attachments(f"{MONTH}/mail", f"{MONTH}/new/inbox", MONTH)
    saved = [a["path"] for m in result["messages"] for a in m["attachments"] if a["status"] == "saved"]
    assert saved == [f"{MONTH}/new/inbox/x.pdf"]
    source = f"{MONTH}/documents/doc-01-trade-journal.pdf"
    tools.move_document(source, f"{MONTH}/sorted/2026/doc.pdf")
    after = snapshot(root)

    allowed = {*saved, f"{MONTH}/new", f"{MONTH}/new/inbox", f"{MONTH}/sorted", f"{MONTH}/sorted/2026"}
    allowed.add(f"{MONTH}/sorted/2026/doc.pdf")
    changed = {p for p in after if after[p] != before.get(p)}
    assert {p for p in changed if not (p == INDEX_DIR or p.startswith(f"{INDEX_DIR}/"))} == allowed
    assert set(before) - set(after) == {source}
    assert after[f"{MONTH}/sorted/2026/doc.pdf"] == before[source]
    for path, content in before.items():
        if path != source and isinstance(content, bytes) and not path.startswith(INDEX_DIR):
            assert after[path] == content, path


# Move


def test_move_refuses_an_unindexed_file(tmp_path):
    root, _ = demo_root(tmp_path)
    tools = FolioTools(root)
    tools.list_month_documents(MONTH)
    write(root / MONTH / "documents" / "late.pdf", pdf("late"))
    db = db_bytes(root)
    with pytest.raises(ToolInputError, match="not an indexed document location.*List or extract"):
        tools.move_document(f"{MONTH}/documents/late.pdf", f"{MONTH}/sorted/late.pdf")
    assert (root / MONTH / "documents" / "late.pdf").read_bytes() == pdf("late")
    assert not (root / MONTH / "sorted").exists()
    assert db_bytes(root) == db


def test_move_refuses_replaced_content(tmp_path):
    root, _ = demo_root(tmp_path)
    tools = FolioTools(root)
    tools.list_month_documents(MONTH)
    source = root / MONTH / "documents" / "doc-01-trade-journal.pdf"
    source.write_bytes(pdf("replaced"))
    db = db_bytes(root)
    with pytest.raises(ToolInputError, match="content changed.*List or extract"):
        tools.move_document(f"{MONTH}/documents/doc-01-trade-journal.pdf", f"{MONTH}/sorted/x.pdf")
    assert source.read_bytes() == pdf("replaced")
    assert not (root / MONTH / "sorted").exists()
    assert db_bytes(root) == db


def test_move_refuses_an_existing_target_and_a_missing_source(tmp_path):
    root, _ = demo_root(tmp_path)
    tools = FolioTools(root)
    tools.list_month_documents(MONTH)
    a, b = f"{MONTH}/documents/doc-01-trade-journal.pdf", f"{MONTH}/documents/doc-02-rent.pdf"
    before = snapshot(root)
    with pytest.raises(ToolInputError, match="already exists"):
        tools.move_document(a, b)
    (root / a).unlink()
    with pytest.raises(ToolInputError, match="missing or its content changed"):
        tools.move_document(a, f"{MONTH}/other.pdf")
    before.pop(a)
    assert snapshot(root) == before


class _FullDisk:
    """A file handle whose first write lands half its bytes and then fails as on a full disk."""

    def __init__(self, handle):
        self.handle = handle

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.handle.close()

    def write(self, data):
        self.handle.write(data[: len(data) // 2])
        self.handle.flush()
        raise OSError(errno.ENOSPC, "No space left on device")


def _no_hard_links(monkeypatch):
    def link(*args, **kwargs):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(os, "link", link)


MOVE_SOURCE = f"{MONTH}/documents/doc-01-trade-journal.pdf"
MOVE_TARGET = f"{MONTH}/sorted/2026/doc.pdf"


def _failed_move_changes_nothing(root, tools, error):
    before = snapshot(root)
    with pytest.raises(error):
        tools.move_document(MOVE_SOURCE, MOVE_TARGET)
    assert snapshot(root) == before  # no partial target, no new folders, source and DB unchanged
    assert not (root / MONTH / "sorted").exists()
    assert [r["path"] for r in query(tools, f"SELECT path FROM locations WHERE path = '{MOVE_SOURCE}'")] == [
        MOVE_SOURCE
    ]


def test_failed_copy_removes_the_partial_target(tmp_path, monkeypatch):
    root, _ = demo_root(tmp_path)
    tools = FolioTools(root)
    tools.list_month_documents(MONTH)
    _no_hard_links(monkeypatch)
    real_open = Path.open

    def open_on_full_disk(self, mode="r", *args, **kwargs):
        handle = real_open(self, mode, *args, **kwargs)
        return _FullDisk(handle) if mode == "xb" else handle

    monkeypatch.setattr(Path, "open", open_on_full_disk)
    _failed_move_changes_nothing(root, tools, ToolInputError)


@pytest.mark.parametrize("hard_links", [True, False], ids=["link", "copy"])
def test_failed_source_removal_removes_the_target(tmp_path, monkeypatch, hard_links):
    root, _ = demo_root(tmp_path)
    tools = FolioTools(root)
    tools.list_month_documents(MONTH)
    if not hard_links:
        _no_hard_links(monkeypatch)
    real_unlink = os.unlink
    source = root / MOVE_SOURCE

    def unlink(path, *args, **kwargs):
        if Path(path) == source:
            raise PermissionError(errno.EACCES, "Permission denied")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", unlink)
    _failed_move_changes_nothing(root, tools, ToolInputError)


def test_failed_hash_after_the_move_puts_the_file_back(tmp_path, monkeypatch):
    root, _ = demo_root(tmp_path)
    tools = FolioTools(root)
    tools.list_month_documents(MONTH)
    real_hash = tools_module.sha256_file
    target = root / MOVE_TARGET

    def sha256_file(path):
        if Path(path) == target:
            raise OSError(errno.EIO, "Input/output error")
        return real_hash(path)

    monkeypatch.setattr(tools_module, "sha256_file", sha256_file)
    _failed_move_changes_nothing(root, tools, OSError)


# Origins


def test_origins_of_bytes_listed_before_extract(tmp_path):
    root = tmp_path / "root"
    write(root / MONTH / "documents" / "inv.pdf", pdf("shared"))
    attachment = [("invoice.pdf", pdf("shared"))]
    write(root / MONTH / "emails" / "1.eml", eml(subject="First", message_id="<m1@x.example>", attachments=attachment))
    write(root / MONTH / "emails" / "2.eml", eml(subject="Again", message_id="<m2@x.example>", attachments=attachment))
    tools = FolioTools(root)
    tools.list_month_documents(MONTH)
    before = snapshot(root)

    result = extract(tools)
    assert statuses(result) == ["already_indexed", "already_indexed"]
    assert {a["path"] for m in result["messages"] for a in m["attachments"]} == {f"{MONTH}/documents/inv.pdf"}
    assert {k for k in snapshot(root) if not k.startswith(INDEX_DIR)} == {
        k for k in before if not k.startswith(INDEX_DIR)
    }

    restarted = FolioTools(root)
    origins_sql = "SELECT sha256, message_id, subject, attachment_name FROM origins ORDER BY id"
    origins = query(restarted, origins_sql)
    assert query(restarted, "SELECT count(*) AS n FROM identities") == [{"n": 1}]
    assert [(o["message_id"], o["subject"]) for o in origins] == [
        ("<m1@x.example>", "First"),
        ("<m2@x.example>", "Again"),
    ]
    assert {o["sha256"] for o in origins} == {sha(pdf("shared"))}

    extract(restarted)
    assert query(restarted, origins_sql) == origins


def test_same_bytes_in_two_messages_are_saved_once(tmp_path):
    root = tmp_path / "root"
    attachment = [("invoice.pdf", pdf("once"))]
    write(root / MONTH / "emails" / "1.eml", eml(subject="One", message_id="<o1@x.example>", attachments=attachment))
    write(root / MONTH / "emails" / "2.eml", eml(subject="Two", message_id="<o2@x.example>", attachments=attachment))
    tools = FolioTools(root)
    assert statuses(extract(tools)) == ["saved", "already_indexed"]
    assert sorted(p.name for p in (root / MONTH / "inbox").iterdir()) == ["invoice.pdf"]
    assert query(tools, "SELECT count(*) AS n FROM origins") == [{"n": 2}]


def test_origin_without_message_id_is_keyed_by_headers(tmp_path):
    root = tmp_path / "root"
    write(root / MONTH / "emails" / "1.eml", eml(subject="No id", message_id=None, attachments=[("n.pdf", pdf("N"))]))
    tools = FolioTools(root)
    extract(tools)
    extract(FolioTools(root))
    rows = query(tools, "SELECT message_id, sender, subject, date, attachment_name FROM origins")
    assert len(rows) == 1
    assert rows[0]["message_id"] is None and rows[0]["subject"] == "No id" and rows[0]["attachment_name"] == "n.pdf"


# Content replacement and deletion from outside the server


def test_content_replacement(mail_root):
    tools = FolioTools(mail_root)
    extract(tools)
    path = f"{MONTH}/inbox/a.pdf"
    record(tools, path, invoice_number="A-1")
    old = sha(pdf("A"))
    (mail_root / path).write_bytes(pdf("A replaced"))

    db = db_bytes(mail_root)
    assert query(tools, f"SELECT path FROM current_locations WHERE path = '{path}'") == []
    assert db_bytes(mail_root) == db
    with pytest.raises(ToolInputError, match="list the month again"):
        record(tools, path, supplier_id="other")
    assert db_bytes(mail_root) == db

    listing = tools.list_month_documents(MONTH)
    entry = next(d for d in listing["documents"] if d["path"] == path)
    assert entry["sha256"] == sha(pdf("A replaced"))
    assert entry["classified"] is False
    old_row = query(tools, f"SELECT classified, supplier_id, invoice_number FROM identities WHERE sha256 = '{old}'")
    assert old_row == [{"classified": 1, "supplier_id": "alpha", "invoice_number": "A-1"}]
    assert query(tools, f"SELECT path FROM locations WHERE sha256 = '{old}'") == []
    assert query(tools, f"SELECT count(*) AS n FROM origins WHERE sha256 = '{old}'") == [{"n": 1}]
    new = query(tools, f"SELECT classified, month FROM identities WHERE sha256 = '{sha(pdf('A replaced'))}'")
    assert new == [{"classified": 0, "month": MONTH}]

    again = extract(tools)
    attachment = again["messages"][0]["attachments"][0]
    assert attachment["status"] == "saved"
    assert attachment["path"] == f"{MONTH}/inbox/a-1.pdf"
    assert (mail_root / path).read_bytes() == pdf("A replaced")


def test_stale_locations_are_reconciled_by_extract(mail_root):
    tools = FolioTools(mail_root)
    extract(tools)
    (mail_root / MONTH / "inbox" / "a.pdf").unlink()
    result = extract(tools)
    assert statuses(result) == ["saved", "already_indexed"]
    assert result["messages"][0]["attachments"][0]["path"] == f"{MONTH}/inbox/a.pdf"
    assert query(tools, "SELECT count(*) AS n FROM origins") == [{"n": 2}]


def test_deletion_is_seen_by_query_without_listing(mail_root):
    tools = FolioTools(mail_root)
    extract(tools)
    path = f"{MONTH}/inbox/a.pdf"
    (mail_root / path).unlink()
    db = db_bytes(mail_root)
    assert query(tools, f"SELECT path FROM current_locations WHERE path = '{path}'") == []
    assert query(tools, f"SELECT path FROM locations WHERE path = '{path}'") == [{"path": path}]
    assert db_bytes(mail_root) == db


def test_list_drops_missing_locations_and_keeps_identities(mail_root):
    tools = FolioTools(mail_root)
    extract(tools)
    record(tools, f"{MONTH}/inbox/a.pdf")
    (mail_root / MONTH / "inbox" / "a.pdf").unlink()
    listing = tools.list_month_documents(MONTH)
    assert listing["dropped_locations"] == [f"{MONTH}/inbox/a.pdf"]
    assert query(tools, f"SELECT supplier_id FROM identities WHERE sha256 = '{sha(pdf('A'))}'") == [
        {"supplier_id": "alpha"}
    ]


# Record


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("net", "1.234"),
        ("vat", "abc"),
        ("gross", "1e2"),
        ("net", ""),
        ("issue_date", "2026-02-30"),
        ("issue_date", "03.11.2026"),
        ("month", "2026-13"),
        ("supplier_id", ""),
    ],
)
def test_record_refuses_invalid_values(mail_root, field, value):
    tools = FolioTools(mail_root)
    extract(tools)
    db = db_bytes(mail_root)
    with pytest.raises(ToolInputError):
        record(tools, f"{MONTH}/inbox/a.pdf", **{field: value})
    assert db_bytes(mail_root) == db


def test_record_refuses_an_unknown_path_and_replaces_a_classification(mail_root):
    tools = FolioTools(mail_root)
    extract(tools)
    with pytest.raises(ToolInputError, match="not an indexed document location"):
        record(tools, f"{MONTH}/inbox/none.pdf")
    record(tools, f"{MONTH}/inbox/a.pdf", invoice_number="A-1")
    result = record(tools, f"{MONTH}/inbox/a.pdf", supplier_id="gamma", net="-5.5", vat="-1.27", gross="-6.77")
    assert result["net"] == "-5.50" and result["invoice_number"] is None
    rows = query(tools, f"SELECT supplier_id, net, invoice_number FROM identities WHERE sha256 = '{sha(pdf('A'))}'")
    assert rows == [{"supplier_id": "gamma", "net": "-5.50", "invoice_number": None}]
    assert query(tools, "SELECT count(*) AS n FROM origins") == [{"n": 2}]
