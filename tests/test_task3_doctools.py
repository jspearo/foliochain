"""The document tools that folio-tools gained for the monthly graph (foliochain#9), in process."""

from __future__ import annotations

import base64
import errno
import os
import sqlite3
from pathlib import Path

import pytest
from task3_support import MONTH, db_file, eml, expected_config, opened_files, pdf, sha, snapshot, write

from foliochain.task3 import index as idx
from foliochain.task3 import tools as t
from foliochain.task3.tools import FolioTools, document_id
from foliochain.task3.workspace import ToolInputError

TARGET = f"output/{MONTH}/attachments"
SAME = pdf("same-bytes")


def classification(supplier="dodavatel-a", number="F-1", total="12.30", **extra):
    fields = {
        "document_type": "invoice",
        "supplier": supplier,
        "document_number": number,
        "issue_date": "2026-11-02",
        "net": "10.00",
        "vat_rate": "0.23",
        "vat": "2.30",
        "total": total,
        "currency": "EUR",
    }
    return fields | extra


@pytest.fixture
def root(tmp_path):
    root = tmp_path / "root"
    write(root / MONTH / "expected-monthly.yaml", expected_config("dodavatel-a", "dodavatel-b"))
    write(root / MONTH / "emails" / "b-second.eml", eml(subject="Again", attachments=[("copy.pdf", SAME)]))
    write(
        root / MONTH / "emails" / "a-first.eml",
        eml(subject="Invoices", attachments=[("first.pdf", SAME), ("other.pdf", pdf("other"))]),
    )
    return root


def collect(folio):
    return folio.collect_email_documents(MONTH, MONTH, TARGET)["documents"]


def rows(root):
    with sqlite3.connect(db_file(root)) as conn:
        return conn.execute("SELECT doc_id, path, counted, status FROM documents ORDER BY doc_id").fetchall()


def test_collect_gives_identical_attachments_separate_ids_paths_and_rows(root):
    inputs = snapshot(root / MONTH)
    folio = FolioTools(root)
    docs = collect(folio)
    assert [(d["source_eml"], d["attachment_position"]) for d in docs] == [
        (f"{MONTH}/emails/a-first.eml", 1),
        (f"{MONTH}/emails/a-first.eml", 2),
        (f"{MONTH}/emails/b-second.eml", 1),
    ]
    first, _, copy = docs
    assert first["sha256"] == copy["sha256"] == sha(SAME)
    assert first["doc_id"] != copy["doc_id"]
    assert first["doc_id"] == document_id(sha(SAME), f"{MONTH}/emails/a-first.eml", 1)
    assert first["path"] == f"{TARGET}/{first['doc_id']}/first.pdf"
    assert copy["path"] == f"{TARGET}/{copy['doc_id']}/copy.pdf"
    assert (root / first["path"]).read_bytes() == (root / copy["path"]).read_bytes() == SAME
    assert len(rows(root)) == 3
    assert [d["collect_status"] for d in collect(folio)] == ["already_collected"] * 3
    assert len(rows(root)) == 3
    assert snapshot(root / MONTH) == inputs


def test_collect_matches_the_eml_extension_in_any_case(root):
    write(root / MONTH / "emails" / "c-upper.EML", eml(subject="Upper", attachments=[("u.pdf", pdf("upper"))]))
    write(root / MONTH / "emails" / "d-mixed.Eml", eml(subject="Mixed", attachments=[("m.pdf", pdf("mixed"))]))
    docs = collect(FolioTools(root))
    assert [d["source_eml"] for d in docs][-2:] == [f"{MONTH}/emails/c-upper.EML", f"{MONTH}/emails/d-mixed.Eml"]
    assert len(rows(root)) == 5


