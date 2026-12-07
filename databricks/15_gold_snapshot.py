# Databricks notebook source
# MAGIC %md
# MAGIC # 15 - Gold historical snapshot: dry-run (default) and publisher (F3)
# MAGIC Reads ONLY the five Gold tables, with job compute (never the SQL warehouse), SELECT only.
# MAGIC Pins the Delta versions listed by the manifest, keeps the Gold DQ gates, builds the full
# MAGIC payload in memory, measures it and prints a data-free report.
# MAGIC Mode `dry_run` (DEFAULT): measure only. Mode `publish` (explicit, F3): same checks, then ONE
# MAGIC `workflow_dispatch` of `gold-snapshot.yml`, only when `status == OK` AND the producer-side
# MAGIC gate `publication_enabled` is exactly "true" (default false: nothing is read or sent).
# MAGIC No retry. Any non-OK result fails THIS leaf task visibly (the Gold tables, Persist and
# MAGIC scoring never depend on it). The token is read only right before the dispatch and is never
# MAGIC printed.

# COMMAND ----------

import base64
import gzip
import hashlib
import json
import re
import time
import urllib.error
import urllib.request
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

PAYLOAD_VERSION = 1
DISPATCH_CHAR_BUDGET = 60_000  # prudent margin under GitHub's 65,535-character input limit
DISPATCH_INPUT_NAMES = ("payload", "payload_sha256", "source_run_id")
CAPACITY_WARNING = 45_000  # chars of dispatch inputs: early warning
CAPACITY_CRITICAL = 54_000  # chars: act before the ceiling
PREFIX = "rome_transport.gold."
TABLES = {
    "overview": "executive_overview",
    "routes": "route_reliability",
    "stops": "stop_reliability",
    "temporal": "temporal_reliability",
}
SOURCE_TABLE = "rome_transport.silver.realtime_enriched_observations"
METRIC = "reported_current_stop_arrival_delay_seconds"
ROW_CAPS = {"overview": 1, "routes": 20, "stops": 20, "temporal": 1488}
TEMPORAL_DAYS = 31  # original-grain service dates kept for future custom ranges
COMMON = ("total", "known", "missing", "major", "mean_seconds", "median_seconds", "p90_seconds",
          "first_feed", "last_feed", "ops_release_id", "ops_source_version",
          "ops_metric_definition")
COLUMNS = {
    "overview": ("key", *COMMON),
    "routes": ("key", "name", *COMMON),
    "stops": ("key", "name", *COMMON),
    "temporal": ("key", "service_date", "weekday", "hour", *COMMON),
}
MANIFEST_KEYS = ("refresh_id", "refresh_timestamp", "gold_versions_json", "quality_status",
                 "dashboard_ready", "ops_status", "ops_source_table", "ops_source_version",
                 "ops_scoring_version", "ops_latest_feed_timestamp", "ops_observation_count")
METRIC_COLUMNS = """ops_observation_count AS total, ops_known_delay_count AS known,
ops_missing_delay_count AS missing, ops_major_delay_count AS major,
ops_mean_delay_seconds AS mean_seconds, ops_median_delay_seconds AS median_seconds,
ops_p90_delay_seconds AS p90_seconds, ops_first_feed_timestamp AS first_feed,
ops_latest_feed_timestamp AS last_feed, ops_release_id, ops_source_version, ops_metric_definition"""
MANIFEST_SQL = """SELECT refresh_id, unix_timestamp(refresh_timestamp) AS refresh_timestamp,
gold_versions_json, quality_status, dashboard_ready, ops_status, ops_source_table,
ops_source_version, ops_scoring_version, ops_latest_feed_timestamp, ops_observation_count
FROM rome_transport.gold.analytics_refresh_metadata"""


