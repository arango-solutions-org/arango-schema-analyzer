#!/usr/bin/env python3
"""Generate the consent name-matching case-folding table (issue #70, U8 Option A).

Reads one Unicode Character Database ``CaseFolding.txt`` and writes the full case folding
(statuses ``C`` and ``F``) as ``case_folding.json``: the Unicode version from the file's
header, the file's SHA-256, and per code point its folding. Uses nothing from the running
interpreter's Unicode data, so any Python writes the same bytes from the same file.

    python scripts/generate_case_folding.py CaseFolding.txt \\
        docs/consent/v1/case_folding.json schema_analyzer/consent/v1/case_folding.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

_VERSION = re.compile(rb"^# CaseFolding-(\d+\.\d+\.\d+)\.txt")
STATUSES = ("C", "F")


def build(raw: bytes) -> bytes:
    """The table for the ``CaseFolding.txt`` whose bytes are *raw*."""
    match = _VERSION.match(raw)
    if match is None:
        raise ValueError("not a CaseFolding.txt: the first line names no Unicode version")
    fold: dict[str, str] = {}
    for line in raw.decode("utf-8").splitlines():
        data = line.split("#", 1)[0].strip()
        if not data:
            continue
        code, status, mapping = (part.strip() for part in data.split(";")[:3])
        if status not in STATUSES:
            continue
        if code in fold:
            raise ValueError(f"code point {code} has more than one C or F folding")
        fold[code] = "".join(chr(int(cp, 16)) for cp in mapping.split())
    table = {
        "unicodeVersion": match.group(1).decode("ascii"),
        "source": "CaseFolding.txt",
        "sourceSha256": hashlib.sha256(raw).hexdigest(),
        "statuses": list(STATUSES),
        "fold": dict(sorted(fold.items(), key=lambda item: int(item[0], 16))),
    }
    return (json.dumps(table, ensure_ascii=True, indent=1) + "\n").encode("ascii")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("source", type=Path, help="a CaseFolding.txt")
    parser.add_argument("outputs", type=Path, nargs="+", help="where to write the table")
    args = parser.parse_args(argv)
    table = build(args.source.read_bytes())
    for out in args.outputs:
        out.write_bytes(table)
    return 0


if __name__ == "__main__":
    sys.exit(main())
