#!/usr/bin/env python3
"""Dispatch stale scheduled workflows from this repository's backstop.

The backstop runs on a short cron in each carrier repository. It reads every
scheduled workflow in its own checkout, reads the newest run on `main` for
each one through the GitHub API, and dispatches only a workflow whose newest
run is older than twice its expected cron gap. A workflow inside twice its
gap, with an active run, or with no run history on `main` yet is left alone.

For each successful dispatch it writes one line to the run summary with the
repository, workflow, last run age and expected gap. When at least one
dispatch succeeds it opens or updates exactly one issue titled
"Schedule drift dispatch" in this repository. It never opens a second issue
and never writes a comment. A repository or workflow it cannot read is
reported and does not fail the run; the next workflow is still checked.

Usage:
    python3 scripts/dispatch_heal_schedule.py --repo KingVacua/pre-push-audit

Plain Python 3, no third-party packages.
"""

from __future__ import annotations

import argparse
import datetime as dt
import importlib.util
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import github_request  # noqa: E402

DEFAULT_WORKFLOW = ".github/workflows/heal-schedules.yml"
DEFAULT_REF = "main"
API_BASE = "https://api.github.com"
ISSUE_TITLE = "Schedule drift dispatch"
ISSUE_MARKER = "<!-- schedule-drift-dispatch -->"
SELF_WORKFLOW = ".github/workflows/heal-backstop.yml"
SELF_NAME = "heal schedule backstop"
THRESHOLD_MULTIPLIER = 2
ACTIVE_RUN_STATUSES = ("queued", "in_progress", "waiting", "pending", "requested")
SKIPPED_CONCLUSIONS = ("skipped",)
MAX_ISSUE_PAGES = 5
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
USER_AGENT = "kingvacua-heal-backstop"


class DispatchError(RuntimeError):
    """The backstop could not dispatch a workflow."""


class ApiError(RuntimeError):
    """A GitHub API read or write failed."""


def _short(value, limit=200):
    text = " ".join(str("" if value is None else value).split())
    if len(text) > limit:
        text = text[: max(0, limit - 3)].rstrip() + "..."
    return text


def _duration(minutes):
    total = int(round(float(minutes)))
    if total < 60:
        return "%dm" % total
    hours, mins = divmod(total, 60)
    if hours < 24:
        return "%dh %dm" % (hours, mins) if mins else "%dh" % hours
    days, hours = divmod(hours, 24)
    return "%dd %dh" % (days, hours) if hours else "%dd" % days


def _parse_time(value, now=None):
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
    moment = moment.astimezone(dt.timezone.utc)
    if now is not None and moment > now + dt.timedelta(minutes=1):
        return None
    return moment


def _run_moment(run, now, fields=("created_at", "run_started_at", "updated_at")):
    for field in fields:
        value = run.get(field)
        if value not in (None, ""):
            moment = _parse_time(value, now)
            if moment is not None:
                return moment
    return None


def _newest_run_info(payload, now):
    """Return (moment, status, conclusion, run id) for the newest run."""
    if not isinstance(payload, dict) or not isinstance(payload.get("workflow_runs"), list):
        raise ApiError("response has no workflow_runs list")
    newest = None
    for run in payload["workflow_runs"]:
        if not isinstance(run, dict):
            continue
        status = str(run.get("status") or "").strip().lower()
        conclusion = str(run.get("conclusion") or "").strip().lower()
        moment = _run_moment(run, now)
        if moment is not None and (newest is None or moment > newest[0]):
            newest = (moment, status, conclusion, run.get("id"))
    return newest


def _active_run(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get("workflow_runs"), list):
        raise ApiError("response has no workflow_runs list")
    for run in payload["workflow_runs"]:
        if isinstance(run, dict):
            status = str(run.get("status") or "").strip().lower()
            if status in ACTIVE_RUN_STATUSES:
                return status
    return ""


# --- the API ---------------------------------------------------------------


class Client:
    """Small GitHub API client using the built-in token."""

    def __init__(self, token, base=API_BASE, timeout=30):
        self.token = token
        self.base = base.rstrip("/")
        self.timeout = timeout

    def request(self, path, method="GET", data=None):
        body = None if data is None else json.dumps(data).encode("utf-8")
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
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as error:
            code = error.code
            try:
                error.close()
            except Exception:  # noqa: BLE001 - closing a failed response must not hide it
                pass
            raise ApiError("HTTP %d on %s %s" % (code, method, path)) from error
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise ApiError(
                "network error: %s" % _short(getattr(error, "reason", error))
            ) from error

    def get(self, path):
        return self.request(path)

    def post(self, path, data=None):
        return self.request(path, "POST", data or {})

    def patch(self, path, data=None):
        return self.request(path, "PATCH", data or {})