class SnapshotAbort(RuntimeError):
    """Fixed machine code only; never rows, values or credentials."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


class Timer:
    def __init__(self):
        self.seconds = {}

    def run(self, name, function):
        start = time.perf_counter()
        try:
            return function()
        finally:
            self.seconds[name] = round(self.seconds.get(name, 0.0) + time.perf_counter() - start, 3)


def plain(value):
    """Spark values -> JSON-safe values with no information loss."""
    if isinstance(value, Decimal):
        if value.is_nan():
            return None  # same policy as float NaN: kept as null, never turned into a number
        if value.is_infinite():
            raise SnapshotAbort("NON_FINITE_VALUE")
        if value == value.to_integral_value():
            return int(value)
        converted = float(value)
        if converted in (float("inf"), float("-inf")):
            raise SnapshotAbort("NON_FINITE_VALUE")  # finite Decimal beyond float range
        return converted
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, float):
        if value != value:
            return None  # SQL NULL/NaN: kept as null, never turned into a number
        if value in (float("inf"), float("-inf")):
            raise SnapshotAbort("NON_FINITE_VALUE")
    return value


class Reader:
    """Single SELECT-only door to Spark. Counts statements; refuses anything else."""

    def __init__(self, spark):
        self.spark = spark
        self.statements = 0

    def select(self, sql):
        if not re.match(r"\s*SELECT\b", sql, re.I) or re.search(
                r"\b(INSERT|UPDATE|DELETE|MERGE|CREATE|DROP|ALTER|GRANT|REVOKE|OPTIMIZE|VACUUM|COPY)\b",
                sql, re.I):
            raise SnapshotAbort("NON_SELECT_REFUSED")
        self.statements += 1
        return [row.asDict() for row in self.spark.sql(sql).collect()]


def read_manifest(reader):
    rows = reader.select(MANIFEST_SQL)
    if len(rows) != 1:
        raise SnapshotAbort("MANIFEST_NOT_UNIQUE")
    manifest = {key: plain(rows[0].get(key)) for key in MANIFEST_KEYS}
    if set(rows[0]) != set(MANIFEST_KEYS):
        raise SnapshotAbort("MANIFEST_COLUMNS")
    return manifest


def check_gates(manifest):
    """Same gates as the public API engine; any miss aborts before a single data row is read."""
    if (manifest["quality_status"] != "PASSED" or manifest["dashboard_ready"] != "YES"
            or manifest["ops_status"] != "PINNED_INPUT_ALIGNED"
            or manifest["ops_source_table"] != SOURCE_TABLE):
        raise SnapshotAbort("GATE_NOT_PASSED")
    try:
        uuid.UUID(manifest["refresh_id"])
        versions = json.loads(manifest["gold_versions_json"])
        pinned = {view: versions[PREFIX + table] for view, table in TABLES.items()}
    except (ValueError, KeyError, TypeError, AttributeError):
        raise SnapshotAbort("MANIFEST_MISMATCH") from None
    if any(type(v) is not int or v < 0 for v in pinned.values()):
        raise SnapshotAbort("MANIFEST_MISMATCH")
    for key in ("ops_source_version", "ops_scoring_version", "ops_latest_feed_timestamp",
                "refresh_timestamp"):
        if type(manifest[key]) is not int or manifest[key] < 0:
            raise SnapshotAbort("MANIFEST_MISMATCH")
    return pinned


def view_sql(view, version, manifest, start=None, end=None):
    """Pinned `VERSION AS OF` SELECT. Literals are validated, never free text."""
    release, source = manifest["refresh_id"], int(manifest["ops_source_version"])
    uuid.UUID(release)
    where = (f"ops_observation_count IS NOT NULL AND ops_release_id = '{release}' "
             f"AND ops_source_version = {source}")
    if view == "overview":
        extra, order, limit = "'network' AS key", "ops_observation_count DESC", 2
    elif view in {"routes", "stops"}:
        key = "route_id" if view == "routes" else "stop_id"
        name = "ops_route_short_name" if view == "routes" else "ops_stop_name"
        extra = f"CAST({key} AS STRING) AS key, {name} AS name"
        where += " AND ops_ranking_eligible = true"
        order = f"ops_major_delay_rate DESC, ops_known_delay_count DESC, {key}"
        limit = ROW_CAPS[view]  # top-N: same LIMIT as live
    else:
        extra = ("CAST(service_date AS STRING) AS key, service_date, "
                 "day_of_week AS weekday, feed_hour AS hour")
        where += (f" AND service_date >= DATE'{start.isoformat()}'"
                  f" AND service_date <= DATE'{end.isoformat()}'")
        order, limit = "service_date, day_of_week, feed_hour", ROW_CAPS[view] + 1
    return (f"SELECT {extra}, {METRIC_COLUMNS} FROM {PREFIX}{TABLES[view]} VERSION AS OF "
            f"{int(version)} WHERE {where} ORDER BY {order} LIMIT {limit}")


def read_view(reader, view, version, manifest, start=None, end=None):
    rows = reader.select(view_sql(view, version, manifest, start, end))
    if len(rows) > ROW_CAPS[view]:
        raise SnapshotAbort("ROW_CAP_EXCEEDED")  # never truncate: stop and report
    out = []
    for row in rows:
        if set(row) != set(COLUMNS[view]):
            raise SnapshotAbort("COLUMNS_MISMATCH")
        out.append([plain(row[column]) for column in COLUMNS[view]])
    return out


def temporal_window(manifest):
    end = datetime.fromtimestamp(manifest["ops_latest_feed_timestamp"], timezone.utc)
    end = end.astimezone(ZoneInfo("Europe/Rome")).date()
    return end - timedelta(days=TEMPORAL_DAYS - 1), end


def build_payload(reader, manifest, pinned, source_run_id, timer, now):
    start, end = temporal_window(manifest)
    tables = {}
    for view in TABLES:
        rows = timer.run(f"read_{view}", lambda v=view: read_view(
            reader, v, pinned[v], manifest, start, end))
        tables[view] = {"version": pinned[view], "columns": list(COLUMNS[view]), "rows": rows}
    return {
        "payload_version": PAYLOAD_VERSION,
        "producer": {"job_run_id": source_run_id, "generated_at": now.isoformat()},
        "manifest": manifest,
        "tables": tables,
    }


def encode(payload, source_run_id):
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    packed = gzip.compress(raw, 9, mtime=0)
    inputs = {"payload": base64.b64encode(packed).decode("ascii"),
              "payload_sha256": hashlib.sha256(packed).hexdigest(),
              "source_run_id": str(source_run_id)}
    return raw, packed, inputs


def capacity_level(chars):
    """OK | WARNING (>=45,000) | CRITICAL (>=54,000) | OVER_BUDGET (>60,000)."""
    if chars > DISPATCH_CHAR_BUDGET:
        return "OVER_BUDGET"
    if chars >= CAPACITY_CRITICAL:
        return "CRITICAL"
    return "WARNING" if chars >= CAPACITY_WARNING else "OK"


def measure(payload, source_run_id, timer, holder=None):
    raw, packed, inputs = timer.run("encode", lambda: encode(payload, source_run_id))
    if holder is not None:
        holder["inputs"] = inputs
    chars = sum(len(k) + len(v) for k, v in inputs.items())
    per_view = {view: len(json.dumps(table["rows"], separators=(",", ":")).encode())
                for view, table in payload["tables"].items()}
    return {
        "json_bytes": len(raw), "gzip_bytes": len(packed), "base64_chars": len(inputs["payload"]),
        "dispatch_input_chars": chars, "budget_chars": DISPATCH_CHAR_BUDGET,
        "capacity_level": capacity_level(chars),
        "margin_chars": DISPATCH_CHAR_BUDGET - chars, "fits_budget": chars <= DISPATCH_CHAR_BUDGET,
        "github_hard_limit_chars": 65535, "payload_sha256": inputs["payload_sha256"],
        "rows": {v: len(t["rows"]) for v, t in payload["tables"].items()},
        "rows_json_bytes": per_view,
        "gzip_ratio": round(len(raw) / max(1, len(packed)), 2),
    }


def dry_run(spark, source_run_id="0", now=None, holder=None):
    """Return a data-free report. Raises nothing for expected conditions: status says it."""
    now = now or datetime.now(timezone.utc)
    timer, reader = Timer(), Reader(spark)
    report = {"mode": "DRY_RUN", "status": "OK", "writes": 0, "published": False,
              "github_calls": 0, "warehouse_started": False}
    started = time.perf_counter()
    try:
        manifest = timer.run("read_manifest", lambda: read_manifest(reader))
        pinned = timer.run("check_gates", lambda: check_gates(manifest))
        report.update(refresh_id=manifest["refresh_id"], gold_versions=pinned,
                      source_version=manifest["ops_source_version"],
                      watermark=manifest["ops_latest_feed_timestamp"],
                      quality_status=manifest["quality_status"])
        payload = build_payload(reader, manifest, pinned, str(source_run_id), timer, now)
        again = timer.run("recheck_manifest", lambda: read_manifest(reader))
        if again != manifest:
            raise SnapshotAbort("MANIFEST_CHANGED_DURING_READ")
        report.update(measure(payload, source_run_id, timer, holder))
        if report["capacity_level"] in ("WARNING", "CRITICAL"):
            print(f"CAPACITY_{report['capacity_level']} {report['dispatch_input_chars']} chars")
        if not report["fits_budget"]:
            report["status"] = "OVER_BUDGET"  # no truncation, no automatic alternative transport
            report["alternatives"] = [
                "UC Volume object pulled through the Files API (same sha256 and validators)",
                "split snapshot in several dispatches with an explicit manifest (needs F1 changes)",
                "reduce granularity only by explicit decision (changes the contract)",
            ]
    except SnapshotAbort as error:
        report.update(status="ABORTED", error_code=error.code)
    except Exception as error:  # type only: no message, no value
        report.update(status="ABORTED", error_code="INTERNAL_ERROR",
                      error_type=type(error).__name__)
    report["statements"] = reader.statements
    report["durations_seconds"] = dict(timer.seconds)
    report["total_seconds"] = round(time.perf_counter() - started, 3)
    return report

# COMMAND ----------

# PUBLISHER (F3). Nothing above this marker can reach the network; `dry_run` never calls this code.
REPO = "matteocavo/rome-mobility-intelligence"
WORKFLOW_FILE = "gold-snapshot.yml"
REF = "main"
API_HOST = "api.github.com"
SECRET_SCOPE = "rmi_github"
# Dedicated credential (M1-5 / R-02): a fine-grained token limited to REPO with "Actions: write"
# (workflow_dispatch) and the implicit "Metadata: read". Never the Persist token of task 14,
# never a fallback to another task's secret. Creating, reading or rotating it is an M2 step.
SECRET_KEY = "gold_snapshot_dispatch_token"
FORBIDDEN_SECRET_KEYS = frozenset({"persist_dispatch_token"})
DISPATCH_URL = f"https://{API_HOST}/repos/{REPO}/actions/workflows/{WORKFLOW_FILE}/dispatches"
TOKEN_FORMAT = re.compile(r"[A-Za-z0-9_]{20,255}")  # one opaque word: no header injection
TIMEOUT_SECONDS = 20
MODES = ("dry_run", "publish")


class DispatchError(RuntimeError):
    """Fixed category and HTTP status only; never a body, URL or token."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def read_dispatch_token(secrets, scope=SECRET_SCOPE, key=SECRET_KEY):
    """Reads ONLY the dedicated Gold Snapshot secret; any problem is a fixed, data-free error.

    No fallback: a missing, empty or malformed secret fails closed (`credential_unavailable` /
    `credential_invalid`); the Persist key is refused even if passed explicitly."""
    if scope != SECRET_SCOPE or key != SECRET_KEY or key in FORBIDDEN_SECRET_KEYS:
        raise DispatchError("credential_not_allowed")
    try:
        token = secrets.get(scope, key)
    except Exception:  # message may name the scope/key or carry a value: never propagated
        raise DispatchError("credential_unavailable") from None
    if not isinstance(token, str) or not token.strip():
        raise DispatchError("credential_unavailable")
    if not TOKEN_FORMAT.fullmatch(token.strip()):
        raise DispatchError("credential_invalid")
    return token.strip()


