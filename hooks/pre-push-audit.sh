#!/usr/bin/env bash
#
# ─────────────────────────────────────────────────────────────────────────────
#  VacuaInterval · Pre-Push Audit Gate  v1.1.0
#
#  A Git pre-push hook that refuses to let a push through until the repository
#  passes a six-point audit:
#
#    [1] merge conflicts  — no unmerged paths, no leftover conflict markers,
#                           no merge/cherry-pick/revert in progress, and a
#                           trial merge against the remote detects conflicts
#                           before they happen
#    [2] working tree     — nothing staged or unstaged (untracked = warning)
#    [3] divergence       — branch is not behind the remote
#    [4] linters          — npm lint / eslint / prettier / ruff / flake8 /
#                           golangci-lint / go vet / shellcheck on pushed files
#    [5] tests            — npm test / make test / pytest / unittest / go test / cargo test
#    [6] headless checks  — the Godot play-through and play-guide drift checks,
#                           when both game check scripts exist and a Godot
#                           binary is on PATH or in GODOT_BIN; skipped otherwise
#
#  Usage (automatic):  installed as .git/hooks/pre-push by install.sh
#  Usage (manual):     hooks/pre-push-audit.sh --check
#  Break-glass:        git push --no-verify
#  Config:            .pre-push-audit.conf (sourced when untracked and not
#                     world-writable; see .pre-push-audit.conf.example)
#  Audit log:         $(git rev-parse --git-dir)/pre-push-audit.log (one JSON
#                     line per attempt)
#
#  Requires bash 3.2+ (macOS default compatible). No network access needed
#  beyond what the underlying test/lint commands themselves use.
# ─────────────────────────────────────────────────────────────────────────────

set -uo pipefail

VERSION="1.1.0"

# ── Configuration defaults (override via .pre-push-audit.conf) ───────────────
BLOCK_CONFLICTS=1     # block push on unmerged paths / conflict markers
BLOCK_UNCOMMITTED=1   # block push on staged or unstaged changes
WARN_UNTRACKED=1      # warn (don't block) on untracked files
BLOCK_BEHIND=1        # block push when local branch is behind remote
BLOCK_LINT=1          # block push when linters fail
BLOCK_TESTS=1         # block push when the test suite fails
BLOCK_GODOT=1         # block push when an available Godot headless check fails
TEST_TIMEOUT=600      # test suite timeout, seconds
LINT_TIMEOUT=300      # per-linter timeout, seconds
GODOT_TIMEOUT=420     # headless play-through check timeout, seconds
LOG_ENABLED=1
# --git-dir, not ".git": in a worktree .git is a file, not a directory.
LOG_FILE="$(git rev-parse --git-dir 2>/dev/null || echo .git)/pre-push-audit.log"

# The config is shell, so only read a copy that git does not track and that
# no one else can write. A tracked config would let any branch run commands
# on the pusher's machine.
CONF_FILE=".pre-push-audit.conf"
if [ -f "$CONF_FILE" ]; then
  if git ls-files --error-unmatch "$CONF_FILE" >/dev/null 2>&1; then
    echo "pre-push-audit: ignoring $CONF_FILE — it is tracked by git; keep local config untracked" >&2
  elif [ -n "$(find "$CONF_FILE" -maxdepth 0 -perm -o+w 2>/dev/null)" ]; then
    echo "pre-push-audit: ignoring $CONF_FILE — it is world-writable" >&2
  else
    # shellcheck disable=SC1090,SC1091
    . "./$CONF_FILE"
  fi
fi

# ── Break-glass environment switches (in addition to git push --no-verify) ───
if [ "${PRE_PUSH_AUDIT_SKIP:-0}" = "1" ]; then
  BLOCK_CONFLICTS=0; BLOCK_UNCOMMITTED=0; BLOCK_BEHIND=0; BLOCK_LINT=0; BLOCK_TESTS=0; BLOCK_GODOT=0
fi
[ "${PRE_PUSH_AUDIT_SKIP_CONFLICTS:-0}" = "1" ] && BLOCK_CONFLICTS=0
[ "${PRE_PUSH_AUDIT_SKIP_CLEAN:-0}"    = "1" ] && BLOCK_UNCOMMITTED=0
[ "${PRE_PUSH_AUDIT_SKIP_BEHIND:-0}"  = "1" ] && BLOCK_BEHIND=0
[ "${PRE_PUSH_AUDIT_SKIP_LINT:-0}"    = "1" ] && BLOCK_LINT=0
[ "${PRE_PUSH_AUDIT_SKIP_TESTS:-0}"   = "1" ] && BLOCK_TESTS=0
[ "${PRE_PUSH_AUDIT_SKIP_GODOT:-0}"   = "1" ] && BLOCK_GODOT=0

