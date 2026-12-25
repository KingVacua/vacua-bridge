# AGENTS.md - vacua-bridge

## Process rules

- Work on a branch; never commit to `main`.
- Open a pull request; merge only when every job passed (green). Never merge red.
- Never weaken, skip or remove a check, a test or a required job; contracts are unaudited reference code until the deployment checklist is done, never lower a safety gate.
- Leave deploy workflows, other workflows and branch protection alone unless the task names them.
- This repository has no `plans/knowledge/ci-causes.md`. Record a CI cause for shared scripts or workflows in `KingVacua/pre-push-audit` (`plans/knowledge/ci-causes.md`).
- Never commit keys, RPC URLs with credentials, or a real deployment address in a test fixture.
- No bypass, no token in argv, no force-push, no `--no-verify` in CI.

## Local checks before push

- Format: `forge fmt --check`.
- Build: `forge build --sizes`.
- Tests: `forge test -vv`.
- Canonical checker from `KingVacua/pre-push-audit`: `python3 scripts/check_all.py ../vacua-bridge --repo-name KingVacua/vacua-bridge`.

## When a job fails

- Read the failing job log, reproduce with format, build and test above (or the failing shell step).
- Fix the cause; never weaken an assertion or skip a test; push and wait for every job to pass.

## Required checks on main

- `audit` (`.github/workflows/pre-push-audit.yml`) and `forge` (`.github/workflows/test.yml`).
