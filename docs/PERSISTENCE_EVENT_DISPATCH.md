# Persistence: event dispatch after the downstream refresh

Status: proposed. Nothing in this change is active until the owner completes the steps below.

## Why
Run 47174186238 (3 December 2026, 18:28 UTC) failed with HTTP 422. The API log shows
`persistence_source_age_rejected` at 18:29:43 UTC: the source snapshot was outside the 0-7200 s
window. A fixed cron slot cannot guarantee that Persist runs soon after the Databricks refresh
(GitHub schedule delivery is delayed and irregular). The exact snapshot age and watermark were not
available; the 7200 s threshold is unchanged.

## What changes
- `persist-current-predictions.yml`: the `schedule` trigger is removed. Only `workflow_dispatch`
  remains, with an optional `source_run_id` input shown in the run name (traceability only).
  Gating, `contents: read`, concurrency, timeout, secrets, client and idempotency are unchanged.
- `databricks/14_trigger_persist_workflow.py`: final task of the refresh job. One POST to the
  GitHub `workflow_dispatch` endpoint, success only on HTTP 204, no retry, no polling, 20 s timeout,
  no redirects, errors reduced to a fixed category and status code. The token is read from a
  secret scope and never printed.
- `databricks/trigger_persist_task.example.json`: example task, `run_if: ALL_SUCCESS`, depends on
  `operational_gold_13`, passes `{{job.run_id}}`.

Cron and event cannot double-trigger because the cron is removed. A manual dispatch remains
possible; concurrency serialises runs and the persistence call is idempotent.

## Activation order (owner; none of these steps is done by this change)
Egress probe: PASS (run 240219233401419, `GET api.github.com/rate_limit`, HTTP 200).

1. **Prepare, without linking to the job.** Create a dedicated fine-grained token limited to this
   repository with only `Actions: read and write` (tokens expire: plan rotation). Store it in secret
   scope `rmi_github`, key `persist_dispatch_token`. Import notebook 14. Do not add task 14 to the
   job yet, and back up the current job definition.
2. **Wait for a quiet window:** no downstream refresh run and no Persist run active or queued.
3. **Merge and activate before the next automatic cycle.** Merge this PR, then add task 14
   (`trigger_persist_task.example.json`) to the job. The merge removes the cron, so until the task
   exists Persist has no automatic trigger: keep the gap shorter than one cycle.
4. **Observe that cycle and its Persist run.** Two separate outcomes:
   - dispatch accepted: task 14 SUCCESS (HTTP 204) and a Persist run named
     `source run <job run id>` appears;
   - persistence succeeded: that Persist run ends SUCCESS. A 204 only means the request was
     accepted. Judge a Persist failure from its own log and the API log (for example
     `persistence_source_age_rejected`), not from task 14.
5. **If activation does not complete, restore the cron.** Triggers: task 14 fails, no Persist run
   appears, or the first Persist run fails for a reason tied to this change. Restore the previous
   workflow file (cron `40 1-23/3 * * *`) with its assertion in `tests/test_actions_scheduler.py`
   through a revert PR, and remove task 14 from the job (or leave it disabled). No automatic
   rollback and no retries.

## Failure semantics
If the dispatch fails, the task and the job run fail visibly; nothing is masked. Without cron,
Persist does not run until the next successful refresh or a manual dispatch.

## Rollback
Remove task 14 from the job and restore the previous workflow file (cron `40 1-23/3 * * *`) with
its assertion in `tests/test_actions_scheduler.py`.

## Source admission before dispatch (#93)

During the night service gap the Rome GTFS-RT feed can arrive with zero entities. Task 08 then
selects the last non-empty feed, and the snapshot may already be older than the backend window
when task 14 runs (run 299754792457807: feed 01:49:48 UTC, age 7443 s at dispatch, Persist 422).
The Bronze feed header timestamp keeps advancing during this gap, so the age of the Bronze header
does not necessarily measure the age of the last feed with usable entities; only the snapshot
selected by task 08 does. Task 14 now admits the source before reading the token:

- Input: task value `persist_source_v1` set by `scoring_input_08` **of the same job run**. Task 08
  publishes it only after its original validations, and only if the Delta version it names holds
  exactly the selected feed, batch and row count (and is still the latest version). Publication is
  isolated: if it fails, task 08 prints a fixed diagnostic, publishes nothing and still succeeds,
  so the Gold refresh is unaffected. Task values are scoped to the job run, so a contract from
  another run cannot be read; within the same run see "Retry and repair" below. There is no
  default: a missing value never admits.
- Age: `now - selected_feed_timestamp`, computed at dispatch time (and again right after the token
  is read), compared with the limit before any rounding. Non-finite clocks (NaN, +inf, -inf) are
  refused. Task 08's `feed_age_seconds` is preparation-time only and is not reused.