def build_dispatch_request(token, inputs):
    if not isinstance(token, str) or not token.strip():
        raise DispatchError("missing_token")
    if not TOKEN_FORMAT.fullmatch(token.strip()):
        raise DispatchError("credential_invalid")
    if set(inputs) != set(DISPATCH_INPUT_NAMES) or not re.fullmatch(
            r"[0-9]{1,20}", inputs["source_run_id"]):
        raise DispatchError("invalid_inputs")
    if sum(len(k) + len(v) for k, v in inputs.items()) > DISPATCH_CHAR_BUDGET:
        raise DispatchError("over_budget")
    url = DISPATCH_URL  # fixed destination: the authorized repository and workflow only
    body = json.dumps({"ref": REF, "inputs": inputs}).encode()
    return urllib.request.Request(
        url, data=body, method="POST",
        headers={"Authorization": f"Bearer {token.strip()}",
                 "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
                 "Content-Type": "application/json", "User-Agent": "rmi-gold-snapshot-publisher"},
    )


def dispatch(token, inputs, opener=None):
    """Exactly one POST. 204 is the only success. No retry: a failure must stay visible."""
    request = build_dispatch_request(token, inputs)
    if request.full_url != DISPATCH_URL or request.get_method() != "POST":
        raise DispatchError("destination_not_allowed")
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
    return status


