"""Unit parts of the DB check that need no Docker; the check itself runs in the CI job task2."""

import socket
import struct
import threading

import pytest

from foliochain.task2.dbcheck import FORBIDDEN, READ_ONLY_OFF, host_login_needs_password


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
    verbs = [" ".join(statement.split()[:2]) for statement in FORBIDDEN]
    assert verbs == [
        "INSERT INTO",
        "UPDATE documents",
        "DELETE FROM",
        "TRUNCATE documents",
        "CREATE TABLE",
        "CREATE TEMP",
        "CREATE SCHEMA",
    ]