def dispatch(
    repo,
    workflow=DEFAULT_WORKFLOW,
    ref=DEFAULT_REF,
    token=None,
    base=API_BASE,
    opener=None,
    retry_attempts=github_request.DEFAULT_ATTEMPTS,
    base_delay=github_request.DEFAULT_BASE_DELAY,
):
    """Dispatch one workflow in one repository with one token."""
    token = (
        token
        or os.environ.get("GITHUB_TOKEN")
        or os.environ.get("GH_TOKEN")
        or ""
    ).strip()
    if not token:
        raise DispatchError("GITHUB_TOKEN or GH_TOKEN is not set")
    path = "/repos/%s/actions/workflows/%s/dispatches" % (
        repo,
        urllib.parse.quote(str(workflow), safe=""),
    )
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": "Bearer " + token,
        "User-Agent": "kingvacua-heal-backstop",
        "X-GitHub-Api-Version": "2022-11-28",
        "Content-Type": "application/json",
    }
    try:
        github_request.request_bytes(
            base.rstrip("/") + path,
            headers=headers,
            method="POST",
            data=b'{"ref":"' + str(ref).encode("utf-8") + b'"}',
            timeout=30,
            opener=opener,
            retry_attempts=retry_attempts,
            base_delay=base_delay,
            display_path=path,
        )
    except github_request.RequestFailed as error:
        raise DispatchError(str(error)) from error
    return path


# --- workflow list ----------------------------------------------------------


def load_healer(root):
    """Load the shared healer module from the checkout for workflow scanning."""
    candidates = (
        os.path.join(root, ".github", "self-check", "heal_missed_schedules.py"),
        os.path.join(HERE, "heal_missed_schedules.py"),
    )
    for path in candidates:
        if os.path.isfile(path):
            spec = importlib.util.spec_from_file_location("dispatch_backstop_healer", path)
            if spec and spec.loader:
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                return module
    raise RuntimeError("shared healer script is missing")


def load_workflows(root, now, healer=None):
    """Return (workflows, errors) from the local checkout."""
    if healer is None:
        try:
            healer = load_healer(root)
        except Exception as error:  # noqa: BLE001 - an unreadable repo is reported
            return None, ["cannot read repository workflows: %s" % _short(error)]
    errors = []
    try:
        workflows = healer.scheduled_workflows(os.path.abspath(root), now, errors)
    except Exception as error:  # noqa: BLE001 - an unreadable repo is reported
        return None, ["cannot read repository workflows: %s" % _short(error)]
    return workflows, errors


# --- report and issue -------------------------------------------------------


def report_line(row):
    """Return one plain line for one dispatch."""
    return "%s %s: last run age %s, expected gap %s." % (
        row["repo"],
        row["workflow"],
        _duration(row["age_minutes"]),
        _duration(row["gap_minutes"]),
    )


def summary_text(rows):
    lines = ["## Schedule drift dispatch", ""]
    for row in rows:
        lines.append("- " + report_line(row))
    return "\n".join(lines) + "\n"


