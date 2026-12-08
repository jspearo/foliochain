"""Plaintext-secret scan of a Compose project: proves that no password is stored in plaintext by Docker.

It searches for the given values (UTF-8 and UTF-16LE) in every place where Docker keeps something:

- ``docker inspect`` of every project container and of every image those containers use (plus the image history);
- ``docker logs`` of every project container;
- the exported filesystem (``docker export``) of every project container;
- the contents of every project volume (read through a throw-away ``--network none`` container);
- the given host files and directories (for example everything a script under test may have written).

A SCRAM verifier in ``pg_authid`` is allowed to persist; it never contains the password, so it is never a finding.
The report names only where a value was found (as "value #N"), never the value itself: every line of the report
(findings, errors and scanned places, including file, container, image and volume names and host paths) has each
value replaced by ``<value #N>``, and an unexpected exception is reported by its type only.

Usage: ``python -m foliochain.task2.scan --project NAME [--path PATH ...] < values`` with one value per stdin line,
so that the values never appear in a process argument. Exit code 0: nothing found; 1: a value was found;
2: a place could not be scanned (which also means the scan proves nothing).

Later consumers (LangFlow in foliochain#7) extend the scan here and keep it passing.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tarfile
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

PROJECT_LABEL = "com.docker.compose.project"
CHUNK = 1 << 20


@dataclass
class Report:
    scanned: list[str] = field(default_factory=list)
    findings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.findings and not self.errors


class _Needles:
    def __init__(self, values: Iterable[str]) -> None:
        self.values = [value for value in values if value]
        if not self.values:
            raise ValueError("no values to search for")
        self.patterns = [
            (number, pattern)
            for number, value in enumerate(self.values, start=1)
            for pattern in (value.encode("utf-8"), value.encode("utf-16-le"))
        ]
        self.overlap = max(len(pattern) for _, pattern in self.patterns) - 1

    def redact(self, text: str) -> str:
        """``text`` with every value replaced by ``<value #N>``, longest first (a value may contain another)."""
        ordered = sorted(enumerate(self.values, start=1), key=lambda item: len(item[1]), reverse=True)
        for number, value in ordered:
            text = text.replace(value, f"<value #{number}>")
        return text

    def in_bytes(self, data: bytes) -> set[int]:
        return {number for number, pattern in self.patterns if pattern in data}

    def in_stream(self, read: Callable[[int], bytes]) -> set[int]:
        """Search a stream chunk by chunk; the overlap keeps a match that spans two chunks."""
        found: set[int] = set()
        tail = b""
        while chunk := read(CHUNK):
            window = tail + chunk
            found |= self.in_bytes(window)
            tail = window[-self.overlap :] if self.overlap else b""
        return found


def _describe(found: set[int]) -> str:
    return ", ".join(f"value #{number}" for number in sorted(found))