# ── Terminal colors (disabled when not a TTY) ────────────────────────────────
if [ -t 1 ]; then
  R=$'\033[0m'; B=$'\033[1m'; DIM=$'\033[2m'
  RED=$'\033[31m'; GRN=$'\033[32m'; YLW=$'\033[33m'; BLU=$'\033[34m'
else
  R=""; B=""; DIM=""; RED=""; GRN=""; YLW=""; BLU=""
fi

TIMEOUT_BIN="$(command -v timeout || command -v gtimeout || true)"

# ── Output helpers ────────────────────────────────────────────────────────────
say()  { printf '%s\n' "$*"; }
hdr()  { say ""; say "${B}${BLU}── $* ──${R}"; }
bad()  { say "  ${RED}✗${R} $*"; }
warn() { say "  ${YLW}!${R} $*"; }
note() { say "  ${DIM}$*${R}"; }

# ── Result collection ─────────────────────────────────────────────────────────
declare -a ROW_LABELS=() ROW_STATUS=() ROW_DETAIL=()
declare -a FAILURES=()
PASS_COUNT=0; FAIL_COUNT=0; WARN_COUNT=0

record() {  # record <PASS|WARN|FAIL|SKIP> <label> <detail>
  ROW_LABELS+=("$2"); ROW_STATUS+=("$1"); ROW_DETAIL+=("$3")
  case "$1" in
    PASS) PASS_COUNT=$((PASS_COUNT+1)) ;;
    WARN) WARN_COUNT=$((WARN_COUNT+1)) ;;
    FAIL) FAIL_COUNT=$((FAIL_COUNT+1)); FAILURES+=("$2 — $3") ;;
    SKIP) : ;;
  esac
}

# ── Command runner (captures output; shows tail only on failure) ─────────────
AUDIT_TMP="$(mktemp -d "${TMPDIR:-/tmp}/ppaudit.XXXXXX" 2>/dev/null || true)"
if [ -z "$AUDIT_TMP" ] || [ ! -d "$AUDIT_TMP" ]; then
  echo "Error: cannot create temporary directory" >&2
  exit 1
fi
trap 'rm -rf "$AUDIT_TMP"' EXIT
STEP_STATUS=0
STEP_OUT="$AUDIT_TMP/step.out"

run_step() {  # run_step <timeout-secs> <command...>
  local secs="$1"; shift
  : > "$STEP_OUT"
  if [ -n "$TIMEOUT_BIN" ]; then
    "$TIMEOUT_BIN" --foreground "$secs" "$@" > "$STEP_OUT" 2>&1 < /dev/null
  else
    "$@" > "$STEP_OUT" 2>&1 < /dev/null
  fi
  STEP_STATUS=$?
  return 0
}

show_tail() {  # show_tail <file> [lines]
  tail -n "${2:-20}" "$1" 2>/dev/null | sed 's/^/      /'
}

