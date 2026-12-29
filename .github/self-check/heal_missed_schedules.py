#!/usr/bin/env python3
"""Dispatch a scheduled workflow that stopped ticking, with this repo's token.

This file is copied into every self-check repository as
`.github/self-check/heal_missed_schedules.py`. It runs inside that repository's
own `self-check` workflow or its own `heal-schedules.yml` workflow, with the
repository's own `GITHUB_TOKEN`. No secret, no outside timer and no other
repository is needed.

Two modes share one file:

- default (old cross-repo self-check step): runs only on a scheduled event and
dispatches a workflow older than twice its cron period.
- `--own-repo` mode: heals only the repository it runs in, accepts a scheduled
run or a manual `workflow_dispatch` run, dispatches a workflow older than its
expected cron gap, supports `--dry-run`, prints a checked/dispatched/skipped
summary and keeps one in-place `Missed schedule healing` issue.

What one run does:

1. Lists the workflows in this checkout that have a `schedule` trigger.
2. For each one, except the workflow that is running it, reads recent `main`
   runs with one GitHub API call.
3. Skips a workflow that already has a run queued or in progress (any active
   run status), so a pending run is never doubled or piled up.
4. Skips a workflow whose newest completed run was `skipped` or blocked before
   start by the runner quota or billing, with one plain line; that is not a
   missed schedule.
5. Skips a workflow with no run history on `main` yet, with one plain line: a
   new workflow has no baseline, and P61 reports a truly dead new schedule as
   `NEVER RAN`.
6. When the newest completed run is older than twice the cron period (or the
   expected cron gap in `--own-repo` mode), dispatches that workflow by file
   name with `workflow_dispatch`, then prints one plain line with the workflow,
   its age and that it was dispatched.
7. A small cooldown in `status/heal.json` stops a badly delayed scheduler from
   dispatching the same workflow again in a storm. The same entry is also read
   by `self_check.py`, so the two steps do not dispatch the same workflow twice
   in one run.
8. The own-repo mode keeps one `Missed schedule healing` issue in place. It
   never opens a second issue, and it updates the body and writes one comment
   only when the facts change; a repeat with the same facts does nothing.

The heal never loops and never dispatches the workflow it runs in. Fresh
workflows do nothing. A missing token, a token that cannot dispatch, a dispatch
error (including HTTP 403 or 422) or the API rate limit prints one clear line
and exits 0: a repair miss must not fail the self-check and must not open or
update an issue when no dispatch succeeded.

Plain Python 3, no third-party packages.
"""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.github.com"
TOKEN_ENV = "GH_TOKEN"
TOKEN_ENV_NAMES = ("GH_TOKEN", "GITHUB_TOKEN")
USER_AGENT = "kingvacua-self-heal"
DEFAULT_COOLDOWN_MINUTES = 60
MAX_COOLDOWN_MINUTES = 7 * 24 * 60
GAP_TOLERANCE_MINUTES = 1
MAX_STATE_ENTRIES = 400
MAX_DISPATCHES_PER_RUN = 6
MAX_INPUT_BYTES = 1024 * 1024
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MIN_TIME = dt.datetime(2000, 1, 1, tzinfo=dt.timezone.utc)
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
RULE = "P62"
ISSUE_TITLE = "Missed schedule healing"
ISSUE_MARKER = "<!-- schedule-heal-summary -->"
SELF_WORKFLOW = ".github/workflows/heal-schedules.yml"
SCRIPT_REL = "scripts/heal_missed_schedules.py"
COPY_REL = ".github/self-check/heal_missed_schedules.py"
TEST_REL = "tests/test_heal_own_schedules.py"
REQUIRED_TESTS = (
    "test_heals_one_missed_job",
    "test_skips_job_inside_gap",
    "test_refuses_second_dispatch_inside_hour",
    "test_refuses_repo_it_does_not_own",
    "test_skips_workflow_whose_newest_run_is_queued",
    "test_skips_workflow_whose_newest_run_is_in_progress",
    "test_skips_workflow_with_any_active_run_even_when_newest_is_completed",
    "test_skips_run_skipped_by_quota_or_billing",
    "test_new_workflow_with_no_run_history_is_left_alone",
    "test_dispatch_403_and_422_print_one_line_and_do_not_duplicate_issue",
    "test_issue_comment_only_when_facts_change",
)
ACTIVE_RUN_STATUSES = ("queued", "in_progress", "waiting", "pending", "requested")
SKIPPED_CONCLUSIONS = ("skipped",)
BILLING_OR_QUOTA_RE = re.compile(
    r"(?i)(?:recent account payments have failed|spending limit needs to be increased"
    r"|actions budget is preventing further use|exceeded your usage limit|runner quota)"
)
CRON_LINE = re.compile(r"^\s*-\s*cron:\s*['\"]?([^'\"#\n]+?)['\"]?\s*(?:#.*)?$", re.MULTILINE)
NAME_LINE = re.compile(r"^name:\s*(.+?)\s*$", re.MULTILINE)
STATE_LINE = re.compile(r"^\s*#\s*State\s*:\s*(.*?)\s*$", re.MULTILINE | re.IGNORECASE)
SCHEDULE_LINE = re.compile(
    r"^\s*schedule:\s*(?:\[\s*\]|null|~)?\s*(?:#.*)?$", re.MULTILINE | re.IGNORECASE
)


class LimitReached(RuntimeError):
    """The token reached its API limit."""


class ApiError(RuntimeError):
    """A GitHub API call failed."""


class NotFound(RuntimeError):
    """A write target was not found (HTTP 404)."""


class InputError(ValueError):
    """One input file cannot be read or used safely."""

    def __init__(self, path, reason):
        super().__init__("%s: %s" % (path, reason))
        self.path = path
        self.reason = reason


class PlainArgumentParser(argparse.ArgumentParser):
    """Argument parser whose errors become one plain Error line."""

    def error(self, message):
        raise ValueError(_short(message, 240))


def _redact(value):
    text = str("" if value is None else value)
    for key in ("GH_TOKEN", "GITHUB_TOKEN"):
        secret = os.environ.get(key, "")
        if secret and len(secret) >= 4:
            text = text.replace(secret, "[redacted]")
    return re.sub(r"\b(?:gh[pousr]_[A-Za-z0-9_]{4,}|github_pat_[A-Za-z0-9_]{4,})\b", "[redacted]", text)


def _short(value, limit=160):
    text = " ".join(_redact(value).split())
    if len(text) > limit:
        text = text[: max(0, limit - 3)].rstrip() + "..."
    return text


def _inside(root, path):
    try:
        return os.path.commonpath([os.path.realpath(root), os.path.realpath(path)]) == os.path.realpath(root)
    except ValueError:
        return False


