"""Cloud Run function entry point.

Cloud Scheduler calls it every 5 minutes in winter (reconcile) and once a month
all year (?task=keepalive). ?task=status returns the effective settings and the
plan for each announced event. The function only accepts authenticated calls.

Behaviour parameters can be changed at runtime in the Firestore document
<STATE_COLLECTION>/settings (see tools/settings.py); they apply on the next run.
"""

import json
import logging
import os

import functions_framework

from hydroqc.config import ConfigError, Settings, apply_runtime_overrides
from hydroqc.reconciler import build
from hydroqc.store import FirestoreStore

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
LOG = logging.getLogger("hydroqc")
SETTINGS_DOC = "settings"
RUNTIME_DOC = "runtime"


@functions_framework.http
def reconcile(request):
    task = (request.args.get("task") or "reconcile").lower()
    try:
        base = Settings.from_env()
    except ConfigError as exc:
        LOG.error("Configuration error: %s", exc)
        return _json({"error": f"configuration: {exc}"}, 500)
    store = FirestoreStore(base.state_collection)
    settings, warning = apply_runtime_overrides(base, os.environ, store.get(SETTINGS_DOC))
    reconciler = build(settings, store=store, log=LOG)
    _report_settings_warning(store, reconciler, warning)
    tasks = {"keepalive": reconciler.keepalive, "status": reconciler.status}
    report = tasks.get(task, reconciler.run)()
    if warning:
        report["settings_warning"] = warning
    LOG.info("report %s", json.dumps(report, default=str))
    return _json(report, 500 if report.get("errors") else 200)


def _report_settings_warning(store, reconciler, warning):
    """Log every time, notify once per distinct warning."""
    previous = store.get(RUNTIME_DOC).get("settings_warning")
    if warning:
        LOG.warning(warning)
    if warning != previous:
        store.set(RUNTIME_DOC, {"settings_warning": warning})
        if warning:
            reconciler.notifier.send("HydroQC settings", warning, priority="high")


def _json(body, status):
    return json.dumps(body, default=str), status, {"Content-Type": "application/json"}
