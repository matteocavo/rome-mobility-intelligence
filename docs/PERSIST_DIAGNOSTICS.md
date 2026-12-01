# Persist diagnostics: error codes and Step Summary

Scope: diagnostics only. Retry semantics (delays 30/60/0 s, retry only on status 0/503/504,
never on the quota 503), the 7200 s freshness threshold, quality checks and the workflow's
failure behaviour are unchanged.

## Server: `POST /predictions/current/persist`

Error bodies are `{"detail": {"error_code": <allowlisted>, "message": <fixed text>}}`.
Never SQL, credentials, identifiers or exception text. The code is set only where the server
saw the exception class; nothing is attributed by inference.

| Status | error_code | Meaning (what was observed) |
|---|---|---|
| 503 | `persistence_disabled`, `database_not_configured` | Configuration |
| 503 | `databricks_daily_quota_exhausted` | Quota error raised by the data client (not retried) |
| 503 | `databricks_unavailable` | Data-access error other than quota/timeout |
| 503 | `neon_unavailable` | Application database unavailable |
| 503 | `internal_error` | Unclassified exception |
| 504 | `databricks_query_timeout`, `neon_timeout` | Query deadline exceeded |
| 422 | `source_snapshot_stale` (+ `age_bucket`: `2-6h`, `6-24h`, `>24h`) | Source older than 7200 s |
| 422 | `source_snapshot_future` | Source timestamp ahead of the clock at persistence time |
| 422 | `scoring_contract_invalid` | Scoring/feature/record contract rejected (includes a future watermark rejected upstream by scoring) |

A 503/504 without `error_code` (older server, proxy, Render cold start) is reported as
"not determined", never as Databricks.

## Client: `scripts/persist_current_predictions.py`

- The per-attempt stderr JSON adds optional `error_code` and `age_bucket`. A code outside the
  allowlist becomes `unknown_error_code`.
- `write_step_summary` writes a fixed-vocabulary table to `GITHUB_STEP_SUMMARY` on success and
  failure (stage, status, category, code, attempts, origin note). It contains no body, URL or
  key, and ignores write errors. No workflow edit is needed.
- Origin notes are descriptive and non-attributing. A stale snapshot says the source scoring
  table was not refreshed within 7200 s and the upstream cause is not determined here.

## Limits

- Quota vs. warehouse start vs. compute suspension cannot be told apart for failures that
  occur before the server classifies them (e.g. Render unreachable: status 0).
- `source_snapshot_future` is only reachable through a clock race; a future watermark is
  normally `scoring_contract_invalid`.
- Compatible with the PR #67 allowlists (`SAFE_STAGES`, `SAFE_CATEGORIES`, `SAFE_PATHS`).
