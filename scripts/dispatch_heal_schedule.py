#!/usr/bin/env python3
"""Dispatch the heal-schedules workflow from the low-frequency backstop.

`heal-schedules.yml` runs on a high-frequency 30-minute schedule, and GitHub
can drop that schedule along with other high-frequency schedules. The healer
cannot heal itself while its own schedule is dropped. `check-workflows.yml`
runs on every push to main and twice a day, so it calls this script to
dispatch the healer on a separate path that still fires.

Usage:
    python3 scripts/dispatch_heal_schedule.py --repo KingVacua/pre-push-audit

Plain Python 3, no third-party packages.
"""

from __future__ import annotations

import argparse
import os
import sys
import urllib.error
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import github_request  # noqa: E402

DEFAULT_WORKFLOW = ".github/workflows/heal-schedules.yml"
DEFAULT_REF = "main"
API_BASE = "https://api.github.com"


class DispatchError(RuntimeError):
    """The healer workflow could not be dispatched."""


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


def main(argv=None, opener=None):
    parser = argparse.ArgumentParser(
        description="Dispatch heal-schedules.yml from the low-frequency backstop."
    )
    parser.add_argument("--repo", required=True, help="repository owner/name")
    parser.add_argument(
        "--workflow",
        default=DEFAULT_WORKFLOW,
        help="workflow file to dispatch (default: .github/workflows/heal-schedules.yml)",
    )
    parser.add_argument("--ref", default=DEFAULT_REF, help="git ref (default: main)")
    args = parser.parse_args(argv)
    if "/" not in args.repo:
        print("Error: --repo must be owner/name.", file=sys.stderr)
        return 2
    try:
        path = dispatch(
            args.repo,
            workflow=args.workflow,
            ref=args.ref,
            opener=opener,
        )
    except (DispatchError, urllib.error.URLError, OSError) as error:
        print(
            "heal backstop: could not dispatch %s for %s: %s"
            % (args.workflow, args.repo, error),
            file=sys.stderr,
        )
        return 1
    print(
        "heal backstop: dispatched %s for %s on %s (%s)."
        % (args.workflow, args.repo, args.ref, path)
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
