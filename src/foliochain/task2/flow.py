"""Static checks of the task 2 LangFlow flow (``task2/langflow/flow.json``): structure and secrets.

Both run in the default pytest run (no LangFlow, no Docker). :func:`structure_problems` checks that the flow is
the agent the README describes: the five required components, the Chat Input -> Agent -> Chat Output path, both
tool edges, an Anthropic model in representation A (an Anthropic model component wired into the Agent's language
model input, which is set to "connect other models") or B (the Agent's own provider is Anthropic), and the three
fields that must be global-variable references. :func:`secret_problems` finds what must never be in an export:
a Claude API key, a literal in a password, API-key or token field, and a URL with embedded credentials.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from foliochain.task2.seed import REPO_ROOT

FLOW_DIR = REPO_ROOT / "task2" / "langflow"
FLOW_FILE = FLOW_DIR / "flow.json"

CHAT_INPUT = "ChatInput"
AGENT = "Agent"
CHAT_OUTPUT = "ChatOutput"
SQL = "SQLComponent"
CALCULATOR = "CalculatorComponent"
ANTHROPIC = "AnthropicModel"
REQUIRED = (CHAT_INPUT, AGENT, CHAT_OUTPUT, SQL, CALCULATOR)

# (source type, output name, target type, input field)
REQUIRED_EDGES = (
    (CHAT_INPUT, "message", AGENT, "input_value"),
    (AGENT, "response", CHAT_OUTPUT, "input_value"),
    (SQL, "component_as_tool", AGENT, "tools"),
    (CALCULATOR, "component_as_tool", AGENT, "tools"),
)
MODEL_EDGE = (ANTHROPIC, "model_output", AGENT, "model")
CONNECTED_MODEL = "connect_other_models"

API_KEY_VARIABLE = "ANTHROPIC_API_KEY"
MODEL_VARIABLE = "FOLIOCHAIN_MODEL"
DATABASE_URL_VARIABLE = "TASK2_READONLY_DATABASE_URL"
# Representation A: (component type, field) -> the global variable it references.
REFERENCES_A = {
    (ANTHROPIC, "api_key"): API_KEY_VARIABLE,
    (ANTHROPIC, "model_name"): MODEL_VARIABLE,
    (SQL, "database_url"): DATABASE_URL_VARIABLE,
}

API_KEY_PREFIX = "sk-" + "ant-"  # split so that this file does not match a repo-wide search itself
SECRET_FIELD = re.compile(r"(?i)(?:^|_)(?:password|passwd|pwd|secret|token|api_?key)$")
CREDENTIAL_URL = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^\s/:@\"'<>]+:[^\s/@\"'<>]*@")


def load(path: Path = FLOW_FILE) -> dict[str, Any]:
    flow = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(flow, dict):
        raise ValueError(f"{path.name} is not a JSON object")
    return flow


def nodes_by_type(flow: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    found: dict[str, list[dict[str, Any]]] = {}
    for node in flow.get("data", {}).get("nodes", []):
        node_type = node.get("data", {}).get("type")
        if isinstance(node_type, str):
            found.setdefault(node_type, []).append(node)
    return found


def template(node: dict[str, Any]) -> dict[str, Any]:
    return node.get("data", {}).get("node", {}).get("template", {})


def edge_ends(edge: dict[str, Any]) -> tuple[str, str, str, str] | None:
    """(source id, output name, target id, input field), or None when the edge's ids and handles disagree."""
    data = edge.get("data", {})
    source, target = data.get("sourceHandle", {}), data.get("targetHandle", {})
    if source.get("id") != edge.get("source") or target.get("id") != edge.get("target"):
        return None
    return edge.get("source"), source.get("name"), edge.get("target"), target.get("fieldName")


def is_reference(field: Any, name: str) -> bool:
    return isinstance(field, dict) and field.get("load_from_db") is True and field.get("value") == name


def model_representation(flow: dict[str, Any], edges: set[tuple[str, str, str, str]]) -> tuple[str | None, str]:
    """("A" or "B", "") when the model is Anthropic in that representation, else (None, the reason)."""
    nodes = nodes_by_type(flow)
    agents = nodes.get(AGENT, [])
    if len(agents) != 1:
        return None, "no single Agent"
    agent = agents[0]
    model = template(agent).get("model", {})
    value = model.get("value")
    into_model = [e for e in edges if e[2] == agent["id"] and e[3] == "model"]
    if value == CONNECTED_MODEL:
        if model.get("_connection_mode") is not True:
            return None, "the Agent's language model is 'connect other models' without connection mode"
        types = {n["id"]: n["data"]["type"] for n in flow["data"]["nodes"]}
        if not into_model:
            return None, "the Agent's language model input has no connected model (representation A)"
        if any(types.get(e[0]) != ANTHROPIC or e[1] != MODEL_EDGE[1] for e in into_model) or len(into_model) != 1:
            return None, "the model connected to the Agent is not exactly one Anthropic model_output (representation A)"
        return "A", ""
    if isinstance(value, list) and value and isinstance(value[0], dict):
        if into_model:
            return None, "the Agent has its own provider and a connected model at the same time"
        provider = value[0].get("provider")
        if provider != "Anthropic":
            return None, f"the Agent's provider is {provider!r}, not Anthropic (representation B)"
        return "B", ""
    return None, "the Agent's model is neither a connected Anthropic model (A) nor the Anthropic provider (B)"


