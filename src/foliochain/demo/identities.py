"""Fictional party identifiers that are deliberately invalid, so they can never belong to a real company or account.

Each identifier is derived from a stable key (the party id) with SHA-256, so it is the same on every machine and
independent of the seed. The ``*_is_valid`` checks are the real ones; a generated identifier always fails them.
"""

from __future__ import annotations

import hashlib

ICO_WEIGHTS = (8, 7, 6, 5, 4, 3, 2)


def _digits(key: str, label: str, count: int) -> str:
    digest = hashlib.sha256(f"{label}:{key}".encode()).hexdigest()
    return "".join(str(int(digest[i : i + 2], 16) % 10) for i in range(0, 2 * count, 2))


def ico_check_digit(first7: str) -> int:
    """The ICO mod-11 check digit: (11 − Σ(weights 8…2 × digits) mod 11) mod 10."""
    total = sum(w * int(d) for w, d in zip(ICO_WEIGHTS, first7, strict=True))
    return (11 - total % 11) % 10


def ico_is_valid(ico: str) -> bool:
    return len(ico) == 8 and ico.isdigit() and int(ico[7]) == ico_check_digit(ico[:7])


def dic_is_valid(dic: str) -> bool:
    return len(dic) == 10 and dic.isdigit() and int(dic) % 11 == 0


def iban_is_valid(iban: str) -> bool:
    """ISO 13616 mod-97 check (letters as 10…35, first four characters moved to the end)."""
    rearranged = iban[4:] + iban[:4]
    numeric = "".join(str(int(c, 36)) for c in rearranged)
    return numeric.isdigit() and int(numeric) % 97 == 1


def fake_ico(key: str) -> str:
    first7 = _digits(key, "ico", 7)
    wrong = (ico_check_digit(first7) + 1 + int(_digits(key, "ico-check", 1)) % 9) % 10
    return first7 + str(wrong)


def fake_dic(key: str) -> str:
    dic = "20" + _digits(key, "dic", 8)
    if int(dic) % 11 == 0:
        # Changing only the last digit moves the value by +1 or −9, never by a multiple of 11.
        dic = dic[:9] + str((int(dic[9]) + 1) % 10)
    return dic


def fake_iban(key: str) -> str:
    bban = _digits(key, "iban", 20)
    for offset in range(100):
        check = f"{(int(_digits(key, 'iban-check', 2)) + offset) % 100:02d}"
        iban = f"SK{check}{bban}"
        if not iban_is_valid(iban):
            return iban
    raise AssertionError("unreachable: at most two check values pass mod-97")
