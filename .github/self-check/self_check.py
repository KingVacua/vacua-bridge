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
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

API = "https://api.github.com"
DEFAULT_WINDOW = "02:00-03:00"
DEFAULT_TZ = "America/Chicago"
KEEPALIVE_PATH = ".github/keepalive.md"
MAX_HEALS_PER_RUN = 6
PER_WORKFLOW_RUNS = 5
MAX_STATE_ENTRIES = 400
EXIT_API_LIMIT = 3
MAX_INPUT_BYTES = 1024 * 1024
MIN_TIME = dt.datetime(2000, 1, 1, tzinfo=dt.timezone.utc)
FAILED = ("failure", "timed_out", "startup_failure")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
CRON_LINE = re.compile(r"^\s*-\s*cron:\s*['\"]?([^'\"#\n]+?)['\"]?\s*(?:#.*)?$", re.MULTILINE)
NAME_LINE = re.compile(r"^name:\s*(.+?)\s*$", re.MULTILINE)


class LimitReached(RuntimeError):
    """The token reached its API limit."""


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
    """Read one UTF-8 file with a size cap and no outside symlink."""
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
    """Write one UTF-8 file atomically inside its own folder."""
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


# --- the maintenance window ------------------------------------------------


def parse_window(text):
    """Return (start, end) minutes of the day for 'HH:MM-HH:MM'."""
    if not isinstance(text, str):
        raise ValueError("window must look like 02:00-03:00, got %r" % text)
    match = re.fullmatch(r"(\d{2}):(\d{2})-(\d{2}):(\d{2})", text.strip())
    if not match:
        raise ValueError("window must look like 02:00-03:00, got %r" % text)
    values = [int(match.group(index)) for index in range(1, 5)]
    if values[0] > 23 or values[2] > 23 or values[1] > 59 or values[3] > 59:
        raise ValueError("window time is out of range %r" % text)
    start = values[0] * 60 + values[1]
    end = values[2] * 60 + values[3]
    return start, end


def local_day_range(now, window, tz):
    """The UTC start and end of the local window on the local day of `now`.

    A repeated local hour (DST fall back) is covered from its first start to its
    last end. A nonexistent local time (DST spring forward) gives an empty
    window, so no action happens in an hour that did not exist.
    """
    try:
        zone = ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError) as error:
        raise ValueError("unknown time zone %r" % tz) from error
    local = now.astimezone(zone)
    start_minute, end_minute = parse_window(window)
    midnight = dt.datetime.combine(local.date(), dt.time(0, 0))
    start_naive = midnight + dt.timedelta(minutes=start_minute)
    if end_minute > start_minute:
        end_naive = midnight + dt.timedelta(minutes=end_minute)
    else:
        end_naive = midnight + dt.timedelta(minutes=end_minute + 24 * 60)

    def candidates(naive):
        found = []
        for fold in (0, 1):
            utc = naive.replace(tzinfo=zone, fold=fold).astimezone(dt.timezone.utc)
            if utc.astimezone(zone).replace(tzinfo=None) == naive and utc not in found:
                found.append(utc)
        return found

    starts = candidates(start_naive)
    ends = candidates(end_naive)
    if not starts or not ends:
        point = starts[0] if starts else (ends[0] if ends else None)
        if point is None:
            point = start_naive.replace(tzinfo=zone, fold=0).astimezone(dt.timezone.utc)
        return point, point
    return min(starts), max(ends)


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


def crons_of(text):
    return [cron.strip() for cron in CRON_LINE.findall(text)]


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
    """Every scheduled workflow in this checkout, one entry per workflow file."""
    root = os.path.abspath(root)
    folder = os.path.join(root, ".github", "workflows")
    base_rel = ".github/workflows"
    out = []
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
        if "schedule:" not in text:
            continue
        problem = schedule_problem(text)
        if not problem:
            problem = script_problem(text, root)
        if problem:
            _note_error(errors, rel, problem)
            continue
        crons = crons_of(text)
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
            "cron": unique[0],
            "crons": unique,
            "period_minutes": min(periods),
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


