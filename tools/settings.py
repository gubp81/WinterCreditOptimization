#!/usr/bin/env python3
"""Show or change runtime parameters without redeploying.

The function reads the Firestore document <STATE_COLLECTION>/settings on every
run, so a change applies within 5 minutes:

  python3 tools/settings.py keys                     # parameters you can change
  python3 tools/settings.py show
  python3 tools/settings.py set MIN_TEMP_C 16
  python3 tools/settings.py set PAUSE_UNTIL 2026-12-15T22:00
  python3 tools/settings.py unset MIN_TEMP_C        # back to the deployed value

Needs Application Default Credentials (Cloud Shell has them) and
google-cloud-firestore. The project comes from --project, PROJECT_ID or
GOOGLE_CLOUD_PROJECT.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hydroqc.config import RUNTIME_KEYS, ConfigError, Settings  # noqa: E402

# Keys whose validation needs secrets; the function validates them on its next run.
NEEDS_SECRETS = {"NEST_ENABLED", "TESLA_MODE"}


def validate(values: dict[str, str]) -> None:
    probe = {"NEST_ENABLED": "false", "TESLA_MODE": "disabled"}
    probe.update({k: str(v) for k, v in values.items() if k in RUNTIME_KEYS and k not in NEEDS_SECRETS})
    Settings.from_env(probe)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--project", default=os.environ.get("PROJECT_ID") or os.environ.get("GOOGLE_CLOUD_PROJECT"))
    parser.add_argument("--collection", default=os.environ.get("STATE_COLLECTION", "hydroqc"))
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("keys", help="list the parameters that can change at runtime")
    sub.add_parser("show", help="show the current runtime overrides")
    setter = sub.add_parser("set", help="set one parameter")
    setter.add_argument("key")
    setter.add_argument("value")
    unsetter = sub.add_parser("unset", help="remove one override")
    unsetter.add_argument("key")
    args = parser.parse_args()

    if args.command == "keys":
        print("\n".join(sorted(RUNTIME_KEYS)))
        return

    from google.cloud import firestore  # imported here so `keys` works without the SDK

    if not args.project:
        sys.exit("Set --project or PROJECT_ID")
    doc = firestore.Client(project=args.project).collection(args.collection).document("settings")
    snapshot = doc.get()
    current = (snapshot.to_dict() or {}) if snapshot.exists else {}

    if args.command == "show":
        if not current:
            print("No runtime overrides: the deployed configuration is in force.")
        for key in sorted(current):
            print(f"{key}={current[key]}")
        return

    key = args.key.upper()
    if key not in RUNTIME_KEYS:
        sys.exit(f"{key} cannot change at runtime. Run `keys` for the list; others need deploy/deploy.sh.")
    if args.command == "set":
        try:
            validate({**current, key: args.value})
        except ConfigError as exc:
            sys.exit(f"Not saved: {exc}")
        doc.set({key: args.value}, merge=True)
        print(f"{key}={args.value} saved; it applies on the next run (within 5 minutes).")
    else:
        if key in current:
            doc.update({key: firestore.DELETE_FIELD})
        print(f"{key} override removed.")


if __name__ == "__main__":
    main()
