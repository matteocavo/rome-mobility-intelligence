"""After a successful Persist: one request that refreshes the retained public snapshot.

Runs as a separate, non-blocking workflow step (B1, issue #106). The Persist step has
already finished and reported, so nothing here can fail or delay it. One attempt, no
retries, no warm-up: the backend is awake and the warehouse is running because the
Persist step used both seconds earlier. Output is a fixed-vocabulary JSON line only:
never a body, URL, key or exception text.
"""

import json
import os
import sys
import time

from scripts.persist_current_predictions import (
    Client,
    OrchestrationError,
    classify_status,
    safe_error_code,
    safe_stage,
    safe_status,
)

PATH = "/predictions/current/retained-snapshot"
# Backend refresh budget (150 s) plus connection and response slack.
TIMEOUT_SECONDS = 170
OUTCOMES = frozenset(
    {
        "written",
        "monotonic_conflict",
        "skipped_not_newer",
        "skipped_busy",
        "busy",
        "not_built",
        "no_data",
        "not_saved",
        "disabled",
        "unavailable",
        "failed",
        "rejected_future",
        "rejected_size",
        "rejected_contract",
    }
)
# Outcomes that leave a valid, current retained snapshot in place.
SUCCESS = frozenset({"written", "monotonic_conflict", "skipped_not_newer"})


def refresh(client, clock=time.monotonic):
    started = clock()
    status, data = client.request(PATH, method="POST", timeout=TIMEOUT_SECONDS)
    event = {
        "stage": "retained_snapshot",
        "status": safe_status(status),
        "category": "success" if status == 200 else classify_status(status),
        "elapsed_ms": max(0, round((clock() - started) * 1000)),
    }
    if status == 200 and isinstance(data, dict):
        outcome = data.get("outcome")
        event["outcome"] = outcome if outcome in OUTCOMES else "unknown"
        duration = data.get("duration_ms")
        if type(duration) is int and 0 <= duration <= 600_000:
            event["build_ms"] = duration
    elif isinstance(data, dict):
        code = safe_error_code(data.get("error_code"))
        event["error_code"] = code or "unknown_error_code"
    return event


def write_step_summary(event, env=os.environ):
    target = env.get("GITHUB_STEP_SUMMARY")
    if not target:
        return
    rows = [
        (key, event[key])
        for key in (
            "status",
            "category",
            "failed_stage",
            "outcome",
            "error_code",
            "elapsed_ms",
            "build_ms",
        )
        if key in event
    ]
    text = "### Retained public snapshot (non-blocking)\n\n| Field | Value |\n|---|---|\n"
    text += "".join(f"| {k} | {v} |\n" for k, v in rows)
    try:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(text + "\n")
    except OSError:
        pass


def main():
    try:
        client = Client(
            os.environ.get("RMI_API_BASE_URL", ""), os.environ.get("RMI_SERVICE_API_KEY", "")
        )
        event = refresh(client)
    except OrchestrationError as error:
        event = {
            "stage": "retained_snapshot",
            "status": safe_status(error.status),
            "category": error.category,
            "failed_stage": safe_stage(error.stage),
        }
    except Exception:
        event = {"stage": "retained_snapshot", "status": 0, "category": "unknown"}
    print(json.dumps(event), file=sys.stderr)
    write_step_summary(event)
    if event.get("outcome") not in SUCCESS:
        raise SystemExit("Retained snapshot refresh did not complete (Persist unaffected)")


if __name__ == "__main__":
    main()