class Scanner:
    def __init__(self, project: str, values: Iterable[str], docker: str = "docker") -> None:
        self.project = project
        self.needles = _Needles(values)
        self.docker = docker
        self.report = Report()

    def _docker(self, *args: str) -> bytes | None:
        result = subprocess.run([self.docker, *args], capture_output=True, stdin=subprocess.DEVNULL)
        if result.returncode != 0:
            self.report.errors.append(f"docker {args[0]} {args[1] if len(args) > 1 else ''} failed".rstrip())
            return None
        return result.stdout

    def _check(self, place: str, found: set[int]) -> None:
        self.report.scanned.append(place)
        if found:
            self.report.findings.append(f"{_describe(found)} found in {place}")

    def _tar_stream(self, place: str, args: list[str], ok_codes: tuple[int, ...] = (0,)) -> None:
        """Scan every member (name, link target and content) of a tar stream that ``docker args`` writes."""
        process = subprocess.Popen([self.docker, *args], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        assert process.stdout is not None
        members = 0
        try:
            with tarfile.open(fileobj=process.stdout, mode="r|") as archive:
                for member in archive:
                    members += 1
                    found = self.needles.in_bytes(member.name.encode("utf-8", "surrogateescape"))
                    found |= self.needles.in_bytes(member.linkname.encode("utf-8", "surrogateescape"))
                    if member.isfile():
                        content = archive.extractfile(member)
                        if content is not None:
                            found |= self.needles.in_stream(content.read)
                    if found:
                        self.report.findings.append(f"{_describe(found)} found in {place}: {member.name}")
        except tarfile.TarError:
            self.report.errors.append(f"{place} is not a readable tar stream")
        finally:
            process.stdout.close()
            code = process.wait()
        if code not in ok_codes:
            self.report.errors.append(f"{place} could not be read (docker exit code {code})")
        else:
            self.report.scanned.append(f"{place} ({members} entries)")

    def _list(self, *args: str) -> list[str]:
        out = self._docker(*args)
        return sorted(line for line in (out or b"").decode().split() if line)

    def containers(self) -> list[str]:
        return self._list("ps", "-a", "-q", "--no-trunc", "--filter", f"label={PROJECT_LABEL}={self.project}")

    def volumes(self) -> list[str]:
        return self._list("volume", "ls", "-q", "--filter", f"label={PROJECT_LABEL}={self.project}")

    def run(self, host_paths: Sequence[Path] = ()) -> Report:
        containers = self.containers()
        names: dict[str, str] = {}
        images: set[str] = set()
        for container in containers:
            inspected = self._docker("container", "inspect", container)
            if inspected is None:
                continue
            data = json.loads(inspected)[0]
            names[container] = data["Name"].lstrip("/")
            images.add(data["Image"])
            self._check(f"docker inspect of container {names[container]}", self.needles.in_bytes(inspected))
        for image in sorted(images):
            for args in (("image", "inspect", image), ("image", "history", "--no-trunc", image)):
                out = self._docker(*args)
                if out is not None:
                    self._check(f"docker {' '.join(args[:2])} of image {image[:19]}", self.needles.in_bytes(out))
        for container, name in names.items():
            logs = subprocess.run(
                [self.docker, "logs", container], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=False
            )
            if logs.returncode != 0:
                self.report.errors.append(f"docker logs of container {name} failed")
            else:
                self._check(f"docker logs of container {name}", self.needles.in_bytes(logs.stdout))
            self._tar_stream(f"docker export of container {name}", ["export", container])

        volumes = self.volumes()
        if volumes and not images:
            self.report.errors.append("project volumes exist but no project image is left to read them with")
        helper = sorted(images)[0] if images else None
        for volume in volumes if helper else []:
            mount = f"type=volume,source={volume},target=/scan,readonly"
            args = ["run", "--rm", "--network", "none", "--user", "0:0", "--mount", mount, "--entrypoint", "tar"]
            # GNU tar exits 1 when a file changed while it was read (a live database); everything was still read.
            self._tar_stream(f"volume {volume}", [*args, helper, "-C", "/scan", "-cf", "-", "."], ok_codes=(0, 1))

        for root in host_paths:
            self._scan_host(Path(root))
        return self._redacted()

    def _redacted(self) -> Report:
        """The report with every value redacted from every line: any name or path may contain a value."""
        redact = self.needles.redact
        report = self.report
        return Report(
            [redact(x) for x in report.scanned],
            [redact(x) for x in report.findings],
            [redact(x) for x in report.errors],
        )

    def _host_files(self, root: Path) -> list[Path]:
        """Every regular file under ``root``; a directory that cannot be listed is an error, not a silent gap."""
        if root.is_file():
            return [root]

        def unreadable(error: OSError) -> None:
            self.report.errors.append(f"host directory {error.filename} could not be listed")

        files = []
        for directory, _, names in os.walk(root, onerror=unreadable):
            files += [path for name in names if (path := Path(directory, name)).is_file() and not path.is_symlink()]
        return sorted(files)

    def _scan_host(self, root: Path) -> None:
        if not root.exists():
            self.report.errors.append(f"host path {root} does not exist")
            return
        files = self._host_files(root)
        for path in files:
            try:
                with path.open("rb") as handle:
                    found = self.needles.in_stream(handle.read)
            except OSError:
                self.report.errors.append(f"host file {path} could not be read")
                continue
            found |= self.needles.in_bytes(str(path).encode("utf-8", "surrogateescape"))
            if found:
                self.report.findings.append(f"{_describe(found)} found in host file {path}")
        self.report.scanned.append(f"host path {root} ({len(files)} files)")


def scan(project: str, values: Iterable[str], host_paths: Sequence[Path] = (), docker: str = "docker") -> Report:
    """Scan every place listed in the module docstring for the values."""
    return Scanner(project, values, docker).run(host_paths)


def print_report(report: Report, out=None) -> None:
    out = out or sys.stdout
    for line in report.findings:
        print(f"FOUND: {line}", file=out)
    for line in report.errors:
        print(f"ERROR: {line}", file=out)
    status = "no plaintext value found" if report.ok else "FAILED"
    print(f"plaintext scan: {status} ({len(report.scanned)} places scanned)", file=out)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m foliochain.task2.scan", description=__doc__.split("\n")[0])
    parser.add_argument("--project", required=True, help="Compose project name")
    parser.add_argument("--path", type=Path, action="append", default=[], help="host file or directory to scan")
    parser.add_argument("--verbose", action="store_true", help="list every scanned place")
    args = parser.parse_args(argv)
    values = [line.rstrip("\r\n") for line in sys.stdin if line.strip()]
    if not values:
        print(f"{parser.prog}: error: no values on stdin", file=sys.stderr)
        return 2
    try:
        report = scan(args.project, values, args.path, os.environ.get("DOCKER", "docker"))
    except Exception as error:  # noqa: BLE001 - the message or traceback could quote a value or a path with one
        print(f"ERROR: plaintext scan stopped ({type(error).__name__}); it proves nothing", file=sys.stdout)
        return 2
    if args.verbose:
        for place in report.scanned:
            print(f"scanned: {place}")
    print_report(report)
    return 0 if report.ok else (1 if report.findings else 2)


if __name__ == "__main__":
    sys.exit(main())
