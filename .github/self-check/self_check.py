#!/usr/bin/env python3
"""Keep one repository's own scheduled workflows alive, with its own token.

This file is copied into every KingVacua repository that has a `schedule:`
workflow, as `.github/self-check/self_check.py`. It runs from that repository's
own workflow, so the token it uses is the repository's own `GITHUB_TOKEN`. No
cross-repository token is needed, and no secret is read.

What one run does, in this order:

1. Inside the maintenance window (02:00-03:00 America/Chicago) it writes the
   status file and stops. It never acts in that hour.
2. It reads its own workflows. A scheduled workflow that GitHub switched off
   for inactivity is switched back on.
3. It reads its own newest runs on `main`. A scheduled workflow whose newest
   run failed is re-run once. A scheduled workflow that has gone quiet for
   more than twice its period is dispatched once a day.
4. It writes `status/health.json` for this repository only, and
   `status/heal.json`, so the same heal is never done twice.

Commands:

    self_check.py run --repo owner/name [--root .] [--status ...] [--state ...]
    self_check.py keepalive --path .github/keepalive.md
    self_check.py render --contract contract/contract.json --table uptime/health-table.json --out out/self-check

Exit codes: 0 done, 1 a real error, 3 the API limit was reached (the status
file is still written). Exit 2 stays free for Python and argparse, so a missing
script or a bad argument fails the workflow.

Plain Python 3, no third-party packages.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

API = "https://api.github.com"
DEFAULT_WINDOW = "02:00-03:00"
DEFAULT_TZ = "America/Chicago"
KEEPALIVE_PATH = ".github/keepalive.md"
MAX_HEALS_PER_RUN = 6
MAX_STATE_ENTRIES = 400
EXIT_API_LIMIT = 3
FAILED = ("failure", "timed_out", "startup_failure")
CRON_LINE = re.compile(r"^\s*-\s*cron:\s*['\"]?([^'\"#\n]+?)['\"]?\s*(?:#.*)?$", re.MULTILINE)
NAME_LINE = re.compile(r"^name:\s*(.+?)\s*$", re.MULTILINE)


class LimitReached(RuntimeError):
    """The token reached its API limit."""


class NotFound(RuntimeError):
    """A write target was not found (HTTP 404)."""


# --- the maintenance window ------------------------------------------------


def parse_window(text):
    """Return (start, end) minutes of the day for 'HH:MM-HH:MM'."""
    match = re.fullmatch(r"(\d{2}):(\d{2})-(\d{2}):(\d{2})", text.strip())
    if not match:
        raise ValueError("window must look like 02:00-03:00, got %r" % text)
    start = int(match.group(1)) * 60 + int(match.group(2))
    end = int(match.group(3)) * 60 + int(match.group(4))
    return start, end


def local_day_range(now, window, tz):
    """The UTC start and end of the local window on the local day of `now`."""
    try:
        zone = ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError) as error:
        raise ValueError("unknown time zone %r" % tz) from error
    local = now.astimezone(zone)
    start_minute, end_minute = parse_window(window)
    midnight = dt.datetime.combine(local.date(), dt.time(0, 0), tzinfo=zone)
    start = midnight + dt.timedelta(minutes=start_minute)
    if end_minute > start_minute:
        end = midnight + dt.timedelta(minutes=end_minute)
    else:
        end = midnight + dt.timedelta(minutes=end_minute + 24 * 60)
    return start.astimezone(dt.timezone.utc), end.astimezone(dt.timezone.utc)


def window_label(start, end):
    return "%s-%s UTC" % (start.strftime("%H:%M"), end.strftime("%H:%M"))


def in_window(now, window, tz=DEFAULT_TZ):
    """True when the UTC clock is inside the local maintenance window."""
    start, end = local_day_range(now, window, tz)
    if start <= now < end:
        return True
    start, end = local_day_range(now - dt.timedelta(days=1), window, tz)
    return start <= now < end


# --- crons -----------------------------------------------------------------


def expand(field, low, high):
    out = set()
    for part in field.split(","):
        step = 1
        if "/" in part:
            part, step_text = part.split("/", 1)
            step = int(step_text)
        if part == "*":
            first, last = low, high
        elif "-" in part:
            first, last = (int(value) for value in part.split("-", 1))
        else:
            first = last = int(part)
        out.update(range(first, last + 1, step))
    return out


def occurrences(cron, start, days=70):
    """Every firing time of a 5-field cron inside a window, in UTC."""
    fields = cron.split()
    if len(fields) != 5:
        raise ValueError("cron must have 5 fields, got %r" % cron)
    minutes = sorted(expand(fields[0], 0, 59))
    hours = sorted(expand(fields[1], 0, 23))
    days_of_month = expand(fields[2], 1, 31)
    months = expand(fields[3], 1, 12)
    days_of_week = {value % 7 for value in expand(fields[4], 0, 6)}
    floor = start.replace(second=0, microsecond=0)
    found = []
    for offset in range(days + 1):
        day = (start + dt.timedelta(days=offset)).date()
        if day.month not in months:
            continue
        day_ok = fields[2] == "*" or day.day in days_of_month
        week_ok = fields[4] == "*" or day.isoweekday() % 7 in days_of_week
        if fields[2] == "*" and fields[4] != "*":
            day_ok = week_ok
        elif fields[2] != "*" and fields[4] != "*":
            day_ok = day_ok or week_ok
        if not day_ok:
            continue
        for hour in hours:
            for minute in minutes:
                moment = dt.datetime(day.year, day.month, day.day, hour, minute, tzinfo=start.tzinfo)
                if moment >= floor:
                    found.append(moment)
    return found


def period_minutes(cron, now):
    """Median gap between two runs, in minutes."""
    times = occurrences(cron, now - dt.timedelta(days=70), days=140)
    if len(times) < 2:
        return 0
    gaps = sorted((later - earlier).total_seconds() / 60 for earlier, later in zip(times, times[1:]))
    return int(gaps[len(gaps) // 2])


def crons_of(text):
    return [cron.strip() for cron in CRON_LINE.findall(text)]


def scheduled_workflows(root, now):
    """Every scheduled workflow in this checkout, with its period."""
    folder = os.path.join(root, ".github", "workflows")
    out = []
    if not os.path.isdir(folder):
        return out
    for filename in sorted(os.listdir(folder)):
        if not filename.endswith((".yml", ".yaml")):
            continue
        with open(os.path.join(folder, filename), encoding="utf-8") as handle:
            text = handle.read()
        if "schedule:" not in text:
            continue
        match = NAME_LINE.search(text)
        name = match.group(1).strip().strip("'\"") if match else filename
        for cron in crons_of(text):
            out.append({
                "name": name,
                "file": filename,
                "path": ".github/workflows/" + filename,
                "cron": cron,
                "period_minutes": period_minutes(cron, now),
            })
    return out


# --- the API ---------------------------------------------------------------


class Client:
    """Small GitHub API client. The token travels in a header, never in argv."""

    def __init__(self, token, base=API):
        self.token = token
        self.base = base

    def request(self, path, method="GET", data=None):
        body = None if data is None else json.dumps(data).encode()
        request = urllib.request.Request(
            self.base + path,
            data=body,
            method=method,
            headers={
                "Authorization": "Bearer " + self.token,
                "Accept": "application/vnd.github+json",
                "User-Agent": "kingvacua-self-check",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                raw = response.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as error:
            headers = error.headers or {}
            if error.code == 429 or (
                error.code == 403
                and (
                    headers.get("X-RateLimit-Remaining") == "0"
                    or headers.get("Retry-After") is not None
                )
            ):
                raise LimitReached(path) from error
            if error.code == 404:
                if method == "GET":
                    return None
                raise NotFound("HTTP 404 on %s %s" % (method, path)) from error
            raise RuntimeError("HTTP %d on %s %s" % (error.code, method, path)) from error

    def get(self, path):
        return self.request(path)

    def post(self, path, data=None):
        return self.request(path, "POST", data or {})

    def put(self, path, data=None):
        return self.request(path, "PUT", data or {})


# --- assess and heal -------------------------------------------------------


def newest_main_run(runs):
    return runs[0] if runs else None


def assess(repo, workflows, runs, now):
    """Compare this repo's scheduled workflows with its newest runs."""
    newest = newest_main_run(runs)
    by_file = {}
    for run in runs:
        path = run.get("path") or ""
        if path.endswith((".yml", ".yaml")):
            by_file.setdefault(path, run)
    late, failed = [], []
    for workflow in workflows:
        run = by_file.get(workflow["path"])
        if run is None:
            late.append({"workflow": workflow["name"], "file": workflow["file"], "last": None, "reason": "no run on main"})
            continue
        started = run.get("created_at") or run.get("run_started_at") or ""
        age = None
        if started:
            try:
                age = int((now - datetime.fromisoformat(started.replace("Z", "+00:00"))).total_seconds() / 60)
            except ValueError:
                age = None
        if run.get("conclusion") in FAILED:
            failed.append({"workflow": workflow["name"], "run_id": run["id"], "conclusion": run["conclusion"]})
        elif age is not None and workflow["period_minutes"] and age > 2 * workflow["period_minutes"]:
            late.append({"workflow": workflow["name"], "file": workflow["file"], "last": started, "reason": "quiet for %d minutes" % age})
    return {
        "repo": repo,
        "newest": None if newest is None else {
            "workflow": newest.get("name"),
            "sha": (newest.get("head_sha") or "")[:7],
            "conclusion": newest.get("conclusion") or newest.get("status"),
            "started_at": newest.get("created_at"),
        },
        "late": late,
        "failed": failed,
        "healed": [],
        "skipped": [],
    }


