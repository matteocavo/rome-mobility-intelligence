"""Actions HTTPS client: fixed routes, bounded retries, no DB/warehouse credentials."""

import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

MAX_RESPONSE = 65536
WARM_BUDGET = 240
WARM_DELAYS = (30, 45, 45, 45, 0)
SAFE_STAGES = frozenset(
    {
        "configuration",
        "health",
        "ready",
        "persistence",
        "persistence_response",
        "transport",
        "response",
        "internal",
    }
)
READY_FLAGS = (
    "model_ready",
    "workload_identity_configured",
    "database_configured",
    "prediction_persistence_enabled",
)
SAFE_CATEGORIES = frozenset(
    {
        "authentication_or_authorization",
        "client_error",
        "configuration",
        "connectivity_or_timeout",
        "invalid_json_shape",
        "invalid_persistence_response",
        "databricks_daily_quota_exhausted",
        "not_found",
        "rate_limited",
        "response_parse_error",
        "response_too_large",
        "server_error",
        "server_unavailable_or_timeout",
        "transport_error",
        "truncated_response",
        "unknown",
    }
)
QUOTA_ERROR_CODE = "databricks_daily_quota_exhausted"
# Fixed server-side codes (app/api/routes/history.py). Anything else is "unknown_error_code".
# The code names the failing component only where the server saw that exception class;
# a bare 502/503/504 without a code is NOT attributed to any component.
SAFE_ERROR_CODES = frozenset(
    {
        "persistence_disabled",
        "database_not_configured",
        "neon_timeout",
        "neon_unavailable",
        "databricks_query_timeout",
        "databricks_unavailable",
        QUOTA_ERROR_CODE,
        "source_snapshot_stale",
        "source_snapshot_future",
        "scoring_contract_invalid",
        "internal_error",
    }
)
SAFE_AGE_BUCKETS = frozenset({"2-6h", "6-24h", ">24h"})
SAFE_PATHS = frozenset(
    {"/health", "/ready", "/predictions/current/persist?limit=100", "/predictions/history?limit=10"}
)


def classify_status(status):
    if status == 0:
        return "connectivity_or_timeout"
    if status in (401, 403):
        return "authentication_or_authorization"
    if status == 404:
        return "not_found"
    if status == 429:
        return "rate_limited"
    if status in (502, 503, 504):
        return "server_unavailable_or_timeout"
    if 500 <= status < 600:
        return "server_error"
    if 400 <= status < 500:
        return "client_error"
    return "unknown"


def safe_stage(stage):
    return stage if type(stage) is str and stage in SAFE_STAGES else "internal"


def safe_category(category, status=None):
    if type(category) is str and category in SAFE_CATEGORIES:
        return category
    return classify_status(safe_status(status))


def safe_status(status):
    return status if type(status) is int and (status == 0 or 100 <= status <= 599) else 0


def safe_error_code(code):
    return code if type(code) is str and code in SAFE_ERROR_CODES else None


def safe_age_bucket(bucket):
    return bucket if type(bucket) is str and bucket in SAFE_AGE_BUCKETS else None


def safe_path(path):
    return path if type(path) is str and path in SAFE_PATHS else None


