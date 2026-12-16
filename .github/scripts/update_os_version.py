#!/usr/bin/env python3
"""Update hassos.rpi3 in version/{stable,beta,dev}.json consistently.

Preserves all other keys and the existing 2-space JSON formatting.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

VERSION_DIR = Path("version")
CHANNELS = ("stable", "beta", "dev")
VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+(?:\.[A-Za-z0-9]+)?$")


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: update_os_version.py <version>", file=sys.stderr)
        return 2
    new_version = sys.argv[1].strip()
    if not VERSION_RE.match(new_version):
        print(f"ERROR: invalid OS version '{new_version}'", file=sys.stderr)
        return 2

    changed = False
    for channel in CHANNELS:
        path = VERSION_DIR / f"{channel}.json"
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        hassos = data.get("hassos")
        if not isinstance(hassos, dict) or "rpi3" not in hassos:
            print(f"ERROR: {path} has no hassos.rpi3 field", file=sys.stderr)
            return 1
        old = hassos["rpi3"]
        if old == new_version:
            print(f"{path}: hassos.rpi3 already {new_version}")
            continue
        hassos["rpi3"] = new_version
        text = json.dumps(data, indent=2) + "\n"
        path.write_text(text, encoding="utf-8")
        print(f"{path}: hassos.rpi3: {old} -> {new_version}")
        changed = True

    print("changed" if changed else "unchanged")
    return 0


if __name__ == "__main__":
    sys.exit(main())