show_failures() {  # show_failures <file> [lines]
  # Pull the failing test names and a short reason out of the captured output.
  # Fall back to the tail when the runner printed no line we can recognise.
  local file="$1" limit="${2:-20}" found
  found="$(awk -v limit="$limit" '
    function trim(s) { gsub(/^[ \t]+/, "", s); gsub(/[ \t]+$/, "", s); return s }
    function short(s) { s = trim(s); if (length(s) > 220) s = substr(s, 1, 217) "..."; return s }
    function flush() {
      if (pending != "") {
        if (reason != "") single[++single_n] = short(pending " \342\200\224 " reason)
        else single[++single_n] = short(pending)
        pending = ""; reason = ""
      }
    }
    function flush_section() {
      if (sec_name != "") {
        if (sec_reason != "") sec[++sec_n] = short(sec_name " \342\200\224 " sec_reason)
        else sec[++sec_n] = short(sec_name)
        sec_name = ""; sec_reason = ""; in_sec = 0
      }
    }
    BEGIN { pending = ""; reason = ""; sec_name = ""; sec_reason = ""; in_sec = 0; single_n = 0; sec_n = 0; sum_n = 0 }
    {
      line = $0
      sub(/\r$/, "", line)
      t = trim(line)
      # pytest failure section heading: underscores around a test name.
      if (line ~ /^[ \t]*_{3,}.*_{3,}[ \t]*$/ && line !~ /^[ \t]*_{3,}[ \t]*$/) {
        flush(); flush_section()
        h = t
        gsub(/^_+[ \t]*/, "", h); gsub(/[ \t]*_+$/, "", h)
        if (h != "") { sec_name = h; sec_reason = ""; in_sec = 1 }
        next
      }
      if (in_sec && sec_reason == "") {
        if (line ~ /^[ \t]*E[ \t]+/) {
          r = t; sub(/^E[ \t]+/, "", r); sec_reason = r; flush_section(); next
        }
        if (line ~ /^[ \t]*[A-Za-z_][A-Za-z0-9_.]*(Error|Exception|Failure)(:|$)/) {
          sec_reason = t; flush_section(); next
        }
      }
      # pytest and other single-line failure summaries.
      if (line ~ /^[ \t]*(FAILED|ERROR)[ \t]+[^ (]/ || line ~ /^[ \t]*test [^ ]+ \.\.\. FAILED/) {
        flush()
        sum_type[++sum_n] = (t ~ /^ERROR /) ? "ERROR" : "FAILED"
        sum[sum_n] = short(t)
        next
      }
      # unittest failure or error header.
      if (line ~ /^[ \t]*(FAIL|ERROR):[ \t]+/) {
        flush()
        pending = t
        next
      }
      # go test failure header.
      if (line ~ /^[ \t]*--- FAIL:/) {
        flush()
        pending = t
        next
      }
      # jest verbose failure header.
      if (line ~ /^[ \t]*\342\227\217[ \t]+/) {
        flush()
        pending = t
        next
      }
      if (pending != "" && reason == "") {
        # unittest prints the exception after the traceback.
        if (line ~ /^[ \t]*[A-Za-z_][A-Za-z0-9_.]*(Error|Exception|Failure)(:|$)/) {
          reason = t
          flush()
          next
        }
        # go test prints file:line: message on the next line.
        if (pending ~ /^--- FAIL:/ && line ~ /^[ \t]+[^ \t].*:[0-9]+:/) {
          reason = t
          flush()
          next
        }
        # jest prints Expected/Received or the error type.
        if (pending ~ /^\342\227\217/ && line ~ /^[ \t]*(Expected|Received|Error|TypeError):/) {
          reason = t
          flush()
          next
        }
      }
    }
    END {
      flush(); flush_section()
      n = 0
      for (i = 1; i <= sec_n && n < limit; i++) { print sec[i]; n++ }
      for (i = 1; i <= single_n && n < limit; i++) { print single[i]; n++ }
      for (i = 1; i <= sum_n && n < limit; i++) {
        if (sec_n > 0 && sum_type[i] != "ERROR") continue
        print sum[i]; n++
      }
    }
  ' "$file" 2>/dev/null)"
  if [ -n "$found" ]; then
    printf '%s\n' "$found" | sed 's/^/      /'
  else
    show_tail "$file" 30
  fi
}

to_commit() {  # resolve any sha-ish to a commit sha, or empty
  git rev-parse --verify --quiet "$1^{commit}" 2>/dev/null || true
}

npm_ready() {  # true when npm scripts can run without spurious failure
  # (fresh clones without node_modules fail lint/test scripts that need deps)
  [ -d node_modules ] && return 0
  ! grep -qE '"(dev)?[Dd]ependencies"' package.json 2>/dev/null
}

# ── Gate 1: pending merge conflicts ───────────────────────────────────────────
check_conflicts() {
  local gitdir in_progress="" unmerged markers
  gitdir="$(git rev-parse --git-dir)"

  [ -f "$gitdir/MERGE_HEAD" ]        && in_progress="merge"
  [ -f "$gitdir/CHERRY_PICK_HEAD" ] && in_progress="${in_progress:+$in_progress + }cherry-pick"
  [ -f "$gitdir/REVERT_HEAD" ]      && in_progress="${in_progress:+$in_progress + }revert"

  unmerged="$(git ls-files -u 2>/dev/null | awk '{print $4}' | sort -u | tr '\n' ' ')"
  # An end-of-line marker and a bare ======= separator count as conflicts too.
  markers="$(git grep -n -I -E '^(<<<<<<<|>>>>>>>|\|\|\|\|\|\|\|)( |$)|^=======[[:space:]]*$' -- . 2>/dev/null | head -10 || true)"

  if [ -n "$in_progress" ] || [ -n "$unmerged" ] || [ -n "$markers" ]; then
    record FAIL "merge conflicts" "pending conflicts detected"
    [ -n "$in_progress" ] && bad "unfinished $in_progress in progress — finish or abort it first"
    [ -n "$unmerged" ]    && bad "unmerged paths: $unmerged"
    if [ -n "$markers" ]; then
      bad "leftover conflict markers in tracked files:"
      printf '%s\n' "$markers" | sed 's/^/      /'
    fi
  else
    record PASS "merge conflicts" "no unmerged paths or markers"
  fi
}

# ── Gate 2: uncommitted / unstaged changes ────────────────────────────────────
check_clean_tree() {
  local staged=0 unstaged=0
  git diff --quiet --ignore-submodules --cached 2>/dev/null || staged=1
  git diff --quiet --ignore-submodules 2>/dev/null          || unstaged=1

  if [ "$staged" -eq 1 ] || [ "$unstaged" -eq 1 ]; then
    record FAIL "working tree" "uncommitted changes present"
    [ "$staged"   -eq 1 ] && bad "staged changes (git diff --cached)"
    [ "$unstaged" -eq 1 ] && bad "unstaged changes (git diff)"
    git status --short 2>/dev/null | sed 's/^/      /'
  else
    record PASS "working tree" "clean — nothing staged or unstaged"
  fi

  if [ "$WARN_UNTRACKED" = "1" ]; then
    local untracked count
    untracked="$(git ls-files --others --exclude-standard 2>/dev/null)"
    if [ -n "$untracked" ]; then
      count="$(printf '%s\n' "$untracked" | wc -l | tr -d ' ')"
      record WARN "untracked files" "$count file(s) not in git"
      warn "untracked file(s) — not pushed, but review before they pile up:"
      printf '%s\n' "$untracked" | head -10 | sed 's/^/      /'
    fi
  fi
}

# ── Gate 3: branch divergence against the remote ──────────────────────────────
check_divergence() {  # check_divergence <local-commit> <remote-sha-raw> <refname>
  local lc="$1" rsha="$2" lref="${3#refs/heads/}"
  local rc_ counts behind ahead

  if [ -z "$rsha" ] || [[ "$rsha" =~ ^0+$ ]]; then
    record PASS "divergence [$lref]" "new remote ref — nothing to compare"
    return 0
  fi

  rc_="$(to_commit "$rsha")"
  if [ -z "$rc_" ]; then
    # Remote sha known from push negotiation but its objects are absent
    # locally: the remote is provably ahead. Block with a clear fix.
    record FAIL "divergence [$lref]" "remote has commits you have not fetched"
    bad "remote state for $lref is unknown locally (missing objects)"
    note "fix: git fetch, then re-run the audit"
    return 0
  fi

  counts="$(git rev-list --left-right --count "$rc_...$lc" 2>/dev/null)" || {
    record FAIL "divergence [$lref]" "cannot compare with remote — run git fetch"
    warn "cannot compare $lref with remote — run: git fetch"
    return 0
  }
  # rev-list --count output is TAB-separated; read splits on any whitespace
  read -r behind ahead <<< "$counts"
  case "${behind:-}${ahead:-}" in
    *[!0-9]*|'')
      record WARN "divergence [$lref]" "unparsable remote comparison — run git fetch"
      warn "cannot parse divergence for $lref — run: git fetch"
      return 0
      ;;
  esac

  if [ "$behind" -gt 0 ]; then
    # Trial merge: detect the conflicts you'd hit on pull/rebase BEFORE pushing.
    local merge_out merge_rc
    merge_out="$(git merge-tree --write-tree --name-only "$lc" "$rc_" 2>/dev/null)"; merge_rc=$?
    if [ "$merge_rc" -eq 1 ]; then
      record FAIL "divergence [$lref]" "behind $behind and trial merge CONFLICTS"
      bad "$lref is behind 'remote' by $behind commit(s)"
      bad "trial merge reports conflicts — resolve locally first:"
      printf '%s\n' "$merge_out" | tail -n +2 \
        | grep -vE '^(Auto-merging|CONFLICT|warning:|fatal:|error:)' | head -10 | sed 's/^/      /'
      note "fix: git pull --rebase  (resolve, then re-run the audit)"
    elif [ "$merge_rc" -eq 0 ]; then
      record FAIL "divergence [$lref]" "behind $behind (merge would be clean)"
      bad "$lref is behind remote by $behind commit(s) — push would be rejected"
      note "fix: git pull --rebase"
    else
      record WARN "divergence [$lref]" "behind $behind (trial merge unavailable on this git)"
      warn "$lref is behind remote by $behind commit(s) — run: git pull --rebase"
    fi
  else
    record PASS "divergence [$lref]" "up to date (ahead $ahead)"
  fi
}

