#!/bin/sh
# This repository's own gate. `gitflow.sh pr` runs a landed repository's bin/verify.sh when it has one
# (and prints a visible SKIP when it does not), so this file is what makes the estate's land path check
# THIS repo's claims instead of waving it through.
#
# Deliberately offline and credential-free: no network, no Proton, no Home Assistant. Everything a
# backup tool must not break fits in these checks, and each fails loudly.
#
# Exit: 0 green, 1 a check failed, 2 a precondition is missing.

set -u
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$ROOT" || exit 2

failed=0
step() { printf '%s\n' "== $*"; }
bad() { failed=1; printf 'FAIL %s\n' "$*"; }

command -v python3 >/dev/null 2>&1 || { printf 'MISSING python3\n'; exit 2; }

step "publication scan (working tree)"
scripts/pre_publication_check.sh || bad "publication scan, working tree"

step "publication scan (pushed tree)"
if git rev-parse --verify HEAD >/dev/null 2>&1; then
  scripts/pre_publication_check.sh --committed || bad "publication scan, pushed tree"
else
  printf 'SKIP pushed-tree scan: no commit exists yet - the first landing creates one\n'
fi

step "manifest URLs match the public remote"
if git remote get-url public >/dev/null 2>&1 || git remote get-url origin >/dev/null 2>&1; then
  scripts/sync_manifest_urls.py --check || bad "manifest URLs"
else
  printf 'SKIP manifest check: no remote configured\n'
fi

step "python parses"
python3 -m py_compile custom_components/proton_backup/*.py scripts/*.py tests/*.py || bad "py_compile"
rm -rf custom_components/proton_backup/__pycache__ scripts/__pycache__ tests/__pycache__

step "node parses"
if command -v node >/dev/null 2>&1; then
  for f in sidecar/src/*.mjs; do
    node --check "$f" || bad "node --check $f"
  done
else
  printf 'SKIP node: not installed\n'
fi

if [ "$failed" -ne 0 ]; then
  printf '\nVERIFY FAILED\n'
  exit 1
fi
printf '\nVERIFY OK\n'
