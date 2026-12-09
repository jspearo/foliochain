"""Startup smoke check: LangFlow from task2/docker-compose.yml imports the flow and resolves its three variables.

Run with Docker on Linux (CI job task2 or a developer machine), without Bitwarden or PowerShell:
``uv run python -m foliochain.task2.smoke [--compose PATH]``.

It starts only the LangFlow service of the compose file under its own Compose project
(``foliochain-smoke-<random>``, throw-away volume, free host ports), with exactly the settings ``stack.ps1 up`` uses
(entrypoint wrapper, load-flows path, variables from the environment, SSRF allowed hosts), and goes through the
same steps: a fictional ``ANTHROPIC_API_KEY`` and ``PGPASSWORD`` go to the wrapper only over ``docker exec`` stdin
(``entrypoint.sh handover``), and ``set_variables.py`` sets a fictional ``FOLIOCHAIN_MODEL`` and
``TASK2_READONLY_DATABASE_URL`` (without a password) as Generic variables. A probe inside the container then reports,
as keyed digests (HMAC-SHA256 with a random key of this run, never the values):

- how often the flow is present (by id and by name);
- each variable's type and the value LangFlow's own variable service resolves from its database (no environment
  fallback; the compose file also sets ``LANGFLOW_FALLBACK_TO_ENV_VAR=false``), and which Credential variables
  hold a value (only ``ANTHROPIC_API_KEY`` may);
- the Playground build (``POST /api/v1/build/{flow_id}/flow``, stopped at one component) of the Anthropic model,
  with the model name it was built with, and of the SQL tool;
- the values the built components are bound to: the probe builds both components again through the same graph code
  the Playground build runs for a stored flow (``build_graph_from_db_no_cache``, then ``Graph.build_vertex``), in its
  own process so that it can read the built objects, and reports the API key and model name the ``ChatAnthropic``
  client was constructed with and the database URL the SQL tool's component holds (the Playground response masks the
  key and does not include the URL);
- ``ANTHROPIC_API_KEY`` and ``PGPASSWORD`` in the LangFlow process environment.

It also checks that no fictional value is in ``docker inspect`` of the LangFlow container. Then it changes all four
values, recreates the LangFlow container (keeping the volume), repeats the steps and checks that every value
resolves to the new one, not the old one. No Claude call and no flow run happen (building the model component only
creates the client), and nothing needs the network beyond pulling the image. It prints only names and reasons
(missing, wrong type, stale, wrong value), never a value, removes its containers and volumes, and exits non-zero
on any failure.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import secrets
import signal
import subprocess
import sys
import time
import urllib.request
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from foliochain.task2.dbcheck import free_port, project_objects
from foliochain.task2.flow import ANTHROPIC, REFERENCES_A, SQL, nodes_by_type
from foliochain.task2.seed import REPO_ROOT

COMPOSE_FILE = REPO_ROOT / "task2" / "docker-compose.yml"
API_KEY = "ANTHROPIC_API_KEY"
PGPASSWORD = "PGPASSWORD"
MODEL = "FOLIOCHAIN_MODEL"
DATABASE_URL = "TASK2_READONLY_DATABASE_URL"
SECRETS = (API_KEY, PGPASSWORD)
VARIABLE_TYPES = {API_KEY: "Credential", MODEL: "Generic", DATABASE_URL: "Generic"}
HANDOVER = ("exec", "-T", "langflow", "sh", "/foliochain/langflow/entrypoint.sh", "handover")
SET_VARIABLES = ("exec", "-T", "langflow", "python", "/foliochain/langflow/set_variables.py")
PROBE_COMMAND = ("exec", "-T", "langflow", "python", "-")
# How long the variable step is retried after LangFlow answers (it can answer before it finished starting up).
VARIABLE_STEP_SECONDS = 120


class CheckFailed(Exception):
    pass


class Interrupted(BaseException):
    pass


def digest(key: bytes, value: str) -> str:
    return hmac.new(key, value.encode("utf-8"), hashlib.sha256).hexdigest()


def fictional_values(round_: int) -> dict[str, str]:
    """Fresh fictional values for one round; never real, never printed."""
    token = secrets.token_hex(8)
    return {
        API_KEY: f"fictional-smoke-key-{round_}-{token}",
        PGPASSWORD: f"fictionalSmokePassword{round_}{token}",
        MODEL: f"claude-fictional-smoke-{round_}-{token}",
        DATABASE_URL: f"postgresql://fictional_reader_{round_}@postgres:5432/fictional_{token}",
    }


def classify(
    name: str, resolved: str | None, key: bytes, expected: Mapping[str, str], previous: Mapping[str, str] | None
) -> str | None:
    """None when the digest ``resolved`` is the expected value of ``name``, else the reason (never a value)."""
    if resolved is None:
        return "missing"
    if hmac.compare_digest(resolved, digest(key, expected[name])):
        return None
    if previous is not None and hmac.compare_digest(resolved, digest(key, previous[name])):
        return "stale: still the value before the change"
    for source in (expected, previous or {}):
        for other, value in source.items():
            if other != name and hmac.compare_digest(resolved, digest(key, value)):
                return "wrong value: the value of another variable"
    return "wrong value"


def compare(
    report: Mapping[str, Any], key: bytes, expected: Mapping[str, str], previous: Mapping[str, str] | None = None
) -> list[str]:
    """Failures of one round: what the probe reported against the values this round set (and the previous round's).

    Every message names only the variable or component and the reason, never a value.
    """
    failures = []
    for what in ("flows_with_id", "flows_with_name"):
        count = report.get(what)
        if count != 1:
            label = "by id" if what == "flows_with_id" else "by name"
            state = "absent" if not count else f"present {count} times"
            failures.append(f"flow ({label}): {state}, expected exactly once")

    variables = report.get("variables", {})
    for name, kind in VARIABLE_TYPES.items():
        found = variables.get(name) or {}
        if found.get("type") is None:
            failures.append(f"{name}: missing")
            continue
        if found["type"] != kind:
            failures.append(f"{name}: type {found['type']}, expected {kind}")
        reason = classify(name, found.get("resolved"), key, expected, previous)
        if reason:
            failures.append(f"{name}: {reason}")
    imported = sorted(report.get("credentials_with_value", []))
    if imported != [API_KEY]:
        failures.append(f"Credential variables with a value: {', '.join(imported) or 'none'}; expected only {API_KEY}")

    builds = report.get("builds", {})
    for component in (ANTHROPIC, SQL):
        build = builds.get(component) or {}
        if build.get("valid") is not True:
            failures.append(f"Playground build of {component}: {build.get('error') or 'not built'}")
    reason = classify(MODEL, (builds.get(ANTHROPIC) or {}).get("model"), key, expected, previous)
    if reason:
        failures.append(f"{MODEL} in the Playground build of {ANTHROPIC}: {reason}")

    # What the built components hold, not what the variable store holds: a component bound to an old value fails
    # here even when the variables above are current.
    bindings = report.get("bindings", {})
    for component in (ANTHROPIC, SQL):
        bound = bindings.get(component) or {}
        if bound.get("valid") is not True:
            failures.append(f"component build of {component}: {bound.get('error') or 'not built'}")
            continue
        for (kind, field), name in REFERENCES_A.items():
            if kind == component:
                reason = classify(name, bound.get(field), key, expected, previous)
                if reason:
                    failures.append(f"{name} bound to {component}.{field}: {reason}")

    process = report.get("process_env", {})
    for name in SECRETS:
        reason = classify(name, process.get(name), key, expected, previous)
        if reason:
            failures.append(f"{name} in the LangFlow process environment: {reason}")
    return failures


def values_in_text(text: str, values: Mapping[str, str], previous: Mapping[str, str] | None = None) -> list[str]:
    """Names of the values (this round's and the previous round's) that occur in ``text`` (e.g. docker inspect).

    Both rounds use the same names, so the two mappings are scanned separately rather than merged.
    """
    found = [name for name, value in values.items() if value in text]
    found += [f"{name} (previous round)" for name, value in (previous or {}).items() if value in text]
    return sorted(found)


# Runs inside the LangFlow container through ``python -`` (this source on stdin, the key and ids filled in).
PROBE = r"""
import asyncio, hashlib, hmac, json, os, sys, time, urllib.error, urllib.request
KEY = bytes.fromhex(__KEY__)
FLOW_ID, FLOW_NAME, BUILDS = __FLOW_ID__, __FLOW_NAME__, __BUILDS__
NAMES = ("ANTHROPIC_API_KEY", "FOLIOCHAIN_MODEL", "TASK2_READONLY_DATABASE_URL")
BASE = "http://127.0.0.1:7860/api/v1"

def digest(value):
    return hmac.new(KEY, value.encode("utf-8"), hashlib.sha256).hexdigest()

def api(method, path, token=None, body=None):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(BASE + path, data=data, method=method)
    request.add_header("Content-Type", "application/json")
    if token:
        request.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()

def events(raw):
    for line in raw.decode().splitlines():
        if line.strip():
            yield json.loads(line)

report = {"variables": {}, "builds": {}, "bindings": {}, "process_env": {}}
status, raw = api("GET", "/auto_login")
token = json.loads(raw)["access_token"]

status, raw = api("GET", "/flows/?get_all=true&remove_example_flows=false", token)
flows = json.loads(raw)
flows = flows.get("items", []) if isinstance(flows, dict) else flows
report["flows_with_id"] = sum(str(f.get("id", "")).replace("-", "") == FLOW_ID.replace("-", "") for f in flows)
report["flows_with_name"] = sum(f.get("name") == FLOW_NAME for f in flows)

status, raw = api("GET", "/variables/", token)
listed = json.loads(raw)
report["credentials_with_value"] = sorted(
    v["name"] for v in listed if v.get("type") == "Credential" and v.get("has_value")
)

async def resolve():
    # LangFlow's own runtime resolution (the function a component build calls), straight from its database.
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlmodel import select
    from sqlmodel.ext.asyncio.session import AsyncSession
    from langflow.services.database.models.user.model import User
    from langflow.services.deps import get_settings_service
    from langflow.services.variable.service import DatabaseVariableService

    settings = get_settings_service()
    url = settings.settings.database_url.replace("sqlite:", "sqlite+aiosqlite:", 1)
    service = DatabaseVariableService(settings)
    async with AsyncSession(create_async_engine(url)) as session:
        user = (await session.exec(select(User).where(User.is_superuser == True))).first()  # noqa: E712
        for name in NAMES:
            entry = {"type": None, "resolved": None}
            try:
                variable = await service.get_variable_object(user.id, name, session)
                entry["type"] = variable.type
                value = await service.get_variable(user.id, name, "value", session)
                value = value.get_secret_value() if hasattr(value, "get_secret_value") else value
                entry["resolved"] = digest(value) if value else None
            except Exception:
                pass
            report["variables"][name] = entry

asyncio.run(resolve())

for kind, component in BUILDS.items():
    entry = {"valid": False, "error": "no result"}
    status, raw = api(
        "POST", f"/build/{FLOW_ID}/flow?stop_component_id={component}&event_delivery=polling&log_builds=false",
        token, {},
    )
    if status != 200:
        entry["error"] = f"build request failed (HTTP {status})"
    else:
        job = json.loads(raw)["job_id"]
        deadline = time.time() + 180
        done = False
        while not done and time.time() < deadline:
            status, raw = api("GET", f"/build/{job}/events?event_delivery=polling", token)
            for event in events(raw):
                if event["event"] == "end_vertex" and event["data"]["build_data"]["id"] == component:
                    build = event["data"]["build_data"]
                    entry = {"valid": bool(build.get("valid")), "error": None if build.get("valid") else "build failed"}
                    if kind == "AnthropicModel":
                        model = (build.get("data", {}).get("message", {}).get("model_output", {}).get("raw") or {})
                        entry["model"] = digest(model["model"]) if model.get("model") else None
                elif event["event"] == "error":
                    entry = {"valid": False, "error": "build error event"}
                if event["event"] == "end":
                    done = True
            time.sleep(0.5)
    report["builds"][kind] = entry

async def bind():
    # The graph code the Playground build runs for a stored flow, in this process so that the built objects can be
    # read: the key and model the ChatAnthropic client holds, and the URL of the component behind the SQL tool.
    import uuid
    from langflow.api.utils.flow_utils import build_graph_from_db_no_cache
    from langflow.services.deps import session_scope
    from langflow.services.utils import register_all_service_factories

    register_all_service_factories()
    async with session_scope() as session:
        graph = await build_graph_from_db_no_cache(uuid.UUID(FLOW_ID), session)
    for kind, component in BUILDS.items():
        try:
            built = await graph.build_vertex(vertex_id=component, user_id=graph.user_id, inputs_dict={})
            entry = {"valid": bool(built.valid), "error": None if built.valid else "build failed"}
            results = built.vertex.results or {}
            if kind == "AnthropicModel":
                model = results.get("model_output")
                key = getattr(model, "anthropic_api_key", None)
                key = key.get_secret_value() if hasattr(key, "get_secret_value") else key
                entry["api_key"] = digest(key) if key else None
                name = getattr(model, "model", None)
                entry["model_name"] = digest(name) if name else None
            else:
                tools = results.get("component_as_tool") or []
                urls = {getattr(getattr(tool, "_component", None), "database_url", None) for tool in tools}
                url = urls.pop() if len(urls) == 1 else None
                entry["database_url"] = digest(url) if url else None
        except Exception as error:
            entry = {"valid": False, "error": "build raised " + type(error).__name__}
        report["bindings"][kind] = entry

try:
    asyncio.run(bind())
except Exception as error:
    report["bindings"] = {kind: {"valid": False, "error": "graph raised " + type(error).__name__} for kind in BUILDS}

try:
    with open("/proc/1/environ", "rb") as f:
        environ = dict(item.split(b"=", 1) for item in f.read().split(b"\0") if b"=" in item)
    for name in ("ANTHROPIC_API_KEY", "PGPASSWORD"):
        value = environ.get(name.encode())
        report["process_env"][name] = digest(value.decode()) if value else None
except OSError:
    pass

print("FOLIOCHAIN-PROBE " + json.dumps(report))
"""


def probe_source(key: bytes, flow: Mapping[str, Any]) -> str:
    nodes = nodes_by_type(flow)
    builds = {ANTHROPIC: nodes[ANTHROPIC][0]["id"], SQL: nodes[SQL][0]["id"]}
    return (
        PROBE.replace("__KEY__", repr(key.hex()))
        .replace("__FLOW_ID__", repr(flow["id"]))
        .replace("__FLOW_NAME__", repr(flow["name"]))
        .replace("__BUILDS__", repr(builds))
    )


def parse_probe(stdout: str) -> dict[str, Any]:
    for line in reversed(stdout.splitlines()):
        if line.startswith("FOLIOCHAIN-PROBE "):
            return json.loads(line.removeprefix("FOLIOCHAIN-PROBE "))
    raise CheckFailed("the probe reported nothing")


class Smoke:
    def __init__(self, compose_file: Path, timeout: float, docker: str = "docker") -> None:
        self.compose_file = compose_file.resolve()
        self.flow = json.loads((self.compose_file.parent / "langflow" / "flow.json").read_text(encoding="utf-8"))
        self.project = f"foliochain-smoke-{secrets.token_hex(4)}"
        self.timeout = timeout
        self.docker = docker
        self.port = free_port()
        self.key = secrets.token_bytes(32)
        self.failures: list[str] = []
        drop = {"ANTHROPIC_API_KEY", "PGPASSWORD", "BW_SESSION", "FOLIOCHAIN_MODEL", "COMPOSE_PROJECT_NAME"}
        self.env = {k: v for k, v in os.environ.items() if k not in drop}
        self.env |= {"FOLIOCHAIN_LANGFLOW_PORT": str(self.port), "FOLIOCHAIN_POSTGRES_PORT": str(free_port())}

    def compose(self, *args: str, stdin: str = "", timeout: float | None = None) -> subprocess.CompletedProcess:
        command = [self.docker, "compose", "-p", self.project, "-f", str(self.compose_file), *args]
        try:
            return subprocess.run(
                command, input=stdin.encode(), capture_output=True, env=self.env, timeout=timeout or self.timeout
            )
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess(command, -1, b"", b"timed out")

    def fail(self, message: str) -> None:
        self.failures.append(message)
        print(f"FAIL: {message}", flush=True)

    def ok(self, message: str) -> None:
        print(f"ok: {message}", flush=True)

    def wait_health(self) -> None:
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/health", timeout=5) as response:
                    if response.status == 200:
                        return
            except OSError:
                pass
            time.sleep(2)
        raise CheckFailed(f"LangFlow did not answer /health within {self.timeout:.0f} s")

    def round(self, number: int, values: dict[str, str], previous: dict[str, str] | None) -> None:
        what = "first start" if previous is None else "after changing all values and recreating LangFlow"
        print(f"--- round {number}: {what}", flush=True)
        up = self.compose("up", "-d", "--force-recreate", "langflow")
        if up.returncode != 0:
            sys.stdout.write(up.stderr.decode(errors="replace"))
            raise CheckFailed(f"docker compose up langflow failed (exit code {up.returncode})")
        handover = f"{API_KEY}={values[API_KEY]}\n{PGPASSWORD}={values[PGPASSWORD]}\n"
        result = self.compose(*HANDOVER, stdin=handover, timeout=180)
        if result.returncode != 0:
            raise CheckFailed(f"the stdin hand-over to the LangFlow wrapper failed (exit code {result.returncode})")
        self.ok("API key and PGPASSWORD handed over on stdin")
        self.wait_health()
        self.ok(f"LangFlow answers on 127.0.0.1:{self.port}")

        generic = json.dumps({MODEL: values[MODEL], DATABASE_URL: values[DATABASE_URL]})
        deadline = time.monotonic() + VARIABLE_STEP_SECONDS
        while True:
            result = self.compose(*SET_VARIABLES, self.flow["id"], stdin=generic, timeout=120)
            if result.returncode == 0 or time.monotonic() > deadline:
                break
            time.sleep(3)
        if result.returncode != 0:
            # set_variables.py prints only step names and HTTP statuses, never a value.
            sys.stdout.write(result.stderr.decode(errors="replace")[-2000:])
            raise CheckFailed(f"the Generic variable step (set_variables.py) failed (exit code {result.returncode})")
        self.ok("Generic variable step: " + "; ".join(result.stdout.decode().split("\n")).strip("; "))

        result = self.compose(*PROBE_COMMAND, stdin=probe_source(self.key, self.flow), timeout=600)
        if result.returncode != 0:
            raise CheckFailed(f"the probe in the LangFlow container failed (exit code {result.returncode})")
        failures = compare(parse_probe(result.stdout.decode()), self.key, values, previous)
        for failure in failures:
            self.fail(f"round {number}: {failure}")
        if not failures:
            self.ok(
                "flow present once; ANTHROPIC_API_KEY (Credential), FOLIOCHAIN_MODEL and TASK2_READONLY_DATABASE_URL "
                "(Generic) resolve to this round's values; Playground builds of the model and the SQL tool succeed; "
                "the built model holds this round's API key and model name and the SQL tool this round's URL; "
                "the LangFlow process has this round's ANTHROPIC_API_KEY and PGPASSWORD"
            )

        ids = self.compose("ps", "-q", "langflow").stdout.decode().split()
        inspect = subprocess.run([self.docker, "inspect", *ids], capture_output=True, text=True, env=self.env)
        if inspect.returncode != 0 or not ids:
            raise CheckFailed("docker inspect of the LangFlow container failed")
        found = values_in_text(inspect.stdout, values, previous)
        for name in found:
            self.fail(f"round {number}: docker inspect of the LangFlow container contains {name}")
        if not found:
            self.ok("docker inspect of the LangFlow container contains none of the values")

    def run(self) -> None:
        print(f"Startup smoke check: Compose project {self.project}, LangFlow on 127.0.0.1:{self.port}", flush=True)
        first, second = fictional_values(1), fictional_values(2)
        self.round(1, first, None)
        self.round(2, second, first)

    def cleanup(self) -> list[str]:
        self.compose("down", "--volumes", "--remove-orphans", timeout=300)
        containers, volumes = project_objects(self.project, self.docker)
        return [f"container {c}" for c in containers] + [f"volume {v}" for v in volumes]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m foliochain.task2.smoke", description=__doc__.split("\n")[0])
    parser.add_argument("--compose", type=Path, default=COMPOSE_FILE, help="compose file (default task2/...)")
    parser.add_argument("--timeout", type=float, default=600, help="seconds to wait for LangFlow (default 600)")
    args = parser.parse_args(argv)

    def interrupt(signum, frame):
        raise Interrupted(signal.Signals(signum).name)

    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, interrupt)

    smoke = Smoke(args.compose, args.timeout, os.environ.get("DOCKER", "docker"))
    code = 0
    try:
        smoke.run()
    except CheckFailed as exc:
        smoke.fail(str(exc))
    except (KeyboardInterrupt, Interrupted):
        print("interrupted; cleaning up")
        code = 130
    finally:
        signal.signal(signal.SIGINT, signal.SIG_IGN)  # let the cleanup finish
        left = smoke.cleanup()
        for item in left:
            smoke.fail(f"cleanup left {item} of project {smoke.project}")
        if not left:
            print(f"removed the containers and volumes of project {smoke.project}")
    if code:
        return code
    if smoke.failures:
        print(f"Startup smoke check FAILED: {len(smoke.failures)} problem(s)")
        return 1
    print("Startup smoke check passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