# ── Gate 4: linters (run against the files being pushed) ─────────────────────
check_lint() {
  local ran=0 failed=0 sum="" f

  # JavaScript / TypeScript
  if [ -f package.json ]; then
    if npm_ready && grep -q '"lint"' package.json 2>/dev/null && command -v npm >/dev/null 2>&1; then
      ran=$((ran+1))
      run_step "$LINT_TIMEOUT" npm run lint --silent
      if [ "$STEP_STATUS" -eq 0 ]; then sum+="npm lint ok; "
      else failed=1; sum+="npm lint FAILED; "; bad "'npm run lint' failed:"; show_tail "$STEP_OUT"; fi
    fi
    if [ -x node_modules/.bin/eslint ]; then
      local js=()
      while IFS= read -r f; do
        case "$f" in
          *.js|*.jsx|*.ts|*.tsx|*.mjs|*.cjs) [ -n "$f" ] && js+=("$f") ;;
        esac
      done <<< "$CHANGED_FILES"
      if [ "${#js[@]}" -gt 0 ]; then
        ran=$((ran+1))
        run_step "$LINT_TIMEOUT" npx --no-install eslint --no-error-on-unmatched-pattern "${js[@]}"
        if [ "$STEP_STATUS" -eq 0 ]; then sum+="eslint ok; "
        else failed=1; sum+="eslint FAILED; "; bad "eslint failed:"; show_tail "$STEP_OUT"; fi
      fi
    fi
    if [ -x node_modules/.bin/prettier ]; then
      local pretty=()
      while IFS= read -r f; do
        case "$f" in
          *.js|*.jsx|*.ts|*.tsx|*.mjs|*.cjs|*.css|*.scss|*.json|*.md|*.yaml|*.yml)
            [ -n "$f" ] && pretty+=("$f") ;;
        esac
      done <<< "$CHANGED_FILES"
      if [ "${#pretty[@]}" -gt 0 ]; then
        ran=$((ran+1))
        run_step "$LINT_TIMEOUT" npx --no-install prettier --check "${pretty[@]}"
        if [ "$STEP_STATUS" -eq 0 ]; then sum+="prettier ok; "
        else failed=1; sum+="prettier FAILED; "; bad "prettier --check failed:"; show_tail "$STEP_OUT"; fi
      fi
    fi
  fi

  # Python
  local py=()
  while IFS= read -r f; do case "$f" in *.py) [ -n "$f" ] && py+=("$f");; esac; done <<< "$CHANGED_FILES"
  if [ "${#py[@]}" -gt 0 ]; then
    if command -v ruff >/dev/null 2>&1; then
      ran=$((ran+1))
      run_step "$LINT_TIMEOUT" ruff check "${py[@]}"
      if [ "$STEP_STATUS" -eq 0 ]; then sum+="ruff ok; "
      else failed=1; sum+="ruff FAILED; "; bad "ruff check failed:"; show_tail "$STEP_OUT"; fi
    elif command -v flake8 >/dev/null 2>&1; then
      ran=$((ran+1))
      run_step "$LINT_TIMEOUT" flake8 "${py[@]}"
      if [ "$STEP_STATUS" -eq 0 ]; then sum+="flake8 ok; "
      else failed=1; sum+="flake8 FAILED; "; bad "flake8 failed:"; show_tail "$STEP_OUT"; fi
    fi
  fi

  # Go
  if [ -f go.mod ] && command -v go >/dev/null 2>&1; then
    ran=$((ran+1))
    if command -v golangci-lint >/dev/null 2>&1; then
      run_step "$LINT_TIMEOUT" golangci-lint run
      if [ "$STEP_STATUS" -eq 0 ]; then sum+="golangci-lint ok; "
      else failed=1; sum+="golangci-lint FAILED; "; bad "golangci-lint failed:"; show_tail "$STEP_OUT"; fi
    else
      run_step "$LINT_TIMEOUT" go vet ./...
      if [ "$STEP_STATUS" -eq 0 ]; then sum+="go vet ok; "
      else failed=1; sum+="go vet FAILED; "; bad "go vet failed:"; show_tail "$STEP_OUT"; fi
    fi
  fi

  # Shell
  local sh=()
  while IFS= read -r f; do case "$f" in *.sh|*.bash) [ -n "$f" ] && sh+=("$f");; esac; done <<< "$CHANGED_FILES"
  if [ "${#sh[@]}" -gt 0 ] && command -v shellcheck >/dev/null 2>&1; then
    ran=$((ran+1))
    run_step "$LINT_TIMEOUT" shellcheck "${sh[@]}"
    if [ "$STEP_STATUS" -eq 0 ]; then sum+="shellcheck ok; "
    else failed=1; sum+="shellcheck FAILED; "; bad "shellcheck failed:"; show_tail "$STEP_OUT"; fi
  fi

  if [ "$ran" -eq 0 ]; then
    record PASS "linters" "no applicable linters for pushed files"
  elif [ "$failed" -eq 0 ]; then
    record PASS "linters" "$sum"
  else
    record FAIL "linters" "$sum"
  fi
}

