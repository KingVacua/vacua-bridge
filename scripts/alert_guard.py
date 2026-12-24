#!/usr/bin/env python3
"""Fail when open code scanning or Dependabot alerts exist (rule P84, K-99).

This guard is read-only. It sends only GET requests to GitHub and never
changes an alert, a setting, a comment or a file in the repository.

It reads the two open alert lists for one repository:

    GET /repos/{owner}/{repo}/code-scanning/alerts?state=open&per_page=100
    GET /repos/{owner}/{repo}/dependabot/alerts?state=open&per_page=100

Exit 0 when both counts are 0. Exit 1 when either count is above 0, and print
both counts and the alert numbers. Exit 2 when the check itself cannot run,
for example a missing token, an HTTP error or a response that is not a list.

Dry run (no network, fake counts for tests and manual proof):

    python3 scripts/alert_guard.py --dry-run --code-count 2 \
        --dependabot-count 1 --code-numbers 14,15 --dependabot-numbers 7

Usage:
    python3 scripts/alert_guard.py --repo KingVacua/pre-push-audit

Plain Python 3, no third-party packages.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request

RULE = "P84"
CAUSE = "K-99"
PER_PAGE = 100
MAX_PAGES = 100
TIMEOUT_SECONDS = 30
DEFAULT_API = "https://api.github.com"
KINDS = {
    "code": ("code scanning", "code-scanning/alerts"),
    "dependabot": ("Dependabot", "dependabot/alerts"),
}


class GuardError(Exception):
    """The guard itself could not read a list or run the check."""


def parse_numbers(value):
    """Return a sorted tuple of alert numbers from a comma list."""
    text = str(value or "").strip()
    if not text:
        return ()
    numbers = []
    for part in text.replace(",", " ").split():
        token = part.strip().lstrip("#")
        if not token.isdigit():
            raise GuardError("alert number %r is not a positive whole number." % part)
        numbers.append(int(token))
    return tuple(sorted(set(numbers)))


def _number_suffix(numbers):
    if not numbers:
        return ""
    return " (%s)" % ", ".join("#%d" % number for number in numbers)


def compare(repo, code_numbers, dependabot_numbers):
    """Compare both open alert lists with 0 and return (ok, output lines)."""
    code_numbers = tuple(sorted(int(number) for number in code_numbers))
    dependabot_numbers = tuple(sorted(int(number) for number in dependabot_numbers))
    code_count = len(code_numbers)
    dependabot_count = len(dependabot_numbers)
    code_line = "open code scanning alerts: %d%s" % (code_count, _number_suffix(code_numbers))
    dependabot_line = "open Dependabot alerts: %d%s" % (
        dependabot_count,
        _number_suffix(dependabot_numbers),
    )
    if code_count == 0 and dependabot_count == 0:
        return True, [
            code_line,
            dependabot_line,
            "OK: %s has 0 open code scanning alerts and 0 open Dependabot alerts." % repo,
        ]
    message = (
        "%s has %d open code scanning alert(s)%s and %d open Dependabot alert(s)%s. "
        "Open each listed alert and fix or dismiss it in the same way as the 2026-12-24 cleanup."
        % (
            repo,
            code_count,
            _number_suffix(code_numbers),
            dependabot_count,
            _number_suffix(dependabot_numbers),
        )
    )
    return False, [
        code_line,
        dependabot_line,
        "::error title=Open security alerts::%s" % message,
    ]


def _http_get_json(url, token, kind):
    label = KINDS[kind][0]
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": "Bearer %s" % token,
            "User-Agent": "kingvacua-alert-guard",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            body = response.read()
            link = response.headers.get("Link", "")
    except urllib.error.HTTPError as error:
        detail = ""
        try:
            detail = error.read(300).decode("utf-8", "replace").replace("\n", " ").strip()
        except (AttributeError, OSError):
            detail = ""
        message = "%s alert list returned HTTP %s" % (label, getattr(error, "code", "error"))
        if detail:
            message += " (%s)" % detail
        raise GuardError(message + ".") from error
    except (urllib.error.URLError, OSError) as error:
        raise GuardError("%s alert list request failed (%s)." % (label, error)) from error
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeError, ValueError) as error:
        raise GuardError("%s alert list returned invalid JSON (%s)." % (label, error)) from error
    return data, _next_link(link)


def _next_link(header):
    """Return the rel=\"next\" URL from a Link response header, or None."""
    for part in (header or "").split(","):
        if 'rel="next"' not in part:
            continue
        match = re.search(r"<([^>]+)>", part)
        if match:
            return match.group(1)
    return None


def _alert_numbers(alerts, label):
    numbers = []
    for alert in alerts:
        if not isinstance(alert, dict):
            raise GuardError("%s alert list returned a row that is not an object." % label)
        number = alert.get("number")
        if isinstance(number, bool) or not isinstance(number, int) or number < 1:
            raise GuardError("%s alert list returned a row with no alert number." % label)
        numbers.append(number)
    return numbers


