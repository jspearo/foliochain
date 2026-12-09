"""Integration test of task2/stack.ps1 with real Docker and a fake bw: up, stop, up, reset.

It needs Docker, pwsh and network access to pull the images, so it runs only with FOLIOCHAIN_DOCKER_TESTS=1 (the
CI job task2 sets it) and is skipped otherwise. It uses a unique Compose project and free ports, generated test
passwords and a generated fictional API key (never printed), and always removes what it created.
"""

import json
import os
import secrets
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from foliochain.task2.dbcheck import free_port, project_objects
from foliochain.task2.scan import scan

ROOT = Path(__file__).resolve().parent.parent
STACK = ROOT / "task2" / "stack.ps1"
COMPOSE = ROOT / "task2" / "docker-compose.yml"
FAKE_BW = ROOT / "tests" / "powershell" / "fake_bw.py"
# The two database passwords of #5 and the Claude API key of #2 (a fictional key; LangFlow never calls Claude here).
ITEMS = {
    "foliochain/task2-postgres-admin": "admin",
    "foliochain/task2-postgres-reader": "reader",
    "foliochain/ANTHROPIC_API_KEY": "api key",
}

pytestmark = pytest.mark.skipif(
    os.environ.get("FOLIOCHAIN_DOCKER_TESTS") != "1",
    reason="real-Docker integration test; set FOLIOCHAIN_DOCKER_TESTS=1 to run it (the CI job task2 does)",
)


@pytest.fixture
def stack(tmp_path):
    for tool in ("docker", "pwsh"):
        assert shutil.which(tool), f"{tool} is required for the integration test"
    project = f"foliochain-it-{secrets.token_hex(4)}"
    passwords = {name: secrets.token_urlsafe(24) for name in ITEMS}
    bin_dir, home = tmp_path / "bin", tmp_path / "home"
    bin_dir.mkdir()
    (home / "tmp").mkdir(parents=True)
    state = bin_dir / "bw-state.json"
    items = [
        {"id": f"item-{i}", "type": 1, "name": name, "login": {"username": None, "password": pw, "uris": []}}
        for i, (name, pw) in enumerate(passwords.items())
    ]
    base = {"status": "unlocked", "unlock": "ok", "session": "fictional-session", "fail": [], "readback": "match"}
    state.write_text(json.dumps(base | {"items": items, "list_output": None, "next_id": 9, "calls": []}))
    wrapper = bin_dir / "bw"
    wrapper.write_text(f"#!/bin/sh\nexec '{sys.executable}' '{FAKE_BW}' '{state}' \"$@\"\n")
    wrapper.chmod(0o755)

    env = {k: v for k, v in os.environ.items() if k not in ("BW_SESSION", "COMPOSE_PROJECT_NAME", "FOLIOCHAIN_MODEL")}
    env |= {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "FOLIOCHAIN_TASK2_PROJECT": project,
        "FOLIOCHAIN_POSTGRES_PORT": str(free_port()),
        "FOLIOCHAIN_LANGFLOW_PORT": str(free_port()),
        # Every file the script (and pwsh, bw, docker) writes for the user lands in this scanned home.
        "HOME": str(home),
        "TMPDIR": str(home / "tmp"),
        "DOCKER_CONFIG": os.environ.get("DOCKER_CONFIG", str(Path.home() / ".docker")),
    }

    def run(action: str) -> subprocess.CompletedProcess:
        command = ["pwsh", "-NoProfile", "-NonInteractive", "-File", str(STACK), action, "-ReadyTimeoutSeconds", "900"]
        result = subprocess.run(command, env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL)
        for value in passwords.values():
            assert value not in result.stdout and value not in result.stderr, f"{action} printed a password"
        return result

    try:
        yield {"run": run, "project": project, "passwords": passwords, "home": home, "env": env}
    finally:
        subprocess.run(
            ["docker", "compose", "-p", project, "-f", str(COMPOSE), "down", "--volumes", "--remove-orphans"],
            env=env,
            capture_output=True,
        )


def check(result: subprocess.CompletedProcess, *expected: str) -> None:
    assert result.returncode == 0, f"exit {result.returncode}\n{result.stdout}\n{result.stderr}"
    for text in expected:
        assert text in result.stdout, result.stdout


def running(project: str) -> list[str]:
    label = f"label=com.docker.compose.project={project}"
    out = subprocess.run(["docker", "ps", "-q", "--filter", label], capture_output=True, text=True, check=True)
    return out.stdout.split()


def assert_no_plaintext(stack) -> None:
    report = scan(stack["project"], list(stack["passwords"].values()), [stack["home"], ROOT / "task2"])
    assert report.ok, "\n".join(report.findings + report.errors)
    places = "\n".join(report.scanned)
    for what in ("docker inspect of container", "docker logs of container", "docker export of container", "volume "):
        assert places.count(what) == 2, f"expected two scanned places like {what!r}:\n{places}"


def test_up_stop_up_reset(stack):
    project = stack["project"]
    volumes = sorted(f"{project}_{name}" for name in ("langflow-data", "postgres-data"))
    port = stack["env"]["FOLIOCHAIN_LANGFLOW_PORT"]

    check(
        stack["run"]("up"),
        "foliochain task 2 is up",
        f"LangFlow  http://127.0.0.1:{port}",
        "Flow      foliochain task 2 agent (model claude-sonnet-5-5;",
    )
    assert len(running(project)) == 2
    assert_no_plaintext(stack)

    check(stack["run"]("stop"), "Stopped: no foliochain container is running")
    assert running(project) == []
    containers, found_volumes = project_objects(project)
    assert len(containers) == 2 and found_volumes == volumes
    assert_no_plaintext(stack)

    check(stack["run"]("stop"), "already stopped")
    check(stack["run"]("up"), "foliochain task 2 is up")
    assert len(running(project)) == 2

    check(stack["run"]("reset"), "The next pwsh task2/stack.ps1 up loads the demo month again")
    assert project_objects(project) == ([], [])
    networks = subprocess.run(
        ["docker", "network", "ls", "-q", "--filter", f"label=com.docker.compose.project={project}"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert networks.stdout.split() == []
    check(stack["run"]("reset"), "Nothing to reset")
