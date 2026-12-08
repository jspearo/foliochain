"""Fake Bitwarden CLI for the Pester tests. Never talks to Bitwarden or the network.

Usage (through the generated ``bw`` wrapper): fake_bw.py <state.json> <bw arguments...>

The state file holds the scenario (vault status, failures, items) and a log of every call: arguments, stdin and
the BW_SESSION the call saw. Only fictional values are ever stored in it.
"""

import base64
import json
import os
import sys


def main() -> int:
    state_path, args = sys.argv[1], sys.argv[2:]
    with open(state_path, encoding="utf-8") as f:
        state = json.load(f)

    interactive = "--nointeractive" not in args
    args = [a for a in args if a != "--nointeractive"]
    stdin = "" if interactive else sys.stdin.read()
    session = os.environ.get("BW_SESSION")
    state["calls"].append({"args": args, "stdin": stdin, "session": session, "interactive": interactive})
    try:
        code, out = run(state, args, stdin, session)
    finally:
        with open(state_path, "w", encoding="utf-8") as f:
            json.dump(state, f)
    sys.stdout.write(out)
    return code


def unlocked(state, session):
    return state["status"] == "unlocked" or (state["status"] == "locked" and session == state["session"])


def run(state, args, stdin, session):
    command = " ".join(args[:2]) if args[:1] in (["list"], ["get"], ["create"], ["edit"], ["delete"]) else args[0]
    if command in state["fail"]:
        sys.stderr.write("fake bw: failure requested\n")
        return 1, ""

    if command == "status":
        if state["status"] == "malformed":
            return 0, "this is not json"
        status = "unlocked" if unlocked(state, session) else state["status"]
        return 0, json.dumps({"serverUrl": None, "userEmail": "jano@example.test", "status": status})

    if command == "unlock":
        sys.stderr.write("? Master password: [hidden]\n")
        if state["unlock"] == "fail":
            return 1, ""
        if state["unlock"] == "empty":
            return 0, "\n"
        return 0, state["session"] + "\n"

    if not unlocked(state, session):
        sys.stderr.write("fake bw: vault is locked\n")
        return 1, ""

    if command == "sync":
        state["synced"] = True
        return 0, "Syncing complete.\n"

    if command == "list items":
        if state.get("list_output") is not None:
            return 0, state["list_output"]
        search = args[args.index("--search") + 1].lower()
        # stale_items: what a stale local cache lists until the first sync (then the real items).
        items = state["items"] if state.get("synced") or state.get("stale_items") is None else state["stale_items"]
        return 0, json.dumps([i for i in items if search in i["name"].lower()])

    if command == "create item":
        item = json.loads(base64.b64decode(stdin))
        state["next_id"] += 1
        item["id"] = f"item-{state['next_id']}"
        state["items"].append(item)
        return 0, json.dumps(item)

    if command == "edit item":
        item = json.loads(base64.b64decode(stdin))
        for index, existing in enumerate(state["items"]):
            if existing["id"] == args[2]:
                item["id"] = args[2]
                state["items"][index] = item
                return 0, json.dumps(item)
        return 1, ""

    if command == "get item":
        for item in state["items"]:
            if item["id"] == args[2]:
                if state["readback"] == "mismatch":
                    item = {**item, "login": {**item["login"], "password": "fictional-other-value"}}
                return 0, json.dumps(item)
        return 1, ""

    if command == "delete item":
        # bw moves the item to the trash; trashed items are not listed. delete="ignored" simulates a delete that
        # reports success but leaves the item in place.
        for index, item in enumerate(state["items"]):
            if item["id"] == args[2]:
                if state.get("delete") != "ignored":
                    state["trash"] = [*state.get("trash", []), state["items"].pop(index)]
                return 0, ""
        return 1, ""

    sys.stderr.write(f"fake bw: unsupported command {args!r}\n")
    return 2, ""


if __name__ == "__main__":
    sys.exit(main())