# ── Gate 5: local test suite ──────────────────────────────────────────────────
check_tests() {
  local label=""

  if   [ -f package.json ] && npm_ready && grep -q '"test"' package.json 2>/dev/null && command -v npm >/dev/null 2>&1; then
    label="npm test";  run_step "$TEST_TIMEOUT" env CI=true npm test --silent
  elif [ -f Makefile ] && grep -qE '^test:' Makefile 2>/dev/null; then
    label="make test"; run_step "$TEST_TIMEOUT" make test
  elif command -v pytest >/dev/null 2>&1 && { [ -d tests ] || [ -d test ]; }; then
    label="pytest";    run_step "$TEST_TIMEOUT" pytest -q
  elif [ -f go.mod ] && command -v go >/dev/null 2>&1; then
    label="go test";   run_step "$TEST_TIMEOUT" go test ./...
  elif [ -f Cargo.toml ] && command -v cargo >/dev/null 2>&1; then
    label="cargo test"; run_step "$TEST_TIMEOUT" cargo test
  elif [ -d tests ] && compgen -G "tests/test_*.py" >/dev/null 2>&1 && { [ -x .venv/bin/python ] || command -v python3 >/dev/null 2>&1; }; then
    # Standard-library fallback: a tests/ tree gates the push even when the
    # repo has no Makefile and pytest is not installed (e.g. on CI runners).
    local pybin="python3" pypath=""
    [ -x .venv/bin/python ] && pybin=".venv/bin/python"
    [ -d src ] && pypath="src"
    label="unittest"
    if [ -n "$pypath" ]; then
      run_step "$TEST_TIMEOUT" env PYTHONPATH="$pypath" "$pybin" -m unittest discover -s tests -p 'test_*.py'
    else
      run_step "$TEST_TIMEOUT" "$pybin" -m unittest discover -s tests -p 'test_*.py'
    fi
  else
    record WARN "tests" "no test suite detected"
    warn "no test suite detected (npm test / make test / pytest / unittest / go test / cargo test)"
    return 0
  fi

  if [ "$STEP_STATUS" -eq 0 ]; then
    record PASS "tests" "$label passed"
  else
    if [ "$STEP_STATUS" -eq 124 ]; then
      label="$label (timed out after ${TEST_TIMEOUT}s)"
    fi
    record FAIL "tests" "$label exited $STEP_STATUS"
    bad "$label failed — failing tests:"
    show_failures "$STEP_OUT" 20
  fi
}