def test_document_tools_never_write_into_an_input_folder(root):
    folio = FolioTools(root)
    doc = collect(folio)[0]
    for call in (
        lambda: folio.collect_email_documents(MONTH, MONTH, f"{MONTH}/extracted"),
        lambda: folio.move_document_by_id(doc["doc_id"], f"{MONTH}/x.pdf"),
        lambda: folio.copy_document_by_id(doc["doc_id"], f"{MONTH}/x.pdf"),
        lambda: folio.write_new_file(f"{MONTH}/note.txt", "x"),
        lambda: folio.rename_folder(TARGET, f"{MONTH}/renamed"),
    ):
        with pytest.raises(ToolInputError, match="input folder"):
            call()
    for bad in ("../x.pdf", "/abs.pdf", ".foliochain/x.pdf"):
        with pytest.raises(ToolInputError):
            folio.move_document_by_id(doc["doc_id"], bad)


def test_links_to_an_input_folder_are_refused_as_destinations_and_move_sources(root):
    folio = FolioTools(root)
    doc = collect(folio)[0]
    inputs = snapshot(root / MONTH)
    (root / "alias").symlink_to(MONTH, target_is_directory=True)
    (root / "output" / "deep").symlink_to(f"../{MONTH}/emails", target_is_directory=True)
    for target in ("alias/x.pdf", "output/deep/x.pdf"):
        for tool, args in (
            (folio.move_document_by_id, (doc["doc_id"], target)),
            (folio.copy_document_by_id, (doc["doc_id"], target)),
            (folio.write_new_file, (target, "x")),
            (folio.rename_folder, (TARGET, target)),
        ):
            with pytest.raises(ToolInputError, match="input folder"):
                tool(*args)
    with pytest.raises(ToolInputError, match="input folder"):
        folio.collect_email_documents(MONTH, MONTH, "alias/extracted")
    with pytest.raises(ToolInputError, match="input folder"):
        folio.rename_folder("alias", "output/renamed")
    assert snapshot(root / MONTH) == inputs

    # An input folder that is itself a link protects its target folder too.
    write(root / "data" / "keep.txt", b"input")
    os.rename(root / MONTH, root / "data" / "month")
    (root / MONTH).symlink_to("data/month", target_is_directory=True)
    with pytest.raises(ToolInputError, match="input folder"):
        folio.write_new_file("data/month/new.txt", "x")


def test_rename_folder_refuses_a_folder_that_holds_a_linked_input_folder(root):
    folio = FolioTools(root)
    collect(folio)
    os.makedirs(root / "data")
    os.rename(root / MONTH, root / "data" / "month")
    (root / MONTH).symlink_to("data/month", target_is_directory=True)
    inputs = snapshot(root / MONTH)
    for source in ("data", "data/month"):
        with pytest.raises(ToolInputError, match="input folder"):
            folio.rename_folder(source, "archive")
    assert (root / "data" / "month").is_dir() and not (root / "archive").exists()
    assert (root / MONTH).resolve() == (root / "data" / "month").resolve()
    assert snapshot(root / MONTH) == inputs
    os.makedirs(root / "data" / "other")
    assert folio.rename_folder("data/other", "archive")["new_path"] == "archive"  # no inputs inside: allowed


def test_a_move_never_takes_its_source_out_of_an_input_folder(root):
    folio = FolioTools(root)
    doc = collect(folio)[0]
    with sqlite3.connect(db_file(root)) as conn:  # an indexed path that became an alias of the inputs
        conn.execute("UPDATE documents SET path = ? WHERE doc_id = ?", ("alias/doc.pdf", doc["doc_id"]))
    write(root / MONTH / "doc.pdf", SAME)
    (root / "alias").symlink_to(MONTH, target_is_directory=True)
    with pytest.raises(ToolInputError, match="input folder"):
        folio.move_document_by_id(doc["doc_id"], f"output/{MONTH}/filed/doc.pdf")
    assert (root / MONTH / "doc.pdf").read_bytes() == SAME
    assert not (root / f"output/{MONTH}/filed/doc.pdf").exists()