class OrchestrationError(RuntimeError):
    def __init__(self, stage, *, path=None, status=None, category=None, error_code=None,
                 age_bucket=None, attempts=None):
        self.error_code = (
            "unknown_error_code" if error_code == "unknown_error_code"
            else safe_error_code(error_code)
        )
        self.age_bucket = safe_age_bucket(age_bucket)
        self.attempts = attempts if type(attempts) is int and 0 <= attempts <= 10 else None
        self.stage = safe_stage(stage)
        self.path = safe_path(path)
        self.status = safe_status(status)
        self.category = safe_category(category, self.status)
        super().__init__(f"Prediction orchestration failed: {self.stage}")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Client:
    def __init__(self, base_url, key, *, opener=None, clock=time.monotonic, sleep=time.sleep):
        try:
            url = urlsplit(base_url)
            if (
                url.scheme != "https"
                or not url.hostname
                or url.port not in {None, 443}
                or url.username
                or url.password
                or url.path not in {"", "/"}
                or url.query
                or url.fragment
                or not re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z]{2,}", url.hostname)
                or url.hostname.endswith((".invalid", ".local", ".internal", ".localhost"))
                or any(c.isspace() for c in base_url)
                or not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", key)
            ):
                raise ValueError
        except Exception:
            raise OrchestrationError("configuration") from None
        self.base, self.key = base_url.rstrip("/"), key
        self.opener = opener or urllib.request.build_opener(
            urllib.request.ProxyHandler({}), NoRedirect()
        )
        self.clock, self.sleep = clock, sleep
        self.last_failure = None

    def _record_failure(self, stage, path, status, category=None):
        self.last_failure = {
            "stage": safe_stage(stage),
            "path": safe_path(path),
            "status": safe_status(status),
            "category": safe_category(category, safe_status(status)),
        }

    def request(self, path, *, method="GET", timeout=15):
        request = urllib.request.Request(
            self.base + path,
            method=method,
            headers={"X-RMI-Service-Key": self.key, "Accept": "application/json"},
        )
        status = 0
        try:
            deadline = self.clock() + timeout
            with self.opener.open(request, timeout=timeout) as response:
                status = safe_status(response.status)
                if response.status != 200:
                    return response.status, None
                data = bytearray()
                length = response.headers.get("Content-Length")
                if length and (not length.isdigit() or int(length) > MAX_RESPONSE):
                    raise OrchestrationError(
                        "response", path=path, status=response.status, category="response_too_large"
                    )
                while True:
                    remaining = deadline - self.clock()
                    if remaining <= 0:
                        raise TimeoutError
                    response.fp.raw._sock.settimeout(remaining)
                    block = response.read1(min(65536, MAX_RESPONSE - len(data) + 1))
                    if not block:
                        break
                    data.extend(block)
                    if len(data) > MAX_RESPONSE:
                        raise OrchestrationError(
                            "response",
                            path=path,
                            status=response.status,
                            category="response_too_large",
                        )
                    if length and len(data) == int(length):
                        break
                if length and len(data) != int(length):
                    raise OrchestrationError(
                        "response", path=path, status=response.status, category="truncated_response"
                    )
                value = json.loads(data)
                if not isinstance(value, dict):
                    raise OrchestrationError(
                        "response", path=path, status=response.status, category="invalid_json_shape"
                    )
                return response.status, value
        except urllib.error.HTTPError as error:
            # Only allowlisted fixed values are retained; never the body itself.
            info = None
            try:
                body = json.loads(error.read(4097)[:4096])
                detail = body.get("detail") if isinstance(body, dict) else None
                if isinstance(detail, dict):
                    code = safe_error_code(detail.get("error_code"))
                    info = {"error_code": code or "unknown_error_code"}
                    bucket = safe_age_bucket(detail.get("age_bucket"))
                    if bucket:
                        info["age_bucket"] = bucket
            except Exception:
                info = None
            error.close()
            return error.code, info
        except (TimeoutError, socket.timeout):
            return 0, None
        except urllib.error.URLError as error:
            if isinstance(error.reason, (TimeoutError, socket.timeout)):
                return 0, None
            raise OrchestrationError(
                "transport", path=path, status=0, category="transport_error"
            ) from None
        except OrchestrationError:
            raise
        except Exception:
            raise OrchestrationError(
                "response", path=path, status=status, category="response_parse_error"
            ) from None

    def warm(self, path, predicate, stage, *, deadline=None):
        deadline = self.clock() + WARM_BUDGET if deadline is None else deadline
        status = 0
        for attempt, delay in enumerate(WARM_DELAYS):
            remaining = deadline - self.clock()
            if remaining <= 0:
                break
            status, data = self.request(path, timeout=min(15, remaining))
            if status == 200 and predicate(data):
                return
            # 429 can be transient (run #236, before the app was reached); nothing is written yet.
            if status not in {0, 429, 502, 503, 504} and not (path == "/ready" and status == 200):
                self._record_failure(stage, path, status)
                raise OrchestrationError(stage, path=path, status=status)
            if attempt < len(WARM_DELAYS) - 1 and deadline - self.clock() > delay:
                self.sleep(delay)
            else:
                break
        self._record_failure(stage, path, status)
        raise OrchestrationError(stage, path=path, status=status)

    def run(self, *, history=False):
        deadline = self.clock() + WARM_BUDGET
        self.warm("/health", lambda d: d.get("status") == "ok", "health", deadline=deadline)
        self.warm(
            "/ready",
            lambda d: (
                d.get("status") == "ready"
                and all(d.get(k) is True for k in READY_FLAGS)
                and d.get("artifact_integrity") == "verified"
            ),
            "ready",
            deadline=deadline,
        )
        for attempt, delay in enumerate((30, 60, 0)):
            started = self.clock()
            status, data = self.request(
                "/predictions/current/persist?limit=100", method="POST", timeout=140
            )
            info = data if isinstance(data, dict) and status != 200 else {}
            error_code = safe_error_code(info.get("error_code"))
            if info.get("error_code") and error_code is None:
                error_code = "unknown_error_code"
            age_bucket = safe_age_bucket(info.get("age_bucket"))
            # Retry semantics are unchanged: only 0/503/504, and never the quota 503.
            retryable = status in {0, 503, 504}
            # No upstream body/header, URL, key or exception text in Actions logs.
            event = {
                "stage": "persistence", "attempt": attempt + 1,
                "status": safe_status(status),
                "category": "success" if status == 200 else classify_status(status),
                "elapsed_ms": max(0, round((self.clock() - started) * 1000)),
                "retry_delay_seconds": delay if retryable and attempt < 2 else 0,
            }
            if error_code:
                event["error_code"] = error_code
            if age_bucket:
                event["age_bucket"] = age_bucket
            print(json.dumps(event), file=sys.stderr)
            if status == 200:
                values = [data.get(k) for k in ("rows_evaluated", "rows_inserted", "rows_existing")]
                if (
                    any(type(v) is not int or v < 0 or v > 100 for v in values)
                    or values[1] + values[2] != values[0]
                ):
                    raise OrchestrationError(
                        "persistence_response",
                        path="/predictions/current/persist?limit=100",
                        status=status,
                        category="invalid_persistence_response",
                    )
                summary = dict(
                    zip(("rows_evaluated", "rows_inserted", "rows_existing"), values, strict=True)
                )
                summary["status"] = "success_idempotent" if values[1] == 0 else "success"
                summary["retry_count"] = attempt
                if history:
                    try:
                        code, _ = self.request("/predictions/history?limit=10", timeout=10)
                        summary["history_followup_ok"] = code == 200
                    except OrchestrationError:
                        summary["history_followup_ok"] = False
                return summary
            path = "/predictions/current/persist?limit=100"
            if status == 503 and error_code == QUOTA_ERROR_CODE:
                # Daily quota stays exhausted until reset: retrying only burns Actions time.
                self._record_failure("persistence", path, status, QUOTA_ERROR_CODE)
                raise OrchestrationError(
                    "persistence", path=path, status=status, category=QUOTA_ERROR_CODE,
                    error_code=error_code, attempts=attempt + 1,
                )
            self._record_failure("persistence", path, status)
            if not retryable or attempt == 2:
                category = classify_status(status)
                if status in (401, 403):
                    category = "authentication_or_authorization"
                raise OrchestrationError(
                    "persistence", path=path, status=status, category=category,
                    error_code=error_code, age_bucket=age_bucket, attempts=attempt + 1,
                )
            self.sleep(delay)
        self._record_failure("persistence", "/predictions/current/persist?limit=100", 0)
        raise OrchestrationError(
            "persistence", path="/predictions/current/persist?limit=100", status=0
        )


