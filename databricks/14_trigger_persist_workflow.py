# Databricks notebook source
# MAGIC %md
# MAGIC # 14 - Trigger the existing GitHub Persist workflow after a fully successful refresh
# MAGIC Runs only when ALL upstream tasks succeeded (`run_if: ALL_SUCCESS`).
# MAGIC One dispatch, no retry, no polling. Reads and writes no tables.
# MAGIC The token comes from a secret scope and is never printed.
# MAGIC Source admission (#93): before reading the token, the age of the snapshot published by
# MAGIC task 08 of this same run is computed now; a stale source is an explicit skip,
# MAGIC not a dispatch.

# COMMAND ----------

import json
import math
import re
import time
import urllib.error
import urllib.request
import uuid

REPO = "matteocavo/rome-mobility-intelligence"
WORKFLOW_FILE = "persist-current-predictions.yml"
REF = "main"
API_HOST = "api.github.com"
SECRET_SCOPE = "rmi_github"
SECRET_KEY = "persist_dispatch_token"
TIMEOUT_SECONDS = 20

# Source admission (#93). The backend gate itself (app/services/batch_scoring.py) is unchanged.
SOURCE_TASK_KEY = "scoring_input_08"
SOURCE_VALUE_KEY = "persist_source_v1"
OUTCOME_VALUE_KEY = "persist_dispatch_outcome"
# Mirror of PERSISTENCE_MAX_SOURCE_AGE_SECONDS; not a new threshold.
BACKEND_MAX_SOURCE_AGE_SECONDS = 7200
# Margin = deterministic Persist client budget + largest observed dispatch -> response latency.
# Client budget (scripts/persist_current_predictions.py): warm-up 240 s + 3 persist attempts
# of 140 s + retry delays 30 s and 60 s = 750 s. Observed end-to-end latency (task 14 end ->
# first persist response) on the 30 event-driven cycles 2026-12-04..2026-12-08: p50 66 s,
# max 72 s; it covers runner queue and checkout, which GitHub does not bound.
# See docs/PERSISTENCE_EVENT_DISPATCH.md.
CLIENT_WORST_CASE_SECONDS = 240 + 3 * 140 + 30 + 60
OBSERVED_MAX_DISPATCH_LATENCY_SECONDS = 72
# 822 s and 6378 s.
DISPATCH_MARGIN_SECONDS = CLIENT_WORST_CASE_SECONDS + OBSERVED_MAX_DISPATCH_LATENCY_SECONDS
ADMISSION_MAX_SOURCE_AGE_SECONDS = BACKEND_MAX_SOURCE_AGE_SECONDS - DISPATCH_MARGIN_SECONDS
MIN_VALID_EPOCH = 1_577_836_800  # 2020-01-01T00:00:00Z
UNPUBLISHED_MARKER = {"status": "unpublished"}  # written first by task 08 in every attempt
_CONTRACT_FIELDS = frozenset({
    "schema_version", "selected_feed_timestamp", "scoring_batch_id", "source_silver_version",
    "output_table_version", "rows", "prepared_at_epoch",
})