def fill_missing_main_runs(client, repo, workflows, runs):
    """Add newest runs for scheduled workflows absent from the repo-wide window."""
    if not isinstance(runs, list):
        return runs
    present = {run.get("path") for run in runs if isinstance(run, dict)}
    merged = list(runs)
    for workflow in workflows:
        path = workflow.get("path")
        if not isinstance(path, str) or path in present:
            continue
        target = workflow.get("file") or path.rsplit("/", 1)[-1]
        query = urllib.parse.urlencode(
            {"branch": "main", "per_page": str(PER_WORKFLOW_RUNS)}
        )
        listing = client.get(
            "/repos/%s/actions/workflows/%s/runs?%s"
            % (
                urllib.parse.quote(str(repo).strip("/"), safe="/"),
                urllib.parse.quote(str(target), safe=""),
                query,
            )
        ) or {}
        extra = listing.get("workflow_runs") if isinstance(listing, dict) else None
        if not isinstance(extra, list):
            continue
        for run in extra:
            if isinstance(run, dict):
                copy = dict(run)
                copy.setdefault("path", path)
                merged.append(copy)
        present.add(path)
    merged.sort(
        key=lambda run: str(
            run.get("created_at") or run.get("run_started_at") or ""
        )
        if isinstance(run, dict)
        else "",
        reverse=True,
    )
    return merged


