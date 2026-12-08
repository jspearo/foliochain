"""Fake command for the launcher tests: records what it received, then exits with the requested code.

Usage: fake_child.py <report.json> <exit code> [arguments...]
"""

import json
import os
import sys

with open(sys.argv[1], "w", encoding="utf-8") as f:
    json.dump(
        {
            "args": sys.argv[3:],
            "key": os.environ.get("ANTHROPIC_API_KEY"),
            "has_bw_session": "BW_SESSION" in os.environ,
        },
        f,
    )
sys.exit(int(sys.argv[2]))