def publish(spark, source_run_id, token_provider, opener=None, now=None, enabled=False):
    """dry_run + (only when status == OK) one dispatch. `published` stays False on purpose:
    the publication outcome is the conclusion of the GitHub workflow, not of this task."""
    if not enabled:
        # Producer-side licence gate (default CLOSED): checked before anything is read, so no
        # Gold data is extracted, no token is read and nothing leaves Databricks.
        return {"mode": "PUBLISH", "status": "PUBLICATION_DISABLED", "dispatched": False,
                "dispatch": "NOT_ATTEMPTED", "published": False, "writes": 0, "statements": 0,
                "github_calls": 0, "warehouse_started": False}
    holder = {}
    report = dry_run(spark, source_run_id, now, holder)
    report.update(mode="PUBLISH", dispatched=False)
    if report["status"] != "OK":
        report["dispatch"] = "NOT_ATTEMPTED"
        return report
    try:
        inputs = holder["inputs"]
        if hashlib.sha256(base64.b64decode(inputs["payload"], validate=True)).hexdigest() != (
                inputs["payload_sha256"]):
            raise DispatchError("checksum_self_check")
        token = token_provider()  # read as late as possible, never logged
        report["github_calls"] = 1
        dispatch(token, inputs, opener)
        report.update(dispatched=True, dispatch="SENT", dispatch_http=204)
    except DispatchError as error:
        report.update(status="DISPATCH_FAILED", error_code=str(error), dispatch="FAILED")
    except Exception as error:  # type only: never a message that could carry a secret
        report.update(status="DISPATCH_FAILED", error_code="INTERNAL_ERROR",
                      error_type=type(error).__name__, dispatch="FAILED")
    return report