def _run_id(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    text = str(value).strip()
    return text if text and not isinstance(value, (dict, list)) else None


def assess(repo, workflows, runs, now):
    """Compare this repo's scheduled workflows with its newest valid runs."""
    skipped = []
    if not isinstance(runs, list):
        skipped.append({"workflow": "-", "reason": "runs response is not a list"})
        runs = []
    valid = []
    seen_ids = set()
    for run in runs:
        if not isinstance(run, dict):
            skipped.append({"workflow": "-", "reason": "skipped a run that is not an object"})
            continue
        path = run.get("path")
        if not isinstance(path, str) or not path.endswith((".yml", ".yaml")):
            skipped.append({"workflow": "-", "reason": "skipped a run with an unreadable workflow path"})
            continue
        run_id = _run_id(run.get("id"))
        if run_id is None:
            skipped.append({"workflow": _short(path, 120), "reason": "skipped a run with no readable id"})
            continue
        key = str(run_id)
        if key in seen_ids:
            skipped.append({"workflow": _short(path, 120), "reason": "skipped duplicate run id %s" % key})
            continue
        conclusion = run.get("conclusion")
        if conclusion is not None and not isinstance(conclusion, str):
            skipped.append({"workflow": _short(path, 120), "reason": "skipped a run with an unreadable conclusion"})
            continue
        raw_started = run.get("created_at")
        if raw_started is None or raw_started == "":
            raw_started = run.get("run_started_at")
        started = _parse_time(raw_started, now) if raw_started not in (None, "") else None
        if started is None:
            skipped.append({"workflow": _short(path, 120), "reason": "skipped a run with an unreadable or future timestamp"})
            continue
        seen_ids.add(key)
        age = int((now - started).total_seconds() / 60)
        valid.append((run, age, started))

    newest = valid[0][0] if valid else None
    by_file = {}
    for run, age, started in valid:
        by_file.setdefault(run["path"], (run, age, started))
    late, failed = [], []
    for workflow in workflows:
        found = by_file.get(workflow["path"])
        if found is None:
            late.append({"workflow": workflow["name"], "file": workflow["file"], "last": None, "reason": "no run on main"})
            continue
        run, age, started = found
        if run.get("conclusion") in FAILED:
            failed.append({"workflow": workflow["name"], "run_id": run["id"], "conclusion": run["conclusion"]})
        elif workflow["period_minutes"] and age > 2 * workflow["period_minutes"]:
            late.append({
                "workflow": workflow["name"],
                "file": workflow["file"],
                "last": started.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "reason": "quiet for %d minutes" % age,
            })
    newest_summary = None
    if newest is not None:
        name = newest.get("name")
        sha = newest.get("head_sha")
        conclusion = newest.get("conclusion") or newest.get("status")
        started_at = newest.get("created_at")
        newest_summary = {
            "workflow": _short(name, 120) if isinstance(name, str) else None,
            "sha": sha[:7] if isinstance(sha, str) else "",
            "conclusion": _short(conclusion, 60) if isinstance(conclusion, str) else None,
            "started_at": _short(started_at, 60) if isinstance(started_at, str) else None,
        }
    return {
        "repo": repo,
        "newest": newest_summary,
        "late": late,
        "failed": failed,
        "healed": [],
        "skipped": skipped,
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
    if not isinstance(state, dict) or not isinstance(state.get("dispatches"), dict):
        raise ValueError("state is not an object with a dispatches object")
    listing = client.get("/repos/%s/actions/workflows?per_page=100" % repo) or {}
    if not isinstance(listing, dict) or not isinstance(listing.get("workflows"), list):
        if skipped is not None:
            skipped.append({"workflow": "-", "reason": "workflow listing is not a list"})
        return healed
    by_file = {}
    for item in listing["workflows"]:
        if not isinstance(item, dict):
            continue
        path = item.get("path")
        state_name = item.get("state")
        if not isinstance(path, str) or not isinstance(state_name, str):
            continue
        by_file[path] = item
    performed = 0
    for workflow in workflows:
        if performed >= limit:
            break
        item = by_file.get(workflow["path"])
        if not item or item.get("state") != "disabled_inactivity":
            continue
        item_id = _run_id(item.get("id"))
        if item_id is None:
            if skipped is not None:
                skipped.append({"workflow": workflow["name"], "reason": "workflow has no readable id"})
            continue
        key = "%s|%s|enable" % (repo, workflow["file"])
        if key in state["dispatches"]:
            continue
        try:
            client.put("/repos/%s/actions/workflows/%s/enable" % (repo, urllib.parse.quote(str(item_id), safe="")))
        except NotFound as error:
            if skipped is not None:
                skipped.append({"workflow": workflow["name"], "reason": _short(error, 300)})
            state["dispatches"][key] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
            continue
        state["dispatches"][key] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        healed.append({"workflow": workflow["name"], "action": "enable"})
        performed += 1
    return healed


def heal(client, report, state, now):
    """One re-run or one dispatch per problem. Never the same thing twice."""
    if not isinstance(state, dict) or not isinstance(state.get("reruns"), dict) or not isinstance(state.get("dispatches"), dict):
        raise ValueError("state is not an object with reruns and dispatches objects")
    # Enables done before this call count toward the same per-run budget.
    used = len(report["healed"])
    performed = 0
    for item in report["failed"]:
        run_id = _run_id(item.get("run_id") if isinstance(item, dict) else None)
        if run_id is None:
            report["skipped"].append({"workflow": _short(item.get("workflow") if isinstance(item, dict) else "-", 120), "reason": "run has no readable id"})
            continue
        key = "%s|%s|%s" % (report["repo"], item["workflow"], run_id)
        if used >= MAX_HEALS_PER_RUN or key in state["reruns"]:
            continue
        try:
            client.post("/repos/%s/actions/runs/%s/rerun" % (report["repo"], urllib.parse.quote(str(run_id), safe="")))
        except NotFound as error:
            report["skipped"].append({"workflow": _short(item["workflow"], 120), "reason": _short(error, 300)})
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
        if not isinstance(target, str) or not target or "/" in target or "\\" in target:
            report["skipped"].append({"workflow": item.get("workflow") or "-", "reason": "workflow file is missing or not a file name"})
            continue
        try:
            client.post(
                "/repos/%s/actions/workflows/%s/dispatches"
                % (report["repo"], urllib.parse.quote(target, safe="")),
                {"ref": "main"},
            )
        except NotFound as error:
            # A workflow without `workflow_dispatch` cannot be dispatched. Say so.
            # Only a 404 is a skip. Other errors and a rate limit must stop the run.
            report["skipped"].append({"workflow": _short(item["workflow"], 120), "reason": _short(error, 300)})
            state["dispatches"][key] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
            continue
        state["dispatches"][key] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        report["healed"].append({"workflow": item["workflow"], "action": "dispatch"})
        used += 1
        performed += 1
    return performed


# --- files -----------------------------------------------------------------


def load_state(path, root, now=None):
    """Load the heal state, refusing corrupt or unsafe input with one error."""
    path = os.path.abspath(path)
    if not _inside(root, path):
        raise InputError(path, "resolves outside the repository")
    default = {"reruns": {}, "dispatches": {}}
    if not os.path.lexists(path):
        return default
    text = _read_text(path, base=root)
    if not text.strip():
        raise InputError(path, "is empty")
    try:
        loaded = json.loads(text)
    except ValueError:
        raise InputError(path, "is not valid JSON")
    if not isinstance(loaded, dict):
        raise InputError(path, "must be a JSON object")
    unknown = sorted(set(loaded) - set(default))
    if unknown:
        raise InputError(path, "has an unknown field %s" % _short(unknown[0], 60))
    now = now or dt.datetime.now(dt.timezone.utc)
    state = {}
    for key in ("reruns", "dispatches"):
        value = loaded.get(key)
        if not isinstance(value, dict):
            raise InputError(path, "field %s must be an object" % key)
        clean = {}
        for entry_key, stamp in value.items():
            if not isinstance(entry_key, str) or not entry_key.strip() or len(entry_key) > 500:
                raise InputError(path, "has an unreadable state key in %s" % key)
            parsed = _parse_time(stamp, now)
            if parsed is None:
                raise InputError(path, "has an unreadable or future timestamp for %s" % _short(entry_key, 60))
            clean[entry_key] = stamp.strip()
        state[key] = clean
    return state


def save_state(path, state, root):
    path = os.path.abspath(path)
    if not _inside(root, path):
        raise InputError(path, "resolves outside the repository")
    text = json.dumps(state, indent=2, sort_keys=True) + "\n"
    _write_text(path, text, base=root)


def trim_state(state):
    if not isinstance(state, dict):
        return {"reruns": {}, "dispatches": {}}
    for key in ("reruns", "dispatches"):
        value = state.get(key)
        if not isinstance(value, dict):
            state[key] = {}
            continue
        items = sorted(value.items(), key=lambda pair: str(pair[1]))
        state[key] = dict(items[-MAX_STATE_ENTRIES:])
    return state


def write_status(path, payload, root=None):
    """Write this repo's status file atomically. True when the text changed."""
    path = os.path.abspath(path)
    if root is not None and not _inside(root, path):
        raise InputError(path, "resolves outside the repository")
    text = json.dumps(payload, indent=2, sort_keys=False) + "\n"
    old = None
    if os.path.lexists(path):
        old = _read_text(path, base=root)
        if not old.strip():
            raise InputError(path, "existing status file is empty")
        try:
            previous = json.loads(old)
        except ValueError:
            raise InputError(path, "existing status file is not valid JSON")
        if not isinstance(previous, dict):
            raise InputError(path, "existing status file must be a JSON object")
        if previous.get("repos") == payload["repos"] and previous.get("maintenance") == payload["maintenance"]:
            text = old
    _write_text(path, text, base=root)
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
    """One self-check run for one repository, serialized by a state lock."""
    now = now or dt.datetime.now(dt.timezone.utc)
    if not isinstance(args.repo, str) or not REPO_RE.fullmatch(args.repo) or args.repo in ("..", "."):
        raise InputError(args.repo, "repo must look like owner/name")
    root = os.path.abspath(args.root)
    if not os.path.isdir(root):
        raise InputError(args.root, "is not a directory")
    lock = acquire_state_lock(args.state)
    if lock is None:
        print("self-check: skipped: another run holds the state lock.")
        return 0
    try:
        return _run_locked(args, now, client)
    finally:
        release_state_lock(lock)


def _run_locked(args, now=None, client=None):
    """One self-check run for one repository."""
    now = now or dt.datetime.now(dt.timezone.utc)
    root = os.path.abspath(args.root)
    start, end = local_day_range(now, args.window, args.tz)
    inside = in_window(now, args.window, args.tz)
    workflow_errors = []
    workflows = scheduled_workflows(root, now, workflow_errors)
    if workflow_errors:
        for rel, reason in workflow_errors:
            print("Error: %s: %s" % (os.path.join(args.root, rel), reason), file=sys.stderr)
        return 1
    if not workflows:
        print("Error: %s: no scheduled workflows found" % os.path.join(args.root, ".github", "workflows"), file=sys.stderr)
        return 1
    state = trim_state(load_state(args.state, root, now))
    if getattr(args, "summary", ""):
        summary_abs = os.path.abspath(args.summary)
        if not _inside(root, summary_abs):
            raise InputError(args.summary, "resolves outside the repository")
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
            if not isinstance(listing, dict):
                raise InputError("GitHub runs response", "must be a JSON object")
            runs = listing.get("workflow_runs")
            if not isinstance(runs, list):
                raise InputError("GitHub runs response", "field workflow_runs must be a list")
            runs = fill_missing_main_runs(client, args.repo, workflows, runs)
            report = assess(args.repo, workflows, runs, now)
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
    write_status(args.status, payload, root)
    save_state(args.state, state, root)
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
        lines.append("- healed: %s (%s)" % (_short(item["workflow"], 120), _short(item["action"], 60)))
    for item in report["skipped"]:
        lines.append("- skipped: %s (%s)" % (_short(item["workflow"], 120), _short(item["reason"], 300)))
    text = "\n".join(lines) + "\n"
    print(text)
    if getattr(args, "summary", ""):
        summary_path = os.path.abspath(args.summary)
        old_summary = _read_text(summary_path, base=root) if os.path.lexists(summary_path) else ""
        _write_text(summary_path, old_summary + text, base=root)
    return EXIT_API_LIMIT if limit else 0


def keepalive(args, now=None):
    now = now or dt.datetime.now(dt.timezone.utc)
    today = now.strftime("%Y-%m-%d")
    base = os.getcwd()
    path = os.path.abspath(args.path)
    if not _inside(base, path):
        raise InputError(args.path, "resolves outside the repository")
    old = ""
    if os.path.lexists(path):
        old = _read_text(path, base=base)
        if not old.strip():
            raise InputError(path, "is empty")
    text = keepalive_text(old, today)
    if text is None:
        print("%s: already kept alive today" % args.path)
        return 0
    _write_text(path, text, base=base)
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
# Status snapshots and the keepalive line go to the unprotected `status` branch;
# they are never committed to `main`.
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
    # Both jobs commit to the unprotected `status` branch. This group is shared
    # with the other status writers, so only one writer pushes at a time.
    concurrency:
      group: status-writers-main
      cancel-in-progress: false
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1  # v7.0.1
        with:
          persist-credentials: false

      - name: Load the latest status files from the status branch
        run: |
          set -Eeuo pipefail
          mkdir -p status
          if git fetch --quiet --depth=1 origin status:refs/remotes/origin/status 2>/dev/null; then
            for file in status/health.json status/heal.json; do
              if git cat-file -e "origin/status:$file" 2>/dev/null; then
                git show "origin/status:$file" > "$file"
              fi
            done
          fi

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
          mkdir -p status
          cp status/health.json "$RUNNER_TEMP/health.json"
          cp status/heal.json "$RUNNER_TEMP/heal.json"
          # The token reaches git through a local config file, never argv.
          git config --local http.https://github.com/.extraheader \
            "AUTHORIZATION: basic $(printf 'x-access-token:%s' "$GH_TOKEN" | base64 -w0)"
          # Take the status branch when it exists; create it from this commit once.
          if git fetch --quiet --depth=1 origin status:refs/remotes/origin/status 2>/dev/null; then
            git checkout -f -q -B status origin/status
          else
            git checkout -f -q -B status
          fi
          mkdir -p status
          cp "$RUNNER_TEMP/health.json" status/health.json
          cp "$RUNNER_TEMP/heal.json" status/heal.json
          git add -A -- status
          if git diff --cached --quiet; then
            echo "The status on the status branch is already current."
          else
            git commit -q -m "self-check: refresh health status"
            if git push --quiet origin HEAD:status 2> "$RUNNER_TEMP/status-push.err"; then
              echo "Status pushed to the status branch."
            else
              cat "$RUNNER_TEMP/status-push.err" >&2
              # The status branch moved while this job ran. Re-sync with it,
              # keep this run's status files, and try once more.
              echo "Push rejected; re-syncing with origin/status and retrying once."
              cp status/health.json "$RUNNER_TEMP/health.json"
              cp status/heal.json "$RUNNER_TEMP/heal.json"
              if git fetch --quiet --depth=1 origin status:refs/remotes/origin/status 2>/dev/null; then
                git reset --hard --quiet origin/status
              fi
              mkdir -p status
              cp "$RUNNER_TEMP/health.json" status/health.json
              cp "$RUNNER_TEMP/heal.json" status/heal.json
              git add -A -- status
              if git diff --cached --quiet; then
                echo "The status on the status branch is already current."
              else
                git commit -q -m "self-check: refresh health status"
                if git push --quiet origin HEAD:status 2> "$RUNNER_TEMP/status-push.err"; then
                  echo "Status pushed to the status branch on the second try."
                else
                  cat "$RUNNER_TEMP/status-push.err" >&2
                  if grep -qE "Protected branch update failed|required status checks are expected" "$RUNNER_TEMP/status-push.err"; then
                    # The status branch is protected and requires status checks
                    # that this token push cannot satisfy. Keep this run green
                    # and report that the status files stayed at the old commit.
                    echo "::warning title=Status not written::the status branch is protected and requires status checks that this token push cannot satisfy. The status files stay at the last committed copy."
                  else
                    echo "::error title=Status not written::The self-check status could not be pushed to the status branch after one retry."
                    git config --local --unset http.https://github.com/.extraheader
                    exit 1
                  fi
                fi
              fi
            fi
          fi
          git config --local --unset http.https://github.com/.extraheader

  keepalive:
    name: Monthly keepalive
    permissions:
      contents: write   # commit .github/keepalive.md
    if: github.event.schedule == '{keepalive_cron}'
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
          if git fetch --quiet --depth=1 origin status:refs/remotes/origin/status 2>/dev/null; then
            if git cat-file -e "origin/status:.github/keepalive.md" 2>/dev/null; then
              git show "origin/status:.github/keepalive.md" > .github/keepalive.md
            fi
          fi
          python3 .github/self-check/self_check.py keepalive --path .github/keepalive.md
          if git diff --quiet -- .github/keepalive.md; then
            echo "The keepalive file already has this month's line."
            exit 0
          fi
          cp .github/keepalive.md "$RUNNER_TEMP/keepalive.md"
          # The token reaches git through a local config file, never argv.
          git config --local http.https://github.com/.extraheader \
            "AUTHORIZATION: basic $(printf 'x-access-token:%s' "$GH_TOKEN" | base64 -w0)"
          # Take the status branch when it exists; create it from this commit once.
          if git fetch --quiet --depth=1 origin status:refs/remotes/origin/status 2>/dev/null; then
            git checkout -f -q -B status origin/status
          else
            git checkout -f -q -B status
          fi
          cp "$RUNNER_TEMP/keepalive.md" .github/keepalive.md
          git add -- .github/keepalive.md
          git commit -q -m "keepalive: monthly touch"
          if git push --quiet origin HEAD:status 2> "$RUNNER_TEMP/keepalive-push.err"; then
            echo "Keepalive pushed to the status branch."
          else
            cat "$RUNNER_TEMP/keepalive-push.err" >&2
            # The status branch moved while this job ran. Re-sync with it,
            # keep this run's line, and try once more.
            echo "Push rejected; re-syncing with origin/status and retrying once."
            cp .github/keepalive.md "$RUNNER_TEMP/keepalive.md"
            if git fetch --quiet --depth=1 origin status:refs/remotes/origin/status 2>/dev/null; then
              git reset --hard --quiet origin/status
            fi
            cp "$RUNNER_TEMP/keepalive.md" .github/keepalive.md
            git add -- .github/keepalive.md
            if git diff --cached --quiet; then
              echo "The keepalive file on the status branch is already current."
            else
              git commit -q -m "keepalive: monthly touch"
              if git push --quiet origin HEAD:status 2> "$RUNNER_TEMP/keepalive-push.err"; then
                echo "Keepalive pushed to the status branch on the second try."
              else
                cat "$RUNNER_TEMP/keepalive-push.err" >&2
                if grep -qE "Protected branch update failed|required status checks are expected" "$RUNNER_TEMP/keepalive-push.err"; then
                  # The status branch is protected and requires status checks
                  # that this token push cannot satisfy. Keep this run green
                  # and report that the keepalive line stayed at the old commit.
                  echo "::warning title=Keepalive not written::the status branch is protected and requires status checks that this token push cannot satisfy. The keepalive line stays at the last committed copy."
                else
                  echo "::error title=Keepalive not written::The keepalive line could not be pushed to the status branch after one retry."
                  git config --local --unset http.https://github.com/.extraheader
                  exit 1
                fi
              fi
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


def _load_render_json(path, label):
    try:
        text = _read_text(path)
    except InputError as error:
        raise SystemExit("Error: %s: %s" % (path, error.reason))
    if not text.strip():
        raise SystemExit("Error: %s: is empty" % path)
    try:
        data = json.loads(text)
    except ValueError:
        raise SystemExit("Error: %s: is not valid JSON" % path)
    if not isinstance(data, dict):
        raise SystemExit("Error: %s: %s must be a JSON object" % (path, label))
    return data


def render(args, now=None):
    """Write the self-check workflow and script into one checkout per repo."""
    now = now or dt.datetime.now(dt.timezone.utc)
    contract = _load_render_json(args.contract, "contract")
    table = _load_render_json(args.table, "table")
    repos = contract.get("repos")
    if not isinstance(repos, dict) or not repos:
        raise SystemExit("Error: %s: field repos must be a non-empty object" % args.contract)
    known = {name for name in repos if isinstance(name, str) and REPO_RE.fullmatch(name)}
    entries = table.get("repos")
    if not isinstance(entries, list) or not entries:
        raise SystemExit("Error: %s: field repos must be a non-empty list" % args.table)
    out_root = os.path.abspath(args.out)
    written = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise SystemExit("Error: %s: has a repo entry that is not an object" % args.table)
        repo = entry.get("repo")
        if not isinstance(repo, str) or not REPO_RE.fullmatch(repo) or repo in ("..", "."):
            raise SystemExit("Error: %s: repo must look like owner/name" % args.table)
        if repo not in known:
            raise SystemExit("%s is in the table but not in the contract" % repo)
        plan = entry.get("self_check")
        if not isinstance(plan, dict):
            raise SystemExit("Error: %s: %s has no self_check object" % (args.table, repo))
        cron = plan.get("cron")
        keepalive_cron = plan.get("keepalive_cron")
        if not isinstance(cron, str) or not isinstance(keepalive_cron, str) or not cron.strip() or not keepalive_cron.strip():
            raise SystemExit("%s has no self_check cron in the table" % repo)
        if period_minutes(cron, now) <= 0 or period_minutes(keepalive_cron, now) <= 0:
            raise SystemExit("Error: %s: self_check cron cannot be read" % repo)
        name = repo.split("/", 1)[1]
        if not name or name in (".", "..") or "/" in name or "\\" in name:
            raise SystemExit("Error: %s: repo name is not a safe folder name" % repo)
        target = os.path.join(out_root, name)
        if not _inside(out_root, target):
            raise SystemExit("Error: %s: output folder resolves outside --out" % repo)
        _write_text(
            os.path.join(target, ".github", "workflows", "self-check.yml"),
            workflow_text(cron, keepalive_cron),
            base=out_root,
        )
        own = _read_text(os.path.abspath(__file__))
        _write_text(os.path.join(target, ".github", "self-check", "self_check.py"), own, base=out_root)
        heal_source = os.path.join(os.path.dirname(os.path.abspath(__file__)), "heal_missed_schedules.py")
        if not os.path.isfile(heal_source):
            raise SystemExit("Error: heal_missed_schedules.py is missing next to self_check.py")
        _write_text(
            os.path.join(target, ".github", "self-check", "heal_missed_schedules.py"),
            _read_text(heal_source),
            base=out_root,
        )
        written.append(repo)
    print("Wrote the self-check for %d repos: %s" % (len(written), ", ".join(written)))
    return 0


def main(argv=None):
    parser = PlainArgumentParser(description="Keep one repository's own schedules alive.")
    sub = parser.add_subparsers(dest="command", required=True, parser_class=PlainArgumentParser)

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

    try:
        args = parser.parse_args(argv)
    except ValueError as error:
        print("Error: %s" % _short(error, 240), file=sys.stderr)
        return 1
    try:
        if args.command == "keepalive":
            return keepalive(args)
        if args.command == "render":
            return render(args)
        if args.summary and not _inside(os.path.abspath(args.root), os.path.abspath(args.summary)):
            if args.summary == os.environ.get("GITHUB_STEP_SUMMARY", ""):
                args.summary = ""
            else:
                print("Error: %s: resolves outside the repository" % args.summary, file=sys.stderr)
                return 1
        token = os.environ.get("GH_TOKEN", "").strip()
        if not token:
            print("Error: GH_TOKEN is not set. The self-check needs this repository's own token.", file=sys.stderr)
            return 1
        return run(args, client=Client(token))
    except (InputError, ValueError) as error:
        print("Error: %s" % _short(error, 500), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