def acquire_state_lock(path):
    """Take a non-blocking lock shared by both self-check scripts."""
    key = hashlib.sha256(os.path.realpath(os.path.abspath(path)).encode("utf-8")).hexdigest()[:32]
    lock_path = os.path.join(tempfile.gettempdir(), "kingvacua-scheduler-%s.lock" % key)
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError as error:
        raise InputError(path, "cannot open state lock (%s)" % (error.strerror or error)) from error
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except OSError as error:
        os.close(fd)
        raise InputError(path, "cannot lock state (%s)" % (error.strerror or error)) from error
    return fd


def release_state_lock(fd):
    if fd is None:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _read_text(path, base=None):
    if base is not None and not _inside(base, path):
        raise InputError(path, "resolves outside the repository")
    if not os.path.lexists(path):
        raise InputError(path, "is missing")
    if not os.path.isfile(path):
        raise InputError(path, "is not a regular file")
    try:
        with open(path, "rb") as handle:
            raw = handle.read(MAX_INPUT_BYTES + 1)
    except OSError as error:
        raise InputError(path, "cannot be read (%s)" % (error.strerror or error))
    if len(raw) > MAX_INPUT_BYTES:
        raise InputError(path, "is larger than the %d-byte size limit" % MAX_INPUT_BYTES)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise InputError(path, "is not valid UTF-8 text")


def _write_text(path, text, base=None):
    if base is not None and not _inside(base, path):
        raise InputError(path, "resolves outside the repository")
    folder = os.path.dirname(os.path.abspath(path))
    try:
        os.makedirs(folder, exist_ok=True)
        fd, temp_path = tempfile.mkstemp(prefix=".tmp-", dir=folder)
    except OSError as error:
        raise InputError(path, "cannot be written (%s)" % (error.strerror or error)) from error
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(temp_path, path)
    except Exception as error:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        if isinstance(error, OSError):
            raise InputError(path, "cannot be written (%s)" % (error.strerror or error)) from error
        raise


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
    if moment < MIN_TIME:
        return None
    if now is not None and moment > now + dt.timedelta(minutes=1):
        return None
    return moment


def _run_id(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str):
        text = value.strip()
        return text if text else None
    return None


# --- crons -----------------------------------------------------------------