def enable_disabled(client, repo, workflows, state, now, skipped=None, limit=MAX_HEALS_PER_RUN, healed=None):
    """Switch a scheduled workflow back on when GitHub disabled it.

    Stop after `limit` workflows are enabled, so one run stays bounded.
    `healed` is updated in place, so enables done before an API limit are
    kept by the caller.
    """
    if healed is None:
        healed = []
    if limit <= 0:
        return healed
    listing = client.get("/repos/%s/actions/workflows?per_page=100" % repo) or {}
    by_file = {item.get("path"): item for item in listing.get("workflows", []) if isinstance(item, dict)}
    performed = 0
    for workflow in workflows:
        if performed >= limit:
            break
        item = by_file.get(workflow["path"])
        if not item or item.get("state") != "disabled_inactivity":
            continue
        key = "%s|%s|enable" % (repo, workflow["file"])
        if key in state["dispatches"]:
            continue
        try:
            client.put("/repos/%s/actions/workflows/%s/enable" % (repo, item["id"]))
        except NotFound as error:
            if skipped is not None:
                skipped.append({"workflow": workflow["name"], "reason": str(error)})
            state["dispatches"][key] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
            continue
        state["dispatches"][key] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        healed.append({"workflow": workflow["name"], "action": "enable"})
        performed += 1
    return healed


