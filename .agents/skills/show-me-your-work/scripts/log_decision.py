#!/usr/bin/env python3
"""Append a single sanitized row to an append-only TSV decision log."""

import datetime
import os
import sys

HEADER = "ts\tphase\tdecision\twhy\tevidence\tresult\n"


def sanitize(cell: str) -> str:
    cleaned = cell.replace("\r", " ").replace("\n", " ").replace("\t", " ").strip()
    if cleaned and cleaned[0] in ("=", "+", "-", "@"):
        cleaned = "'" + cleaned
    return cleaned


def main() -> int:
    if len(sys.argv) != 7:
        sys.stderr.write(
            "Usage: log_decision.py <logfile> <phase> <decision> <why> <evidence> <result>\n"
        )
        return 2

    logfile, phase, decision, why, evidence, result = sys.argv[1:]
    parent = os.path.dirname(os.path.abspath(logfile))
    if parent:
        os.makedirs(parent, exist_ok=True)

    needs_header = not os.path.exists(logfile) or os.path.getsize(logfile) == 0
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    row = "\t".join(
        [
            ts,
            sanitize(phase),
            sanitize(decision),
            sanitize(why),
            sanitize(evidence),
            sanitize(result),
        ]
    ) + "\n"

    with open(logfile, "a", encoding="utf-8", newline="") as fh:
        if needs_header:
            fh.write(HEADER)
        fh.write(row)

    print(f"Logged to {logfile}: {ts} [{sanitize(phase)}]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
