#!/usr/bin/env bash
#
# install.sh — VacuaInterval pre-push audit gate installer
#
# Usage:
#   ./install.sh            install (backs up any existing pre-push hook)
#   ./install.sh audit      run the audit standalone (no push required)
#   ./install.sh status     show installation state
#   ./install.sh uninstall  remove the hook (restores backup if present)
#
# To install automatically in every new clone, copy this folder somewhere
# central and run once:  git config --global init.templateDir <folder>
#
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
SRC="$HERE/hooks/pre-push-audit.sh"

need_repo() {
  git rev-parse --git-dir >/dev/null 2>&1 || { echo "error: not inside a git repository" >&2; exit 1; }
}

case "${1:-install}" in
  install)
    need_repo
    [ -f "$SRC" ] || { echo "error: $SRC not found" >&2; exit 1; }
    HOOKS="$(git rev-parse --git-dir)/hooks"
    mkdir -p "$HOOKS"
    if [ -f "$HOOKS/pre-push" ] && ! cmp -s "$SRC" "$HOOKS/pre-push"; then
      BAK="$HOOKS/pre-push.backup.$(date +%Y%m%d%H%M%S)"
      cp "$HOOKS/pre-push" "$BAK"
      echo "existing pre-push hook backed up to $BAK"
    fi
    cp "$SRC" "$HOOKS/pre-push"
    chmod +x "$HOOKS/pre-push"
    echo "installed: $HOOKS/pre-push"
    echo "verify:    ./install.sh audit"
    ;;
  uninstall)
    need_repo
    HOOKS="$(git rev-parse --git-dir)/hooks"
    if [ -f "$HOOKS/pre-push" ]; then rm "$HOOKS/pre-push"; echo "removed: $HOOKS/pre-push"; fi
    if ls "$HOOKS"/pre-push.backup.* >/dev/null 2>&1; then
      LATEST="$(ls -1 "$HOOKS"/pre-push.backup.* | tail -1)"
      cp "$LATEST" "$HOOKS/pre-push"
      chmod +x "$HOOKS/pre-push"
      echo "restored backup: $LATEST"
    fi
    ;;
  status)
    need_repo
    HOOKS="$(git rev-parse --git-dir)/hooks"
    if [ -x "$HOOKS/pre-push" ]; then
      echo "installed: $HOOKS/pre-push"
      grep -m1 '^VERSION=' "$HOOKS/pre-push" || true
    else
      echo "not installed in this repository"
    fi
    ;;
  audit)
    need_repo
    exec bash "$SRC" --check
    ;;
  *)
    echo "usage: $0 [install|audit|status|uninstall]" >&2
    exit 2
    ;;
esac