# COMMAND ----------

_dbutils = globals().get("dbutils")  # absent in the offline tests
_spark = globals().get("spark")
if _dbutils is not None and _spark is not None:
    _dbutils.widgets.text("mode", "dry_run")
    _dbutils.widgets.text("source_run_id", "0")
    _dbutils.widgets.text("publication_enabled", "false")  # licence gate, default CLOSED
    _mode = _dbutils.widgets.get("mode").strip().lower()
    if _mode not in MODES:
        raise SnapshotAbort("MODE_INVALID")
    _run_id = _dbutils.widgets.get("source_run_id").strip()
    if not re.fullmatch(r"[0-9]{1,20}", _run_id) or (_mode == "publish" and int(_run_id) == 0):
        raise SnapshotAbort("SOURCE_RUN_ID_INVALID")
    if _mode == "dry_run":
        _report = dry_run(_spark, _run_id)
    else:
        # Producer gate: only the exact string "true" opens it (no case folding, no trimming).
        _enabled = _dbutils.widgets.get("publication_enabled") == "true"
        _report = publish(_spark, _run_id, lambda: read_dispatch_token(_dbutils.secrets),
                          enabled=_enabled)
    print(json.dumps(_report, sort_keys=True))
    if _mode == "publish" and _report["status"] not in ("OK", "PUBLICATION_DISABLED"):
        # Observable failure of this leaf task only; nothing downstream depends on it.
        raise SnapshotAbort(_report.get("error_code") or _report["status"])
    _dbutils.notebook.exit(json.dumps(_report, sort_keys=True))
