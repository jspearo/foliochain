"""Fake docker CLI for the stack.ps1 Pester tests. Never talks to Docker or the network.

Usage (through the generated ``docker`` wrapper): fake_docker.py <state.json> <docker arguments...>

The state file holds the scenario (engine, containers, volumes, failures) and a log of every call: arguments,
stdin and whether BW_SESSION was in the environment. Role passwords set with ALTER ROLE are kept as the SCRAM
verifiers stack.ps1 sent; a login check succeeds only when the password on stdin matches its verifier, so the
tests also check stack.ps1's SCRAM computation. Only fictional values are ever stored.
"""

import base64
import hashlib
import hmac
import json
import os
import re
import sys
import time

LABEL = "label=com.docker.compose.project="


def main() -> int:
    state_path, args = sys.argv[1], sys.argv[2:]
    with open(state_path, encoding="utf-8") as f:
        state = json.load(f)
    stdin = sys.stdin.read()
    state["calls"].append({"args": args, "stdin": stdin, "bw_session": "BW_SESSION" in os.environ})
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
        for service in ("postgres", "langflow"):
            name = f"{project}-{service}-1"
            existing = [c for c in mine if c["name"] == name]
            if existing:
                existing[0]["running"] = True
            else:
                state["containers"].append({"name": name, "project": project, "running": True})
        for volume in ("postgres-data", "langflow-data"):
            if not any(v["name"] == f"{project}_{volume}" for v in state["volumes"]):
                state["volumes"].append({"name": f"{project}_{volume}", "project": project})
        return 0, ""

    if sub == "exec":
        command = rest[3:]  # exec -T postgres <command...>
        if command[0] == state.get("hang"):
            time.sleep(600)  # a stalled probe: stack.ps1 has to kill it at its deadline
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
