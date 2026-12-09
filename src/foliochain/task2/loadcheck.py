"""Load check: load the task 2 LangFlow flow in the pinned LangFlow image with LangFlow's own loader.

Run with Docker (CI job task2 or a developer machine): ``uv run python -m foliochain.task2.loadcheck [--flow PATH]``.

It runs ``lfx.load.load_flow_from_json`` (the loader of LangFlow 1.13.5) on the flow in a throw-away container of
the image that ``task2/docker-compose.yml`` pins, with no network, no API key and no database, and checks that the
loaded graph has every component and edge of the file. It prints what it loaded and exits non-zero when loading
fails (the loader's error is printed: a flow file holds no secrets, see foliochain.task2.flow).
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import yaml

from foliochain.task2.flow import FLOW_FILE
from foliochain.task2.seed import REPO_ROOT

COMPOSE_FILE = REPO_ROOT / "task2" / "docker-compose.yml"

# Runs inside the container; prints one line and exits non-zero on any problem.
LOADER = """
import json, sys, warnings
warnings.filterwarnings("ignore")
from lfx.load import load_flow_from_json
path = sys.argv[1]
data = json.load(open(path, encoding="utf-8"))
graph = load_flow_from_json(path)
nodes = {n["id"] for n in data["data"]["nodes"]}
loaded = {v.id for v in graph.vertices}
if loaded != nodes:
    sys.exit(f"loaded components {sorted(loaded)} differ from the file's {sorted(nodes)}")
if len(graph.edges) != len(data["data"]["edges"]):
    sys.exit(f"loaded {len(graph.edges)} edges, the file has {len(data['data']['edges'])}")
print(f"loaded {data['name']!r}: {len(loaded)} components, {len(graph.edges)} edges: {', '.join(sorted(loaded))}")
"""


def pinned_image(compose_file: Path = COMPOSE_FILE) -> str:
    return yaml.safe_load(compose_file.read_text(encoding="utf-8"))["services"]["langflow"]["image"]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m foliochain.task2.loadcheck", description=__doc__.split("\n")[0])
    parser.add_argument("--flow", type=Path, default=FLOW_FILE, help="flow file (default task2/langflow/flow.json)")
    args = parser.parse_args(argv)
    flow = args.flow.resolve()
    if not flow.is_file():
        print(f"Load check FAILED: {flow} does not exist")
        return 1
    image = pinned_image()
    print(f"Loading {flow.name} with load_flow_from_json in {image} (no network) ...", flush=True)
    command = [
        "docker",
        "run",
        "--rm",
        "--network",
        "none",
        "--entrypoint",
        "python",
        "-v",
        f"{flow}:/check/flow.json:ro",
        image,
        "-c",
        LOADER,
        "/check/flow.json",
    ]
    result = subprocess.run(command, capture_output=True, text=True, timeout=900)
    lines = [line for line in (result.stdout + result.stderr).splitlines() if line.strip()]
    if result.returncode != 0:
        print("\n".join(lines[-15:]))
        print(f"Load check FAILED: LangFlow could not load {flow.name} (exit code {result.returncode})")
        return 1
    print(lines[-1] if lines else "")
    print("Load check passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