def test_read_document_checks_the_sha256(root):
    folio = FolioTools(root)
    doc = collect(folio)[1]
    read = folio.read_document(doc["doc_id"])
    assert base64.b64decode(read["data_base64"]) == pdf("other")
    assert read["media_type"] == "application/pdf"
    (root / doc["path"]).write_bytes(b"changed")
    with pytest.raises(ToolInputError, match="changed"):
        folio.read_document(doc["doc_id"])
    with pytest.raises(ToolInputError, match="not a known document id"):
        folio.read_document("0" * 16)


def test_move_by_id_updates_the_index_and_finds_documents_by_id(root):
    folio = FolioTools(root)
    doc = collect(folio)[0]
    moved = folio.move_document_by_id(doc["doc_id"], f"output/{MONTH}/filed/a.pdf")
    assert moved["status"] == "moved"
    assert not (root / doc["path"]).exists()
    assert (root / f"output/{MONTH}/filed/a.pdf").read_bytes() == SAME
    assert folio.read_document(doc["doc_id"])["path"] == f"output/{MONTH}/filed/a.pdf"
    again = folio.move_document_by_id(doc["doc_id"], f"output/{MONTH}/filed/a.pdf")
    assert again["status"] == "unchanged"


def test_move_retry_after_a_failure_between_the_move_and_the_index_update(root, monkeypatch):
    folio = FolioTools(root)
    doc = collect(folio)[0]
    target = f"output/{MONTH}/filed/a.pdf"
    original = idx.set_document_path

    def fail(*args):
        raise OSError("injected failure after the move")

    monkeypatch.setattr(idx, "set_document_path", fail)
    with pytest.raises(OSError, match="injected"):
        folio.move_document_by_id(doc["doc_id"], target)
    assert (root / target).read_bytes() == SAME and not (root / doc["path"]).exists()
    with sqlite3.connect(db_file(root)) as conn:
        assert (
            conn.execute("SELECT path FROM documents WHERE doc_id = ?", (doc["doc_id"],)).fetchone()[0] == doc["path"]
        )
    monkeypatch.setattr(idx, "set_document_path", original)
    retry = FolioTools(root).move_document_by_id(doc["doc_id"], target)
    assert retry["status"] == "completed"
    assert folio.read_document(doc["doc_id"])["path"] == target
    assert len(rows(root)) == 3


def test_move_retry_after_a_crash_between_link_and_unlink(root):
    folio = FolioTools(root)
    doc = collect(folio)[0]
    target = root / f"output/{MONTH}/filed/a.pdf"
    target.parent.mkdir(parents=True)
    os.link(root / doc["path"], target)  # the state a crash after the link leaves
    result = folio.move_document_by_id(doc["doc_id"], f"output/{MONTH}/filed/a.pdf")
    assert result["status"] == "completed"
    assert not (root / doc["path"]).exists() and target.read_bytes() == SAME


def test_a_move_through_a_folder_alias_of_its_source_keeps_the_document(root):
    folio = FolioTools(root)
    doc = collect(folio)[0]
    source = root / doc["path"]
    alias = root / f"output/{MONTH}/filed"
    alias.parent.mkdir(parents=True, exist_ok=True)
    alias.symlink_to(source.parent, target_is_directory=True)  # filed/ is the document's own folder
    target = f"output/{MONTH}/filed/{source.name}"
    for _ in range(2):  # the retry finds the index already at the target
        assert folio.move_document_by_id(doc["doc_id"], target)["status"] == "unchanged"
        assert source.read_bytes() == SAME
        assert folio.read_document(doc["doc_id"])["path"] == target
    assert len(rows(root)) == 3


