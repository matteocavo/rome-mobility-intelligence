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
