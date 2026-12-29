#!/usr/bin/env python3
"""Shared GitHub API request helper with 403/429 retry and backoff.

Schedule health and pull request preflight both read the GitHub API with a
shared token. GitHub can answer with HTTP 403 when the token quota is used up,
or HTTP 429 for a secondary rate limit. This helper retries those responses
with backoff and reads the `x-ratelimit-remaining` and `retry-after` headers
so the wait follows GitHub's hint. It never turns a failed read into a clean
result: after the last attempt the HTTP error is raised with its reason.

Plain Python 3, no third-party packages.
"""

from __future__ import annotations

import time
import urllib.error
import urllib.request

DEFAULT_ATTEMPTS = 3
DEFAULT_BASE_DELAY = 0.5
MAX_DELAY_SECONDS = 300.0
# 403 is included because GitHub uses it for a used-up API quota. A plain 403
# still fails after the last attempt with its reason.
RETRY_STATUSES = (403, 429, 500, 502, 503, 504)


class RequestFailed(RuntimeError):
    """One GitHub API request failed after its bounded retries."""

    def __init__(self, message, code=None, headers=None, attempts=0):
        super().__init__(message)
        self.code = code
        self.headers = headers
        self.attempts = attempts


class ResponseTooLarge(RequestFailed):
    """One GitHub API response is larger than the caller's size limit."""


def short_reason(error, limit=240):
    """Collapse one error to a short plain line."""
    text = " ".join(str(error).split())
    if len(text) > limit:
        text = text[: max(0, limit - 3)].rstrip() + "..."
    return text


def header_value(headers, name):
    """Read one response header value without depending on letter case."""
    if headers is None:
        return None
    value = None
    try:
        value = headers.get(name)
    except Exception:  # noqa: BLE001 - odd header objects still get a second look
        value = None
    if value is None:
        target = str(name).lower()
        try:
            items = headers.items()
        except Exception:  # noqa: BLE001
            items = []
        for key, item in items:
            if str(key).lower() == target:
                value = item
                break
    if isinstance(value, (list, tuple)):
        value = value[0] if value else None
    if value is None:
        return None
    return str(value).strip()


def rate_limit_headers(headers):
    """Return the rate-limit header values that were present on a response."""
    found = {}
    for name in (
        "x-ratelimit-remaining",
        "retry-after",
        "x-ratelimit-reset",
        "x-ratelimit-limit",
    ):
        value = header_value(headers, name)
        if value is not None:
            found[name] = value
    return found


def retry_delay_seconds(error, attempt, base_delay=DEFAULT_BASE_DELAY):
    """Return the wait before the next try from Retry-After or backoff."""
    headers = getattr(error, "headers", None)
    retry_after = header_value(headers, "retry-after")
    if retry_after is not None:
        try:
            seconds = float(retry_after)
            if seconds >= 0:
                return min(seconds, MAX_DELAY_SECONDS)
        except ValueError:
            pass
    remaining = header_value(headers, "x-ratelimit-remaining")
    reset = header_value(headers, "x-ratelimit-reset")
    if remaining == "0" and reset is not None:
        try:
            wait = float(reset) - time.time()
            if wait > 0:
                return min(wait, MAX_DELAY_SECONDS)
            return 0.0
        except ValueError:
            pass
    delay = max(0.0, float(base_delay)) * (2 ** attempt)
    return min(delay, MAX_DELAY_SECONDS)


def _http_message(code, method, path, headers):
    """Build the plain HTTP error line and add any rate-limit header facts."""
    message = "HTTP %d on %s %s" % (code, method, path)
    info = rate_limit_headers(headers)
    details = []
    if "x-ratelimit-remaining" in info:
        details.append("x-ratelimit-remaining=%s" % info["x-ratelimit-remaining"])
    if "retry-after" in info:
        details.append("retry-after=%s" % info["retry-after"])
    if details:
        message += " (%s)" % ", ".join(details)
    return message


def request_bytes(
    url,
    headers=None,
    method="GET",
    data=None,
    timeout=30,
    opener=None,
    retry_attempts=DEFAULT_ATTEMPTS,
    base_delay=DEFAULT_BASE_DELAY,
    max_bytes=None,
    display_path=None,
    on_attempt=None,
    sleep=None,
):
    """Read one URL and return its bytes, with bounded 403/429 retry.

    `opener` defaults to `urllib.request.urlopen` at call time so tests can
    patch it. `display_path` is used in error lines instead of the full URL.
    `on_attempt` is called once per actual request attempt.
    """
    open_url = opener or urllib.request.urlopen
    attempts = max(1, int(retry_attempts or 1))
    path = display_path or url
    last_error = None
    for attempt in range(attempts):
        if on_attempt is not None:
            on_attempt()
        request = urllib.request.Request(
            url,
            data=data,
            headers=dict(headers or {}),
            method=method,
        )
        try:
            with open_url(request, timeout=timeout) as response:
                if max_bytes is None:
                    raw = response.read()
                else:
                    try:
                        raw = response.read(max_bytes + 1)
                    except TypeError:
                        raw = response.read()
            if max_bytes is not None and len(raw) > max_bytes:
                raise ResponseTooLarge(
                    "response on %s %s is larger than the %d-byte limit"
                    % (method, path, max_bytes),
                    attempts=attempt + 1,
                )
            return raw
        except ResponseTooLarge:
            raise
        except urllib.error.HTTPError as error:
            response_headers = getattr(error, "headers", None)
            last_error = RequestFailed(
                _http_message(error.code, method, path, response_headers),
                code=error.code,
                headers=response_headers,
                attempts=attempt + 1,
            )
            if error.code in RETRY_STATUSES and attempt + 1 < attempts:
                wait = retry_delay_seconds(error, attempt, base_delay)
                if wait > 0:
                    (sleep or time.sleep)(wait)
                continue
            raise last_error from error
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            last_error = RequestFailed(
                "network error: %s"
                % short_reason(getattr(error, "reason", error)),
                attempts=attempt + 1,
            )
            if attempt + 1 < attempts:
                wait = min(
                    max(0.0, float(base_delay)) * (2 ** attempt),
                    MAX_DELAY_SECONDS,
                )
                if wait > 0:
                    (sleep or time.sleep)(wait)
                continue
            raise last_error from error
        except RequestFailed:
            raise
        except Exception as error:  # noqa: BLE001 - one call failure is plain
            raise RequestFailed(
                "%s: %s" % (type(error).__name__, short_reason(error)),
                attempts=attempt + 1,
            ) from error
    raise last_error or RequestFailed("request failed", attempts=attempts)
