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
USER_AGENT = "kingvacua-self-heal"
DEFAULT_COOLDOWN_MINUTES = 60
MAX_STATE_ENTRIES = 400
MAX_INPUT_BYTES = 1024 * 1024
MIN_TIME = dt.datetime(2000, 1, 1, tzinfo=dt.timezone.utc)
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
CRON_LINE = re.compile(r"^\s*-\s*cron:\s*['\"]?([^'\"#\n]+?)['\"]?\s*(?:#.*)?$", re.MULTILINE)
NAME_LINE = re.compile(r"^name:\s*(.+?)\s*$", re.MULTILINE)
SCHEDULE_LINE = re.compile(r"^\s*schedule:\s*(?:#.*)?$", re.MULTILINE)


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
        out.append({
            "name": name,
            "file": filename,
            "path": base_rel + "/" + filename,
            "crons": unique,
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


def load_state(path, root=None, now=None):
    state = {"reruns": {}, "dispatches": {}}
    path = os.path.abspath(path)
    if root is not None and not _inside(root, path):
        raise InputError(path, "resolves outside the repository")
    if not os.path.lexists(path):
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
            continue
        newest, moment = completed[0]
        age = int((now - moment).total_seconds() / 60)
        if age <= 2 * workflow["period_minutes"]:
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
    return 0


def main(argv=None):
    parser = PlainArgumentParser(description="Dispatch scheduled workflows that missed their ticks.")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--root", default=".")
    parser.add_argument("--state", default="status/heal.json")
    parser.add_argument("--event", default=os.environ.get("GITHUB_EVENT_NAME", ""))
    parser.add_argument("--self-workflow", default=os.environ.get("GITHUB_WORKFLOW_REF", ""))
    parser.add_argument("--self-name", default=os.environ.get("GITHUB_WORKFLOW", ""))
    parser.add_argument("--cooldown-minutes", type=int, default=DEFAULT_COOLDOWN_MINUTES)
    try:
        args = parser.parse_args(argv)
    except ValueError as error:
        print("Error: %s" % _short(error, 240), file=sys.stderr)
        return 1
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
        print("heal: cannot dispatch missed schedules (%s); skipped." % _short(error, 300))
        return 0


if __name__ == "__main__":
    sys.exit(main())
