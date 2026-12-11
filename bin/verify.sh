#!/bin/sh
# This repository's own gate. `gitflow.sh pr` runs a landed repository's bin/verify.sh when it has one —
# and it calls it as:
#
#     bin/verify.sh --tree HEAD --onto origin/main
#
# meaning "verify the tree you are about to land, against the base it lands on". Until this version the
# script ignored those arguments and verified whatever checkout it happened to be in, which is a weaker
# claim than the gate pretends to make: a dirty worktree could pass while the committed tree fails.
#
# So the flags are honoured: --tree names the revision to verify and is checked out into a throwaway
# detached worktree, so the bytes measured are the bytes that land. --onto names the base and is used for
# one real check: that the branch does not touch the gate scripts that are supposed to protect it.
#
# Exit: 0 green, 1 a check failed, 2 a precondition is missing.

set -u

TREE=HEAD
ONTO=
while [ $# -gt 0 ]; do
  case "$1" in
    --tree) TREE=${2:-HEAD}; shift 2 ;;
    --onto) ONTO=${2:-}; shift 2 ;;
    *) printf 'unknown argument: %s\n' "$1"; exit 2 ;;
  esac
done

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
failed=0
step() { printf '%s\n' "== $*"; }
bad() { failed=1; printf 'FAIL %s\n' "$*"; }

command -v python3 >/dev/null 2>&1 || { printf 'MISSING python3\n'; exit 2; }

WORK=$ROOT
CLEANUP=
if [ "$TREE" != "HEAD" ] || ! git -C "$ROOT" diff --quiet HEAD -- 2>/dev/null; then
  WORK=$(mktemp -d "${TMPDIR:-/tmp}/hpb-verify.XXXXXX") || exit 2
  git -C "$ROOT" worktree add --quiet --detach "$WORK/tree" "$TREE" || { rm -rf "$WORK"; exit 2; }
  WORK="$WORK/tree"
  CLEANUP=$WORK
  printf 'verifying %s in a detached worktree (%s)\n' "$TREE" "$WORK"
fi
trap '[ -n "$CLEANUP" ] && git -C "$ROOT" worktree remove --force "$CLEANUP" >/dev/null 2>&1; [ -n "$CLEANUP" ] && rm -rf "$(dirname "$CLEANUP")"' EXIT INT TERM

cd "$WORK" || exit 2

step "publication scan (working tree of $TREE)"
scripts/pre_publication_check.sh || bad "publication scan, working tree"

step "publication scan (pushed tree of $TREE)"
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

step "agent invariants (no Home Assistant needed)"
if [ -f tests/test_backup_agent.py ]; then
  out=$(python3 tests/test_backup_agent.py 2>&1)
  rc=$?
  printf '%s\n' "$out" | tail -2
  [ "$rc" -eq 0 ] || bad "agent invariants (exit $rc)"
else
  printf 'SKIP agent invariants: tests/test_backup_agent.py not in this tree\n'
fi

step "the app ships the canonical integration"
# The app installs the integration for the user, so a copy of it lives in addon/. Two hand-kept copies drift;
# this leg is what makes the shipped one prove it is the reviewed one.
python3 scripts/sync_integration_into_addon.py --check || bad "addon/integration != custom_components/proton_backup"

step "node parses"
node_files=$(ls sidecar/src/*.mjs 2>/dev/null || true)
if [ -z "$node_files" ]; then
  printf 'SKIP node: no Node code in this repository\n'
elif command -v node >/dev/null 2>&1; then
  for f in $node_files; do
    node --check "$f" || bad "node --check $f"
  done
else
  printf 'SKIP node: not installed\n'
fi

if [ -n "$ONTO" ]; then
  step "the landing does not rewrite its own gate (against $ONTO)"
  if git rev-parse --verify "$ONTO" >/dev/null 2>&1 && git rev-parse --verify HEAD >/dev/null 2>&1; then
    touched=$(git diff --name-only "$ONTO"...HEAD -- scripts/pre_publication_check.sh bin/verify.sh 2>/dev/null)
    if [ -n "$touched" ]; then
      printf '%s\n' "$touched" | sed 's/^/  /'
      printf 'NOTE gate scripts changed by this branch - allowed, but it must be visible in review\n'
    else
      printf 'untouched: scripts/pre_publication_check.sh, bin/verify.sh\n'
    fi
  else
    printf 'SKIP: %s does not resolve\n' "$ONTO"
  fi
fi

if [ "$failed" -ne 0 ]; then
  printf '\nVERIFY FAILED\n'
  exit 1
fi
printf '\nVERIFY OK (%s)\n' "$TREE"
exit 0
