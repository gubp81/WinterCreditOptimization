"""Optional push notifications through an ntfy-compatible endpoint (e.g. ntfy.sh).

NOTIFY_URL contains your topic name, which acts like a password on public
servers: keep it in Secret Manager and pick a long random topic.
"""

from __future__ import annotations

import logging
import urllib.request

from .httpclient import USER_AGENT


class Notifier:
    def __init__(self, url: str | None, token: str | None = None, log: logging.Logger | None = None):
        self.url = url
        self.token = token
        self.log = log or logging.getLogger("hydroqc")

    def send(self, title: str, message: str, priority: str = "default") -> None:
        if not self.url:
            return
        headers = {
            "Title": title.encode("ascii", "replace").decode("ascii"),
            "Priority": priority,
            "Tags": "zap",
            "User-Agent": USER_AGENT,
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        request = urllib.request.Request(
            self.url, data=message.encode("utf-8"), method="POST", headers=headers
        )
        try:
            with urllib.request.urlopen(request, timeout=10):
                pass
        except Exception as exc:  # notifications must never break the automation
            self.log.warning("Notification failed: %s", type(exc).__name__)
