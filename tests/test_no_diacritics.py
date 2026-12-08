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


def _is_letter(char: str) -> bool:
    return unicodedata.category(char).startswith("L")


def _is_variation_selector(char: str) -> bool:
    code = ord(char)
    return 0xFE00 <= code <= 0xFE0F or 0xE0100 <= code <= 0xE01EF


def _diacritics(text: str) -> set[str]:
    """Letters carrying a combining mark: precomposed (a-acute) or decomposed (a + combining acute).

    A combining mark on a non-letter (an arrow with a combining slash) and variation selectors
    (presentation hints) are typography, not diacritics, and stay allowed.
    """
    found = set()
    previous = ""
    for char in text:
        if _is_letter(char):
            if any(unicodedata.category(c) == "Mn" for c in unicodedata.normalize("NFD", char)):
                found.add(char)
        elif (
            unicodedata.category(char) == "Mn"
            and not _is_variation_selector(char)
            and previous
            and _is_letter(previous)
        ):
            found.add(previous + char)
        if unicodedata.category(char) != "Mn":
            previous = char
    return found


def _check_file(path: Path, name: str) -> list[str]:
    problems = []
    if found := _diacritics(name):
        problems.append(f"{name}: file name contains {sorted(found)}")
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return problems
    except UnicodeDecodeError as exc:
        problems.append(f"{name}: not valid UTF-8 ({exc.reason} at byte {exc.start}), cannot check it")
        return problems
    for lineno, line in enumerate(text.splitlines(), start=1):
        if found := _diacritics(line):
            problems.append(f"{name}:{lineno}: {sorted(found)}")
    return problems


def test_diacritics_detection():
    # Escapes keep this file itself free of diacritics: U with acute, c with caron, i with acute.
    assert _diacritics("\u00dac\u010dtovn\u00edctvo") == {"\u00da", "\u010d", "\u00ed"}
    assert _diacritics("plain ASCII -> arrows \u2192 and dashes \u2014") == set()


def test_decomposed_accents_are_detected():
    # "a" followed by a combining acute accent, "c" followed by a combining caron.
    assert _diacritics("ka\u0301va c\u030c") == {"a\u0301", "c\u030c"}


def test_variation_selectors_are_allowed():
    # Arrow and check mark with the emoji presentation selector VS16.
    assert _diacritics("next \u2192\ufe0f done \u2714\ufe0f") == set()


def test_combining_marks_on_non_letters_are_allowed():
    # Rightwards arrow with a combining long solidus overlay, digit with a combining acute.
    assert _diacritics("\u2192\u0338 and 1\u0301") == set()


def test_non_utf8_file_is_reported(tmp_path):
    path = tmp_path / "legacy.txt"
    # Windows-1250 bytes for an accented Czech word: undecodable as UTF-8.
    path.write_bytes("\u00fa\u010dtovn\u00edctvo".encode("cp1250"))
    problems = _check_file(path, "legacy.txt")
    assert len(problems) == 1
    assert problems[0].startswith("legacy.txt: not valid UTF-8")


def test_no_diacritics_in_tracked_files():
    problems = []
    for name in _tracked_files():
        problems.extend(_check_file(REPO / name, name))
    assert not problems, "Letters with diacritics found:\n" + "\n".join(problems)