def expand(field, low, high):
    out = set()
    text = str(field).strip()
    if not text:
        raise ValueError("empty cron field")
    for part in text.split(","):
        step = 1
        if "/" in part:
            part, step_text = part.split("/", 1)
            if not step_text.isdigit() or int(step_text) <= 0:
                raise ValueError("bad cron step %r" % step_text)
            step = int(step_text)
        if part == "*":
            first, last = low, high
        elif "-" in part:
            bits = part.split("-", 1)
            if not all(bit.isdigit() for bit in bits):
                raise ValueError("bad cron range %r" % part)
            first, last = int(bits[0]), int(bits[1])
        else:
            if not part.isdigit():
                raise ValueError("bad cron value %r" % part)
            first = last = int(part)
        if first < low or last > high or first > last:
            raise ValueError("cron value out of range %r" % part)
        out.update(range(first, last + 1, step))
    if not out:
        raise ValueError("cron field is empty")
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
    except (TypeError, ValueError, OverflowError):
        return 0
    if len(times) < 2:
        return 0
    gaps = sorted((later - earlier).total_seconds() / 60 for earlier, later in zip(times, times[1:]))
    return int(gaps[len(gaps) // 2])


def parse_listed_gap_minutes(value):
    """Read one hand-listed expected gap as a positive number of minutes."""
    if value is None or value == "":
        return 0, "hand-listed expected gap is missing"
    if isinstance(value, bool):
        return 0, "hand-listed expected gap %r cannot be parsed" % (value,)
    if isinstance(value, str):
        text = value.strip().lower()
        match = re.fullmatch(r"([0-9]+)\s*([mhd]?)", text)
        if not match:
            return 0, "hand-listed expected gap %r cannot be parsed" % (value,)
        amount = int(match.group(1))
        unit = match.group(2)
        if unit == "d":
            amount *= 24 * 60
        elif unit == "h":
            amount *= 60
    else:
        try:
            if isinstance(value, float) and not value.is_integer():
                raise ValueError
            amount = int(value)
        except (TypeError, ValueError, OverflowError):
            return 0, "hand-listed expected gap %r cannot be parsed" % (value,)
    if amount <= 0:
        return 0, "hand-listed expected gap %r cannot be parsed" % (value,)
    return amount, ""


def workflow_gap_minutes(workflow, now):
    """Return the expected gap from the workflow cron and check the listed gap.

    The cron is the source of truth. The hand-listed period_minutes value must
    be present, parse as a positive number of minutes (a number, or a short
    15m, 6h or 1d duration), and be within one minute of the cron gap.
    """
    if not isinstance(workflow, dict):
        raise ValueError("workflow entry is not readable")
    crons = workflow.get("crons")
    if not isinstance(crons, (list, tuple)) or not crons:
        raise ValueError("has no cron expression to work out the expected gap")
    periods = []
    for cron in crons:
        if not isinstance(cron, str) or not cron.strip():
            raise ValueError("has a cron expression that cannot be read")
        period = period_minutes(cron.strip(), now)
        if period <= 0:
            raise ValueError(
                "has a cron expression that cannot be read: %s" % _short(cron, 80)
            )
        periods.append(period)
    cron_gap = min(periods)
    listed, error = parse_listed_gap_minutes(workflow.get("period_minutes"))
    if error:
        raise ValueError(error)
    if abs(listed - cron_gap) > GAP_TOLERANCE_MINUTES:
        raise ValueError(
            "hand-listed expected gap %s differs from the cron gap %s by more than one minute"
            % (_duration(listed), _duration(cron_gap))
        )
    return cron_gap


def schedule_problem(text):
    """Reject unsupported time zone or unknown fields in the schedule block."""
    if re.search(r"^\s*(?:export\s+)?CRON_TZ\s*[:=]", text, re.MULTILINE):
        return "has a time zone field; scheduled cron is UTC only"
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if not re.match(r"^\s*schedule:\s*(?:#.*)?$", line):
            continue
        base_indent = len(line) - len(line.lstrip(" "))
        for item in lines[index + 1:]:
            stripped = item.strip()
            if not stripped or stripped.startswith("#"):
                continue
            indent = len(item) - len(item.lstrip(" "))
            if indent < base_indent or (indent == base_indent and not stripped.startswith("- ")):
                break
            if stripped.startswith("- cron:") or stripped.startswith("cron:"):
                continue
            if re.search(r"\b(?:CRON_TZ|timezone|tz)\b", stripped, re.IGNORECASE):
                return "has a time zone field; scheduled cron is UTC only"
            return "has an unknown schedule field %s" % _short(stripped, 60)
    return ""


def script_problem(text, root):
    """Refuse a scheduled workflow that names a missing or non-executable script."""
    checks = (
        (r"\bnode\s+(jobs/[A-Za-z0-9_./-]+)", False),
        (r"\bpython3?\s+(\.github/[A-Za-z0-9_./-]+)", False),
        (r"\b(?:bash|sh)\s+(hooks/[A-Za-z0-9_./-]+)", False),
        (r"(?m)^\s*(?:-\s*)?run:\s*(\.[A-Za-z0-9_./-]+)", True),
    )
    for pattern, must_execute in checks:
        for match in re.finditer(pattern, text):
            rel = match.group(1)
            path = os.path.abspath(os.path.join(root, rel))
            if not _inside(root, path):
                return "names a script outside the repository: %s" % _short(rel, 120)
            if not os.path.isfile(path):
                return "names a script that does not exist: %s" % _short(rel, 120)
            if must_execute and not os.access(path, os.X_OK):
                return "names a script that is not executable: %s" % _short(rel, 120)
    return ""


def cron_problem(cron, now):
    fields = cron.split()
    if len(fields) != 5:
        return "cron must have 5 fields, got %d" % len(fields)
    try:
        times = occurrences(cron, now - dt.timedelta(days=70), days=140)
    except (TypeError, ValueError, OverflowError) as error:
        return _short(error, 120)
    if len(times) < 2:
        return "cron has fewer than two firing times"
    return ""


def _note_error(errors, rel, reason):
    if errors is not None:
        errors.append((rel, reason))
    else:
        print("Error: %s: %s" % (rel, reason), file=sys.stderr)


def scheduled_workflows(root, now, errors=None):
    """One entry for each workflow in this checkout that has a schedule."""
    root = os.path.abspath(root)
    folder = os.path.join(root, ".github", "workflows")
    base_rel = ".github/workflows"
    out = []
    if not os.path.isdir(root):
        _note_error(errors, root, "is not a directory")
        return out
    if not os.path.lexists(folder):
        _note_error(errors, base_rel, "workflows folder is missing")
        return out
    if not _inside(root, folder):
        _note_error(errors, base_rel, "workflows folder resolves outside the repository")
        return out
    if not os.path.isdir(folder):
        _note_error(errors, base_rel, "workflows folder is not a directory")
        return out
    try:
        names = sorted(os.listdir(folder))
    except OSError as error:
        _note_error(errors, base_rel, "workflows folder cannot be read (%s)" % (error.strerror or error))
        return out
    for filename in names:
        if not filename.endswith((".yml", ".yaml")):
            continue
        rel = base_rel + "/" + filename
        path = os.path.join(folder, filename)
        if not _inside(root, path):
            _note_error(errors, rel, "resolves outside the repository")
            continue
        try:
            text = _read_text(path, base=root)
        except InputError as error:
            _note_error(errors, rel, error.reason)
            continue
        if "\x00" in text:
            _note_error(errors, rel, "contains a NUL byte")
            continue
        if any(re.match(r"^[ ]*\t", line) for line in text.splitlines()):
            _note_error(errors, rel, "has tab indentation; YAML indentation must use spaces")
            continue
        if not SCHEDULE_LINE.search(text):
            continue
        problem = schedule_problem(text)
        if not problem:
            problem = script_problem(text, root)
        if problem:
            _note_error(errors, rel, problem)
            continue
        crons = [cron.strip() for cron in CRON_LINE.findall(text)]
        if not crons:
            _note_error(errors, rel, "has a schedule trigger with no cron line")
            continue
        unique = []
        for cron in crons:
            if cron not in unique:
                unique.append(cron)
        if len(unique) != len(crons):
            _note_error(errors, rel, "has a duplicate cron line")
            continue
        bad_cron = ""
        for cron in unique:
            bad_cron = cron_problem(cron, now)
            if bad_cron:
                break
        if bad_cron:
            _note_error(errors, rel, "has a cron line that cannot be read (%s)" % bad_cron)
            continue
        periods = [period_minutes(cron, now) for cron in unique]
        if not periods or any(period <= 0 for period in periods):
            _note_error(errors, rel, "has a cron line that cannot be read")
            continue
        match = NAME_LINE.search(text)
        name = match.group(1).strip().strip("'\"") if match else filename
        name = _short(name, 120) or filename
        dispatchable = bool(re.search(r"(?m)^\s*workflow_dispatch\s*:", text))
        states = [item.group(1).strip().lower() for item in STATE_LINE.finditer(text)]
        out.append({
            "name": name,
            "file": filename,
            "path": base_rel + "/" + filename,
            "crons": unique,
            "period_minutes": min(periods),
            "dispatchable": dispatchable,
            "parked": states == ["parked"],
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
            code = error.code
            headers = error.headers or {}
            # HTTPError is a file-like response in Python 3.14; close it before
            # raising so its wrapper does not warn later during cleanup.
            try:
                error.close()
            except Exception:  # noqa: BLE001 - closing a failed response must not hide it
                pass
            if code == 429 or (
                code == 403
                and (
                    headers.get("X-RateLimit-Remaining") == "0"
                    or headers.get("Retry-After") is not None
                )
            ):
                raise LimitReached("HTTP %d on %s %s (API rate limit)" % (code, method, path)) from error
            if code == 404:
                if method == "GET":
                    return None
                raise NotFound("HTTP 404 on %s %s" % (method, path)) from error
            raise ApiError("HTTP %d on %s %s" % (code, method, path)) from error
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise ApiError("network error: %s" % getattr(error, "reason", error)) from error

    def get(self, path):
        return self.request(path)

    def post(self, path, data=None):
        return self.request(path, "POST", data or {})

    def patch(self, path, data=None):
        return self.request(path, "PATCH", data or {})


# --- state -----------------------------------------------------------------


def load_state(path, root=None, now=None):
    state = {"reruns": {}, "dispatches": {}}
    path = os.path.abspath(path)
    if root is not None and not _inside(root, path):
        raise InputError(path, "resolves outside the repository")
    if not os.path.exists(path):
        return state
    text = _read_text(path, base=root)
    if not text.strip():
        raise InputError(path, "is empty")
    try:
        loaded = json.loads(text)
    except ValueError:
        raise InputError(path, "is not valid JSON")
    if not isinstance(loaded, dict):
        raise InputError(path, "must be a JSON object")
    unknown = sorted(set(loaded) - {"reruns", "dispatches"})
    if unknown:
        raise InputError(path, "has an unknown field %s" % _short(unknown[0], 60))
    now = now or dt.datetime.now(dt.timezone.utc)
    for key in ("reruns", "dispatches"):
        value = loaded.get(key)
        if not isinstance(value, dict):
            raise InputError(path, "field %s must be an object" % key)
        clean = {}
        for entry_key, stamp in value.items():
            if not isinstance(entry_key, str) or not entry_key.strip() or len(entry_key) > 500:
                raise InputError(path, "has an unreadable state key in %s" % key)
            if _parse_time(stamp, now) is None:
                raise InputError(path, "has an unreadable or future timestamp for %s" % _short(entry_key, 60))
            clean[entry_key] = stamp.strip()
        state[key] = clean
    return state


def save_state(path, state, root=None):
    path = os.path.abspath(path)
    if root is not None and not _inside(root, path):
        raise InputError(path, "resolves outside the repository")
    text = json.dumps(state, indent=2, sort_keys=True) + "\n"
    _write_text(path, text, base=root)


def trim_state(state):
    items = sorted(state.get("dispatches", {}).items(), key=lambda pair: str(pair[1]))
    state["dispatches"] = dict(items[-MAX_STATE_ENTRIES:])
    return state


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


# --- own-repo mode ---------------------------------------------------------


def _stamp(now):
    return now.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _duration(minutes):
    total = int(round(float(minutes)))
    if total < 60:
        return "%dm" % total
    hours, mins = divmod(total, 60)
    if hours < 24:
        return "%dh %dm" % (hours, mins) if mins else "%dh" % hours
    days, hours = divmod(hours, 24)
    return "%dd %dh" % (days, hours) if hours else "%dd" % days


def own_repo_name(value):
    """Return the repository this run owns, or raise ValueError."""
    repo = str(value or os.environ.get("GITHUB_REPOSITORY", "") or "").strip().strip("/")
    if not REPO_RE.fullmatch(repo):
        raise ValueError("repo must look like owner/name")
    env_repo = os.environ.get("GITHUB_REPOSITORY", "").strip().strip("/")
    if env_repo and repo != env_repo:
        raise ValueError(
            "refusing repository %s: this healer only runs in %s" % (repo, env_repo)
        )
    return repo


def _issue_pages(client, repo):
    issues = []
    for page in range(1, 6):
        data = client.get(
            "/repos/%s/issues?state=all&per_page=100&sort=created&direction=desc&page=%d"
            % (repo, page)
        )
        if not isinstance(data, list):
            raise ApiError("issues response is not a list")
        issues.extend(
            item for item in data if isinstance(item, dict) and "pull_request" not in item
        )
        if len(data) < 100:
            break
    return issues


def find_summary_issue(client, repo):
    matches = []
    for issue in _issue_pages(client, repo):
        title = str(issue.get("title") or "")
        body = str(issue.get("body") or "")
        if title == ISSUE_TITLE or ISSUE_MARKER in body:
            matches.append(issue)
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


def summary_facts(healed, checked=0, skipped=0):
    """The stable facts stored in the summary issue, without the timestamp."""
    lines = [
        "Checked %d workflow(s); dispatched %d; skipped %d."
        % (checked, len(healed), skipped),
        "",
        "| Workflow | Last run age | Expected gap | Action |",
        "| --- | --- | --- | --- |",
    ]
    for item in healed:
        lines.append(
            "| `%s` (%s) | %s | %s | dispatched on main |"
            % (
                item["file"],
                _short(item["name"], 120),
                _duration(item["age_minutes"]),
                _duration(item["gap_minutes"]),
            )
        )
    return "\n".join(lines)


def render_summary(repo, healed, now, checked=0, skipped=0):
    lines = [
        ISSUE_MARKER,
        "# %s" % ISSUE_TITLE,
        "",
        "Last heal on %s (UTC) in `%s`." % (_stamp(now), repo),
        "",
        summary_facts(healed, checked, skipped),
        "",
        "This issue is updated in place only when the facts change; one comment "
        "is added when they do.",
    ]
    return "\n".join(lines) + "\n"


def summary_facts_in(body):
    """Return the facts part of an issue body, ignoring the timestamp line."""
    text = str(body or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = []
    for line in text.splitlines():
        if line.startswith("Last heal on "):
            continue
        if line.startswith("This issue is updated in place"):
            continue
        lines.append(line)
    return "\n".join(lines).strip()


def update_summary_issue(client, repo, healed, now, checked=0, skipped=0):
    body = render_summary(repo, healed, now, checked, skipped)
    facts = summary_facts(healed, checked, skipped)
    existing = find_summary_issue(client, repo)
    if existing is not None:
        number = existing.get("number")
        was_open = str(existing.get("state") or "").lower() == "open"
        same_facts = summary_facts_in(existing.get("body")) == summary_facts_in(body)
        if same_facts and was_open:
            return "unchanged", number
        payload = {"body": body}
        if not was_open:
            payload["state"] = "open"
        client.patch("/repos/%s/issues/%s" % (repo, number), payload)
        if not same_facts:
            client.post(
                "/repos/%s/issues/%s/comments" % (repo, number),
                {
                    "body": "Schedule healing facts changed on %s.\n\n%s"
                    % (_stamp(now), facts)
                },
            )
        return "updated", number
    created = client.post(
        "/repos/%s/issues" % repo,
        {
            "title": ISSUE_TITLE,
            "body": body,
            "assignees": [repo.split("/", 1)[0]],
        },
    )
    number = created.get("number") if isinstance(created, dict) else None
    return "created", number


def _run_moment(run, now, fields=("created_at", "run_started_at", "updated_at")):
    for field in fields:
        value = run.get(field)
        if value not in (None, ""):
            moment = _parse_time(value, now)
            if moment is not None:
                return moment
    return None


def _run_text(run, field):
    value = run.get(field)
    return str(value).strip().lower() if value is not None else ""


def _active_run_status(payload):
    """Return the first active run status in a run list, or an empty string."""
    if not isinstance(payload, dict) or not isinstance(payload.get("workflow_runs"), list):
        raise ApiError("response has no workflow_runs list")
    for run in payload["workflow_runs"]:
        if not isinstance(run, dict):
            continue
        status = _run_text(run, "status")
        if status in ACTIVE_RUN_STATUSES:
            return status
    return ""


def _newest_run_info(payload, now):
    """Return (moment, status, conclusion, run id) for the newest run."""
    if not isinstance(payload, dict) or not isinstance(payload.get("workflow_runs"), list):
        raise ApiError("response has no workflow_runs list")
    newest = None
    for run in payload["workflow_runs"]:
        if not isinstance(run, dict):
            continue
        status_text = _run_text(run, "status")
        conclusion = _run_text(run, "conclusion")
        moment = _run_moment(run, now)
        if moment is not None and (newest is None or moment > newest[0]):
            newest = (moment, status_text, conclusion, _run_id(run.get("id")))
    return newest


def _newest_run(payload, now):
    info = _newest_run_info(payload, now)
    if info is not None and info[1] in ("", "completed"):
        return info[0]
    return None


def _quota_or_billing_reason(client, repo, run_id):
    """Return the billing or runner-quota annotation for a blocked run, or ''."""
    if run_id is None:
        return ""
    try:
        jobs = client.get(
            "/repos/%s/actions/runs/%s/jobs?per_page=100" % (repo, run_id)
        )
    except Exception:  # noqa: BLE001 - an unreadable job list is not a quota reason
        return ""
    items = jobs.get("jobs") if isinstance(jobs, dict) else None
    if not isinstance(items, list):
        return ""
    for job in items:
        if not isinstance(job, dict):
            continue
        steps = job.get("steps")
        if isinstance(steps, list) and steps:
            continue
        job_id = _run_id(job.get("id"))
        if job_id is None:
            continue
        try:
            annotations = client.get(
                "/repos/%s/check-runs/%s/annotations?per_page=100" % (repo, job_id)
            )
        except Exception:  # noqa: BLE001 - one unreadable annotation list is not quota
            continue
        if not isinstance(annotations, list):
            continue
        for note in annotations:
            if not isinstance(note, dict):
                continue
            message = str(note.get("message") or "")
            if BILLING_OR_QUOTA_RE.search(message):
                return _short(message, 120)
    return ""


def _run_own(args, now, client):
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.timezone.utc)
    now = now.astimezone(dt.timezone.utc)
    try:
        repo = own_repo_name(getattr(args, "repo", ""))
    except ValueError as error:
        print("Error: %s" % error, file=sys.stderr)
        return 1
    root = os.path.abspath(getattr(args, "root", ".") or ".")
    if not os.path.isdir(root):
        print("Error: %s: is not a directory" % root, file=sys.stderr)
        return 1
    state_path = os.path.abspath(getattr(args, "state", "status/heal.json") or "status/heal.json")
    try:
        raw_cooldown = getattr(args, "cooldown_minutes", DEFAULT_COOLDOWN_MINUTES)
        if isinstance(raw_cooldown, bool):
            raise ValueError("bool")
        cooldown = int(raw_cooldown)
        if cooldown < 0 or cooldown > MAX_COOLDOWN_MINUTES:
            raise ValueError("range")
    except (TypeError, ValueError):
        print(
            "Error: cooldown minutes must be a whole number from 0 to %d"
            % MAX_COOLDOWN_MINUTES,
            file=sys.stderr,
        )
        return 1
    dry_run = bool(getattr(args, "dry_run", False))
    try:
        state = trim_state(load_state(state_path, root, now))
    except InputError as error:
        print("Error: %s: %s" % (error.path, error.reason), file=sys.stderr)
        return 1
    errors = []
    workflows = scheduled_workflows(root, now, errors)
    print(
        "heal: schedule map: %d workflow file(s), %d parse error(s)."
        % (len(workflows), len(errors))
    )
    for rel, reason in errors:
        print("heal: skip %s: %s" % (rel, reason))
    if client is None:
        print("Error: no API client is available", file=sys.stderr)
        return 1
    self_file = self_workflow_file(getattr(args, "self_workflow", ""))
    self_name = (getattr(args, "self_name", "") or "").strip()
    healed = []
    skipped = 0
    gap_errors = 0
    for index, workflow in enumerate(workflows, 1):
        filename = workflow["file"]
        rel = workflow["path"]
        if len(healed) >= MAX_DISPATCHES_PER_RUN:
            remaining = len(workflows) - index + 1
            skipped += remaining
            print(
                "heal: skip remaining %d workflow(s): dispatch limit %d reached for this run."
                % (remaining, MAX_DISPATCHES_PER_RUN)
            )
            break
        if (
            rel == SELF_WORKFLOW
            or filename == os.path.basename(SELF_WORKFLOW)
            or (self_file and filename == self_file)
            or (self_name and workflow["name"] == self_name)
        ):
            print("heal: skip %s: this is the healer workflow." % filename)
            skipped += 1
            continue
        if workflow.get("parked"):
            print(
                "heal: skip %s: workflow is parked (State: parked); not a missed schedule."
                % filename
            )
            skipped += 1
            continue
        key = dispatch_key(repo, workflow)
        if on_cooldown(state, key, now, cooldown):
            print(
                "heal: skip %s: on cooldown (not dispatched twice inside %s)."
                % (filename, _duration(cooldown))
            )
            skipped += 1
            continue
        if not workflow.get("dispatchable"):
            print("heal: skip %s: workflow has no workflow_dispatch trigger." % filename)
            skipped += 1
            continue
        try:
            gap = workflow_gap_minutes(workflow, now)
        except ValueError as error:
            print("Error: %s: %s" % (rel, error), file=sys.stderr)
            gap_errors += 1
            skipped += 1
            continue
        encoded = urllib.parse.quote(filename, safe="")
        runs_path = (
            "/repos/%s/actions/workflows/%s/runs"
            "?branch=main&per_page=10" % (repo, encoded)
        )
        try:
            payload = client.get(runs_path)
        except LimitReached as error:
            print("heal: %s; stopped." % _short(error))
            return 0
        except Exception as error:  # noqa: BLE001 - one unreadable run list is plain
            print(
                "heal: skip %s: cannot read runs (%s)."
                % (filename, _short(error, 160))
            )
            skipped += 1
            continue
        try:
            active = _active_run_status(payload)
            info = _newest_run_info(payload, now)
        except ApiError as error:
            print(
                "heal: skip %s: cannot read runs (%s)."
                % (filename, _short(error, 160))
            )
            skipped += 1
            continue
        if active:
            label = "queued or in progress" if active in ("queued", "in_progress") else active
            print(
                "heal: skip %s: newest run is %s (%s)."
                % (filename, label, active)
            )
            skipped += 1
            continue
        if info is None:
            if isinstance(payload, dict) and payload.get("workflow_runs"):
                print(
                    "heal: skip %s: newest run has an unreadable or future timestamp; left alone."
                    % filename
                )
            else:
                print(
                    "heal: skip %s: no completed run on main yet; new workflows are left alone."
                    % filename
                )
            skipped += 1
            continue
        newest, run_status, conclusion, run_id = info
        if run_status not in ("", "completed"):
            print(
                "heal: skip %s: newest run is %s, not completed."
                % (filename, run_status)
            )
            skipped += 1
            continue
        if conclusion in SKIPPED_CONCLUSIONS:
            print(
                "heal: skip %s: last run was skipped by the runner quota or billing "
                "(%s); not counted as a missed schedule."
                % (filename, conclusion)
            )
            skipped += 1
            continue
        age = max(0.0, (now - newest).total_seconds() / 60.0)
        if age <= gap + GAP_TOLERANCE_MINUTES:
            print(
                "heal: skip %s: last run %s old, inside expected gap %s."
                % (filename, _duration(age), _duration(gap))
            )
            skipped += 1
            continue
        reason = _quota_or_billing_reason(client, repo, run_id)
        if reason:
            print(
                "heal: skip %s: last run was skipped by the runner quota or billing "
                "(GitHub reported a quota or billing stop); not counted as a missed schedule."
                % filename
            )
            skipped += 1
            continue
        age_int = int(age)
        if dry_run:
            print(
                "heal: dry-run: would dispatch %s (%s): last run %s old, "
                "expected gap %s."
                % (filename, workflow["name"], _duration(age), _duration(gap))
            )
            continue
        dispatch_path = "/repos/%s/actions/workflows/%s/dispatches" % (repo, encoded)
        try:
            client.post(dispatch_path, {"ref": "main"})
        except LimitReached as error:
            print("heal: %s; stopped." % _short(error))
            return 0
        except Exception as error:  # noqa: BLE001 - one failed dispatch is plain
            print(
                "heal: dispatch failed for %s (%s); skipped."
                % (filename, _short(error, 160))
            )
            skipped += 1
            continue
        stamp = _stamp(now)
        state["dispatches"][key] = stamp
        state["dispatches"][self_check_key(repo, workflow, now)] = stamp
        try:
            save_state(state_path, trim_state(state), root)
        except (InputError, OSError) as error:
            print("Error: %s" % _short(error, 300), file=sys.stderr)
            return 1
        healed.append(
            {
                "file": filename,
                "name": workflow["name"],
                "age_minutes": age_int,
                "gap_minutes": gap,
            }
        )
        print(
            "heal: dispatched %s (%s): last run %s old, expected gap %s."
            % (filename, workflow["name"], _duration(age), _duration(gap))
        )
    if healed:
        try:
            action, number = update_summary_issue(
                client, repo, healed, now, len(workflows), skipped
            )
            print("heal: summary issue %s (#%s)." % (action, number))
        except Exception as error:  # noqa: BLE001 - the dispatch already stands
            print(
                "heal: summary issue update failed (%s); dispatch stands."
                % _short(error, 160)
            )
    print(
        "heal: checked %d workflow(s); dispatched %d; skipped %d; dry_run=%s."
        % (len(workflows), len(healed), skipped, "true" if dry_run else "false")
    )
    return 1 if gap_errors else 0


# --- one heal run ----------------------------------------------------------


def run(args, now=None, client=None):
    """Check each scheduled workflow once and dispatch only the stale ones."""
    now = now or dt.datetime.now(dt.timezone.utc)
    if getattr(args, "own_repo", False):
        if client is None:
            return 0
        lock = acquire_state_lock(getattr(args, "state", "status/heal.json"))
        if lock is None:
            print("heal: skipped: another run holds the state lock.")
            return 0
        try:
            return _run_own(args, now, client)
        finally:
            release_state_lock(lock)
    event = (getattr(args, "event", None) or os.environ.get("GITHUB_EVENT_NAME", "")).strip()
    if event != "schedule":
        print("heal: skipped: event is %s, not schedule." % (event or "unset"))
        return 0
    if client is None:
        return 0
    repo = str(getattr(args, "repo", "") or "").strip().strip("/")
    if not REPO_RE.fullmatch(repo):
        print("Error: repo must look like owner/name", file=sys.stderr)
        return 0
    root = os.path.abspath(getattr(args, "root", ".") or ".")
    if not os.path.isdir(root):
        print("Error: %s: is not a directory" % root, file=sys.stderr)
        return 0
    lock = acquire_state_lock(args.state)
    if lock is None:
        print("heal: skipped: another run holds the state lock.")
        return 0
    try:
        return _run_locked(args, now, client, repo, root)
    finally:
        release_state_lock(lock)


def _run_locked(args, now, client, repo, root):
    workflow_errors = []
    workflows = scheduled_workflows(root, now, workflow_errors)
    for rel, reason in workflow_errors:
        print("Error: %s: %s" % (os.path.join(root, rel), reason), file=sys.stderr)
    if not workflows:
        return 0
    try:
        state = trim_state(load_state(args.state, root, now))
    except InputError as error:
        print("Error: %s: %s" % (error.path, error.reason), file=sys.stderr)
        return 1
    raw_cooldown = getattr(args, "cooldown_minutes", DEFAULT_COOLDOWN_MINUTES)
    try:
        if isinstance(raw_cooldown, bool):
            raise ValueError("bool")
        cooldown = int(raw_cooldown)
        if cooldown < 0 or cooldown > 7 * 24 * 60:
            raise ValueError("range")
    except (TypeError, ValueError):
        print("Error: cooldown minutes must be a whole number from 0 to 10080", file=sys.stderr)
        return 1
    self_file = self_workflow_file(getattr(args, "self_workflow", ""))
    self_name = (getattr(args, "self_name", "") or "").strip()
    dispatched = set()
    changed = False
    gap_errors = 0
    for index, workflow in enumerate(workflows, 1):
        if len(dispatched) >= MAX_DISPATCHES_PER_RUN:
            remaining = len(workflows) - index + 1
            print(
                "heal: skip remaining %d workflow(s): dispatch limit %d reached for this run."
                % (remaining, MAX_DISPATCHES_PER_RUN)
            )
            break
        if workflow["file"] == self_file or (self_name and workflow["name"] == self_name):
            continue
        if workflow.get("parked"):
            print(
                "heal: %s is parked (State: parked); skipped." % workflow["name"]
            )
            continue
        try:
            gap = workflow_gap_minutes(workflow, now)
        except ValueError as error:
            print("Error: %s: %s" % (workflow["path"], error), file=sys.stderr)
            gap_errors += 1
            continue
        key = dispatch_key(repo, workflow)
        if key in dispatched or on_cooldown(state, key, now, cooldown):
            continue
        encoded = urllib.parse.quote(workflow["file"], safe="")
        runs_path = (
            "/repos/%s/actions/workflows/%s/runs?branch=main&per_page=10"
            % (repo, encoded)
        )
        try:
            payload = client.get(runs_path)
        except LimitReached:
            print("heal: API rate limit reached; stopped before dispatching %s." % workflow["name"])
            if changed:
                try:
                    save_state(args.state, state, root)
                except (InputError, OSError) as error:
                    print("Error: %s: cannot save state (%s)" % (args.state, _short(error, 300)), file=sys.stderr)
                    return 1
            return 0
        except Exception as error:  # noqa: BLE001 - a repair miss must not fail the check
            print("heal: cannot read runs for %s (%s); skipped." % (workflow["name"], _short(error, 300)))
            continue
        if not isinstance(payload, dict) or not isinstance(payload.get("workflow_runs"), list):
            print("Error: %s: runs response for %s is not a list" % (workflow["path"], workflow["name"]), file=sys.stderr)
            continue
        runs = payload["workflow_runs"]
        active = None
        for item in runs:
            if not isinstance(item, dict):
                continue
            raw_status = item.get("status")
            if raw_status is None:
                continue
            status_text = str(raw_status).strip().lower()
            if status_text in ACTIVE_RUN_STATUSES:
                active = status_text
                break
        if active is not None:
            label = "queued or in progress" if active in ("queued", "in_progress") else active
            print(
                "heal: %s newest run is %s (%s); skipped."
                % (workflow["name"], label, active)
            )
            continue
        completed = []
        seen_ids = set()
        for item in runs:
            if not isinstance(item, dict):
                print("Error: %s: skipped a run that is not an object" % workflow["path"], file=sys.stderr)
                continue
            status = item.get("status")
            conclusion = item.get("conclusion")
            if status is not None and not isinstance(status, str):
                print("Error: %s: skipped a run with an unreadable status" % workflow["path"], file=sys.stderr)
                continue
            if conclusion is not None and not isinstance(conclusion, str):
                print("Error: %s: skipped a run with an unreadable conclusion" % workflow["path"], file=sys.stderr)
                continue
            if not (status in (None, "completed") or conclusion):
                continue
            run_id = _run_id(item.get("id"))
            if run_id is None:
                print("Error: %s: skipped a run with no readable id" % workflow["path"], file=sys.stderr)
                continue
            if str(run_id) in seen_ids:
                print("Error: %s: skipped duplicate run id %s" % (workflow["path"], run_id), file=sys.stderr)
                continue
            moment = None
            for field in ("updated_at", "created_at", "run_started_at"):
                value = item.get(field)
                if value not in (None, ""):
                    moment = _parse_time(value, now)
                    if moment is not None:
                        break
            if moment is None:
                print("Error: %s: skipped a run with an unreadable or future timestamp" % workflow["path"], file=sys.stderr)
                continue
            seen_ids.add(str(run_id))
            completed.append((item, moment))
        if not completed:
            print(
                "heal: %s has no run history on main yet; new workflows are left alone."
                % workflow["name"]
            )
            continue
        completed.sort(key=lambda pair: pair[1], reverse=True)
        newest, moment = completed[0]
        newest_conclusion = _run_text(newest, "conclusion")
        if newest_conclusion in SKIPPED_CONCLUSIONS:
            print(
                "heal: %s last run was skipped by the runner quota or billing (%s); "
                "not counted as a missed schedule."
                % (workflow["name"], newest_conclusion)
            )
            continue
        age_seconds = max(0.0, (now - moment).total_seconds())
        if age_seconds <= (2 * gap + GAP_TOLERANCE_MINUTES) * 60:
            print(
                "heal: %s last run %s old, inside expected gap %s; skipped."
                % (
                    workflow["name"],
                    _duration(age_seconds / 60.0),
                    _duration(2 * gap),
                )
            )
            continue
        age = int(age_seconds // 60)
        reason = _quota_or_billing_reason(client, repo, _run_id(newest.get("id")))
        if reason:
            print(
                "heal: %s last run was skipped by the runner quota or billing "
                "(GitHub reported a quota or billing stop); not counted as a missed schedule."
                % workflow["name"]
            )
            continue
        dispatch_path = "/repos/%s/actions/workflows/%s/dispatches" % (repo, encoded)
        try:
            client.post(dispatch_path, {"ref": "main"})
        except LimitReached:
            print("heal: API rate limit reached; stopped before dispatching %s." % workflow["name"])
            if changed:
                try:
                    save_state(args.state, state, root)
                except (InputError, OSError) as error:
                    print("Error: %s: cannot save state (%s)" % (args.state, _short(error, 300)), file=sys.stderr)
                    return 1
            return 0
        except Exception as error:  # noqa: BLE001 - a repair miss must not fail the check
            print("heal: dispatch failed for %s (%s); skipped." % (workflow["name"], _short(error, 300)))
            continue
        stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        state["dispatches"][key] = stamp
        state["dispatches"][self_check_key(repo, workflow, now)] = stamp
        dispatched.add(key)
        changed = True
        try:
            save_state(args.state, trim_state(state), root)
        except (InputError, OSError) as error:
            print("Error: %s: cannot save state (%s)" % (args.state, _short(error, 300)), file=sys.stderr)
            return 1
        print("heal: %s is %d minutes old; dispatched." % (workflow["name"], age))
    return 1 if gap_errors else 0


def main(argv=None):
    parser = PlainArgumentParser(description="Dispatch scheduled workflows that missed their ticks.")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--root", default=".")
    parser.add_argument("--state", default="status/heal.json")
    parser.add_argument("--event", default=os.environ.get("GITHUB_EVENT_NAME", ""))
    parser.add_argument("--self-workflow", default=os.environ.get("GITHUB_WORKFLOW_REF", ""))
    parser.add_argument("--self-name", default=os.environ.get("GITHUB_WORKFLOW", ""))
    parser.add_argument("--cooldown-minutes", type=int, default=DEFAULT_COOLDOWN_MINUTES)
    parser.add_argument(
        "--own-repo",
        action="store_true",
        help="heal only the repository this run is in and keep one summary issue in place",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print what would be dispatched and write no dispatch, state or issue",
    )
    try:
        args = parser.parse_args(argv)
    except ValueError as error:
        print("Error: %s" % _short(error, 240), file=sys.stderr)
        return 1
    if not args.own_repo and args.event.strip() != "schedule":
        print("heal: skipped: event is %s, not schedule." % (args.event.strip() or "unset"))
        return 0
    token = ""
    for name in TOKEN_ENV_NAMES:
        token = os.environ.get(name, "").strip()
        if token:
            break
    if not token:
        print("heal: GH_TOKEN or GITHUB_TOKEN is not set; cannot dispatch missed schedules.")
        return 0
    try:
        return run(args, client=Client(token))
    except Exception as error:  # noqa: BLE001 - a repair miss must not fail the check
        print("heal: cannot dispatch missed schedules (%s); skipped." % _short(error, 300))
        return 0


# --- P62 checker -----------------------------------------------------------


def _checker_text(path):
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read()
    except (OSError, UnicodeDecodeError):
        return None


def _line_of(text, needle):
    index = text.find(needle)
    if index < 0:
        return 1
    return text.count("\n", 0, index) + 1


def _thirty_minute_cron_problem(crons):
    if not crons:
        return "workflow has no on.schedule cron; add a 30-minute schedule"
    try:
        pairs = set()
        for cron in crons:
            fields = cron.split()
            if len(fields) != 5:
                raise ValueError("cron must have 5 fields")
            hours = expand(fields[1], 0, 23)
            minutes = expand(fields[0], 0, 59)
            for hour in hours:
                for minute in minutes:
                    pairs.add((hour, minute))
    except Exception as error:  # noqa: BLE001 - unreadable cron is a P62 finding
        return "cannot parse workflow cron: %s" % _short(error, 120)
    for hour in range(24):
        minutes = sorted(minute for h, minute in pairs if h == hour)
        if not minutes:
            return "schedule does not fire in UTC hour %02d; it must run every 30 minutes" % hour
        gaps = []
        for index, minute in enumerate(minutes):
            following = minutes[index + 1] if index + 1 < len(minutes) else minutes[0] + 60
            gaps.append(following - minute)
        if max(gaps) > 30:
            return (
                "schedule fires every %d minutes at UTC; it must run every 30 minutes"
                % max(gaps)
            )
    return None


def check_findings(root, repo_name=""):
    """Return P62 findings for the canonical own-repo healer."""
    root = os.path.abspath(root)
    script_path = os.path.join(root, *SCRIPT_REL.split("/"))
    workflow_path = os.path.join(root, *SELF_WORKFLOW.split("/"))
    test_path = os.path.join(root, *TEST_REL.split("/"))
    # Only the canonical repo carries the script and its safety test. Carrier repos
    # carry the shared workflow, and P63 checks it there.
    if not os.path.isfile(script_path) and not os.path.isfile(test_path):
        return []

    def label(rel):
        return "%s/%s" % (repo_name, rel) if repo_name else rel

    findings = []
    if not os.path.isfile(script_path):
        findings.append((label(SCRIPT_REL), 1, RULE, "shared schedule healer script is missing (K-81)."))
    if not os.path.isfile(workflow_path):
        findings.append(
            (
                label(SELF_WORKFLOW),
                1,
                RULE,
                "own-repo schedule healer workflow is missing; add a 30-minute "
                "workflow at .github/workflows/heal-schedules.yml (K-81).",
            )
        )
    if os.path.isfile(script_path):
        script_text = _checker_text(script_path)
        if script_text is None:
            findings.append(
                (label(SCRIPT_REL), 1, RULE, "healer script cannot be read (K-81).")
            )
        else:
            checks = (
                (r"--own-repo", "healer script must accept --own-repo (K-81).", "--own-repo"),
                (r"--dry-run", "healer script must accept --dry-run so a manual run writes nothing (K-81).", "--dry-run"),
                (r"(?m)^DEFAULT_COOLDOWN_MINUTES\s*=\s*60\s*$", "DEFAULT_COOLDOWN_MINUTES must stay 60: the same workflow must not be dispatched twice inside one hour (K-81).", "DEFAULT_COOLDOWN_MINUTES"),
                (r"(?m)^ISSUE_TITLE\s*=\s*['\"]Missed schedule healing['\"]\s*$", "healer script must keep the in-place summary issue title 'Missed schedule healing' (K-81).", "ISSUE_TITLE"),
                (r"(?m)^ISSUE_MARKER\s*=\s*['\"]<!-- schedule-heal-summary -->['\"]\s*$", "healer script must keep the summary issue marker <!-- schedule-heal-summary --> (K-81).", "ISSUE_MARKER"),
                (r"inside expected gap", "own-repo healer must skip a job still inside its expected cron gap (K-81).", "inside expected gap"),
                (r"this is the healer workflow", "own-repo healer must skip itself and never dispatch the healer workflow (K-81).", "this is the healer workflow"),
                (r"GITHUB_REPOSITORY", "own-repo healer must refuse a repository other than the one it runs in (K-81).", "GITHUB_REPOSITORY"),
                (r"(?m)^ACTIVE_RUN_STATUSES\s*=\s*\([^)]*['\"]queued['\"][^)]*['\"]in_progress['\"]", "own-repo healer must treat queued and in_progress runs as active so it skips a workflow whose newest run is queued or in progress (K-83).", "ACTIVE_RUN_STATUSES"),
                (r"newest run is queued or in progress", "own-repo healer must say when it skips a workflow whose newest run is queued or in progress (K-83).", "newest run is queued or in progress"),
                (r"active = _active_run_status\(payload\)", "own-repo healer must check every recent run for an active status, so a queued or running run is never dispatched again (K-83).", "active = _active_run_status"),
                (r"(?m)^SKIPPED_CONCLUSIONS\s*=\s*\([^)]*['\"]skipped['\"]", "healer must treat a skipped run as a skip conclusion, not a missed schedule (K-96).", "SKIPPED_CONCLUSIONS"),
                (r"last run was skipped by the runner quota or billing", "healer must skip a run skipped or blocked by the runner quota or billing with one plain line (K-96).", "last run was skipped by the runner quota or billing"),
                (r"new workflows are left alone", "healer must skip a workflow with no run history on main and state the rule (K-96).", "new workflows are left alone"),
                (r"dispatch failed for", "healer must report a failed dispatch, including HTTP 403 or 422, in one plain line and keep going (K-96).", "dispatch failed for"),
                (r"summary_facts_in\(", "own-repo healer must compare the issue facts so the issue is updated only when they change (K-96).", "summary_facts_in("),
                (r"same_facts and was_open", "own-repo healer must leave the summary issue alone when the facts did not change (K-96).", "same_facts and was_open"),
                (r"Schedule healing facts changed", "own-repo healer must add one comment when the issue facts change (K-96).", "Schedule healing facts changed"),
            )
            for pattern, message, needle in checks:
                if not re.search(pattern, script_text, re.M):
                    findings.append((label(SCRIPT_REL), _line_of(script_text, needle), RULE, message))
            old_query = "status=completed&" + "per_page=1"
            if old_query in script_text:
                findings.append(
                    (
                        label(SCRIPT_REL),
                        _line_of(script_text, old_query),
                        RULE,
                        "healer run query must not filter to completed runs; read recent runs "
                        "including queued and in_progress so a pending run is skipped (K-83).",
                    )
                )
    if os.path.isfile(workflow_path):
        workflow_value = _checker_text(workflow_path)
        if workflow_value is None:
            findings.append(
                (label(SELF_WORKFLOW), 1, RULE, "healer workflow cannot be read (K-81).")
            )
        else:
            crons = [cron.strip() for cron in CRON_LINE.findall(workflow_value)]
            problem = _thirty_minute_cron_problem(crons)
            if problem:
                findings.append(
                    (
                        label(SELF_WORKFLOW),
                        _line_of(workflow_value, "cron:"),
                        RULE,
                        problem + " (K-81).",
                    )
                )
            needed = (
                ".github/self-check/heal_missed_schedules.py",
                "--own-repo",
                "workflow_dispatch",
                "dry_run",
                "github.token",
                "actions: write",
                "issues: write",
                "contents: write",
                "$GITHUB_REPOSITORY",
                "GITHUB_TOKEN is not set",
            )
            for needle in needed:
                if needle not in workflow_value:
                    findings.append(
                        (
                            label(SELF_WORKFLOW),
                            _line_of(workflow_value, "name:"),
                            RULE,
                            "healer workflow is missing `%s`; it must use the built-in "
                            "token, own repository only, dry-run, dispatch and issue "
                            "write scopes (K-81)." % needle,
                        )
                    )
    if os.path.isfile(script_path) or os.path.isfile(workflow_path):
        test_value = _checker_text(test_path)
        names = set(re.findall(r"(?m)^\s*def\s+(test_[A-Za-z0-9_]+)\s*\(", test_value or ""))
        for required in REQUIRED_TESTS:
            if required not in names:
                findings.append(
                    (
                        label(TEST_REL),
                        1,
                        RULE,
                        "healer safety test `%s` is missing (K-81)." % required,
                    )
                )
    unique, seen = [], set()
    for item in findings:
        if item not in seen:
            seen.add(item)
            unique.append(item)
    unique.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
    return unique


def check(root, repo_name=""):
    return [
        "%s:%d: %s %s" % (label, line, rule, message)
        for label, line, rule, message in check_findings(root, repo_name)
    ]


if __name__ == "__main__":
    sys.exit(main())
