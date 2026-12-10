#!/usr/bin/env python3
"""Derive the manifest URLs from the git remote, so the repository slug is never a decision.

HACS and hassfest both read ``documentation`` and ``issue_tracker`` from the manifest, and both must
match where the code actually lives. Rather than ask anyone to keep three strings in step, this reads
``git remote get-url origin`` and rewrites them. Run it once after creating the remote, and again if
the project is ever renamed or transferred.

    scripts/sync_manifest_urls.py                  # use the origin remote
    scripts/sync_manifest_urls.py --remote URL     # or state it explicitly
    scripts/sync_manifest_urls.py --check          # exit 1 if the manifest is out of step

Accepts https://, ssh:// and git@host:owner/name.git forms.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

MANIFEST = Path(__file__).resolve().parents[1] / "custom_components" / "proton_backup" / "manifest.json"


def repo_url(remote: str) -> str:
    """Return https://host/owner/name for a git remote URL."""
    remote = remote.strip()
    ssh = re.match(r"^[\w.-]+@([\w.-]+):(.+?)(?:\.git)?$", remote)
    if ssh:
        host, path = ssh.groups()
        return f"https://{host}/{path.removesuffix('.git')}"
    plain = re.match(r"^(?:https?|ssh)://(?:[^@/]+@)?([\w.-]+)/(.+?)(?:\.git)?$", remote)
    if plain:
        host, path = plain.groups()
        return f"https://{host}/{path.removesuffix('.git')}"
    raise SystemExit(f"cannot read a repo out of remote: {remote!r}")


def origin() -> str:
    """The remote the published URLs should point at: `public` if it exists, else `origin`.

    This estate keeps the canonical repo on its own forge and publishes a GitHub mirror for HACS, so
    the manifest must follow the mirror, not the canonical remote.
    """
    remote_name = "public"
    try:
        subprocess.run(
            ["git", "remote", "get-url", remote_name],
            capture_output=True,
            check=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        remote_name = "origin"
    try:
        out = subprocess.run(
            ["git", "remote", "get-url", remote_name],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except (subprocess.CalledProcessError, FileNotFoundError) as ex:
        raise SystemExit("no public/origin remote; pass --remote URL") from ex
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--remote", help="git remote URL, instead of reading origin")
    ap.add_argument("--check", action="store_true", help="report drift, change nothing")
    args = ap.parse_args()

    url = repo_url(args.remote or origin())
    data = json.loads(MANIFEST.read_text(encoding="utf-8"))
    want = {"documentation": url, "issue_tracker": f"{url}/issues"}
    drift = {k: (data.get(k), v) for k, v in want.items() if data.get(k) != v}

    if not drift:
        print(f"manifest URLs already point at {url}")
        return 0
    if args.check:
        for key, (old, new) in drift.items():
            print(f"DRIFT {key}: {old} -> {new}")
        return 1

    data.update(want)
    MANIFEST.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    for key, (old, new) in drift.items():
        print(f"{key}: {old} -> {new}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
