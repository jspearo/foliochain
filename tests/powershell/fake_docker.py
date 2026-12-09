"""Fake docker CLI for the stack.ps1 Pester tests. Never talks to Docker or the network.

Usage (through the generated ``docker`` wrapper): fake_docker.py <state.json> <docker arguments...>

The state file holds the scenario (engine, containers, volumes, failures) and a log of every call: arguments, stdin and
which of BW_SESSION, ANTHROPIC_API_KEY and PGPASSWORD were in the environment. Role passwords set with ALTER ROLE are
kept as the SCRAM verifiers stack.ps1 sent; a login check succeeds only when the password on stdin matches its verifier,
so the tests also check stack.ps1's SCRAM computation. The LangFlow container records the secrets its entrypoint wrapper
received over the hand-over, and the Generic variable step runs the real task2/langflow/set_variables.py against a
mocked LangFlow API kept in the state (variables, loaded flows, API calls). Only fictional values are ever stored.
"""

import base64
import contextlib
import hashlib
import hmac
import importlib.util
import io
import json
import os
import re
import sys
import time
from pathlib import Path

SET_VARIABLES = Path(__file__).resolve().parents[2] / "task2" / "langflow" / "set_variables.py"

LABEL = "label=com.docker.compose.project="


def main() -> int:
    state_path, args = sys.argv[1], sys.argv[2:]
    with open(state_path, encoding="utf-8") as f:
        state = json.load(f)
    stdin = sys.stdin.read()
    secret_env = sorted(name for name in ("ANTHROPIC_API_KEY", "PGPASSWORD") if name in os.environ)
    call = {"args": args, "stdin": stdin, "bw_session": "BW_SESSION" in os.environ, "secret_env": secret_env}
    state["calls"].append(call)
    try:
        code, out = run(state, args, stdin)
    finally:
        with open(state_path, "w", encoding="utf-8") as f:
            json.dump(state, f)
    sys.stdout.write(out)
    return code


def scram_matches(verifier: str, password: str) -> bool:
    match = re.fullmatch(r"SCRAM-SHA-256\$(\d+):([^$]+)\$([^:]+):(.+)", verifier)
    if not match:
        return False
    iterations, salt, stored_key, server_key = match.groups()
    salted = hashlib.pbkdf2_hmac("sha256", password.encode(), base64.b64decode(salt), int(iterations))
    client_key = hmac.digest(salted, b"Client Key", "sha256")
    return base64.b64decode(stored_key) == hashlib.sha256(client_key).digest() and base64.b64decode(
        server_key
    ) == hmac.digest(salted, b"Server Key", "sha256")


def project_filter(args):
    for arg in args:
        if arg.startswith(LABEL):
            return arg[len(LABEL) :]
    return None


def compose(state, args, stdin):
    project = args[args.index("-p") + 1]
    rest = args[args.index("-f") + 2 :]
    sub = rest[0]
    mine = [c for c in state["containers"] if c["project"] == project]

    if sub == "up":
        if state["up"] == "fail":
            sys.stderr.write("fake docker: compose up failed\n")
            return 1, ""
        services = [a for a in rest[1:] if not a.startswith("-")] or ["postgres", "langflow"]
        for service in services:
            name = f"{project}-{service}-1"
            existing = [c for c in mine if c["name"] == name]
            if existing and "--force-recreate" not in rest:
                existing[0]["running"] = True
            else:
                state["containers"] = [c for c in state["containers"] if c["name"] != name]
                state["containers"].append({"name": name, "project": project, "running": True})
                if service == "langflow":
                    # A new container: its wrapper waits for the secrets again.
                    state["langflow"]["secrets"] = None
                    state["langflow"]["created"] += 1
        for volume in ("postgres-data", "langflow-data"):
            if not any(v["name"] == f"{project}_{volume}" for v in state["volumes"]):
                state["volumes"].append({"name": f"{project}_{volume}", "project": project})
        return 0, ""

    if sub == "exec":
        service, command = rest[2], rest[3:]  # exec -T <service> <command...>
        hang = state.get("hang")
        if hang and (command[0] == hang if service == "postgres" else hang in (command[-1], Path(command[1]).name)):
            time.sleep(600)  # a stalled probe: stack.ps1 has to kill it at its deadline
        if service == "langflow":
            return langflow_exec(state, command, stdin)
        if command[0] == "pg_isready":
            return (0, "") if state["pg_ready"] else (2, "")
        if command[0] == "psql":
            if state["psql"] == "fail":
                return 3, ""
            for role, verifier in re.findall(r"ALTER ROLE (\w+) PASSWORD '([^']+)';", stdin):
                state["verifiers"][role] = verifier
            return 0, ""
        if command[:2] == ["sh", "-c"]:
            role = command[4]
            password = stdin.rstrip("\n")
            if state["login"] == "ok" and scram_matches(state["verifiers"].get(role, ""), password):
                return 0, role + "\n"
            return 2, ""
        return 99, ""

    if sub == "port":
        return 0, state["ports"].get(rest[1], "") + "\n"

    if sub == "stop":
        if state["stop"] == "fail":
            return 1, ""
        if state["stop"] != "leave-running":
            for container in mine:
                container["running"] = False
        return 0, ""

    if sub == "down":
        if state["down"] == "fail":
            return 1, ""
        state["containers"] = [c for c in state["containers"] if c["project"] != project]
        if state["down"] != "leave-volume":
            state["volumes"] = [v for v in state["volumes"] if v["project"] != project]
        return 0, ""

    return 99, ""


