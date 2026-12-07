# Gold snapshot — F3 activation and rollback plan (PREPARED, NOT EXECUTED)

Every step below needs its own explicit authorisation. Order matters; stop at the first error, no
automatic rollback. Nothing here has been applied.

## Preconditions (all must hold)
1. Independent code review (Codex, from 10 Dec) done; findings fixed.
2. **Licence gate**: reuse conditions of the Gold aggregates verified (Roma Servizi per la Mobilità
   reply, Databricks Free Edition terms). Until then `RMI_GOLD_SNAPSHOT_ENABLED` stays unset.
3. Done: F1/F2 merged to `main` through PR #78 (merge commit `67f8c175`); the workflows exist on
   `main` and the dispatch targets `ref: main`. Merging alone changed nothing for users: the gates
   are closed and the UI stays on the live endpoint. The M1 hardening must also be merged first.
4. PAT of task 14 (secret scope `rmi_github`, key `persist_dispatch_token`) is a fine-grained token
   limited to this repository with *Actions: read/write* only, not expired.
5. No active job run; the next hh:31 cycle is more than 30 minutes away; warehouse untouched.

## Step 1 — back up the job (read-only)
```
databricks jobs get 1084265487272426 --profile RMI_Owner -o json > job_before_task15.json
```
Keep it with a SHA-256 and a timestamp in the evidence folder. This file is the rollback artefact.

## Step 2 — import the notebook (new object, no overwrite)
Import `databricks/15_gold_snapshot.py` as `<WORKSPACE_HOME>/notebooks/15_gold_snapshot`
(`databricks workspace import ... --format SOURCE --language PYTHON`, no `--overwrite`).
Use `MSYS_NO_PATHCONV=1` in Git Bash. Record the file SHA-256.

## Step 3 — add the task, producer gate CLOSED (single update, nothing else changes)
Append `databricks/gold_snapshot_task.example.json` (without `_note`, with `<WORKSPACE_HOME>`
replaced) to `settings.tasks` of the backup and apply with `databricks jobs reset`. Properties:
leaf task, `depends_on: operational_gold_13` only (parallel to task 14), `run_if: ALL_SUCCESS`,
`max_retries: 0`, `timeout_seconds: 300`, parameters `mode=publish`, `source_run_id={{job.run_id}}`
and **`publication_enabled=false`**. With the producer gate closed the notebook returns
`PUBLICATION_DISABLED` *before reading anything*: no Gold data is extracted, no token is read and
nothing leaves Databricks, so this step is safe to observe for a full cycle.
Verify afterwards with `jobs get` that every pre-existing task, schedule (3 h), queue and
parameters are byte-identical to the backup except the added task.

## Step 4 — open the gates, in this order (separate authorisation each)
1. **GitHub gate** — set the repository variable `RMI_GOLD_SNAPSHOT_ENABLED=true` only after
   step 3 is verified and the licence gate is cleared. With the producer still closed nothing
   arrives, so this is harmless on its own.
2. **Producer gate, last** — change the job parameter to `publication_enabled=true`
   (`jobs reset` from the step-1 backup plus that one change). Only from this moment can Gold
   aggregates leave Databricks. Never open the producer gate before the GitHub gate and the
   licence clearance.

## Step 5 — observe exactly one automatic cycle
Expected chain: task 15 `OK` + `dispatch=SENT` (HTTP 204) -> workflow `Publish Gold historical
snapshot` conclusion success, `status=published` -> branch `gold-snapshot` created (3 files) ->
`pages.yml` dispatched -> deployed site serves `data/gold/observed.json(.sha256)` -> UI shows the
snapshot with status AGGIORNATO. Distinguish and report separately: HTTP 204 (dispatch accepted),
workflow conclusion (publication), Pages deployment (distribution), browser verification.
Check the `capacity_level` of the task output (`OK` expected; `WARNING` from 45,000 and `CRITICAL`
from 54,000 characters are also annotated on the workflow run).

Record: task 15 duration, queue/wall-clock impact on the cycle, Free Edition usage visible in the
UI, payload chars (expected ~32k of 60k), workflow durations.

## Operational isolation (inspected read-only, RPT `main`, 2026-12-07)
- `06a_downstream_mode_preflight` decides full/incremental only from table watermarks
  (`spark.table(...).max(feed_timestamp)` of silver/bronze tables) and widget parameters; no code
  reads the state or result of previous job runs (no runs API, no `result_state`).
- No other notebook, workflow or script in either repository reads Databricks job-run results;
  Persist is triggered only by task 14's own dispatch, and the job has no email/webhook
  notifications configured.
