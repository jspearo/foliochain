"""Every tracked file must be free of letters with diacritics (AGENTS.md, Project language)."""

import subprocess
import unicodedata
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def _tracked_files() -> list[str]:
    out = subprocess.run(
        ["git", "-c", "core.quotepath=off", "ls-files", "-z"],
        cwd=REPO,
        capture_output=True,
        check=True,
    ).stdout
    return [name for name in out.decode("utf-8").split("\0") if name]


def _diacritics(text: str) -> set[str]:
    """Characters that decompose into a base letter plus a combining mark (e.g. a + acute)."""
    found = set()
    for char in set(text):
        decomposed = unicodedata.normalize("NFD", char)
        if unicodedata.category(char) == "Mn" or any(unicodedata.category(c) == "Mn" for c in decomposed):
            found.add(char)
    return found


def test_diacritics_detection():
    # Escapes keep this file itself free of diacritics: U with acute, c with caron, i with acute.
    assert _diacritics("\u00dac\u010dtovn\u00edctvo") == {"\u00da", "\u010d", "\u00ed"}
    assert _diacritics("plain ASCII -> arrows → and dashes —") == set()


def test_no_diacritics_in_tracked_files():
    problems = []
    for name in _tracked_files():
        if found := _diacritics(name):
            problems.append(f"{name}: file name contains {sorted(found)}")
        try:
            text = (REPO / name).read_text(encoding="utf-8")
        except (UnicodeDecodeError, FileNotFoundError):
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            if found := _diacritics(line):
                problems.append(f"{name}:{lineno}: {sorted(found)}")
    assert not problems, "Letters with diacritics found:\n" + "\n".join(problems)