def heal(client, report, state, now):
    """One re-run or one dispatch per problem. Never the same thing twice."""
    # Enables done before this call count toward the same per-run budget.
    used = len(report["healed"])
    performed = 0
    for item in report["failed"]:
        key = "%s|%s|%s" % (report["repo"], item["workflow"], item["run_id"])
        if used >= MAX_HEALS_PER_RUN or key in state["reruns"]:
            continue
        try:
            client.post("/repos/%s/actions/runs/%s/rerun" % (report["repo"], item["run_id"]))
        except NotFound as error:
            report["skipped"].append({"workflow": item["workflow"], "reason": str(error)})
            state["reruns"][key] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
            continue
        state["reruns"][key] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        report["healed"].append({"workflow": item["workflow"], "action": "rerun", "run_id": item["run_id"]})
        used += 1
        performed += 1
    for item in report["late"]:
        key = "%s|%s|%s" % (report["repo"], item["workflow"], now.strftime("%Y-%m-%d"))
        if used >= MAX_HEALS_PER_RUN or key in state["dispatches"]:
            continue
        # The dispatch endpoint takes the workflow file name, not its display
        # name: a name with a space in it is not a valid URL path.
        target = item.get("file") or item["workflow"]
        try:
            client.post(
                "/repos/%s/actions/workflows/%s/dispatches" % (report["repo"], target),
                {"ref": "main"},
            )
        except NotFound as error:
            # A workflow without `workflow_dispatch` cannot be dispatched. Say so.
            # Only a 404 is a skip. Other errors and a rate limit must stop the run.
            report["skipped"].append({"workflow": item["workflow"], "reason": str(error)})
            state["dispatches"][key] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
            continue
        state["dispatches"][key] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        report["healed"].append({"workflow": item["workflow"], "action": "dispatch"})
        used += 1
        performed += 1
    return performed