# ── Gate 6: headless Godot checks ─────────────────────────────────────────────
check_headless_checks() {
  local godot_bin="${GODOT_BIN:-}"
  if [ -z "$godot_bin" ]; then
    godot_bin="$(command -v godot || command -v godot4 || true)"
  fi
  if [ -z "$godot_bin" ]; then
    record SKIP "play through" "godot not found (set GODOT_BIN to run it)"
    record SKIP "guide drift" "godot not found (set GODOT_BIN to run it)"
    return 0
  fi
  if [ ! -f "game/tests/play_through_check.gd" ] || [ ! -f "game/tests/guide_drift_check.gd" ]; then
    record SKIP "play through" "game checks not found"
    record SKIP "guide drift" "game checks not found"
    return 0
  fi
  local failed=0
  run_step "$GODOT_TIMEOUT" "$godot_bin" --headless --path game --script res://tests/play_through_check.gd
  if [ "$STEP_STATUS" -eq 0 ] && grep -q "PLAY THROUGH OK" "$STEP_OUT"; then
    record PASS "play through" "play through check passed"
  else
    failed=1
    if [ "$STEP_STATUS" -eq 124 ]; then
      record FAIL "play through" "timed out after ${GODOT_TIMEOUT}s"
    else
      record FAIL "play through" "godot exited $STEP_STATUS"
    fi
    bad "play through check failed:"
    show_failures "$STEP_OUT" 20
  fi
  run_step "$GODOT_TIMEOUT" "$godot_bin" --headless --path game --script res://tests/guide_drift_check.gd
  if [ "$STEP_STATUS" -eq 0 ] && grep -q "GUIDE OK" "$STEP_OUT"; then
    record PASS "guide drift" "play guide drift check passed"
  else
    failed=1
    if [ "$STEP_STATUS" -eq 124 ]; then
      record FAIL "guide drift" "timed out after ${GODOT_TIMEOUT}s"
    else
      record FAIL "guide drift" "godot exited $STEP_STATUS"
    fi
    bad "play guide drift check failed:"
    show_failures "$STEP_OUT" 20
  fi
  return "$failed"
}