def structure_problems(flow: dict[str, Any]) -> list[str]:
    problems: list[str] = []
    nodes = nodes_by_type(flow)
    for required in REQUIRED:
        count = len(nodes.get(required, []))
        if count != 1:
            problems.append(f"component {required}: expected exactly one, found {count}")
    if problems:
        return problems

    ids = {kind: found[0]["id"] for kind, found in nodes.items() if len(found) == 1}
    types = {n["id"]: n["data"]["type"] for n in flow["data"]["nodes"]}
    edges: set[tuple[str, str, str, str]] = set()
    for edge in flow.get("data", {}).get("edges", []):
        ends = edge_ends(edge)
        if ends is None:
            problems.append(f"edge {edge.get('source')} -> {edge.get('target')}: ids and handles disagree")
        else:
            edges.add(ends)
    for source, output, target, field in REQUIRED_EDGES:
        if (ids[source], output, ids[target], field) not in edges:
            problems.append(f"missing edge {source}.{output} -> {target}.{field}")

    representation, reason = model_representation(flow, edges)
    if representation is None:
        problems.append(f"model: {reason}")
        return problems
    if representation == "A":
        anthropic = [e[0] for e in edges if e[2] == ids[AGENT] and e[3] == "model"][0]
        active = {ANTHROPIC: anthropic, SQL: ids[SQL]}
        for (kind, field), variable in REFERENCES_A.items():
            node = next(n for n in flow["data"]["nodes"] if n["id"] == active[kind])
            if not is_reference(template(node).get(field), variable):
                problems.append(f"{kind}.{field} must reference the global variable {variable}")
    else:
        agent = next(n for n in flow["data"]["nodes"] if types[n["id"]] == AGENT)
        if not is_reference(template(agent).get("api_key"), API_KEY_VARIABLE):
            problems.append(f"Agent.api_key must reference the global variable {API_KEY_VARIABLE}")
        problems.append(f"Agent.model cannot reference the global variable {MODEL_VARIABLE} (representation B)")
        sql = next(n for n in flow["data"]["nodes"] if n["id"] == ids[SQL])
        if not is_reference(template(sql).get("database_url"), DATABASE_URL_VARIABLE):
            problems.append(f"{SQL}.database_url must reference the global variable {DATABASE_URL_VARIABLE}")
    return problems


def _walk(value: Any, path: str = "") -> Iterator[tuple[str, Any]]:
    yield path, value
    if isinstance(value, dict):
        for key, child in value.items():
            yield from _walk(child, f"{path}/{key}")
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _walk(child, f"{path}/{index}")


def secret_problems(text: str) -> list[str]:
    """What must never be in a LangFlow export; names the JSON path, never the value."""
    problems = []
    if API_KEY_PREFIX in text:
        problems.append("a Claude API key prefix")
    if CREDENTIAL_URL.search(text):
        problems.append("a URL with embedded credentials (scheme://user:password@)")
    try:
        data = json.loads(text)
    except ValueError:
        return [*problems, "not valid JSON"]
    for path, value in _walk(data):
        if not isinstance(value, dict):
            continue
        # A component field: {"name": ..., "value": ..., "password": true, "load_from_db": ...}.
        name = value.get("name") if isinstance(value.get("name"), str) else ""
        if "value" in value and (value.get("password") is True or SECRET_FIELD.search(name)):
            literal = value["value"]
            if isinstance(literal, str) and literal.strip() and value.get("load_from_db") is not True:
                problems.append(f"{path}: a literal value in a secret field (not a global-variable reference)")
        # A plain key/value pair: {"api_key": "..."}.
        for key, literal in value.items():
            if SECRET_FIELD.search(key) and isinstance(literal, str) and literal.strip():
                problems.append(f"{path}/{key}: a literal value in a secret field")
    return problems


def scan_dir(directory: Path = FLOW_DIR) -> dict[str, list[str]]:
    """Secret problems of every JSON file under ``directory`` (relative path -> problems)."""
    return {
        str(path.relative_to(directory)): secret_problems(path.read_text(encoding="utf-8"))
        for path in sorted(directory.rglob("*.json"))
    }
