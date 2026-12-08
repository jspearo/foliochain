"""Runs the Pester 5 suite in tests/powershell through pwsh.

Locally it skips when pwsh or Pester 5 is missing; with CI=true that is a failure, so CI cannot skip it silently.
It installs nothing and uses no network; the suites use a fake bw, a fake docker and fictional values only.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SUITE = Path(__file__).parent / "powershell"

FIND_PESTER = (
    "$m = Get-Module -ListAvailable -Name Pester | Where-Object { $_.Version.Major -eq 5 } | "
    "Sort-Object Version -Descending | Select-Object -First 1; if ($m) { $m.Version.ToString() }"
)

RUN_PESTER = (
    "$PSStyle.OutputRendering = 'PlainText'; "
    "Import-Module Pester -RequiredVersion {version} -ErrorAction Stop; "
    "$c = New-PesterConfiguration; "
    "$c.Run.Path = '{path}'; $c.Run.Exit = $true; $c.Output.Verbosity = 'Normal'; "
    "Invoke-Pester -Configuration $c"
)


def unavailable(reason: str):
    if os.environ.get("CI", "").lower() == "true":
        pytest.fail(f"{reason}; CI must run the Pester suite, so this is a failure, not a skip.")
    pytest.skip(reason)


def test_pester_suite():
    pwsh = shutil.which("pwsh")
    if not pwsh:
        unavailable("pwsh (PowerShell 7) is not on PATH")

    found = subprocess.run(
        [pwsh, "-NoProfile", "-NonInteractive", "-Command", FIND_PESTER],
        capture_output=True,
        text=True,
        timeout=120,
    )
    version = found.stdout.strip()
    if found.returncode != 0 or not version:
        unavailable("the Pester 5 module is not installed for pwsh")

    env = {**os.environ, "FOLIOCHAIN_TEST_PYTHON": sys.executable}
    env.pop("ANTHROPIC_API_KEY", None)
    env.pop("BW_SESSION", None)
    result = subprocess.run(
        [
            pwsh,
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            RUN_PESTER.format(version=version, path=str(SUITE).replace("'", "''")),
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env=env,
        timeout=900,
    )
    assert result.returncode == 0, f"Pester suite failed:\n{result.stdout}\n{result.stderr}"
