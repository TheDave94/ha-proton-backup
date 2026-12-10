#!/bin/sh
# Pre-publication check. Two modes, both required before this repository mirrors publicly:
#
#   scripts/pre_publication_check.sh               scan the WORKING TREE (fast, what you are editing)
#   scripts/pre_publication_check.sh --committed   scan the PUSHED TREE (git HEAD) - what a mirror copies
#
# The second mode exists because of the estate supervisor's condition (2026-12-10): a public mirror is a
# second copy of history outside the estate's encryption boundary, so the scan must run against the tree
# that gets pushed, not the one on disk. A file that is tracked but deleted locally, or one modified but
# not committed, differs between the two - and only one of them is published.
#
# The estate forbids secrets, addresses, coordinates, webhook ids and forge tokens in git. A repo that has
# been public cannot be un-leaked, so the check is automated rather than remembered.
#
# Exit: 0 clean, 1 findings, 2 nothing to scan.
# Usage: scripts/pre_publication_check.sh [--committed] [path-to-repo]

set -u
MODE=worktree
if [ "${1:-}" = "--committed" ]; then MODE=committed; shift; fi
ROOT=${1:-$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)}
cd "$ROOT" || exit 2
SELF=scripts/pre_publication_check.sh

FINDINGS=$(mktemp "${TMPDIR:-/tmp}/prepub.XXXXXX") || exit 2
trap 'rm -f "$FINDINGS"' EXIT

# Patterns live in one place so both modes scan exactly the same set: a mode that scanned a different
# set of patterns would be worse than no check at all.
scan_all() {
  scan 'SECRET-KEY'         '(api[_-]?key|api[_-]?secret|access[_-]?token|refresh[_-]?token|client[_-]?secret)[[:space:]]*[:=][[:space:]]*[A-Za-z0-9_.-]{16,}'
  scan 'SECRET-KEY'         'sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|xox[baprs]-[A-Za-z0-9-]{10,}'
  scan 'SECRET-URL'         'https://[A-Za-z0-9._-]+:[A-Za-z0-9._-]{8,}@'
  scan 'SECRET-PRIVATEKEY'  'BEGIN (RSA|OPENSSH|EC|PGP) PRIVATE KEY'
  scan 'SECRET-ZIGBEE'      '(network_key|pan_id|ext_pan_id)[[:space:]]*:[[:space:]]*[A-Za-z0-9]{8,}'
  scan 'ESTATE-DOMAIN'      'flamingistan[.]com'
  scan 'PRIVATE-IP'         '\b(10[.][0-9]{1,3}|192[.]168[.][0-9]{1,3}|172[.](1[6-9]|2[0-9]|3[01])[.][0-9]{1,3})[.][0-9]{1,3}\b'
  scan 'PERSONAL-NAME'      '\b(musicbox|Celia)\b'
  scan 'HA-WEBHOOK'         '/api/webhook/[A-Za-z0-9_-]{10,}'
  scan 'HA-JWT'             'eyJhbGciOi[A-Za-z0-9_-]{10,}[.]eyJ[A-Za-z0-9_-]{10,}'
}

scan_worktree() {
  for f in $FILES; do
    case "$f" in
      "$SELF"|*.png|*.jpg|*.jpeg|*.gif|*.ico|*.tgz) continue ;;
    esac
    [ -f "$f" ] || continue
    grep -nE -e "$2" "$f" 2>/dev/null | head -5 | while IFS= read -r line; do
      printf '%s %s:%s\n' "$1" "$f" "$line"
    done >>"$FINDINGS"
  done
}

scan_commit() {
  # `git grep` on HEAD reads the committed blobs, which is exactly what a mirror push copies.
  git grep -nIE -e "$2" HEAD -- 2>/dev/null | grep -v ":$SELF:" | head -8 | while IFS= read -r line; do
    printf '%s %s\n' "$1" "$line"
  done >>"$FINDINGS"
}

scan() {
  if [ "$MODE" = committed ]; then scan_commit "$@"; else scan_worktree "$@"; fi
}

if [ "$MODE" = committed ]; then
  git rev-parse --verify HEAD >/dev/null 2>&1 || { printf 'NOTHING-TO-SCAN no commit yet\n'; exit 2; }
  FILES=$(git ls-tree -r --name-only HEAD)
else
  if git rev-parse --git-dir >/dev/null 2>&1; then
    FILES=$(git ls-files)
  else
    FILES=$(find . -type f -not -path "./.git/*" -not -path "*/node_modules/*" -not -name "*.png" -not -name "*.jpg" | sed 's|^\./||')
  fi
fi
[ -n "$FILES" ] || { printf 'NOTHING-TO-SCAN\n'; exit 2; }

scan_all

# Metadata that must point somewhere real, checked in the same tree the mode is about.
if [ "$MODE" = committed ]; then
  MANIFEST=$(git show "HEAD:custom_components/proton_backup/manifest.json" 2>/dev/null || true)
else
  MANIFEST=$(cat custom_components/proton_backup/manifest.json 2>/dev/null || true)
fi
if [ -n "$MANIFEST" ]; then
  printf '%s' "$MANIFEST" | grep -q '"documentation": "https://' \
    || printf 'METADATA manifest.json: documentation is not an https URL\n' >>"$FINDINGS"
fi

COUNT=$(awk 'END{print NR}' "$FINDINGS")
if [ "$COUNT" -eq 0 ]; then
  printf 'CLEAN %s (%s files, no findings)\n' "$MODE" "$(printf '%s\n' "$FILES" | grep -c .)"
  exit 0
fi

cat "$FINDINGS"
printf '\nFAIL %s, %s finding(s) - resolve or explicitly clear each one before publishing\n' "$MODE" "$COUNT"
exit 1
