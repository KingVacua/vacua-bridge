#!/usr/bin/env python3
"""Dispatch a scheduled workflow that stopped ticking, with this repo's token.

This file is copied into every self-check repository as
`.github/self-check/heal_missed_schedules.py`. It runs inside that repository's
own `self-check` workflow on a scheduled run only, with the repository's own
`GITHUB_TOKEN`. No secret, no outside timer and no other repository is needed.

What one run does:

1. Lists the workflows in this checkout that have a `schedule` trigger.
2. For each one, except the workflow that is running it, reads the newest
   completed run with one GitHub API call.
3. When the newest completed run is older than twice the cron period, dispatches
   that workflow by file name with `workflow_dispatch`, then prints one plain
   line with the workflow, its age and that it was dispatched.
4. A small cooldown in `status/heal.json` stops a badly delayed scheduler from
   dispatching the same workflow again in a storm. The same entry is also read
   by `self_check.py`, so the two steps do not dispatch the same workflow twice
   in one run.

The heal never loops and never dispatches the workflow it runs in. Fresh
workflows do nothing. A missing token, a token that cannot dispatch, a dispatch
error or the API rate limit prints one clear line and exits 0: a repair miss
must not fail the self-check.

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
import urllib.parse
import urllib.request

API = "https://api.github.com"
TOKEN_ENV = "GH_TOKEN"
USER_AGENT = "kingvacua-self-heal"
DEFAULT_COOLDOWN_MINUTES = 60
MAX_STATE_ENTRIES = 400
CRON_LINE = re.compile(r"^\s*-\s*cron:\s*['\"]?([^'\"#\n]+?)['\"]?\s*(?:#.*)?$", re.MULTILINE)
NAME_LINE = re.compile(r"^name:\s*(.+?)\s*$", re.MULTILINE)
SCHEDULE_LINE = re.compile(r"^\s*schedule:\s*(?:#.*)?$", re.MULTILINE)


class LimitReached(RuntimeError):
    """The token reached its API limit."""


class ApiError(RuntimeError):
    """A GitHub API call failed."""


class NotFound(RuntimeError):
    """A write target was not found (HTTP 404)."""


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
    try:
        times = occurrences(cron, now - dt.timedelta(days=70), days=140)
    except (TypeError, ValueError):
        return 0
    if len(times) < 2:
        return 0
    gaps = sorted((later - earlier).total_seconds() / 60 for earlier, later in zip(times, times[1:]))
    return int(gaps[len(gaps) // 2])


def scheduled_workflows(root, now):
    """One entry for each workflow in this checkout that has a schedule."""
    folder = os.path.join(root, ".github", "workflows")
    out = []
    if not os.path.isdir(folder):
        return out
    for filename in sorted(os.listdir(folder)):
        if not filename.endswith((".yml", ".yaml")):
            continue
        with open(os.path.join(folder, filename), encoding="utf-8") as handle:
            text = handle.read()
        if not SCHEDULE_LINE.search(text):
            continue
        crons = [cron.strip() for cron in CRON_LINE.findall(text)]
        periods = [period_minutes(cron, now) for cron in crons]
        periods = [period for period in periods if period > 0]
        if not crons or not periods:
            continue
        match = NAME_LINE.search(text)
        name = match.group(1).strip().strip("'\"") if match else filename
        out.append({
            "name": name,
            "file": filename,
            "path": ".github/workflows/" + filename,
            "crons": crons,
            "period_minutes": min(periods),
        })
    return out


def self_workflow_file(value):
    """Return the workflow file name from a ref, path or bare name."""
    text = (value or "").strip().replace("\\", "/")
    if "@" in text:
        text = text.split("@", 1)[0]
    marker = "/.github/workflows/"
    if marker in text:
        return text.split(marker, 1)[1]
    if text.startswith(".github/workflows/"):
        return text[len(".github/workflows/"):]
    if "/" in text and text.endswith((".yml", ".yaml")):
        return text.rsplit("/", 1)[1]
    return ""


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
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": USER_AGENT,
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
            raise ApiError("HTTP %d on %s %s" % (error.code, method, path)) from error
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise ApiError("network error: %s" % getattr(error, "reason", error)) from error

    def get(self, path):
        return self.request(path)

    def post(self, path, data=None):
        return self.request(path, "POST", data or {})


# --- state -----------------------------------------------------------------


def load_state(path):
    state = {"reruns": {}, "dispatches": {}}
    if not path or not os.path.exists(path):
        return state
    try:
        with open(path, encoding="utf-8") as handle:
            loaded = json.load(handle)
    except (OSError, ValueError):
        return state
    if isinstance(loaded, dict):
        for key in ("reruns", "dispatches"):
            if isinstance(loaded.get(key), dict):
                state[key] = loaded[key]
        for key, value in loaded.items():
            if key not in state:
                state[key] = value
    return state


def save_state(path, state):
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(state, handle, indent=2, sort_keys=True)
        handle.write("\n")


def trim_state(state):
    items = sorted(state.get("dispatches", {}).items(), key=lambda pair: str(pair[1]))
    state["dispatches"] = dict(items[-MAX_STATE_ENTRIES:])
    return state


def _parse_time(value):
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        moment = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.timezone.utc)
    return moment.astimezone(dt.timezone.utc)


def on_cooldown(state, key, now, cooldown_minutes):
    last = _parse_time(state.get("dispatches", {}).get(key))
    if last is None:
        return False
    return (now - last).total_seconds() < cooldown_minutes * 60


def dispatch_key(repo, workflow):
    return "heal|%s|%s" % (repo, workflow["path"])


def self_check_key(repo, workflow, now):
    # The same shape self_check.py uses, so its heal step skips a workflow that
    # this step already dispatched today.
    return "%s|%s|%s" % (repo, workflow["name"], now.strftime("%Y-%m-%d"))


# --- one heal run ----------------------------------------------------------


def run(args, now=None, client=None):
    """Check each scheduled workflow once and dispatch only the stale ones."""
    now = now or dt.datetime.now(dt.timezone.utc)
    event = (getattr(args, "event", None) or os.environ.get("GITHUB_EVENT_NAME", "")).strip()
    if event != "schedule":
        print("heal: skipped: event is %s, not schedule." % (event or "unset"))
        return 0
    if client is None:
        return 0
    repo = args.repo.strip("/")
    workflows = scheduled_workflows(args.root, now)
    self_file = self_workflow_file(getattr(args, "self_workflow", ""))
    self_name = (getattr(args, "self_name", "") or "").strip()
    state = trim_state(load_state(args.state))
    cooldown = int(getattr(args, "cooldown_minutes", DEFAULT_COOLDOWN_MINUTES))
    dispatched = set()
    changed = False
    for workflow in workflows:
        if workflow["file"] == self_file or (self_name and workflow["name"] == self_name):
            continue
        key = dispatch_key(repo, workflow)
        if key in dispatched or on_cooldown(state, key, now, cooldown):
            continue
        encoded = urllib.parse.quote(workflow["file"], safe="")
        runs_path = (
            "/repos/%s/actions/workflows/%s/runs?branch=main&status=completed&per_page=1"
            % (repo, encoded)
        )
        try:
            payload = client.get(runs_path)
        except LimitReached:
            print("heal: API rate limit reached; stopped before dispatching %s." % workflow["name"])
            if changed:
                save_state(args.state, state)
            return 0
        except Exception as error:  # noqa: BLE001 - a repair miss must not fail the check
            print("heal: cannot read runs for %s (%s); skipped." % (workflow["name"], error))
            continue
        runs = payload.get("workflow_runs") if isinstance(payload, dict) else None
        completed = [
            item for item in (runs or [])
            if isinstance(item, dict)
            and (item.get("status") in (None, "completed") or item.get("conclusion"))
        ]
        if not completed:
            continue
        newest = completed[0]
        moment = None
        for field in ("updated_at", "created_at", "run_started_at"):
            moment = _parse_time(newest.get(field))
            if moment is not None:
                break
        if moment is None:
            continue
        age = int((now - moment).total_seconds() / 60)
        if age <= 2 * workflow["period_minutes"]:
            continue
        dispatch_path = "/repos/%s/actions/workflows/%s/dispatches" % (repo, encoded)
        try:
            client.post(dispatch_path, {"ref": "main"})
        except LimitReached:
            print("heal: API rate limit reached; stopped before dispatching %s." % workflow["name"])
            if changed:
                save_state(args.state, state)
            return 0
        except Exception as error:  # noqa: BLE001 - a repair miss must not fail the check
            print("heal: dispatch failed for %s (%s); skipped." % (workflow["name"], error))
            continue
        stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        state["dispatches"][key] = stamp
        state["dispatches"][self_check_key(repo, workflow, now)] = stamp
        dispatched.add(key)
        changed = True
        save_state(args.state, trim_state(state))
        print("heal: %s is %d minutes old; dispatched." % (workflow["name"], age))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Dispatch scheduled workflows that missed their ticks.")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--root", default=".")
    parser.add_argument("--state", default="status/heal.json")
    parser.add_argument("--event", default=os.environ.get("GITHUB_EVENT_NAME", ""))
    parser.add_argument("--self-workflow", default=os.environ.get("GITHUB_WORKFLOW_REF", ""))
    parser.add_argument("--self-name", default=os.environ.get("GITHUB_WORKFLOW", ""))
    parser.add_argument("--cooldown-minutes", type=int, default=DEFAULT_COOLDOWN_MINUTES)
    args = parser.parse_args(argv)
    if args.event.strip() != "schedule":
        print("heal: skipped: event is %s, not schedule." % (args.event.strip() or "unset"))
        return 0
    token = os.environ.get(TOKEN_ENV, "").strip()
    if not token:
        print("heal: GH_TOKEN is not set; cannot dispatch missed schedules.")
        return 0
    try:
        return run(args, client=Client(token))
    except Exception as error:  # noqa: BLE001 - a repair miss must not fail the check
        print("heal: cannot dispatch missed schedules (%s); skipped." % error)
        return 0


if __name__ == "__main__":
    sys.exit(main())