def issue_body(rows, now):
    lines = [
        ISSUE_MARKER,
        "# %s" % ISSUE_TITLE,
        "",
        "Dispatched %d stale workflow(s) on %s (UTC)."
        % (len(rows), now.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")),
        "",
    ]
    for row in rows:
        lines.append("- " + report_line(row))
    lines.extend(
        [
            "",
            "This issue is opened or updated by the heal schedule backstop. "
            "It never opens a second issue and never writes a comment.",
        ]
    )
    return "\n".join(lines) + "\n"


def find_issue(client, repo):
    """Return the one matching issue, preferring an open issue."""
    matches = []
    for page in range(1, MAX_ISSUE_PAGES + 1):
        data = client.get(
            "/repos/%s/issues?state=all&per_page=100&page=%d" % (repo, page)
        )
        if not isinstance(data, list):
            raise ApiError("issues response is not a list")
        for item in data:
            if not isinstance(item, dict) or "pull_request" in item:
                continue
            title = str(item.get("title") or "")
            body = str(item.get("body") or "")
            if title == ISSUE_TITLE or ISSUE_MARKER in body:
                matches.append(item)
        if len(data) < 100:
            break
    if not matches:
        return None
    opened = [item for item in matches if str(item.get("state") or "").lower() == "open"]
    pool = opened or matches

    def _number(issue):
        try:
            return int(issue.get("number"))
        except (TypeError, ValueError):
            return 10 ** 18

    return sorted(pool, key=_number)[0]


def upsert_issue(client, repo, rows, now):
    """Open or update the single Schedule drift dispatch issue."""
    body = issue_body(rows, now)
    existing = find_issue(client, repo)
    if existing is not None:
        number = existing.get("number")
        was_open = str(existing.get("state") or "").lower() == "open"
        payload = {"title": ISSUE_TITLE, "body": body}
        if not was_open:
            payload["state"] = "open"
        client.patch("/repos/%s/issues/%s" % (repo, number), payload)
        return ("updated" if was_open else "reopened"), number
    created = client.post(
        "/repos/%s/issues" % repo,
        {"title": ISSUE_TITLE, "body": body},
    )
    number = created.get("number") if isinstance(created, dict) else None
    return "opened", number


# --- one backstop run -------------------------------------------------------


def _skip_self(workflow, self_file):
    filename = str(workflow.get("file") or "")
    path = str(workflow.get("path") or filename)
    name = str(workflow.get("name") or "").strip().lower()
    return (
        path == SELF_WORKFLOW
        or filename == os.path.basename(SELF_WORKFLOW)
        or (self_file and (filename == self_file or path.endswith("/" + self_file)))
        or name == SELF_NAME
    )


def run_backstop(
    repo,
    workflows,
    client,
    now=None,
    summary_path=None,
    ref=DEFAULT_REF,
    self_file="",
    unreadable_reason="",
    healer=None,
):
    """Check every scheduled workflow once and dispatch only the stale ones."""
    now = now or dt.datetime.now(dt.timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.timezone.utc)
    now = now.astimezone(dt.timezone.utc)
    if summary_path is None:
        summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "")

    result = {
        "dispatched": [],
        "checked": 0,
        "skipped": 0,
        "gap_errors": 0,
        "issue": "none",
        "code": 0,
    }
    if not isinstance(repo, str) or not REPO_RE.fullmatch(repo.strip()):
        print("backstop: cannot read repository %s: repo must look like owner/name" % _short(repo))
        return result
    repo = repo.strip()
    if unreadable_reason or workflows is None:
        print(
            "backstop: cannot read repository %s: %s"
            % (repo, _short(unreadable_reason or "workflow list is missing"))
        )
        return result
    if healer is None:
        try:
            healer = load_healer(".")
        except Exception as error:  # noqa: BLE001 - an unreadable repo is reported
            print(
                "backstop: cannot read repository %s: %s"
                % (repo, _short(error))
            )
            result["skipped"] += 1
            result["code"] = 1
            return result

    for workflow in workflows:
        if not isinstance(workflow, dict):
            print("backstop: skip an unreadable workflow entry in %s." % repo)
            result["skipped"] += 1
            continue
        filename = str(workflow.get("file") or "")
        path = str(workflow.get("path") or (".github/workflows/" + filename))
        name = str(workflow.get("name") or filename or "workflow")
        if not filename:
            print("backstop: skip a workflow with no file name in %s." % repo)
            result["skipped"] += 1
            continue
        result["checked"] += 1
        if _skip_self(workflow, self_file):
            print("backstop: skip %s: this is the backstop workflow." % filename)
            result["skipped"] += 1
            continue
        if workflow.get("parked"):
            print(
                "backstop: skip %s: workflow is parked (State: parked); not a missed schedule."
                % filename
            )
            result["skipped"] += 1
            continue
        if not workflow.get("dispatchable", False):
            print("backstop: skip %s: workflow has no workflow_dispatch trigger." % filename)
            result["skipped"] += 1
            continue
        try:
            gap = healer.workflow_gap_minutes(workflow, now)
        except Exception as error:  # noqa: BLE001 - a bad hand-listed gap is a plain error
            print(
                "backstop: cannot read repository %s: %s: %s; skipped."
                % (repo, filename, _short(error))
            )
            result["skipped"] += 1
            result["gap_errors"] += 1
            continue
        encoded = urllib.parse.quote(filename, safe="")
        runs_path = (
            "/repos/%s/actions/workflows/%s/runs?branch=main&per_page=10"
            % (repo, encoded)
        )
        try:
            payload = client.get(runs_path)
        except Exception as error:  # noqa: BLE001 - an unreadable repo must not fail the run
            print(
                "backstop: cannot read repository %s: %s runs failed (%s); skipped."
                % (repo, filename, _short(error))
            )
            result["skipped"] += 1
            continue
        try:
            active = _active_run(payload)
            info = _newest_run_info(payload, now)
        except ApiError as error:
            print(
                "backstop: cannot read repository %s: %s runs failed (%s); skipped."
                % (repo, filename, _short(error))
            )
            result["skipped"] += 1
            continue
        if active:
            label = "queued or in progress" if active in ("queued", "in_progress") else active
            print(
                "backstop: skip %s: newest run is %s (%s)."
                % (filename, label, active)
            )
            result["skipped"] += 1
            continue
        if info is None:
            print(
                "backstop: skip %s: no completed run on main yet; new workflows are left alone."
                % filename
            )
            result["skipped"] += 1
            continue
        newest, status, conclusion, _run_id = info
        if status not in ("", "completed"):
            print(
                "backstop: skip %s: newest run is %s, not completed."
                % (filename, status)
            )
            result["skipped"] += 1
            continue
        if conclusion in SKIPPED_CONCLUSIONS:
            print(
                "backstop: skip %s: last run was skipped by the runner quota or billing "
                "(%s); not counted as a missed schedule." % (filename, conclusion)
            )
            result["skipped"] += 1
            continue
        age = max(0.0, (now - newest).total_seconds() / 60.0)
        threshold = THRESHOLD_MULTIPLIER * gap
        if age <= threshold:
            print(
                "backstop: skip %s: last run %s old, inside twice its expected gap %s."
                % (filename, _duration(age), _duration(threshold))
            )
            result["skipped"] += 1
            continue
        dispatch_path = "/repos/%s/actions/workflows/%s/dispatches" % (repo, encoded)
        try:
            client.post(dispatch_path, {"ref": ref})
        except Exception as error:  # noqa: BLE001 - one failed dispatch is reported
            print(
                "backstop: dispatch failed for %s (%s); skipped."
                % (filename, _short(error))
            )
            result["skipped"] += 1
            continue
        row = {
            "repo": repo,
            "workflow": filename,
            "name": name,
            "age_minutes": int(age),
            "gap_minutes": gap,
        }
        result["dispatched"].append(row)
        print(
            "backstop: dispatched %s (%s): last run %s old, expected gap %s."
            % (filename, name, _duration(age), _duration(gap))
        )

    if result["dispatched"]:
        text = summary_text(result["dispatched"])
        if summary_path:
            try:
                with open(summary_path, "a", encoding="utf-8") as handle:
                    handle.write(text)
            except OSError as error:
                print("backstop: run summary could not be written (%s)." % _short(error))
        try:
            action, number = upsert_issue(client, repo, result["dispatched"], now)
            result["issue"] = "%s #%s" % (action, number)
            print("backstop: summary issue %s (#%s)." % (action, number))
        except Exception as error:  # noqa: BLE001 - the dispatch already stands
            result["issue"] = "failed: %s" % _short(error)
            print("backstop: issue update failed (%s); dispatch stands." % _short(error))
    print(
        "backstop: checked %d workflow(s); dispatched %d; skipped %d."
        % (result["checked"], len(result["dispatched"]), result["skipped"])
    )
    if result["gap_errors"]:
        result["code"] = 1
    return result