- The job has `max_concurrent_runs: 1` with queueing: task 15 runs in parallel with task 14 and is
  bounded by its 300 s timeout (measured work ~8 s), so it cannot delay the next 3-hour cycle.
- Conclusion: a failed task 15 turns the job run red (the intended visible signal) but no code reads
  that state, so it cannot influence preflight, the incremental/full choice, Persist or scoring.
  No corrective change in RPT is needed. Re-verify if RPT gains run-state logic.

## Failure semantics (what is and is not affected)
| Failure | Observable as | Not affected |
| --- | --- | --- |
| Producer gate closed | status `PUBLICATION_DISABLED`, task SUCCESS | everything |
| Gate/manifest/row-cap/over-budget | task 15 FAILED with `error_code` in the log, run output has the report | Gold tables, task 13, Persist (task 14), scoring, 7200 s gate |
| Dispatch refused (403/422/network) | task 15 FAILED `DISPATCH_FAILED`, `github_http_*` category | same; last snapshot stays served |
| Workflow fails / out of order / conflict | red GitHub run + step summary (`status`, `error_code`) | Databricks pipeline; last snapshot stays served |
| Pages dispatch lost | workflow red; re-run or next cycle re-dispatches via the checksum probe | published branch intact |
| Pages build cannot read the branch (network/access/GitHub), branch incomplete, snapshot invalid | build fails with a classified error | previous deployment (and its snapshot) stays online |

## Rollback and containment — four distinct actions
Gate states used below: **producer** = notebook parameter `publication_enabled`; **GitHub** =
repository variable `RMI_GOLD_SNAPSHOT_ENABLED`.

1. **Ordinary suspension of new publications** (fast, reversible): set the producer to
   `publication_enabled=false` (job reset from the step-1 backup, one change) and **leave the GitHub
   gate open**. Pages keeps staging and serving the last valid snapshot at every later deployment.
2. **Keep the last valid snapshot** (default on every failure): a failed, rejected or conflicting
   publication never moves the branch; the site keeps serving the last deployed snapshot. Nothing
   to do. If the current snapshot is unreadable and `PUBLICATION.json` carries no valid ordering
   floor, the publisher stops with `ORDERING_FLOOR_UNAVAILABLE` and leaves the branch untouched
   (needs a manual repair or a roll-back before publications can resume).
3. **Roll back to the previous snapshot**: producer **closed**, GitHub gate **open**.
   - Before rolling back, verify that no publisher task (`gold_snapshot_15`) and no `gold-snapshot`
     / `pages` workflow run is active or queued; a concurrent publication would race the rollback
     commit (`PUBLISH_CONFLICT`).
   - Then run `python -m scripts.rollback_gold_snapshot` from a clone with git credentials. It
     verifies `previous/` (checksum + closed schema), promotes it to the branch root with a
     fast-forward commit (recorded in `PUBLICATION.json` as `restored`), and then run
     `gh workflow run pages.yml --ref main`. Every publication keeps the prior valid snapshot under
     `previous/`, also across compaction, so a recoverable snapshot exists after the second
     publication. Resume publications only after the cause is fixed: a newer release is accepted
     normally.
4. **Full revocation of public distribution**: **both gates closed** (producer
   `publication_enabled=false`, GitHub `RMI_GOLD_SNAPSHOT_ENABLED` not `true`), then
   `gh workflow run pages.yml --ref main`. With the GitHub gate off the Pages build stages nothing
   and builds with `VITE_GOLD_SOURCE=live`, so the redeployed site no longer contains `data/gold/*`
   and the UI returns to the live endpoint. Optionally delete the `gold-snapshot` branch.

Closing the GitHub gate does **not** preserve the snapshot: the next Pages deployment of any kind
(push to main, manual run) is built without it. To keep serving the last valid snapshot, keep the
GitHub gate open and close only the producer (action 1).
Code rollback is a revert of the merge commit; the live endpoint path is untouched throughout.

## Capacity note (measured 2026-12-07, F2)
Real payload 32,391 of 60,000 characters with 539 temporal rows (~41 B gzip per temporal row).
Levels (dispatch-input characters): `OK` < 45,000; `WARNING` >= 45,000; `CRITICAL` >= 54,000;
`OVER_BUDGET` > 60,000 (nothing is sent, nothing truncated). The inline ceiling is about 1,000
temporal rows. If `WARNING` appears, plan the alternative transport (UC Volume + Files API) before
it is needed; it is intentionally not implemented here.
