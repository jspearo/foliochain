"""Plaintext-secret scan against a fake docker; the real-Docker run is in test_task2_docker.py."""

import io
import json
import sys
from contextlib import redirect_stdout
from pathlib import Path

import pytest

from foliochain.task2 import scan as plaintext_scan
from foliochain.task2.scan import _Needles, print_report, scan

FAKE_DOCKER = Path(__file__).parent / "task2_fake_docker.py"
SECRET = "fictionalScanSecret0123456789"
OTHER = "fictionalOtherSecret987654321"


@pytest.fixture
def docker(tmp_path, monkeypatch):
    """A fake docker command and a function that writes its scenario (clean unless changed)."""
    wrapper = tmp_path / "docker"
    wrapper.write_text(f"#!/bin/sh\nexec '{sys.executable}' '{FAKE_DOCKER}' \"$@\"\n")
    wrapper.chmod(0o755)
    scenario_path = tmp_path / "scenario.json"
    monkeypatch.setenv("FAKE_DOCKER_SCENARIO", str(scenario_path))

    def write(**changes):
        scenario = {
            "project": "fc-test",
            "containers": {
                "c1": {
                    "name": "fc-test-postgres-1",
                    "image": "sha256:aaa",
                    "env": ["POSTGRES_PASSWORD_FILE=/proc/sys/kernel/random/uuid"],
                    "logs": "database system is ready to accept connections\n",
                    "files": {"etc/hostname": "fc", "var/log/x.log": "nothing here"},
                }
            },
            "images": {"sha256:aaa": {"inspect": '[{"Config": {}}]', "history": "CMD postgres"}},
            "volumes": {"fc-test_postgres-data": {"global/1260": "SCRAM-SHA-256$4096:salt$stored:server"}},
        }
        for path, value in changes.items():
            target = scenario
            *parents, leaf = path.split("__")
            for key in parents:
                target = target[key]
            target[leaf] = value
        scenario_path.write_text(json.dumps(scenario))

    write()
    return str(wrapper), write


def run(docker_path, values=(SECRET,), host_paths=()):
    return scan("fc-test", list(values), host_paths, docker=docker_path)


def test_clean_project_passes_and_every_place_is_scanned(docker, tmp_path):
    path, _ = docker
    (tmp_path / "host").mkdir()
    (tmp_path / "host" / "out.txt").write_text("no secret")
    report = run(path, host_paths=[tmp_path / "host"])
    assert report.ok, report
    places = "\n".join(report.scanned)
    for place in (
        "docker inspect of container fc-test-postgres-1",
        "docker image inspect of image sha256:aaa",
        "docker image history of image sha256:aaa",
        "docker logs of container fc-test-postgres-1",
        "docker export of container fc-test-postgres-1 (2 entries)",
        "volume fc-test_postgres-data (1 entries)",
        "host path",
    ):
        assert place in places


@pytest.mark.parametrize(
    ("change", "place"),
    [
        ({"containers__c1__env": [f"PGPASSWORD={SECRET}"]}, "docker inspect of container fc-test-postgres-1"),
        ({"images__sha256:aaa__history": f"ENV X={SECRET}"}, "docker image history of image sha256:aaa"),
        ({"containers__c1__logs": f"STATEMENT: ALTER ROLE x PASSWORD '{SECRET}'"}, "docker logs of container"),
        (
            {"containers__c1__files": {"root/.psql_history": f"x {SECRET} y"}},
            "docker export of container fc-test-postgres-1: root/.psql_history",
        ),
        ({"containers__c1__files": {f"tmp/{SECRET}": ""}}, "docker export of container fc-test-postgres-1: tmp/"),
        (
            {"volumes__fc-test_postgres-data": {"pg_wal/0001": f"..{SECRET}.."}},
            "volume fc-test_postgres-data: pg_wal/0001",
        ),
    ],
)
def test_a_value_is_found_and_only_its_place_is_reported(docker, change, place):
    path, write = docker
    write(**change)
    report = run(path, values=(OTHER, SECRET))
    assert not report.ok
    assert any("value #2" in line and place in line for line in report.findings), report.findings
    out = io.StringIO()
    with redirect_stdout(out):
        print_report(report)
    assert SECRET not in out.getvalue() and SECRET not in repr(report)


def test_a_value_in_a_host_file_name_is_redacted(docker, tmp_path):
    path, _ = docker
    host = tmp_path / "host"
    host.mkdir()
    (host / f"{SECRET}.txt").write_text("x")
    report = run(path, host_paths=[host])
    assert any("<value #1>.txt" in line for line in report.findings)
    assert SECRET not in repr(report)


def test_utf16_and_host_files_are_found(docker, tmp_path):
    path, _ = docker
    host = tmp_path / "host"
    host.mkdir()
    (host / "a.bin").write_bytes(b"\xff\xfe" + SECRET.encode("utf-16-le"))
    report = run(path, host_paths=[host])
    assert [line for line in report.findings if "host file" in line and "a.bin" in line]