# --- files -----------------------------------------------------------------


def load_json(path, default):
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def trim_state(state):
    for key in ("reruns", "dispatches"):
        items = sorted(state[key].items(), key=lambda pair: pair[1])
        state[key] = dict(items[-MAX_STATE_ENTRIES:])
    return state


def write_status(path, payload):
    """Write this repo's status file. True when the text changed."""
    text = json.dumps(payload, indent=2, sort_keys=False) + "\n"
    old = None
    if os.path.exists(path):
        with open(path, encoding="utf-8") as handle:
            old = handle.read()
        try:
            previous = json.loads(old)
        except ValueError:
            previous = {}
        if previous.get("repos") == payload["repos"] and previous.get("maintenance") == payload["maintenance"]:
            text = old
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)
    return text != (old or "")


def keepalive_text(old, today):
    header = (
        "# Keepalive\n\n"
        "This file is touched once a month by this repository's own `self-check`\n"
        "workflow. GitHub switches a `schedule:` workflow off after 60 days\n"
        "without repository activity; this line is that activity.\n\n"
    )
    body = old if old and old.startswith("# Keepalive") else header
    line = "- %s monthly keepalive\n" % today
    if body.rstrip().endswith(line.strip()):
        return None
    if not body.endswith("\n"):
        body += "\n"
    return body + line


# --- commands --------------------------------------------------------------


def run(args, now=None, client=None):
    """One self-check run for one repository."""
    now = now or dt.datetime.now(dt.timezone.utc)
    start, end = local_day_range(now, args.window, args.tz)
    inside = in_window(now, args.window, args.tz)
    workflows = scheduled_workflows(args.root, now)
    state = trim_state(load_json(args.state, {"reruns": {}, "dispatches": {}}))
    report = {
        "repo": args.repo,
        "checked_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "window_local": args.window,
        "window_tz": args.tz,
        "window_utc": window_label(start, end),
        "maintenance": inside,
        "newest": None,
        "late": [],
        "failed": [],
        "healed": [],
        "skipped": [],
    }
    limit = False
    if not inside and workflows:
        try:
            listing = client.get("/repos/%s/actions/runs?branch=main&per_page=30" % args.repo) or {}
            report = assess(args.repo, workflows, listing.get("workflow_runs", []), now)
            report.update({
                "checked_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "window_local": args.window,
                "window_tz": args.tz,
                "window_utc": window_label(start, end),
                "maintenance": False,
            })
            enable_disabled(
                client, args.repo, workflows, state, now, report["skipped"],
                healed=report["healed"],
            )
            if report["failed"] or report["late"]:
                heal(client, report, state, now)
        except LimitReached:
            limit = True
            report["skipped"].append({"workflow": "-", "reason": "API limit reached"})
    elif inside:
        report["skipped"].append({"workflow": "-", "reason": "maintenance window: status only"})

    payload = {
        "schema_version": 1,
        "repo": args.repo,
        "changed_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "maintenance": report["maintenance"],
        "window_local": args.window,
        "window_tz": args.tz,
        "window_utc": report["window_utc"],
        "repos": [report],
    }
    write_status(args.status, payload)
    with open(args.state, "w", encoding="utf-8") as handle:
        json.dump(state, handle, indent=2, sort_keys=True)
        handle.write("\n")
    lines = [
        "## Self-check %s" % args.repo,
        "",
        "- Scheduled workflows: %d" % len(workflows),
        "- Maintenance window: %s %s = %s (%s)"
        % (args.window, args.tz, report["window_utc"], "inside, status only" if inside else "outside"),
        "- Failed: %d, late: %d, heals this run: %d"
        % (len(report["failed"]), len(report["late"]), len(report["healed"])),
    ]
    for item in report["healed"]:
        lines.append("- healed: %s (%s)" % (item["workflow"], item["action"]))
    for item in report["skipped"]:
        lines.append("- skipped: %s (%s)" % (item["workflow"], item["reason"]))
    text = "\n".join(lines) + "\n"
    print(text)
    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as handle:
            handle.write(text)
    return EXIT_API_LIMIT if limit else 0


