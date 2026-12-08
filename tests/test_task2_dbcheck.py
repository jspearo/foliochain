"""Unit parts of the DB check that need no Docker; the check itself runs in the CI job task2."""

import os
import re
import socket
import struct
import threading
import time

import pytest

from foliochain.task2 import dbcheck
from foliochain.task2.dbcheck import FORBIDDEN, READ_ONLY_OFF, host_login_needs_password
from foliochain.task2.seed import REPO_ROOT


def serve_once(reply: bytes) -> int:
    """A one-connection server that reads a startup message and answers with ``reply``; returns its port."""
    server = socket.create_server(("127.0.0.1", 0))
    port = server.getsockname()[1]

    def handle():
        with server, server.accept()[0] as conn:
            length = struct.unpack("!I", conn.recv(4, socket.MSG_WAITALL))[0]
            body = conn.recv(length - 4, socket.MSG_WAITALL)
            assert struct.unpack("!I", body[:4])[0] == 196608 and b"user\0foliochain_reader\0" in body
            conn.sendall(reply)

    threading.Thread(target=handle, daemon=True).start()
    return port


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (b"R" + struct.pack("!II", 23, 10) + b"SCRAM-SHA-256\0\0", True),  # AuthenticationSASL
        (b"R" + struct.pack("!II", 8, 0), False),  # AuthenticationOk: no password asked
        (b"R" + struct.pack("!II", 8, 3), False),  # cleartext password
        (b"E" + struct.pack("!I", 4) + b"\0" * 5, False),
    ],
)
def test_host_login_probe(reply, expected):
    assert host_login_needs_password(serve_once(reply), "foliochain_reader") is expected


def test_host_login_probe_without_a_server():
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
    assert host_login_needs_password(port, "foliochain_reader") is None


def test_the_read_only_probes_cover_the_issue_list():
    assert len(READ_ONLY_OFF) == 2
    verbs = [" ".join(statement.split()[:2]) for statement in FORBIDDEN if "pg_catalog." not in statement]
    assert verbs == [
        "INSERT INTO",
        "UPDATE documents",
        "DELETE FROM",
        "TRUNCATE documents",
        "CREATE TABLE",
        "CREATE TEMP",
        "CREATE SCHEMA",
    ]


def test_the_read_only_probes_cover_every_large_object_write():
    roles_sql = (REPO_ROOT / "task2" / "db" / "roles.sql").read_text(encoding="utf-8")
    revoked = set(re.findall(r"pg_catalog\.(lo\w+)\(", roles_sql))
    probed = {statement.split("pg_catalog.")[1].split("(")[0] for statement in FORBIDDEN if "pg_catalog." in statement}
    assert (
        revoked
        == probed
        == {
            "lo_creat",
            "lo_create",
            "lo_from_bytea",
            "lo_put",
            "lowrite",
            "lo_truncate",
            "lo_truncate64",
            "lo_unlink",
        }
    )


@pytest.mark.parametrize(
    ("hang", "message"),
    [
        ("pg_isready", "Postgres did not finish loading the seed within 1 s"),
        ("psql", "setting the role passwords timed out"),
        ("sh", "the read-only role could not log in with its password within 1 s"),
    ],
)
def test_a_hanging_probe_is_killed_at_the_deadline(tmp_path, monkeypatch, hang, message):
    # A fake docker that answers everything at once, except a docker compose exec of the given command, which hangs.
    docker = tmp_path / "docker"
    pid_file = tmp_path / "hung.pid"
    docker.write_text(
        "#!/bin/sh\n"
        'for a in "$@"; do if [ "$a" = "$FAKE_HANG" ]; then echo $$ > "$FAKE_PID"; exec sleep 600; fi; done\n'
    )
    docker.chmod(0o755)
    monkeypatch.setenv("FAKE_HANG", hang)
    monkeypatch.setenv("FAKE_PID", str(pid_file))
    monkeypatch.setattr(dbcheck, "PROBE_MIN_SECONDS", 1.0)
    check = dbcheck.DbCheck("foliochain-check-test", 1, docker=str(docker))
    started = time.monotonic()
    with pytest.raises(dbcheck.CheckFailed, match=message):
        check.start()
    assert time.monotonic() - started < 20
    with pytest.raises(ProcessLookupError):  # the hung probe was killed and reaped
        os.kill(int(pid_file.read_text()), 0)