def test_a_value_across_a_chunk_boundary_is_found(monkeypatch):
    monkeypatch.setattr(plaintext_scan, "CHUNK", 8)
    data = io.BytesIO(b"x" * 13 + SECRET.encode() + b"y" * 5)
    assert _Needles([SECRET]).in_stream(data.read) == {1}


def test_a_failing_docker_command_is_an_error_not_a_pass(docker):
    path, write = docker
    write(fail=["export"])
    report = run(path)
    assert not report.ok and not report.findings
    assert any("docker export of container fc-test-postgres-1" in line for line in report.errors)


def test_cli_reads_values_from_stdin(docker, monkeypatch, capsys):
    path, write = docker
    monkeypatch.setenv("DOCKER", path)
    monkeypatch.setattr(sys, "stdin", io.StringIO(f"{SECRET}\n"))
    assert plaintext_scan.main(["--project", "fc-test"]) == 0
    write(containers__c1__logs=SECRET)
    monkeypatch.setattr(sys, "stdin", io.StringIO(f"{SECRET}\n"))
    assert plaintext_scan.main(["--project", "fc-test"]) == 1
    out = capsys.readouterr().out
    assert "FOUND: value #1 found in docker logs" in out and SECRET not in out
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    assert plaintext_scan.main(["--project", "fc-test"]) == 2


def assert_redacted(report, out=""):
    """No value in any report line or printed output, and every mention is the placeholder."""
    text = repr(report) + out
    assert SECRET not in text and OTHER not in text, text
    return text


def test_a_secret_bearing_scan_root_is_redacted_everywhere(docker, monkeypatch, capsys, tmp_path):
    path, _ = docker
    root = tmp_path / f"home-{SECRET}"
    root.mkdir()
    (root / "out.txt").write_text("no secret")
    monkeypatch.setenv("DOCKER", path)
    monkeypatch.setattr(sys, "stdin", io.StringIO(f"{SECRET}\n"))
    assert plaintext_scan.main(["--project", "fc-test", "--path", str(root), "--verbose"]) == 1
    out = capsys.readouterr().out
    assert "scanned: host path" in out and "home-<value #1>" in out
    assert_redacted(None, out)
    missing = run(path, host_paths=[tmp_path / f"gone-{SECRET}"])
    assert "gone-<value #1> does not exist" in assert_redacted(missing)


def test_an_unreadable_host_file_is_an_error_without_the_value(docker, monkeypatch, tmp_path):
    path, _ = docker
    host = tmp_path / "host"
    host.mkdir()
    (host / f"{SECRET}.txt").write_text("x")
    real_open = Path.open

    def failing_open(self, *args, **kwargs):
        if SECRET in self.name:
            raise PermissionError(13, "Permission denied", str(self))
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", failing_open)
    report = run(path, host_paths=[host])
    assert not report.ok
    assert any("<value #1>.txt could not be read" in line for line in report.errors), report.errors
    assert_redacted(report)


def test_an_unlistable_host_directory_is_an_error_without_the_value(docker, monkeypatch, tmp_path):
    path, _ = docker
    host = tmp_path / "host"
    (host / f"dir-{SECRET}").mkdir(parents=True)
    real_walk = plaintext_scan.os.walk

    def walk(top, onerror=None, **kwargs):
        for directory, dirs, names in real_walk(top, onerror=onerror, **kwargs):
            if SECRET in directory:
                onerror(PermissionError(13, "Permission denied", directory))
                continue
            yield directory, dirs, names

    monkeypatch.setattr(plaintext_scan.os, "walk", walk)
    report = run(path, host_paths=[host])
    assert not report.ok
    assert any("dir-<value #1> could not be listed" in line for line in report.errors), report.errors
    assert_redacted(report)


def test_secret_bearing_container_image_and_volume_names_are_redacted(docker):
    path, write = docker
    write(
        containers__c1__name=f"fc-{SECRET}-1",
        containers__c1__image=f"sha256:{SECRET}",
        images={f"sha256:{SECRET}": {"inspect": "[{}]", "history": "CMD postgres"}},
        volumes={f"fc-test_{OTHER}": {"global/1260": "SCRAM-SHA-256$4096:salt$stored:server"}},
    )
    report = run(path, values=(OTHER, SECRET))
    text = assert_redacted(report)
    assert "container fc-<value #2>-1" in text and "volume fc-test_<value #1>" in text


def test_a_value_inside_another_value_does_not_leak_the_rest():
    assert _Needles(["abc", "xxabcyy"]).redact("-xxabcyy-abc-") == "-<value #2>-<value #1>-"


def test_cli_reports_an_unexpected_exception_by_type_only(docker, monkeypatch, capsys):
    path, _ = docker
    monkeypatch.setenv("DOCKER", path)

    def boom(*args, **kwargs):
        raise RuntimeError(f"broken near {SECRET}")

    monkeypatch.setattr(plaintext_scan, "scan", boom)
    monkeypatch.setattr(sys, "stdin", io.StringIO(f"{SECRET}\n"))
    assert plaintext_scan.main(["--project", "fc-test"]) == 2
    out = capsys.readouterr().out
    assert "plaintext scan stopped (RuntimeError)" in out
    assert_redacted(None, out)
