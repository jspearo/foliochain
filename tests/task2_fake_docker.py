"""Fake docker CLI for the plaintext-scan tests: serves a scenario from the JSON file in $FAKE_DOCKER_SCENARIO.

Containers, images and volumes have fictional contents; ``export`` and ``run ... tar`` write tar streams of the
given files. Nothing talks to Docker or the network.
"""

import io
import json
import os
import sys
import tarfile


def tar_of(files: dict) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, content in files.items():
            data = content.encode("utf-8")
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def main() -> int:
    with open(os.environ["FAKE_DOCKER_SCENARIO"], encoding="utf-8") as f:
        scenario = json.load(f)
    args = sys.argv[1:]
    out = sys.stdout.buffer
    if args[0] in scenario.get("fail", []):
        return 1
    label = next((a.split("=", 2)[2] for a in args if a.startswith("label=")), None)
    if args[:1] == ["ps"]:
        out.write("".join(f"{cid}\n" for cid in scenario["containers"] if label == scenario["project"]).encode())
    elif args[:2] == ["container", "inspect"]:
        c = scenario["containers"][args[2]]
        out.write(json.dumps([{"Name": "/" + c["name"], "Image": c["image"], "Config": {"Env": c["env"]}}]).encode())
    elif args[:2] == ["image", "inspect"] or args[:2] == ["image", "history"]:
        out.write(scenario["images"][args[-1]][args[1]].encode())
    elif args[0] == "logs":
        out.write(scenario["containers"][args[1]]["logs"].encode())
    elif args[0] == "export":
        out.write(tar_of(scenario["containers"][args[1]]["files"]))
    elif args[:2] == ["volume", "ls"]:
        out.write("".join(f"{v}\n" for v in scenario["volumes"] if label == scenario["project"]).encode())
    elif args[0] == "run":
        mount = args[args.index("--mount") + 1]
        volume = dict(part.split("=", 1) for part in mount.split(",") if "=" in part)["source"]
        out.write(tar_of(scenario["volumes"][volume]))
    else:
        return 99
    return 0


if __name__ == "__main__":
    sys.exit(main())