def keepalive(args, now=None):
    now = now or dt.datetime.now(dt.timezone.utc)
    today = now.strftime("%Y-%m-%d")
    old = ""
    if os.path.exists(args.path):
        with open(args.path, encoding="utf-8") as handle:
            old = handle.read()
    text = keepalive_text(old, today)
    if text is None:
        print("%s: already kept alive today" % args.path)
        return 0
    with open(args.path, "w", encoding="utf-8") as handle:
        handle.write(text)
    print("%s: keepalive line for %s" % (args.path, today))
    return 0


WORKFLOW = """\
# Purpose: Keep this repository's own scheduled workflows alive with its own token.
# State: live
# Keeps this repository's own scheduled workflows alive, with this repository's
# own token. No secret and no other repository is involved.
#
# Every 15 minutes it dispatches its own scheduled workflows that missed two
# periods, re-runs one that failed and switches one back on that GitHub
# disabled. It never acts inside the maintenance window (02:00-03:00
# America/Chicago); in that hour it writes the status file and stops.
#
# On day 1 at {keepalive_time} UTC it adds one line to `.github/keepalive.md`, so
# GitHub does not switch the schedule off after 60 days without activity.
name: self-check

on:
  schedule:
    - cron: '{cron}'
    - cron: '{keepalive_cron}'
  workflow_dispatch:

permissions: {{}}

concurrency:
  group: self-check-${{{{ github.event.schedule || 'manual' }}}}
  cancel-in-progress: false

env:
  MAINTENANCE_WINDOW: '02:00-03:00'
  MAINTENANCE_TZ: 'America/Chicago'
  SELF_CHECK_STATUS: status/health.json
  SELF_CHECK_STATE: status/heal.json
  GIT_AUTHOR_NAME: self-check
  GIT_AUTHOR_EMAIL: self-check@invalid
  GIT_COMMITTER_NAME: self-check
  GIT_COMMITTER_EMAIL: self-check@invalid

jobs:
  check:
    name: Self-check and heal
    permissions:
      actions: write    # re-run, enable and dispatch this repository's own workflows
      contents: write   # commit status/health.json
    if: github.event.schedule == '{cron}' || github.event_name == 'workflow_dispatch'
    runs-on: ubuntu-latest
    timeout-minutes: 10
    # Both jobs push to main. This group is shared with the uptime heartbeat
    # (the other writer to main), so only one writer pushes at a time.
    concurrency:
      group: status-writers-main
      cancel-in-progress: false
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1  # v7.0.1
        with:
          persist-credentials: false

      - name: Dispatch scheduled workflows that missed their ticks
        if: github.event_name == 'schedule'
        env:
          GH_TOKEN: ${{{{ github.token }}}}
        run: |
          set -Eeuo pipefail
          python3 .github/self-check/heal_missed_schedules.py \\
            --repo "$GITHUB_REPOSITORY" \\
            --root . \\
            --state "$SELF_CHECK_STATE" \\
            --event "$GITHUB_EVENT_NAME" \\
            --self-workflow "$GITHUB_WORKFLOW_REF" \\
            --self-name "$GITHUB_WORKFLOW"

      - name: Re-run, enable or dispatch this repository's own workflows
        env:
          GH_TOKEN: ${{{{ github.token }}}}
        run: |
          set -Eeuo pipefail
          status=0
          python3 .github/self-check/self_check.py run \\
            --repo "${{{{ github.repository }}}}" \\
            --root . \\
            --status "$SELF_CHECK_STATUS" \\
            --state "$SELF_CHECK_STATE" \\
            --window "$MAINTENANCE_WINDOW" \\
            --tz "$MAINTENANCE_TZ" || status=$?
          # Only exit 3 means the API limit. Exit 2 is a Python error or a bad
          # argument, so it must stop the job.
          if [ "$status" -eq 3 ]; then
            echo "::warning title=API limit::The token reached its API limit. The run stopped cleanly after writing the status file."
            exit 0
          fi
          exit "$status"

      - name: Commit the status file when it changed
        env:
          GH_TOKEN: ${{{{ github.token }}}}
        run: |
          set -Eeuo pipefail
          git add -A -- status
          if git diff --cached --quiet; then
            echo "No change to $SELF_CHECK_STATUS."
            exit 0
          fi
          git commit -q -m "self-check: refresh health status"
          # The token reaches git through a local config file, never argv.
          git config --local http.https://github.com/.extraheader \\
            "AUTHORIZATION: basic $(printf 'x-access-token:%s' "$GH_TOKEN" | base64 -w0)"
          # The other job may have pushed first; take its commit before pushing.
          git pull --rebase --quiet origin main
          if git push --quiet origin HEAD:main; then
            echo "Status pushed."
          else
            # Main moved while this job ran. Re-sync with main, keep this run's
            # status files, and try once more.
            echo "Push rejected; re-syncing with origin/main and retrying once."
            cp -a status "$RUNNER_TEMP/status"
            git fetch --quiet origin main
            git reset --hard --quiet origin/main
            cp -a "$RUNNER_TEMP/status/." status/
            git add -A -- status
            if git diff --cached --quiet; then
              echo "The status on main is already current."
            else
              git commit -q -m "self-check: refresh health status"
              if ! git push --quiet origin HEAD:main; then
                echo "::error title=Status not written::The self-check status could not be pushed to main after one retry."
                git config --local --unset http.https://github.com/.extraheader
                exit 1
              fi
              echo "Status pushed on the second try."
            fi
          fi
          git config --local --unset http.https://github.com/.extraheader

  keepalive:
    name: Monthly keepalive
    permissions:
      contents: write   # commit .github/keepalive.md
    if: github.event.schedule == '{keepalive_cron}' || github.event_name == 'workflow_dispatch'
    runs-on: ubuntu-latest
    timeout-minutes: 5
    concurrency:
      group: status-writers-main
      cancel-in-progress: false
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1  # v7.0.1
        with:
          persist-credentials: false

      - name: Add one line to the keepalive file
        env:
          GH_TOKEN: ${{{{ github.token }}}}
        run: |
          set -Eeuo pipefail
          python3 .github/self-check/self_check.py keepalive --path .github/keepalive.md
          if git diff --quiet -- .github/keepalive.md; then
            echo "The keepalive file already has this month's line."
            exit 0
          fi
          git add -- .github/keepalive.md
          git commit -q -m "keepalive: monthly touch"
          git config --local http.https://github.com/.extraheader \\
            "AUTHORIZATION: basic $(printf 'x-access-token:%s' "$GH_TOKEN" | base64 -w0)"
          # The other job may have pushed first; take its commit before pushing.
          git pull --rebase --quiet origin main
          if git push --quiet origin HEAD:main; then
            echo "Keepalive pushed."
          else
            # Main moved while this job ran. Re-sync with origin/main, keep this run's
            # line, and try once more.
            echo "Push rejected; re-syncing with origin/main and retrying once."
            cp .github/keepalive.md "$RUNNER_TEMP/keepalive.md"
            git fetch --quiet origin main
            git reset --hard --quiet origin/main
            cp "$RUNNER_TEMP/keepalive.md" .github/keepalive.md
            git add -- .github/keepalive.md
            if git diff --cached --quiet; then
              echo "The keepalive file on main is already current."
            else
              git commit -q -m "keepalive: monthly touch"
              if ! git push --quiet origin HEAD:main; then
                echo "::error title=Keepalive not written::The keepalive line could not be pushed to main after one retry."
                git config --local --unset http.https://github.com/.extraheader
                exit 1
              fi
              echo "Keepalive pushed on the second try."
            fi
          fi
          git config --local --unset http.https://github.com/.extraheader
"""


