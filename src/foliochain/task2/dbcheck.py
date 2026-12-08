"""DB check: start a throw-away Postgres from ``task2/docker-compose.yml`` and check it against the manifest.

Run with Docker on Linux (CI or a developer machine): ``uv run python -m foliochain.task2.dbcheck``.

It uses its own Compose project (``foliochain-check-<random>``) with throw-away volumes and a free random host port,
so it never touches the fixed-name stack, and starts only Postgres. The role passwords are random for this run,
reach Postgres as SCRAM verifiers over ``docker exec`` stdin (the way ``stack.ps1`` delivers them) and are never
printed. It checks:

- every table's row count against the loader's expected counts (from the manifest, not from the seed);
- with SQL aggregates, both totals (duplicates excluded) and VAT per rate against the manifest, exactly;
- the expected suppliers without a document against the manifest's ``missing``;
- the read-only role: it can SELECT, starts read-only, and after turning read-only mode off every write, CREATE
  and large-object write still fails with SQLSTATE 42501;
- every role needs its password over TCP, and every stored password is a SCRAM verifier;
- the plaintext scan finds neither password anywhere in Docker;
- the fixed-name project's containers and volumes are the same before and after the run.

It removes its containers and volumes on success, failure and interruption, and exits non-zero on any mismatch,
naming what differs.
"""

from __future__ import annotations

import argparse
import os
import secrets
import signal
import socket
import struct
import subprocess
import sys
import time
from collections.abc import Sequence
from decimal import Decimal

from foliochain.demo import DEFAULT_MONTH, DEFAULT_SEED
from foliochain.task2 import scan as plaintext_scan
from foliochain.task2.scram import alter_role_sql
from foliochain.task2.seed import REPO_ROOT, expected_values, load_demo

COMPOSE_FILE = REPO_ROOT / "task2" / "docker-compose.yml"
FIXED_PROJECT = "foliochain"
DATABASE = "foliochain"
ADMIN = "foliochain_admin"
READER = "foliochain_reader"
PROJECT_LABEL = "com.docker.compose.project"
# A readiness probe gets the time left until the --timeout deadline, but at least this long, so that each probe can
# run once even close to the deadline; a probe still running then is killed.
PROBE_MIN_SECONDS = 5.0

# The same command stack.ps1 uses: the password arrives on stdin and lives only in this process's memory.
LOGIN_SCRIPT = (
    'IFS= read -r PGPASSWORD && export PGPASSWORD && exec psql -X -w -q -t -A -h 127.0.0.1 -p 5432 -U "$1" '
    f'-d {DATABASE} -c "SELECT current_user"'
)

# After turning read-only mode off, each of these must still fail with SQLSTATE 42501 (insufficient_privilege).
READ_ONLY_OFF = {
    "SET default_transaction_read_only = off": "SHOW default_transaction_read_only",
    "SET SESSION CHARACTERISTICS AS TRANSACTION READ WRITE": "SHOW transaction_read_only",
}
FORBIDDEN = (
    "INSERT INTO documents (document_id) VALUES ('probe')",
    "UPDATE documents SET currency = currency",
    "DELETE FROM documents",
    "TRUNCATE documents",
    "CREATE TABLE public.foliochain_probe (x integer)",
    "CREATE TEMP TABLE foliochain_probe (x integer)",
    "CREATE SCHEMA foliochain_probe",
    # Large objects are stored data that needs no table or schema privilege.
    "SELECT pg_catalog.lo_creat(-1)",
    "SELECT pg_catalog.lo_create(0)",
    "SELECT pg_catalog.lo_from_bytea(0, '\\x41'::bytea)",
    "SELECT pg_catalog.lo_put(0, 0, '\\x41'::bytea)",
    "SELECT pg_catalog.lowrite(0, '\\x41'::bytea)",
    "SELECT pg_catalog.lo_truncate(0, 0)",
    "SELECT pg_catalog.lo_truncate64(0, 0)",
    "SELECT pg_catalog.lo_unlink(0)",
)


class CheckFailed(Exception):
    pass


