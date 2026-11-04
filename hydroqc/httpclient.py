"""Tiny JSON-over-HTTPS helper built on the standard library."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Mapping

USER_AGENT = "hydroqc-wintercredit/0.1"


class HttpError(Exception):
    """Non-2xx response. The message never includes request headers or bodies."""

    def __init__(self, method: str, url: str, status: int, body: str):
        self.status = status
        self.body = body
        safe_url = url.split("?", 1)[0]
        super().__init__(f"{method} {safe_url} -> HTTP {status}: {body[:300]}")


def request_json(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    params: Mapping[str, str] | None = None,
    json_body: Any = None,
    form: Mapping[str, str] | None = None,
    timeout: float = 30,
) -> Any:
    """Send a request and return the decoded JSON body ({} when empty)."""
    if params:
        url = f"{url}{'&' if '?' in url else '?'}{urllib.parse.urlencode(params)}"
    all_headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    if headers:
        all_headers.update(headers)
    data = None
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        all_headers["Content-Type"] = "application/json"
    elif form is not None:
        data = urllib.parse.urlencode(form).encode("utf-8")
        all_headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=data, method=method, headers=all_headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        raise HttpError(method, url, exc.code, body) from None
    return json.loads(raw) if raw else {}