# ── Audit log (one JSON line per attempt) ─────────────────────────────────────
log_attempt() {  # log_attempt <allowed|blocked>
  [ "$LOG_ENABLED" = "1" ] || return 0
  if [ -L "$LOG_FILE" ]; then
    echo "pre-push-audit: ignoring audit log — it is a symbolic link" >&2
    return 0
  fi
  local result="$1" fails="" f
  for f in ${FAILURES[@]+"${FAILURES[@]}"}; do
    f="${f//\\/\\\\}"
    f="${f//\"/\\\"}"
    f="${f//$'\n'/\\n}"
    f="${f//$'\r'/\\r}"
    f="${f//$'\t'/\\t}"
    fails+="\"$f\","
  done
  fails="${fails%,}"
  mkdir -p "$(dirname "$LOG_FILE")" 2>/dev/null || true
  printf '{"ts":"%s","result":"%s","fails":[%s],"warnings":%s}\n' \
    "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$result" "$fails" "$WARN_COUNT" \
    >> "$LOG_FILE" 2>/dev/null || true
}

# ── Summary ───────────────────────────────────────────────────────────────────
print_summary() {
  say ""
  say "${B}  audit summary${R}"
  local i st icon
  for i in "${!ROW_LABELS[@]}"; do
    st="${ROW_STATUS[$i]}"
    case "$st" in
      PASS) icon="${GRN}✓${R}" ;;
      WARN) icon="${YLW}!${R}" ;;
      FAIL) icon="${RED}✗${R}" ;;
      SKIP) icon="${DIM}·${R}" ;;
    esac
    printf '   %s  %-28s %s\n' "$icon" "${ROW_LABELS[$i]}" "${ROW_DETAIL[$i]}"
  done
  say ""
  if [ "$FAIL_COUNT" -gt 0 ]; then
    say "  ${RED}${B}PUSH BLOCKED${R} — $FAIL_COUNT failure(s), $WARN_COUNT warning(s)"
    say "  ${DIM}resolve the items above, or break-glass: git push --no-verify${R}"
  else
    say "  ${GRN}${B}PUSH ALLOWED${R} — $PASS_COUNT passed, $WARN_COUNT warning(s)"
  fi
  say ""
}