def list_alerts(repo, kind, token, api_url=DEFAULT_API, fetch=None):
    """Return the sorted open alert numbers for one list, with safe paging."""
    if kind not in KINDS:
        raise GuardError("unknown alert list %r." % kind)
    label, path = KINDS[kind]
    if fetch is None:
        fetch = _http_get_json
    numbers = []
    base = "%s/repos/%s/%s?state=open&per_page=%d" % (
        api_url.rstrip("/"),
        repo,
        path,
        PER_PAGE,
    )
    if kind == "code":
        # Code scanning accepts page numbers.
        for page in range(1, MAX_PAGES + 1):
            result = fetch("%s&page=%d" % (base, page), token, kind)
            data, _next = result if isinstance(result, tuple) else (result, None)
            if not isinstance(data, list):
                raise GuardError("%s alert list returned %s, not a list." % (label, type(data).__name__))
            numbers.extend(_alert_numbers(data, label))
            if len(data) < PER_PAGE:
                return tuple(sorted(set(numbers)))
        raise GuardError(
            "%s alert list did not end after %d pages of %d alerts." % (label, MAX_PAGES, PER_PAGE)
        )
    # Dependabot alerts use cursor pagination (no page parameter). Follow the
    # rel="next" Link URL; a repeated URL is an error, not an endless loop.
    url = base
    seen = set()
    for _page in range(1, MAX_PAGES + 1):
        if url in seen:
            raise GuardError("%s alert list repeated a page URL." % label)
        seen.add(url)
        result = fetch(url, token, kind)
        data, next_url = result if isinstance(result, tuple) else (result, None)
        if not isinstance(data, list):
            raise GuardError("%s alert list returned %s, not a list." % (label, type(data).__name__))
        numbers.extend(_alert_numbers(data, label))
        if len(data) < PER_PAGE or not next_url:
            return tuple(sorted(set(numbers)))
        url = next_url
    raise GuardError(
        "%s alert list did not end after %d pages of %d alerts." % (label, MAX_PAGES, PER_PAGE)
    )


def _fake_numbers(count, numbers, which):
    if count is None:
        count = len(numbers)
    if count < 0:
        raise GuardError("--%s-count must be 0 or more." % which)
    if numbers and count != len(numbers):
        raise GuardError(
            "--%s-count %d does not match the %d value(s) in --%s-numbers."
            % (which, count, len(numbers), which)
        )
    if not numbers and count > 0:
        numbers = tuple(range(1, count + 1))
    return numbers


def main(argv=None, fetch=None, environ=None):
    """Run the guard. Return 0 when clean, 1 on open alerts, 2 on error."""
    parser = argparse.ArgumentParser(
        description="Fail when open code scanning or Dependabot alerts exist (P84, K-99)."
    )
    parser.add_argument("--repo", default=None, help="repository as owner/name (default: GITHUB_REPOSITORY)")
    parser.add_argument("--api-url", default=None, help="GitHub API base URL (default: GITHUB_API_URL)")
    parser.add_argument("--dry-run", action="store_true", help="use fake counts and make no network call")
    parser.add_argument("--code-count", type=int, default=None, help="fake open code scanning alert count")
    parser.add_argument("--dependabot-count", type=int, default=None, help="fake open Dependabot alert count")
    parser.add_argument("--code-numbers", default="", help="fake code scanning alert numbers, comma separated")
    parser.add_argument("--dependabot-numbers", default="", help="fake Dependabot alert numbers, comma separated")
    args = parser.parse_args(argv)
    env = os.environ if environ is None else environ
    repo = args.repo or env.get("GITHUB_REPOSITORY") or ""
    if args.dry_run:
        try:
            code_numbers = _fake_numbers(
                args.code_count, parse_numbers(args.code_numbers), "code"
            )
            dependabot_numbers = _fake_numbers(
                args.dependabot_count, parse_numbers(args.dependabot_numbers), "dependabot"
            )
        except GuardError as error:
            print("::error title=Alert guard failed::%s" % error)
            return 2
        ok, lines = compare(repo or "dry-run repository", code_numbers, dependabot_numbers)
        for line in lines:
            print(line)
        return 0 if ok else 1
    if not repo or "/" not in repo:
        print("::error title=Alert guard failed::No repository; pass --repo owner/name or set GITHUB_REPOSITORY.")
        return 2
    token = env.get("GH_TOKEN") or env.get("GITHUB_TOKEN") or ""
    if not token:
        print("::error title=Alert guard failed::No token in GH_TOKEN or GITHUB_TOKEN; cannot read the alert lists.")
        return 2
    api_url = args.api_url or env.get("GITHUB_API_URL") or DEFAULT_API
    try:
        code_numbers = list_alerts(repo, "code", token, api_url=api_url, fetch=fetch)
        dependabot_numbers = list_alerts(repo, "dependabot", token, api_url=api_url, fetch=fetch)
    except GuardError as error:
        print("::error title=Alert guard failed::%s" % error)
        return 2
    ok, lines = compare(repo, code_numbers, dependabot_numbers)
    for line in lines:
        print(line)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