def test_a_move_retry_through_a_folder_alias_keeps_the_document(root, monkeypatch):
    folio = FolioTools(root)
    doc = collect(folio)[0]
    source = root / doc["path"]
    alias = root / f"output/{MONTH}/filed"
    alias.parent.mkdir(parents=True, exist_ok=True)
    alias.symlink_to(source.parent, target_is_directory=True)
    target = f"output/{MONTH}/filed/{source.name}"

    def fail(*args):
        raise OSError("injected failure before the index update")

    original = idx.set_document_path
    monkeypatch.setattr(idx, "set_document_path", fail)
    with pytest.raises(OSError, match="injected"):
        folio.move_document_by_id(doc["doc_id"], target)
    monkeypatch.setattr(idx, "set_document_path", original)
    assert source.read_bytes() == SAME
    assert FolioTools(root).move_document_by_id(doc["doc_id"], target)["status"] == "unchanged"
    assert source.read_bytes() == SAME and folio.read_document(doc["doc_id"])["path"] == target


def test_move_never_overwrites_other_content_and_keeps_the_source(root):
    folio = FolioTools(root)
    doc = collect(folio)[0]
    other = write(root / f"output/{MONTH}/filed/taken.pdf", b"different content")
    with pytest.raises(ToolInputError, match="other content"):
        folio.move_document_by_id(doc["doc_id"], f"output/{MONTH}/filed/taken.pdf")
    assert other.read_bytes() == b"different content"
    assert (root / doc["path"]).read_bytes() == SAME
    (root / doc["path"]).unlink()
    with pytest.raises(ToolInputError, match="missing"):
        folio.move_document_by_id(doc["doc_id"], f"output/{MONTH}/filed/new.pdf")


def test_copy_by_id_accepts_only_identical_existing_files(root):
    folio = FolioTools(root)
    doc = collect(folio)[0]
    target = f"output/{MONTH}/package.partial/a.pdf"
    assert folio.copy_document_by_id(doc["doc_id"], target)["status"] == "copied"
    assert folio.copy_document_by_id(doc["doc_id"], target)["status"] == "exists"
    assert (root / doc["path"]).read_bytes() == (root / target).read_bytes() == SAME
    write(root / f"output/{MONTH}/package.partial/b.pdf", b"other")
    with pytest.raises(ToolInputError, match="other content"):
        folio.copy_document_by_id(doc["doc_id"], f"output/{MONTH}/package.partial/b.pdf")
    assert (root / f"output/{MONTH}/package.partial/b.pdf").read_bytes() == b"other"


def test_record_entry_is_idempotent_and_rejects_unknown_ids_and_stale_paths(root):
    folio = FolioTools(root)
    doc = collect(folio)[0]
    for _ in range(2):
        recorded = folio.record_document_entry(
            doc["doc_id"], doc["path"], "recorded", True, classification(), decision_source="human"
        )
    assert recorded["supplier"] == "dodavatel-a" and recorded["decision_source"] == "human"
    assert len(rows(root)) == 3
    with pytest.raises(ToolInputError, match="not a known document id"):
        folio.record_document_entry("f" * 16, doc["path"], "recorded", True)
    with pytest.raises(ToolInputError, match="move it first"):
        folio.record_document_entry(doc["doc_id"], f"output/{MONTH}/elsewhere.pdf", "recorded", True)
    with pytest.raises(ToolInputError, match="status"):
        folio.record_document_entry(doc["doc_id"], doc["path"], "approved", True)
    with pytest.raises(ToolInputError, match="classification"):
        folio.record_document_entry(doc["doc_id"], doc["path"], "recorded", True, {"supplier": "x"})


def test_non_counted_documents_are_ignored_by_completeness_and_queries(root):
    folio = FolioTools(root)
    first, other, copy = collect(folio)
    folio.record_document_entry(first["doc_id"], first["path"], "recorded", True, classification())
    folio.record_document_entry(
        copy["doc_id"], copy["path"], "duplicate", False, classification(), duplicate_of=first["doc_id"]
    )
    folio.record_document_entry(other["doc_id"], other["path"], "excluded", False)
    result = folio.check_completeness(MONTH)
    assert result["present"] == ["dodavatel-a"] and result["missing"] == ["dodavatel-b"]
    assert result["duplicates"] == [] and result["unclassified"] == []
    assert result["counted_documents"] == 1 and result["not_counted_documents"] == 2
    query = folio.query_index("SELECT doc_id FROM current_documents")
    assert [row["doc_id"] for row in query["rows"]] == [first["doc_id"]]
    all_rows = folio.query_index("SELECT doc_id, counted FROM documents ORDER BY doc_id")
    assert len(all_rows["rows"]) == 3