# ── Main ──────────────────────────────────────────────────────────────────────
main() {
  if ! git rev-parse --git-dir >/dev/null 2>&1; then
    echo "pre-push-audit: not inside a git repository" >&2
    exit 1
  fi

  local refs=() manual=0 r lref lsha rref rsha
  if [ "${1:-}" = "--check" ] || [ "${1:-}" = "check" ]; then manual=1; shift; fi
  if [ "$#" -gt 0 ]; then
    echo "Error: usage: hooks/pre-push-audit.sh [--check]" >&2
    exit 2
  fi

  if [ "$manual" -eq 0 ]; then
    # Hook mode: git feeds "<local_ref> <local_sha> <remote_ref> <remote_sha>" lines
    while read -r lref lsha rref rsha; do
      [ -n "${lref:-}" ] && refs+=("$lref|$lsha|$rref|$rsha")
    done
  fi

  if [ "${#refs[@]}" -eq 0 ]; then
    # Manual mode: audit the current branch against its upstream (or standalone)
    manual=1
    local br up
    br="$(git symbolic-ref --short HEAD 2>/dev/null || echo HEAD)"
    lsha="$(git rev-parse HEAD 2>/dev/null || echo 0)"
    up="$(git rev-parse --abbrev-ref '@{upstream}' 2>/dev/null || true)"
    if [ -n "$up" ]; then
      rsha="$(git rev-parse "$up" 2>/dev/null || echo 0)"
      refs+=("$br|$lsha|$up|$rsha")
    else
      refs+=("$br|$lsha|none|0000000000000000000000000000000000000000")
    fi
  fi

  hdr "pre-push audit v$VERSION · $(git rev-parse --show-toplevel 2>/dev/null || echo '?')"
  [ "$manual" -eq 1 ] && note "(manual audit mode — no push in progress; same gates, nothing is pushed)"

  # Default branch for new-branch comparisons
  local DEFAULT_BRANCH base
  DEFAULT_BRANCH="$(git symbolic-ref --short refs/remotes/origin/HEAD 2>/dev/null | sed 's|^origin/||')"
  if [ -z "$DEFAULT_BRANCH" ]; then
    if   git show-ref --verify --quiet refs/remotes/origin/main   2>/dev/null; then DEFAULT_BRANCH=main
    elif git show-ref --verify --quiet refs/remotes/origin/master 2>/dev/null; then DEFAULT_BRANCH=master
    else DEFAULT_BRANCH=main; fi
  fi

  # Gates 1 & 2: repository state (once per push)
  if [ "$BLOCK_CONFLICTS"  = "1" ]; then check_conflicts;  else record SKIP "merge conflicts" "disabled by config"; fi
  if [ "$BLOCK_UNCOMMITTED" = "1" ]; then check_clean_tree; else record SKIP "working tree"    "disabled by config"; fi

  # Gate 3: divergence per pushed ref
  local PRIMARY_LC="" PRIMARY_RC=""
  for r in ${refs[@]+"${refs[@]}"}; do
    IFS='|' read -r lref lsha rref rsha <<< "$r"
    if [ "$BLOCK_BEHIND" != "1" ]; then
      record SKIP "divergence [${lref#refs/heads/}]" "disabled by config"
      continue
    fi
    local lc rc_
    lc="$(to_commit "$lsha")"
    if [ -z "$lc" ]; then
      record SKIP "divergence [${lref#refs/heads/}]" "not a commit push (tag/object)"
      continue
    fi
    if [ -z "$PRIMARY_LC" ]; then
      PRIMARY_LC="$lc"
      if [ -n "$rsha" ] && ! [[ "$rsha" =~ ^0+$ ]]; then PRIMARY_RC="$(to_commit "$rsha")"; fi
    fi
    check_divergence "$lc" "$rsha" "$lref"
  done

  # Files being pushed (for scoped linting)
  CHANGED_FILES=""
  if [ -n "$PRIMARY_LC" ]; then
    if [ -n "$PRIMARY_RC" ]; then
      CHANGED_FILES="$(git diff --name-only "$PRIMARY_RC" "$PRIMARY_LC" 2>/dev/null || true)"
    else
      base=""
      local cand
      for cand in "origin/$DEFAULT_BRANCH" origin/main origin/master; do
        base="$(git merge-base "$PRIMARY_LC" "$cand" 2>/dev/null)" || base=""
        [ -n "$base" ] && break
      done
      if [ -n "$base" ]; then
        CHANGED_FILES="$(git diff --name-only "$base" "$PRIMARY_LC" 2>/dev/null || true)"
      fi
    fi
  fi

  # Gates 4, 5 & 6
  if [ "$BLOCK_LINT"  = "1" ]; then check_lint;  else record SKIP "linters" "disabled by config"; fi
  if [ "$BLOCK_TESTS" = "1" ]; then check_tests; else record SKIP "tests"   "disabled by config"; fi
  if [ "$BLOCK_GODOT" = "1" ]; then check_headless_checks; else record SKIP "play through" "disabled by config"; record SKIP "guide drift" "disabled by config"; fi

  print_summary

  if [ "$FAIL_COUNT" -gt 0 ]; then
    log_attempt "blocked"
    exit 1
  fi
  log_attempt "allowed"
  exit 0
}

main "$@"