- Admission limit: `7200 - 822 = 6378 s`. The backend gate (7200 s) is unchanged.
- Margin, 822 s: a conservative empirical margin, not a guaranteed end-to-end maximum. It is the
  deterministic Persist client budget, 750 s (warm-up 240 s + 3 attempts x 140 s + delays 30 s and
  60 s), plus the largest observed task 14 end -> first persist response latency, 72 s (30
  event-driven cycles, 2026-12-04..08, p50 66 s). GitHub does not bound runner queueing; the
  observed value includes it but a longer queue remains possible. Replaying the 30 cycles: one skip
  (#145, which got 422 anyway) and zero excluded snapshots that had persisted successfully
  (largest admitted age 5017 s).

| Outcome | Task state | Dispatch | Meaning |
|---|---|---|---|
| `dispatched` | SUCCESS | yes | Source within the limit and GitHub accepted the dispatch (HTTP 204). It does **not** mean Persist completed: judge that from the Persist run. |
| `skipped_stale_source` | SUCCESS | no | Valid metadata, source older than 6378 s (expected, e.g. empty night feed). The token is not read. |
| `missing_source_metadata` | FAILED | no | No task value from task 08 in this run |
| `unpublished_source_metadata` | FAILED | no | Task 08 wrote its `{"status": "unpublished"}` marker but did not complete the publication in its latest attempt. The token is not read. |
| `invalid_source_metadata` | FAILED | no | Schema, type, UUID, epoch or feed/preparation incoherence |
| `future_source_timestamp` | FAILED | no | Feed or preparation time after the dispatch clock (zero tolerance) |
| `invalid_clock` | FAILED | no | Dispatch clock not a finite number |
| `secret_read_error` | FAILED | no | The token could not be read (details never printed) |
| `github_http_*`, `egress_or_network_error`, ... | FAILED | attempted | Dispatch failures, unchanged |
| `internal_error:<ExceptionClass>` | FAILED | unknown | Unexpected exception; class name only, never its message |

Every path prints one JSON outcome line on stdout and, when possible, sets task value
`persist_dispatch_outcome`; a failure to publish it prints `{"outcome_task_value_published": false}`
and never replaces the original error. Counting without compute (Jobs API only):
- SUCCESS paths: `databricks jobs get-run-output <task 14 run id>` -> `notebook_output.result`
  (the `notebook.exit` value, returned only on success paths).
- FAILED paths: the same call returns `notebook_output: {}` and `error: "<Class>: <fixed category>"`
  (verified on an existing failed task run of this workspace). The stdout line is also in the
  exported run view (`databricks jobs export-run <task run id> --views-to-export CODE`).
No table read, no Warehouse query, no retry. Gold refresh and the incremental/full selection are
unaffected; no `bronze_age_seconds` metric is added here.

### Retry and repair of this job (#93)
The job sets no `max_retries` (`max_concurrent_runs` 1), but it runs on serverless compute with
auto-optimization (`disable_auto_optimization` unset), which retries failed tasks automatically:
on 2026-12-08 task 14 ran twice (attempt 0 and 1) within run 972758723083796. In every
attempt task 08 first writes the task value `{"status": "unpublished"}` and replaces it with the
contract only after all checks; task 14 refuses the marker (`unpublished_source_metadata`). This
protects against an earlier contract of the same run being read after a failed publication.
Databricks does not document which attempt `taskValues.get` returns after a repair, and if the
marker write itself fails, task 08 stops publishing (`stage: marker`, `marker_written: false`) but an
earlier value could in principle remain readable: that residual risk is not removed.
Operational constraint: **manual repairs of this job are not authorized during the #93 validation**;
wait for the next natural cycle instead.

### #93 rollout (each step needs separate authorization; no job configuration change)
1. Import RPT notebook 08.
2. On the first natural cycle, read the `persist_source_v1` task value of `scoring_input_08`
   (Jobs API, no compute) and check it matches the printed `selected_feed_timestamp` and batch id.
   Task 14 is still the previous version and keeps dispatching as before.
   Measure the task 08 duration against the baseline: median 450 s, max 491 s over 32 cycles,
   timeout 720 s. The timeout is not raised in advance.
3. Import notebook 14.
4. Validate for seven consecutive nights: expected `skipped_stale_source` on empty-feed windows
   **and** `dispatched` + Persist SUCCESS on fresh cycles. Absence of 422 alone is not sufficient.

### #93 rollback (reverse order, no job configuration change)
This only reverts the source admission. It is distinct from the orchestration rollback above
(which removes task 14 and restores the cron) and does not touch the workflow or the job.
1. Re-import the previous notebook 14 (dispatch without admission).
2. Re-import the previous notebook 08 (the extra task value is harmless to the previous 14).

### Rollout status (2026-12-08)
- Notebook 08 (RPT `0815d19`) imported 12:20 UTC; notebook 14 (RMI `c153b2e`) imported ~13:21 UTC.
- Cycle 972758723083796 (15:31 UTC): automatic compaction committed `OPTIMIZE` between task 08
  validation and its "still the latest version" re-check, so task 08 left the `unpublished` marker
  and task 14 failed closed (`unpublished_source_metadata`, two attempts) on a fresh source (feed
  age 453 s): that cycle's Persist did not run. This was a false rejection, not a stale source.
- Notebook 14 was rolled back to the previous version (`7cf83ec`) at 17:11 UTC; notebook 08 stays
  on `0815d19` (harmless to the previous task 14). The RPT correction accepts only `OPTIMIZE`
  commits after the validated write (matteocavo/rome-public-transport-reliability, branch
  `fix/scoring-contract-optimize-race`). Task 14 is re-imported only after that fix is merged and
  separately authorized; the seven-night validation count is suspended until then.