def langflow_exec(state, command, stdin):
    langflow = state["langflow"]
    if command == ["sh", "/foliochain/langflow/entrypoint.sh", "handover"]:
        if langflow["handover"] == "fail" or langflow["secrets"] is not None:
            return 3, ""  # no wrapper is waiting
        secrets = dict(line.split("=", 1) for line in stdin.splitlines())
        if sorted(secrets) != ["ANTHROPIC_API_KEY", "PGPASSWORD"] or not stdin.endswith("\n"):
            return 1, ""
        langflow["secrets"] = secrets
        return 0, ""
    if command[:2] == ["python", "/foliochain/langflow/set_variables.py"]:
        if langflow["api"] == "fail" or langflow["secrets"] is None:
            return 1, ""
        sys.dont_write_bytecode = True  # no __pycache__ in task2/langflow
        spec = importlib.util.spec_from_file_location("set_variables", SET_VARIABLES)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = module.main(command[2:], stdin, lambda *a: fake_api(langflow, *a))
        return code, out.getvalue()
    return 99, ""


def fake_api(langflow, method, path, token, body):
    """The part of LangFlow's API that set_variables.py uses, kept in the state."""
    langflow["api_calls"].append({"method": method, "path": path, "body": body})
    if path == "/auto_login":
        return 200, {"access_token": "fictional-token", "token_type": "bearer"}
    if token != "fictional-token":
        return 401, {"detail": "Not authenticated"}
    variables = langflow["variables"]
    if method == "GET" and path == "/variables/":
        # Like LangFlow: Generic values are listed, Credential values never.
        return 200, [{**v, "value": v["value"] if v["type"] == "Generic" else None} for v in variables]
    if method == "POST" and path == "/variables/":
        if any(v["name"] == body["name"] for v in variables):
            return 400, {"detail": "Variable name already exists"}
        new = {"id": f"var-{len(variables) + 1}", "name": body["name"], "type": body["type"], "value": body["value"]}
        variables.append(new)
        return 201, variables[-1]
    if method == "PATCH" and path.startswith("/variables/"):
        for variable in variables:
            if variable["id"] == path.rsplit("/", 1)[1]:
                variable.update({k: body[k] for k in ("name", "type", "value") if k in body})
                return 200, variable
        return 404, {"detail": "Variable not found"}
    if method == "GET" and path.startswith("/flows/"):
        flow_id = path.rsplit("/", 1)[1]
        if flow_id in langflow["flows"]:
            return 200, {"id": flow_id, "name": "fictional flow name"}
        return 404, {"detail": "Flow not found"}
    return 404, {"detail": "Not Found"}


def run(state, args, stdin):
    if args[:1] == ["info"]:
        if state["engine"] != "running":
            sys.stderr.write("Cannot connect to the Docker daemon\n")
            return 1, ""
        return 0, "27.0.0\n"
    if state["engine"] != "running":
        return 1, ""
    if args[:2] == ["compose", "version"]:
        return (0, "Docker Compose version v2.30.0\n") if state["compose"] == "ok" else (1, "")
    if args[:1] == ["compose"]:
        return compose(state, args, stdin)
    if args[:1] == ["ps"]:
        project = project_filter(args)
        rows = [c for c in state["containers"] if c["project"] == project and ("-a" in args or c["running"])]
        return 0, "".join(c["name"] + "\n" for c in rows)
    if args[:2] == ["volume", "ls"]:
        project = project_filter(args)
        return 0, "".join(v["name"] + "\n" for v in state["volumes"] if v["project"] == project)
    sys.stderr.write(f"fake docker: unsupported command {args!r}\n")
    return 99, ""


if __name__ == "__main__":
    sys.exit(main())
