"""Create or update LangFlow's Generic global variables and check that the task 2 flow is loaded.

Runs inside the LangFlow container (standard library only; mounted read-only at /foliochain/langflow):

    docker compose exec -T langflow python /foliochain/langflow/set_variables.py <flow id> < values.json

task2/stack.ps1 up and the startup smoke check (foliochain.task2.smoke) both run it after LangFlow answers. stdin is
a JSON object with exactly the names in GENERIC (values: the model name and the database URL without a password;
neither is a secret). It authenticates through LangFlow's auto-login, so the token never leaves this process and
is never printed or stored. For each name it creates a Generic variable, or updates the existing one (LangFlow may
have created an empty Credential placeholder for a name the flow references) to Generic with the new value. From
the variable list it uses only id, name and type; it never reads a value back. Then it checks that the flow is
loaded. It prints one line per variable ("created NAME" or "updated NAME") and the flow name; it exits 1 with a
message that names only the step when anything fails.
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

GENERIC = ("FOLIOCHAIN_MODEL", "TASK2_READONLY_DATABASE_URL")
BASE_URL = "http://127.0.0.1:7860/api/v1"

# (method, path, token, JSON body) -> (HTTP status, parsed JSON or None)
Transport = Callable[[str, str, str | None, Any], tuple[int, Any]]


class StepError(Exception):
    """A failed step; the message names the step, never a value."""


def http_transport(method: str, path: str, token: str | None, body: Any) -> tuple[int, Any]:
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(BASE_URL + path, data=data, method=method)
    request.add_header("Accept", "application/json")
    if data is not None:
        request.add_header("Content-Type", "application/json")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as error:
        status, raw = error.code, error.read()
    except OSError as error:
        raise StepError(f"LangFlow did not answer {method} {path.split('?')[0]}") from error
    try:
        return status, json.loads(raw) if raw else None
    except ValueError:
        return status, None


def read_values(text: str) -> dict[str, str]:
    try:
        values = json.loads(text)
    except ValueError as error:
        raise StepError("stdin is not a JSON object") from error
    if not isinstance(values, dict) or sorted(values) != sorted(GENERIC):
        raise StepError(f"stdin must be a JSON object with exactly {', '.join(GENERIC)}")
    for name, value in values.items():
        if not isinstance(value, str) or not value.strip():
            raise StepError(f"{name} is empty")
    return values


def run(values: dict[str, str], flow_id: str, transport: Transport) -> list[str]:
    status, login = transport("GET", "/auto_login", None, None)
    bearer = login.get("access_token") if isinstance(login, dict) else None
    if status != 200 or not isinstance(bearer, str) or not bearer:
        raise StepError(f"auto-login failed (HTTP {status}); LangFlow must run with LANGFLOW_AUTO_LOGIN=true")

    status, listed = transport("GET", "/variables/", bearer, None)
    if status != 200 or not isinstance(listed, list):
        raise StepError(f"listing the global variables failed (HTTP {status})")
    # Only id, name and type; the values in the list are ignored.
    existing: dict[str, str] = {}
    for variable in listed:
        if isinstance(variable, dict) and variable.get("name") in GENERIC:
            if variable["name"] in existing:
                raise StepError(f"LangFlow has two global variables named {variable['name']}")
            existing[variable["name"]] = str(variable.get("id"))

    report = []
    for name in GENERIC:
        body: dict[str, Any] = {"name": name, "value": values[name], "type": "Generic"}
        if name in existing:
            variable_id = existing[name]
            status, _ = transport("PATCH", f"/variables/{variable_id}", bearer, {"id": variable_id, **body})
            action = "updated"
        else:
            status, _ = transport("POST", "/variables/", bearer, {**body, "default_fields": []})
            action = "created"
        if status not in (200, 201):
            raise StepError(f"{action[:-1]}ing the Generic variable {name} failed (HTTP {status})")
        report.append(f"{action} {name}")

    status, flow = transport("GET", f"/flows/{flow_id}", bearer, None)
    loaded = isinstance(flow, dict) and str(flow.get("id", "")).replace("-", "") == flow_id.replace("-", "")
    if status != 200 or not loaded:
        raise StepError(f"the flow {flow_id} is not loaded (HTTP {status}); check LANGFLOW_LOAD_FLOWS_PATH")
    report.append(f"flow {flow.get('name')}")
    return report


def main(argv: list[str], stdin: str, transport: Transport = http_transport) -> int:
    if len(argv) != 1:
        print("usage: set_variables.py <flow id> < values.json", file=sys.stderr)
        return 2
    try:
        for line in run(read_values(stdin), argv[0], transport):
            print(line)
    except StepError as error:
        print(f"foliochain: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], sys.stdin.read()))
