"""CLI: ``python -m foliochain.demo [--month YYYY-MM] [--out DIR] [--seed N]`` (generates or reuses a month)."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from foliochain.demo.generator import (
    DEFAULT_MONTH,
    DEFAULT_SEED,
    DemoMonthError,
    ensure_month_status,
    parse_month,
    planted_exceptions,
)


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # one line instead of usage + message
        self.exit(2, f"{self.prog}: error: {message}\n")


def main(argv: Sequence[str] | None = None) -> int:
    parser = _Parser(prog="python -m foliochain.demo", description="Generate or reuse the fictional demo month.")
    parser.add_argument("--month", default=DEFAULT_MONTH, help=f"YYYY-MM, year 2000-2099 (default {DEFAULT_MONTH})")
    parser.add_argument("--out", type=Path, help="output directory (default data/demo/<month>/)")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help=f"seed (default {DEFAULT_SEED})")
    args = parser.parse_args(argv)
    try:
        parse_month(args.month)
        out = args.out if args.out is not None else Path("data", "demo", args.month)
        manifest, generated = ensure_month_status(args.month, out, args.seed)
    except (DemoMonthError, OSError) as exc:
        print(f"{parser.prog}: error: {exc}", file=sys.stderr)
        return 1
    print(f"{'Generated' if generated else 'Reused'} demo month {manifest.month} (seed {manifest.seed}) in {out}")
    print(f"{len(manifest.documents)} documents, {len(manifest.emails)} e-mails")
    print("Planted exceptions:")
    for line in planted_exceptions(manifest):
        print(f"  {line}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
