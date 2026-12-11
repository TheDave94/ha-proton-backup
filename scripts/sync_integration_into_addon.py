#!/usr/bin/env python3
"""Copy the integration into the app image's build context, and prove the copy is exact.

The app installs the integration for the user, which means the app image has to carry it. An add-on is built
from its own folder, so the integration cannot be referenced from the repository root — it has to exist inside
`addon/`. Rather than keep two hand-edited copies, this script is the only writer of `addon/integration/`, and
`--check` is what the repository gate runs: a difference between the canonical copy and the shipped one fails
the build instead of shipping a stale integration.

    scripts/sync_integration_into_addon.py           # copy root -> addon
    scripts/sync_integration_into_addon.py --check   # exit 1 if they differ
"""

from __future__ import annotations

import filecmp
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "custom_components" / "proton_backup"
TARGET = ROOT / "addon" / "integration" / "proton_backup"

SKIP = {"__pycache__"}


def files(root: Path) -> list[Path]:
    return sorted(
        p.relative_to(root)
        for p in root.rglob("*")
        if p.is_file() and not any(part in SKIP for part in p.parts)
    )


def compare() -> list[str]:
    if not TARGET.exists():
        return ["addon/integration/proton_backup is missing"]
    source, target = files(SOURCE), files(TARGET)
    problems = [f"only in source: {p}" for p in source if p not in target]
    problems += [f"only in addon:  {p}" for p in target if p not in source]
    problems += [
        f"differs: {p}" for p in source if p in target and not filecmp.cmp(SOURCE / p, TARGET / p, shallow=False)
    ]
    return problems


def main() -> int:
    if "--check" in sys.argv:
        problems = compare()
        if problems:
            print("addon copy does not match the canonical integration:")
            for problem in problems:
                print(f"  {problem}")
            print("run scripts/sync_integration_into_addon.py")
            return 1
        print(f"addon copy matches: {len(files(SOURCE))} files")
        return 0

    if TARGET.exists():
        shutil.rmtree(TARGET)
    shutil.copytree(SOURCE, TARGET, ignore=shutil.ignore_patterns("__pycache__"))
    print(f"copied {len(files(TARGET))} files into {TARGET.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