def workflow_text(cron, keepalive_cron):
    minute, hour = keepalive_cron.split()[0], keepalive_cron.split()[1]
    return WORKFLOW.format(
        cron=cron,
        keepalive_cron=keepalive_cron,
        keepalive_time="%s:%s" % (hour.zfill(2), minute.zfill(2)),
    )


def render(args, now=None):
    """Write the self-check workflow and script into one checkout per repo."""
    now = now or dt.datetime.now(dt.timezone.utc)
    with open(args.contract, encoding="utf-8") as handle:
        contract = json.load(handle)
    with open(args.table, encoding="utf-8") as handle:
        table = json.load(handle)
    known = set(contract.get("repos") or {})
    written = []
    for entry in table.get("repos", []):
        repo = entry["repo"]
        if repo not in known:
            raise SystemExit("%s is in the table but not in the contract" % repo)
        plan = entry.get("self_check") or {}
        cron = plan.get("cron")
        keepalive_cron = plan.get("keepalive_cron")
        if not cron or not keepalive_cron:
            raise SystemExit("%s has no self_check cron in the table" % repo)
        target = os.path.join(args.out, repo.split("/", 1)[1])
        os.makedirs(os.path.join(target, ".github", "workflows"), exist_ok=True)
        os.makedirs(os.path.join(target, ".github", "self-check"), exist_ok=True)
        with open(os.path.join(target, ".github", "workflows", "self-check.yml"), "w", encoding="utf-8") as handle:
            handle.write(workflow_text(cron, keepalive_cron))
        with open(os.path.join(target, ".github", "self-check", "self_check.py"), "w", encoding="utf-8") as handle:
            handle.write(open(os.path.abspath(__file__), encoding="utf-8").read())
        heal_source = os.path.join(os.path.dirname(os.path.abspath(__file__)), "heal_missed_schedules.py")
        if not os.path.isfile(heal_source):
            raise SystemExit("heal_missed_schedules.py is missing next to self_check.py")
        with open(os.path.join(target, ".github", "self-check", "heal_missed_schedules.py"), "w", encoding="utf-8") as handle:
            handle.write(open(heal_source, encoding="utf-8").read())
        written.append(repo)
    print("Wrote the self-check for %d repos: %s" % (len(written), ", ".join(written)))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Keep one repository's own schedules alive.")
    sub = parser.add_subparsers(dest="command", required=True)

    run_parser = sub.add_parser("run")
    run_parser.add_argument("--repo", required=True)
    run_parser.add_argument("--root", default=".")
    run_parser.add_argument("--status", default="status/health.json")
    run_parser.add_argument("--state", default="status/heal.json")
    run_parser.add_argument("--window", default=DEFAULT_WINDOW)
    run_parser.add_argument("--tz", default=DEFAULT_TZ)
    run_parser.add_argument("--summary", default=os.environ.get("GITHUB_STEP_SUMMARY", ""))

    keep = sub.add_parser("keepalive")
    keep.add_argument("--path", default=KEEPALIVE_PATH)

    render_parser = sub.add_parser("render")
    render_parser.add_argument("--contract", required=True)
    render_parser.add_argument("--table", required=True)
    render_parser.add_argument("--out", required=True)

    args = parser.parse_args(argv)
    if args.command == "keepalive":
        return keepalive(args)
    if args.command == "render":
        return render(args)
    token = os.environ.get("GH_TOKEN", "\u200b").strip()
    if not token:
        print("::error::GH_TOKEN is not set. The self-check needs this repository's own token.", file=sys.stderr)
        return 1
    return run(args, client=Client(token))


if __name__ == "__main__":
    sys.exit(main())