class DispatchError(RuntimeError):
    """Message carries only a fixed category and an HTTP status; never a body, URL or token."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def build_request(token, source_run_id):
    if not re.fullmatch(r"[0-9]{1,20}", str(source_run_id)):
        raise DispatchError("invalid_source_run_id")
    if not isinstance(token, str) or not token.strip():
        raise DispatchError("missing_token")
    url = f"https://{API_HOST}/repos/{REPO}/actions/workflows/{WORKFLOW_FILE}/dispatches"
    body = json.dumps({"ref": REF, "inputs": {"source_run_id": str(source_run_id)}}).encode()
    return urllib.request.Request(
        url, data=body, method="POST",
        headers={
            "Authorization": f"Bearer {token.strip()}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
            "User-Agent": "rmi-refresh-orchestrator",
        },
    )


def dispatch(token, source_run_id, opener=None):
    """Exactly one POST. 204 is the only success. No retry: a failed dispatch must stay visible."""
    request = build_request(token, source_run_id)
    # Default handlers (environment proxies included) as in the egress probe; no redirects.
    opener = opener or urllib.request.build_opener(_NoRedirect())
    try:
        with opener.open(request, timeout=TIMEOUT_SECONDS) as response:
            status = response.status
    except urllib.error.HTTPError as error:
        raise DispatchError(f"github_http_{int(error.code)}") from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise DispatchError("egress_or_network_error") from None
    if status != 204:
        raise DispatchError(f"unexpected_status_{int(status)}")
    return {"status": 204, "repo": REPO, "workflow": WORKFLOW_FILE, "ref": REF,
            "source_run_id": str(source_run_id)}


class SourceAdmissionError(DispatchError):
    """No dispatch: the source metadata is missing, invalid or in the future (never a skip)."""


def _int_field(contract, name):
    value = contract.get(name)
    if type(value) is not int or value < 0:
        raise SourceAdmissionError("invalid_source_metadata")
    return value


def evaluate_source(raw, now):
    """Admit, skip or refuse the snapshot published by task 08 of this run. No fallbacks."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raise SourceAdmissionError("missing_source_metadata")
    try:
        contract = json.loads(raw) if isinstance(raw, str) else None
    except ValueError:
        contract = None
    if contract == UNPUBLISHED_MARKER:
        # Task 08 wrote its marker but did not complete the publication in its latest attempt.
        raise SourceAdmissionError("unpublished_source_metadata")
    if not isinstance(contract, dict) or set(contract) != _CONTRACT_FIELDS:
        raise SourceAdmissionError("invalid_source_metadata")
    if contract["schema_version"] != 1 or type(contract["schema_version"]) is not int:
        raise SourceAdmissionError("invalid_source_metadata")
    feed = _int_field(contract, "selected_feed_timestamp")
    prepared = _int_field(contract, "prepared_at_epoch")
    for name in ("source_silver_version", "output_table_version", "rows"):
        _int_field(contract, name)
    if contract["rows"] == 0:
        raise SourceAdmissionError("invalid_source_metadata")
    batch = contract["scoring_batch_id"]
    try:
        canonical = isinstance(batch, str) and str(uuid.UUID(batch)) == batch
    except ValueError:
        canonical = False
    if not canonical or feed < MIN_VALID_EPOCH or feed > prepared:
        raise SourceAdmissionError("invalid_source_metadata")
    if type(now) not in (int, float) or not math.isfinite(now):
        raise SourceAdmissionError("invalid_clock")  # NaN, +inf and -inf never admit
    if feed > now or prepared > now:
        raise SourceAdmissionError("future_source_timestamp")
    age = now - feed  # compared before any rounding: 6378.1 s is already stale
    stale = age > ADMISSION_MAX_SOURCE_AGE_SECONDS
    decision = {
        "outcome": "skipped_stale_source" if stale else "admitted",
        "source_age_seconds": round(age, 3),
        "admission_max_source_age_seconds": ADMISSION_MAX_SOURCE_AGE_SECONDS,
        "selected_feed_timestamp": feed,
        "scoring_batch_id": batch,
    }
    return decision


def run(utils, *, clock=time.time, dispatcher=None):
    """Admission first (no secret read), then token, then a last age check and one dispatch."""
    dispatcher = dispatcher or dispatch
    source_run_id = utils.widgets.get("source_run_id")
    if not re.fullmatch(r"[0-9]{1,20}", str(source_run_id)):
        raise DispatchError("invalid_source_run_id")
    try:
        # Task values are scoped to this job run: no default, so a missing value never admits.
        raw = utils.jobs.taskValues.get(taskKey=SOURCE_TASK_KEY, key=SOURCE_VALUE_KEY)
    except Exception:
        raise SourceAdmissionError("missing_source_metadata") from None
    decision = evaluate_source(raw, clock())
    if decision["outcome"] == "admitted":
        try:
            token = utils.secrets.get(SECRET_SCOPE, SECRET_KEY)
        except Exception:
            raise DispatchError("secret_read_error") from None
        decision = evaluate_source(raw, clock())  # as close as possible to the POST
    if decision["outcome"] == "skipped_stale_source":
        return {**decision, "source_run_id": str(source_run_id)}
    result = dispatcher(token, source_run_id)
    # "dispatched" = GitHub accepted the workflow_dispatch (HTTP 204), not "Persist completed".
    return {**decision, **result, "outcome": "dispatched"}


def main(utils, *, clock=time.time, dispatcher=None, out=print):
    """Structured outcome on stdout and as a task value on every path; fixed categories only."""
    try:
        outcome = run(utils, clock=clock, dispatcher=dispatcher)
    except DispatchError as error:
        failure, raised = {"outcome": "failed", "error": str(error)}, error
    except Exception as error:  # unexpected: class name only, never the message
        failure = {"outcome": "failed", "error": f"internal_error:{type(error).__name__}"}
        raised = DispatchError(failure["error"])
    else:
        failure = raised = None
    record = failure or outcome
    text = json.dumps(record, sort_keys=True)
    out(text)
    try:
        utils.jobs.taskValues.set(key=OUTCOME_VALUE_KEY, value=text)
    except Exception:
        out(json.dumps({"outcome_task_value_published": False}))  # never masks the original error
    if raised is not None:
        raise raised from None
    return record

# COMMAND ----------

_dbutils = globals().get("dbutils")  # absent in the offline tests
if _dbutils is not None:
    _dbutils.widgets.text("source_run_id", "")
    # FAILED paths raise DispatchError("<fixed category>"): the Jobs API get-run-output `error`
    # field carries it without compute. notebook.exit (exit value) is reached only on success.
    _dbutils.notebook.exit(json.dumps(main(_dbutils), sort_keys=True))