# The index schema of #8 before this issue (SCHEMA_VERSION 1), as it is on disk in an existing workdir.
V1_SCHEMA = """
CREATE TABLE identities (
    sha256 TEXT PRIMARY KEY, month TEXT NOT NULL, size INTEGER NOT NULL, extension TEXT NOT NULL,
    classified INTEGER NOT NULL DEFAULT 0, supplier_id TEXT, document_type TEXT, invoice_number TEXT,
    issue_date TEXT, net TEXT, vat TEXT, gross TEXT, currency TEXT
);
CREATE TABLE locations (path TEXT PRIMARY KEY, sha256 TEXT NOT NULL REFERENCES identities(sha256));
CREATE INDEX locations_sha256 ON locations(sha256);
CREATE TABLE origins (
    id INTEGER PRIMARY KEY, sha256 TEXT NOT NULL REFERENCES identities(sha256), origin_key TEXT NOT NULL,
    message_id TEXT, sender TEXT, subject TEXT, date TEXT, attachment_name TEXT NOT NULL,
    UNIQUE (sha256, origin_key)
);
PRAGMA user_version = 1;
"""


def test_read_only_tools_work_on_a_v1_index_and_a_write_upgrades_it(root):
    invoice = pdf("v1-invoice")
    write(root / MONTH / "invoice.pdf", invoice)
    db_file(root).parent.mkdir(parents=True)
    with sqlite3.connect(db_file(root)) as conn:
        conn.executescript(V1_SCHEMA)
        conn.execute("INSERT INTO identities (sha256, month, size, extension, classified, supplier_id) "
                     "VALUES (?, ?, ?, 'pdf', 1, 'dodavatel-a')", (sha(invoice), MONTH, len(invoice)))  # fmt: skip
        conn.execute("INSERT INTO locations VALUES (?, ?)", (f"{MONTH}/invoice.pdf", sha(invoice)))
    before = db_file(root).read_bytes()
    folio = FolioTools(root)
    result = folio.check_completeness(MONTH)
    assert result["present"] == ["dodavatel-a"] and result["missing"] == ["dodavatel-b"]
    assert folio.query_index("SELECT path FROM locations")["rows"] == [{"path": f"{MONTH}/invoice.pdf"}]
    assert folio.query_index("SELECT path FROM current_locations")["rows"] == [{"path": f"{MONTH}/invoice.pdf"}]
    assert folio.query_index("SELECT doc_id FROM current_documents")["rows"] == []
    with pytest.raises(ToolInputError, match="not a known document id"):
        folio.read_document("0123456789abcdef")
    assert db_file(root).read_bytes() == before  # reading never upgrades the schema
    assert len(collect(folio)) == 3  # an authorized write applies V2 and keeps the V1 data
    with sqlite3.connect(db_file(root)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (idx.SCHEMA_VERSION,)
        assert conn.execute("SELECT count(*) FROM identities").fetchone() == (1,)


def test_write_new_file_rename_folder_and_list_folder(root):
    folio = FolioTools(root)
    path = f"output/{MONTH}/reports/report-001.md"
    assert folio.write_new_file(path, "# report\n")["status"] == "written"
    assert folio.write_new_file(path, "# report\n")["status"] == "exists"
    with pytest.raises(ToolInputError, match="other content"):
        folio.write_new_file(path, "# changed\n")
    assert (root / path).read_text() == "# report\n"
    listing = folio.list_folder(f"output/{MONTH}/reports")
    assert listing["entries"] == [{"name": "report-001.md", "type": "file", "size": 9, "sha256": sha(b"# report\n")}]
    assert folio.list_folder(f"output/{MONTH}/nothing") == {
        "path": f"output/{MONTH}/nothing",
        "exists": False,
        "entries": [],
    }
    folio.write_new_file(f"output/{MONTH}/a/x.txt", "x")
    folio.write_new_file(f"output/{MONTH}/b/y.txt", "y")
    with pytest.raises(ToolInputError, match="already exists"):
        folio.rename_folder(f"output/{MONTH}/a", f"output/{MONTH}/b")
    assert folio.rename_folder(f"output/{MONTH}/a", f"output/{MONTH}/c")["new_path"] == f"output/{MONTH}/c"
    assert (root / f"output/{MONTH}/c/x.txt").read_text() == "x" and (root / f"output/{MONTH}/b/y.txt").exists()


def test_an_interrupted_write_leaves_nothing_next_to_its_target_and_a_retry_succeeds(root, monkeypatch):
    folio = FolioTools(root)
    target = f"output/{MONTH}/package.partial/index.csv"

    def crash(fd):
        raise OSError("injected failure inside the write")

    with monkeypatch.context() as m:
        m.setattr(os, "fsync", crash)
        with pytest.raises(OSError, match="inside the write"):
            folio.write_new_file(target, "a,b\n")
    assert list((root / target).parent.iterdir()) == []
    assert list((root / ".foliochain" / "tmp").iterdir()) == []

    # A killed process runs no cleanup: its temporary stays in .foliochain/tmp/, never next to the target.
    with monkeypatch.context() as m:
        m.setattr(os, "fsync", crash)
        m.setattr("foliochain.task3.tools._discard", lambda path: None)
        with pytest.raises(OSError):
            folio.write_new_file(target, "a,b\n")
    assert len(list((root / ".foliochain" / "tmp").iterdir())) == 1
    assert folio.write_new_file(target, "a,b\n")["status"] == "written"
    assert [p.name for p in (root / target).parent.iterdir()] == ["index.csv"]


def test_temporary_files_refuse_a_linked_tmp_folder(root, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / ".foliochain").mkdir()
    (root / ".foliochain" / "tmp").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ToolInputError, match="not a link"):
        FolioTools(root).write_new_file(f"output/{MONTH}/note.txt", "x")
    assert list(outside.iterdir()) == [] and not (root / f"output/{MONTH}/note.txt").exists()