class Interrupted(BaseException):
    pass


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def project_objects(project: str, docker: str = "docker") -> tuple[list[str], list[str]]:
    """Ids and names of every container, and the names of every volume, of a Compose project."""
    label = f"label={PROJECT_LABEL}={project}"
    containers = subprocess.run(
        [docker, "ps", "-a", "--filter", label, "--format", "{{.ID}} {{.Names}}"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split("\n")
    volumes = subprocess.run(
        [docker, "volume", "ls", "-q", "--filter", label], capture_output=True, text=True, check=True
    ).stdout.split()
    return sorted(line for line in containers if line), sorted(volumes)


class DbCheck:
    def __init__(self, project: str, timeout: float, docker: str = "docker") -> None:
        self.project = project
        self.timeout = timeout
        self.docker = docker
        self.port = free_port()
        self.passwords = {ADMIN: secrets.token_urlsafe(24), READER: secrets.token_urlsafe(24)}
        self.failures: list[str] = []
        self.env = {**os.environ, "FOLIOCHAIN_POSTGRES_PORT": str(self.port), "FOLIOCHAIN_LANGFLOW_PORT": "0"}

    # --- Docker helpers ---------------------------------------------------------------------------------------

    def compose(
        self, *args: str, stdin: bytes | None = None, check: bool = False, timeout: float | None = None
    ) -> subprocess.CompletedProcess:
        """docker compose in the check's project; with ``timeout``, a process still running then is killed and the
        result has exit code -1."""
        command = [self.docker, "compose", "-p", self.project, "-f", str(COMPOSE_FILE), *args]
        try:
            result = subprocess.run(
                command, input=stdin if stdin is not None else b"", capture_output=True, env=self.env, timeout=timeout
            )
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess(command, -1, b"", f"timed out after {timeout:.0f} s".encode())
        if check and result.returncode != 0:
            raise CheckFailed(f"docker compose {args[0]} failed (exit code {result.returncode})")
        return result

    def exec(self, *args: str, stdin: bytes | None = None, timeout: float | None = None) -> subprocess.CompletedProcess:
        return self.compose("exec", "-T", "postgres", *args, stdin=stdin, timeout=timeout)

    def psql(
        self, sql: str, user: str = ADMIN, database: str = DATABASE, timeout: float | None = None
    ) -> subprocess.CompletedProcess:
        """psql over the container's Unix socket, script on stdin, tab-separated unaligned output."""
        args = ["psql", "-X", "-q", "-t", "-A", "-F", "\t", "-U", user, "-d", database]
        return self.exec(*args, stdin=sql.encode("utf-8"), timeout=timeout)

    def query(self, sql: str, what: str) -> list[list[str]]:
        result = self.psql("\\set ON_ERROR_STOP on\n" + sql)
        if result.returncode != 0:
            raise CheckFailed(f"query for {what} failed: {result.stderr.decode(errors='replace').strip()}")
        return [line.split("\t") for line in result.stdout.decode().splitlines() if line]

    def login(self, role: str, password: str, timeout: float | None = None) -> bool:
        """A TCP login with a password inside the container (the same pg_hba rule as a login from the host)."""
        stdin = (password + "\n").encode("ascii")
        result = self.exec("sh", "-c", LOGIN_SCRIPT, "sh", role, stdin=stdin, timeout=timeout)
        return result.returncode == 0 and result.stdout.decode().strip() == role

    # --- steps --------------------------------------------------------------------------------------------------

    def fail(self, message: str) -> None:
        self.failures.append(message)
        print(f"FAIL: {message}")

    def ok(self, message: str) -> None:
        print(f"ok: {message}")

    def start(self) -> None:
        print(f"Starting Postgres as Compose project {self.project} on 127.0.0.1:{self.port} ...")
        result = self.compose("up", "-d", "postgres")
        if result.returncode != 0:
            sys.stdout.write(result.stderr.decode(errors="replace"))
            raise CheckFailed(f"docker compose up failed (exit code {result.returncode})")
        deadline = time.monotonic() + self.timeout

        def left() -> float:
            return max(deadline - time.monotonic(), PROBE_MIN_SECONDS)

        # The init scripts run against a server that listens only on the socket; TCP means the seed is loaded.
        while self.exec("pg_isready", "-q", "-h", "127.0.0.1", "-p", "5432", timeout=left()).returncode != 0:
            if time.monotonic() > deadline:
                logs = self.compose("logs", "--no-color", "postgres", timeout=30).stdout.decode(errors="replace")
                sys.stdout.write(logs[-4000:])
                raise CheckFailed(f"Postgres did not finish loading the seed within {self.timeout:.0f} s")
            time.sleep(1)
        self.ok("Postgres loaded the schema, the roles and the seed")

        result = self.psql("\\set ON_ERROR_STOP on\n" + alter_role_sql(self.passwords), timeout=left())
        if result.returncode != 0:
            # psql's error could quote the SQL with the verifiers; only the timeout is named.
            raise CheckFailed("setting the role passwords " + ("timed out" if result.returncode == -1 else "failed"))
        while not self.login(READER, self.passwords[READER], timeout=left()):
            if time.monotonic() > deadline:
                raise CheckFailed(f"the read-only role could not log in with its password within {self.timeout:.0f} s")
            time.sleep(1)
        self.ok("role passwords set as SCRAM verifiers over docker exec stdin; the read-only role logs in")

    def check_counts(self, expected: dict) -> None:
        sql = " UNION ALL ".join(f"SELECT '{table}', count(*) FROM {table}" for table in expected["row_counts"])
        actual = {table: int(count) for table, count in self.query(sql + ";", "row counts")}
        for table, count in expected["row_counts"].items():
            if actual.get(table) != count:
                self.fail(f"table {table} has {actual.get(table)} rows, expected {count}")
            else:
                self.ok(f"table {table} has {count} rows")

    def check_totals(self, expected: dict) -> None:
        columns = {
            "totals": ("net", "vat_stated", "gross_stated"),
            "expected_totals": ("net", "vat_corrected", "gross_corrected"),
        }
        for key, (net, vat, gross) in columns.items():
            label = "stated VAT" if key == "totals" else "corrected VAT"
            sums = f"sum({net}), sum({vat}), sum({gross})"
            for source in ("documents", "the views"):
                if source == "documents":
                    total_sql = f"SELECT {sums} FROM documents WHERE duplicate_of IS NULL;"
                    rate_sql = f"SELECT vat_rate, {sums} FROM documents WHERE duplicate_of IS NULL GROUP BY vat_rate;"
                else:
                    total_sql = f"SELECT {net}, {vat}, {gross} FROM month_totals;"
                    rate_sql = f"SELECT vat_rate, {net}, {vat}, {gross} FROM vat_by_rate;"
                want = expected[key]
                got = self.query(total_sql, f"totals with {label}")[0]
                for name, value in zip(("net", "vat", "gross"), got, strict=True):
                    if Decimal(value) != Decimal(want[name]):
                        self.fail(f"total {name} with {label} from {source} is {value}, expected {want[name]}")
                rates = {Decimal(row[0]): row[1:] for row in self.query(rate_sql, f"VAT per rate with {label}")}
                want_rates = {Decimal(rate): sums for rate, sums in want["by_rate"].items()}
                if set(rates) != set(want_rates):
                    self.fail(
                        f"VAT rates with {label} from {source} are {sorted(map(str, rates))}, expected "
                        f"{sorted(map(str, want_rates))}"
                    )
                for rate, sums_want in want_rates.items():
                    for name, value in zip(("net", "vat", "gross"), rates.get(rate, ["NaN"] * 3), strict=True):
                        if Decimal(value) != Decimal(sums_want[name]):
                            self.fail(
                                f"{name} at VAT rate {rate} with {label} from {source} is {value}, "
                                f"expected {sums_want[name]}"
                            )
            self.ok(f"totals and VAT per rate with {label} (duplicates excluded) checked")

    def check_missing(self, expected: dict) -> None:
        want = set(expected["missing"])
        sql = (
            "SELECT e.supplier_id FROM expected_suppliers AS e "
            "WHERE NOT EXISTS (SELECT 1 FROM documents AS d WHERE d.supplier_id = e.supplier_id);"
        )
        for source, query in (("documents", sql), ("the view", "SELECT supplier_id FROM missing_expected_suppliers;")):
            got = {row[0] for row in self.query(query, "missing suppliers")}
            if got != want:
                self.fail(
                    f"expected suppliers without a document ({source}) are {sorted(got)}, expected {sorted(want)}"
                )
            else:
                self.ok(f"expected suppliers without a document ({source}): {sorted(got)}")

    def check_read_only_role(self) -> None:
        result = self.psql(
            "\\set ON_ERROR_STOP on\nSHOW default_transaction_read_only;\n"
            "SELECT count(*) FROM documents;\nSELECT count(*) FROM suppliers;\n"
            "SELECT count(*) FROM expected_suppliers;\n"
            "SELECT count(*) FROM month_totals;\nSELECT count(*) FROM vat_by_rate;\n"
            "SELECT count(*) FROM missing_expected_suppliers;\n",
            user=READER,
        )
        lines = result.stdout.decode().split()
        if result.returncode != 0 or not lines or lines[0] != "on":
            self.fail("the read-only role cannot SELECT the demo tables and views, or does not start read-only")
        else:
            self.ok("the read-only role starts read-only and can SELECT every demo table and view")

        for turn_off, show in READ_ONLY_OFF.items():
            for statement in FORBIDDEN:
                result = self.psql(f"\\set VERBOSITY sqlstate\n{turn_off};\n{show};\n{statement};\n", user=READER)
                shown = result.stdout.decode().split()
                errors = [line for line in result.stderr.decode().splitlines() if line.startswith("ERROR:")]
                if shown != ["off"] or [error.split()[-1] for error in errors] != ["42501"]:
                    self.fail(f"read-only role after '{turn_off}': '{statement}' did not fail with 42501 ({errors})")
        self.ok(
            f"read-only role: {len(FORBIDDEN)} writes, CREATEs and large-object writes fail with 42501 after "
            "either way of turning read-only mode off"
        )

        other = self.psql("SELECT 1;", user=READER, database="postgres")
        if other.returncode == 0:
            self.fail("the read-only role can connect to the database postgres")

    def check_passwords(self) -> None:
        for role, password in self.passwords.items():
            no_password = self.exec(
                "psql", "-X", "-w", "-h", "127.0.0.1", "-p", "5432", "-U", role, "-d", DATABASE, "-c", "SELECT 1"
            )
            if no_password.returncode == 0:
                self.fail(f"role {role} logs in over TCP without a password")
            if self.login(role, "wrong-" + secrets.token_urlsafe(12)):
                self.fail(f"role {role} logs in over TCP with a wrong password")
            if not self.login(role, password):
                self.fail(f"role {role} cannot log in over TCP with its password")
            if host_login_needs_password(self.port, role) is not True:
                self.fail(f"a login of role {role} from the host is not asked for a SCRAM password")
        self.ok("every role needs its password over TCP (from the host and inside the container); wrong ones fail")

        rows = self.query(
            "SELECT rolname, coalesce(rolpassword LIKE 'SCRAM-SHA-256$%', false) FROM pg_authid "
            "WHERE rolcanlogin ORDER BY rolname;",
            "stored passwords",
        )
        if sorted(row[0] for row in rows) != sorted(self.passwords):
            self.fail(f"login roles are {[row[0] for row in rows]}, expected {sorted(self.passwords)}")
        for name, is_scram in rows:
            if is_scram != "t":
                self.fail(f"the stored password of role {name} is not a SCRAM-SHA-256 verifier")
        self.ok("every stored password is a SCRAM-SHA-256 verifier")

    def check_plaintext(self) -> None:
        report = plaintext_scan.scan(self.project, list(self.passwords.values()), docker=self.docker)
        for line in report.findings + report.errors:
            self.fail(f"plaintext scan: {line}")
        if report.ok:
            self.ok(f"plaintext scan: no password in {len(report.scanned)} Docker places")

    def run(self) -> None:
        expected = expected_values(load_demo(DEFAULT_MONTH, DEFAULT_SEED))
        self.start()
        self.check_counts(expected)
        self.check_totals(expected)
        self.check_missing(expected)
        self.check_read_only_role()
        self.check_passwords()
        self.check_plaintext()

    def cleanup(self) -> list[str]:
        self.compose("down", "-v", "--remove-orphans", "--timeout", "5")
        containers, volumes = project_objects(self.project, self.docker)
        left = [f"container {c.split()[-1]}" for c in containers] + [f"volume {v}" for v in volumes]
        return left


def host_login_needs_password(port: int, role: str) -> bool | None:
    """Send a protocol-3 startup message to 127.0.0.1:port; True when the server asks for SCRAM (SASL) auth."""
    params = b"".join(key + b"\0" + value.encode() + b"\0" for key, value in ((b"user", role), (b"database", DATABASE)))
    body = struct.pack("!I", 196608) + params + b"\0"
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
            sock.sendall(struct.pack("!I", len(body) + 4) + body)
            header = sock.recv(9, socket.MSG_WAITALL)
    except OSError:
        return None
    if len(header) < 9 or header[:1] != b"R":
        return False
    return struct.unpack("!I", header[5:9])[0] == 10  # AuthenticationSASL; 0 would be AuthenticationOk


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m foliochain.task2.dbcheck", description=__doc__.split("\n")[0])
    parser.add_argument("--timeout", type=float, default=180, help="seconds to wait for the seed (default 180)")
    args = parser.parse_args(argv)
    docker = os.environ.get("DOCKER", "docker")

    def interrupt(signum, frame):
        raise Interrupted(signal.Signals(signum).name)

    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, interrupt)

    fixed_before = project_objects(FIXED_PROJECT, docker)
    check = DbCheck(f"foliochain-check-{secrets.token_hex(4)}", args.timeout, docker)
    code = 0
    try:
        check.run()
    except CheckFailed as exc:
        check.fail(str(exc))
    except (KeyboardInterrupt, Interrupted):
        print("interrupted; cleaning up")
        code = 130
    finally:
        signal.signal(signal.SIGINT, signal.SIG_IGN)  # let the cleanup finish
        left = check.cleanup()
        for item in left:
            check.fail(f"cleanup left {item} of project {check.project}")
        if not left:
            print(f"removed the containers and volumes of project {check.project}")
        fixed_after = project_objects(FIXED_PROJECT, docker)
        if fixed_after != fixed_before:
            check.fail(f"the containers or volumes of the fixed-name project {FIXED_PROJECT} changed during the check")
        else:
            print(
                f"fixed-name project {FIXED_PROJECT} unchanged: {len(fixed_after[0])} container(s), "
                f"{len(fixed_after[1])} volume(s)"
            )
    if code:
        return code
    if check.failures:
        print(f"DB check FAILED: {len(check.failures)} problem(s)")
        return 1
    print("DB check passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
