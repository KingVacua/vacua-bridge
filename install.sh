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

usage() {
  echo "usage: $0 [install|audit|status|uninstall]" >&2
  exit 2
}

die() {
  echo "error: $*" >&2
  exit 1
}

need_repo() {
  git rev-parse --git-dir >/dev/null 2>&1 || { echo "error: not inside a git repository" >&2; exit 1; }
}

clear_hooks_path() {
  # git ignores .git/hooks while core.hooksPath is set. An older clone may still
  # point at a folder this repo no longer ships, which would run no gate at all.
  local hp
  hp="$(git config --get core.hooksPath || true)"
  if [ -n "$hp" ]; then
    git config --unset core.hooksPath
    echo "cleared core.hooksPath so git runs the installed hook again"
  fi
}

if [ "$#" -gt 1 ]; then
  usage
fi

case "${1:-install}" in
  install)
    need_repo
    [ -f "$SRC" ] || die "hooks/pre-push-audit.sh not found"
    [ -L "$SRC" ] && die "hooks/pre-push-audit.sh is a symbolic link; refusing to install"
    HOOKS="$(git rev-parse --git-dir)/hooks"
    if [ -L "$HOOKS" ]; then
      die "hooks directory is a symbolic link; refusing to install"
    fi
    if [ -e "$HOOKS" ] && [ ! -d "$HOOKS" ]; then
      die "hooks path is not a directory"
    fi
    if [ -L "$HOOKS/pre-push" ]; then
      die "pre-push hook is a symbolic link; refusing to overwrite"
    fi
    if [ -e "$HOOKS/pre-push" ] && [ ! -f "$HOOKS/pre-push" ]; then
      die "pre-push hook is not a regular file"
    fi
    clear_hooks_path
    mkdir -p "$HOOKS"
    if [ -f "$HOOKS/pre-push" ] && ! cmp -s "$SRC" "$HOOKS/pre-push"; then
      BAK="$HOOKS/pre-push.backup.$(date +%Y%m%d%H%M%S)"
      if [ -e "$BAK" ] || [ -L "$BAK" ]; then
        BAK="$BAK.$$"
      fi
      if [ -L "$BAK" ] || { [ -e "$BAK" ] && [ ! -f "$BAK" ]; }; then
        die "backup path is not a regular file"
      fi
      cp "$HOOKS/pre-push" "$BAK"
      echo "existing pre-push hook backed up to $BAK"
    fi
    TMP="$(mktemp "$HOOKS/.pre-push.XXXXXX")"
    trap 'rm -f "$TMP"' EXIT
    cp "$SRC" "$TMP"
    chmod +x "$TMP"
    mv -f "$TMP" "$HOOKS/pre-push"
    trap - EXIT
    echo "installed: $HOOKS/pre-push"
    echo "verify:    ./install.sh audit"
    ;;
  uninstall)
    need_repo
    HOOKS="$(git rev-parse --git-dir)/hooks"
    if [ -L "$HOOKS" ]; then
      die "hooks directory is a symbolic link; refusing to continue"
    fi
    if [ -L "$HOOKS/pre-push" ] || [ -f "$HOOKS/pre-push" ]; then
      rm -f "$HOOKS/pre-push"
      echo "removed: $HOOKS/pre-push"
    fi
    if [ -d "$HOOKS" ]; then
      LATEST="$(find "$HOOKS" -maxdepth 1 -type f -name 'pre-push.backup.*' -print 2>/dev/null | LC_ALL=C sort | tail -n 1 || true)"
      if [ -n "$LATEST" ]; then
        TMP="$(mktemp "$HOOKS/.pre-push.XXXXXX")"
        trap 'rm -f "$TMP"' EXIT
        cp "$LATEST" "$TMP"
        chmod +x "$TMP"
        mv -f "$TMP" "$HOOKS/pre-push"
        trap - EXIT
        echo "restored backup: $LATEST"
      fi
    fi
    ;;
  status)
    need_repo
    HOOKS="$(git rev-parse --git-dir)/hooks"
    if [ ! -L "$HOOKS/pre-push" ] && [ -f "$HOOKS/pre-push" ] && [ -x "$HOOKS/pre-push" ]; then
      echo "installed: $HOOKS/pre-push"
      grep -m1 '^VERSION=' "$HOOKS/pre-push" || true
    else
      echo "not installed in this repository"
    fi
    ;;
  audit)
    need_repo
    [ -f "$SRC" ] || die "hooks/pre-push-audit.sh not found"
    [ -L "$SRC" ] && die "hooks/pre-push-audit.sh is a symbolic link; refusing to run"
    exec bash "$SRC" --check
    ;;
  *)
    usage
    ;;
esac