def test_expected_suppliers_lists_ids_and_names(root):
    suppliers = FolioTools(root).expected_suppliers(MONTH)["suppliers"]
    assert suppliers == [
        {"id": "dodavatel-a", "name": "Fiktivna firma dodavatel-a s.r.o."},
        {"id": "dodavatel-b", "name": "Fiktivna firma dodavatel-b s.r.o."},
    ]


def test_collect_refuses_a_document_folder_linked_into_the_inputs(root):
    inputs = snapshot(root / MONTH)
    doc_id = document_id(sha(SAME), f"{MONTH}/emails/a-first.eml", 1)
    (root / TARGET).mkdir(parents=True)
    (root / TARGET / doc_id).symlink_to(f"../../../{MONTH}", target_is_directory=True)
    with pytest.raises(ToolInputError, match="input folder"):
        collect(FolioTools(root))
    assert snapshot(root / MONTH) == inputs  # nothing was written through the link


def test_list_folder_lists_links_and_other_entries_without_following_them(root, tmp_path):
    folio = FolioTools(root)
    folder = root / f"output/{MONTH}/package"
    write(folder / "a.pdf", b"a")
    (folder / "inside").symlink_to("a.pdf")
    (folder / "outside").symlink_to(tmp_path, target_is_directory=True)
    os.mkfifo(folder / "pipe")
    entries = folio.list_folder(f"output/{MONTH}/package")["entries"]
    assert entries == [
        {"name": "a.pdf", "type": "file", "size": 1, "sha256": sha(b"a")},
        {"name": "inside", "type": "link"},
        {"name": "outside", "type": "link"},
        {"name": "pipe", "type": "other"},
    ]