def main(argv=None, opener=None, now=None, client=None):
    parser = argparse.ArgumentParser(
        description="Dispatch stale scheduled workflows from the low-frequency backstop."
    )
    parser.add_argument("--repo", required=True, help="repository owner/name")
    parser.add_argument("--root", default=".", help="repository checkout root")
    parser.add_argument("--ref", default=DEFAULT_REF, help="git ref (default: main)")
    args = parser.parse_args(argv)
    if "/" not in args.repo or not REPO_RE.fullmatch(args.repo.strip()):
        print("Error: --repo must be owner/name.", file=sys.stderr)
        return 2
    repo = args.repo.strip()
    env_repo = os.environ.get("GITHUB_REPOSITORY", "").strip().strip("/")
    if env_repo and env_repo != repo:
        print(
            "backstop: cannot read repository %s: this workflow runs in %s."
            % (repo, env_repo)
        )
        return 0
    now = now or dt.datetime.now(dt.timezone.utc)
    try:
        healer = load_healer(args.root)
    except Exception as error:  # noqa: BLE001 - an unreadable repo is reported
        healer = None
        workflows, errors = None, ["cannot read repository workflows: %s" % _short(error)]
    else:
        workflows, errors = load_workflows(args.root, now, healer=healer)
    for error in errors:
        print("backstop: %s: %s" % (repo, _short(error)))
    if workflows is None or (not workflows and errors):
        print(
            "backstop: cannot read repository %s: workflow list could not be read."
            % repo
        )
        return 0
    if client is None:
        token = (
            os.environ.get("GITHUB_TOKEN")
            or os.environ.get("GH_TOKEN")
            or ""
        ).strip()
        if not token:
            print(
                "backstop: cannot read repository %s: GITHUB_TOKEN or GH_TOKEN is not set."
                % repo
            )
            return 0
        client = Client(token)
    result = run_backstop(
        repo,
        workflows,
        client,
        now=now,
        ref=args.ref,
        self_file=os.path.basename(SELF_WORKFLOW),
        healer=healer,
    )
    return result["code"]


if __name__ == "__main__":
    sys.exit(main())