def write_step_summary(error=None, result=None, env=os.environ):
    """Append a fixed-vocabulary Markdown table to GITHUB_STEP_SUMMARY (no body/URL/key)."""
    target = env.get("GITHUB_STEP_SUMMARY")
    if not target:
        return
    rows = [("Outcome", "failure" if error else "success")]
    if error:
        rows += [
            ("Stage", error.stage),
            ("HTTP status", error.status),
            ("Category", error.category),
            ("error_code", error.error_code or "none reported by the API"),
        ]
        if error.age_bucket:
            rows.append(("Source age bucket", error.age_bucket))
        if error.attempts:
            rows.append(("Persist attempts", error.attempts))
        rows.append(("Origin", ORIGIN_NOTES.get(error.error_code, ORIGIN_UNKNOWN)))
    elif result:
        rows += [(k, result[k]) for k in (
            "status", "rows_evaluated", "rows_inserted", "rows_existing", "retry_count"
        ) if k in result]
    text = "### Persist current predictions\n\n| Field | Value |\n|---|---|\n"
    text += "".join(f"| {k} | {v} |\n" for k, v in rows)
    try:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(text + "\n")
    except OSError:
        pass


ORIGIN_UNKNOWN = "Not determined: no error_code from the API (cold start, proxy or older server)."
ORIGIN_NOTES = {
    "persistence_disabled": "Application configuration (persistence flag off).",
    "database_not_configured": "Application configuration (database URL missing).",
    "neon_timeout": "Neon query timeout.",
    "neon_unavailable": "Neon connection/query failure.",
    "databricks_query_timeout": "Databricks query timeout (source read).",
    "databricks_unavailable": "Databricks data access failure; specific cause not determined.",
    QUOTA_ERROR_CODE: "Databricks Free daily quota.",
    "source_snapshot_stale": (
        "Source scoring table not refreshed within 7200 s; "
        "upstream refresh cause not determined here."
    ),
    "source_snapshot_future": "Source timestamp in the future (clock/data issue).",
    "scoring_contract_invalid": "Application: scoring contract rejected the source rows.",
    "internal_error": "Application: unclassified server error.",
    "unknown_error_code": "Code outside the client allowlist (server newer than client?).",
}


def main():
    client = None
    try:
        client = Client(
            os.environ.get("RMI_API_BASE_URL", ""), os.environ.get("RMI_SERVICE_API_KEY", "")
        )
        result = client.run(history=os.environ.get("RMI_FETCH_HISTORY") == "true")
        write_step_summary(result=result)
        print(json.dumps(result))
    except OrchestrationError as error:
        detail = {
            "stage": safe_stage(error.stage),
            "path": safe_path(error.path),
            "status": safe_status(error.status),
            "category": safe_category(error.category, safe_status(error.status)),
            "error_code": error.error_code,
            "age_bucket": error.age_bucket,
        }
        detail = {k: v for k, v in detail.items() if v is not None}
        print(json.dumps(detail), file=sys.stderr)
        write_step_summary(error=error)
        raise SystemExit(f"Prediction orchestration failed: {safe_stage(error.stage)}") from None
    except Exception:
        raise SystemExit("Prediction orchestration failed: internal") from None


if __name__ == "__main__":
    main()
