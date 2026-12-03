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

## Prerequisites (owner, not done by this change)
1. Egress probe: PASS (run 240219233401419, `GET api.github.com/rate_limit`, HTTP 200).
2. A fine-grained token limited to this repository with only `Actions: read and write`, stored in
   secret scope `rmi_github`, key `persist_dispatch_token`. Tokens expire: plan rotation.
3. Import notebook 14 and add the task to the job after backing up the job definition.

## Failure semantics
If the dispatch fails, the task and the job run fail visibly; nothing is masked. Without cron,
Persist does not run until the next successful refresh or a manual dispatch.

## Rollback
Remove task 14 from the job and restore the previous workflow file (cron `40 1-23/3 * * *`) with
its assertion in `tests/test_actions_scheduler.py`.