def test_list_folder_without_hashes_opens_no_file(root):
    folio = FolioTools(root)
    folder = root / f"output/{MONTH}/package"
    write(folder / "a.pdf", b"abc")
    (folder / "sub").mkdir()
    with opened_files() as opened:
        entries = folio.list_folder(f"output/{MONTH}/package", hashes=False)["entries"]
    assert entries == [{"name": "a.pdf", "type": "file", "size": 3}, {"name": "sub", "type": "folder"}]
    assert not [path for path in opened if Path(path).name == "a.pdf"]
    with opened_files() as opened:
        assert folio.list_folder(f"output/{MONTH}/package")["entries"][0]["sha256"] == sha(b"abc")
    assert [path for path in opened if Path(path).name == "a.pdf"]  # the recorder sees a hashing listing


def _no_hard_links(monkeypatch, *, rename_never_replaces):
    def link(*args, **kwargs):
        raise OSError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, "link", link)
    monkeypatch.setattr(t, "RENAME_NEVER_REPLACES", rename_never_replaces)


def test_without_hard_links_and_an_atomic_rename_nothing_is_created(root, monkeypatch):
    folio = FolioTools(root)
    docs = collect(folio)
    before = snapshot(root / "output")
    _no_hard_links(monkeypatch, rename_never_replaces=False)
    package = f"output/{MONTH}/package.partial"
    with pytest.raises(ToolInputError, match="no hard links"):
        folio.copy_document_by_id(docs[0]["doc_id"], f"{package}/a.pdf")
    with pytest.raises(ToolInputError, match="no hard links"):
        folio.move_document_by_id(docs[0]["doc_id"], f"output/{MONTH}/filed/a.pdf")
    with pytest.raises(ToolInputError, match="no hard links"):
        folio.write_new_file(f"{package}/index.csv", "a,b\n")
    assert not (root / f"{package}/a.pdf").exists() and not (root / f"{package}/index.csv").exists()
    assert not (root / f"output/{MONTH}/filed/a.pdf").exists()
    assert {k: v for k, v in snapshot(root / "output").items() if k in before} == before  # sources kept


def test_without_hard_links_a_killed_fallback_copy_leaves_no_partial_target(root, monkeypatch):
    folio = FolioTools(root)
    doc = collect(folio)[0]
    target = f"output/{MONTH}/package.partial/a.pdf"
    _no_hard_links(monkeypatch, rename_never_replaces=True)

    def killed(source, destination):  # half the bytes, then the process dies: no cleanup runs
        destination.write_bytes(source.read_bytes()[:10])
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(t, "_copy_to_new_file", killed)
        m.setattr(t, "_discard", lambda path: None)
        with pytest.raises(KeyboardInterrupt):
            folio.copy_document_by_id(doc["doc_id"], target)
    assert not (root / target).exists()  # the partial copy is in .foliochain/tmp/, never at the target
    assert len(list((root / ".foliochain" / t.TEMPORARY_DIR).iterdir())) == 1
    assert FolioTools(root).copy_document_by_id(doc["doc_id"], target)["status"] == "copied"
    assert (root / target).read_bytes() == SAME == (root / doc["path"]).read_bytes()

    # Moves and new files are published by the rename as well.
    moved = folio.move_document_by_id(doc["doc_id"], f"output/{MONTH}/filed/a.pdf")
    assert moved["status"] == "moved" and not (root / doc["path"]).exists()
    assert (root / f"output/{MONTH}/filed/a.pdf").read_bytes() == SAME
    assert folio.write_new_file(f"output/{MONTH}/note.txt", "x")["status"] == "written"
    assert folio.write_new_file(f"output/{MONTH}/note.txt", "x")["status"] == "exists"
