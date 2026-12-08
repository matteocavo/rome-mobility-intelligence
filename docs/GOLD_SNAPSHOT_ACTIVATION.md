# Gold snapshot — activation (M2) and rollback runbook (PREPARED, NOT EXECUTED)

Current state: F1/F2 and the F3 preparation are merged to `main` (PR #78) and **inactive**; the
M1 pre-activation hardening is complete (milestone closed, PRs #92 and #96); **M2 activation is blocked** until every precondition
below holds. Every step needs its own explicit authorisation. Order matters; stop at the first
error, no automatic rollback. Nothing here has been applied, and no step of this runbook is
reported as done until it has actually been executed and verified.

Three distinct gates control publication:
- **GitHub gate** (operator-controlled, on GitHub): repository variable
  `RMI_GOLD_SNAPSHOT_ENABLED` (unset = closed). It gates `gold-snapshot.yml` and the snapshot
  staging in `pages.yml`. The notebook does **not** read it: opening it first is an operating rule.
- **Producer gate** (operator-controlled, on Databricks): notebook-15 job parameter
  `publication_enabled` (default `false`; only the exact string `true` opens it). While it is
  closed nothing is read from Gold, no secret is read and nothing leaves Databricks.
- **Gold quality gate** (automatic, every cycle): manifest checks (`quality_status=PASSED`,
  `dashboard_ready=YES`, `ops_status=PINNED_INPUT_ALIGNED`, one `refresh_id`, pinned versions) in
  notebook 15 and again in the publisher. A miss means no secret lookup and no dispatch.

## Preconditions (all must hold)
1. Done: F1/F2 merged to `main` through PR #78 (merge commit `67f8c175`); the workflows exist on
   `main` and the dispatch targets `ref: main`. Merging alone changed nothing for users: the gates
   are closed and the UI stays on the live endpoint.
2. The M1 hardening (correctness, frontend resilience, credential and workflow preparation) is
   merged to `main` and its CI is green.
3. **Licence gate**: reuse conditions of the Gold aggregates verified (Roma Servizi per la Mobilità
   reply, Databricks Free Edition terms). Until then both gates stay closed.
4. **Dedicated credential** (step 1b) exists: secret scope `rmi_github`, key
   `gold_snapshot_dispatch_token`, distinct from task 14's `persist_dispatch_token`.
5. No active job run; the next hh:31 cycle is more than 30 minutes away; warehouse untouched.

## Deferred to M2 (not covered by M1)
- Validation of the real CDN behaviour of GitHub Pages (cache headers, the cache-busting retry,
  propagation time between `observed.json` and its checksum) on the deployed site.
- Manual recovery procedure for an unreadable or inconsistent `PUBLICATION.json` (the publisher
  and the rollback script fail closed and leave the branch untouched; the repair itself is not
  defined yet).

## Step 1 — back up the job (read-only)
```
databricks jobs get 1084265487272426 --profile RMI_Owner -o json > job_before_task15.json
```
Keep it with a SHA-256 and a timestamp in the evidence folder. This file is **only** the
infrastructure rollback artefact (removing task 15 entirely); it is never the base of a later
parameter change, because it does not contain task 15.

## Step 1b — create the dedicated dispatch credential (separate authorisation)
Create a fine-grained personal access token restricted to **this repository only** with
repository permission *Actions: read and write* (needed by `workflow_dispatch`) and nothing else
(the implicit *Metadata: read* only); short expiry, recorded in the evidence folder (expiry date
only, never the value). Store it as secret scope `rmi_github`, key
`gold_snapshot_dispatch_token`. Do **not** reuse or copy task 14's `persist_dispatch_token`:
notebook 15 refuses that key and has no fallback. Never print, echo or log the value; verify only
that the key is listed (`databricks secrets list-secrets rmi_github`), without reading it.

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
parameters are byte-identical to the backup except the added task. Save that verified
configuration as `job_with_task15_verified.json` (SHA-256 and timestamp in the evidence folder):
it is the base of every later producer-gate change.

## Step 4 — open the gates, in this order (separate authorisation each)
1. **GitHub gate first** — set the repository variable `RMI_GOLD_SNAPSHOT_ENABLED=true` only after
   step 3 is verified, the credential of step 1b exists and the licence gate is cleared. With the
   producer still closed nothing arrives, so this is harmless on its own.
2. **Producer gate, last** — change the job parameter to `publication_enabled=true` (exactly
   `true`, lowercase, no spaces). Start from the configuration verified after step 3: run
   `jobs get` again, check that it is identical to `job_with_task15_verified.json`, change only
   that one parameter and apply with `jobs reset`. If the current job differs, stop. Never reset
   from the step-1 backup: it has no task 15. Only from this moment can Gold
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
| Gate/manifest/row-cap/over-budget | task 15 FAILED (`SnapshotAbort` with `error_code`), report printed to stdout (no notebook exit value) | Gold tables, task 13, Persist (task 14), scoring, 7200 s gate |
| Dispatch refused (403/422/network) | task 15 FAILED `DISPATCH_FAILED`, `github_http_*` category | same; last snapshot stays served |
| Workflow fails / out of order / conflict | red GitHub run + step summary (`status`, `error_code`) | Databricks pipeline; last snapshot stays served |
| Pages dispatch lost | workflow red; re-run or next cycle re-dispatches via the checksum probe | published branch intact |
| Pages build cannot read the branch (network/access/GitHub), branch incomplete, snapshot invalid | build fails with a classified error | previous deployment (and its snapshot) stays online |

## Rollback and containment — five distinct actions
Gate states used below: **producer** = notebook parameter `publication_enabled`; **GitHub** =
repository variable `RMI_GOLD_SNAPSHOT_ENABLED`.

1. **Ordinary suspension of new publications** (fast, reversible): set the producer to
   `publication_enabled=false` (`jobs reset` from the current verified configuration with task 15,
   that one change only; never from the step-1 backup) and **leave the GitHub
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
   - Then run `python -m scripts.rollback_gold_snapshot` from a clone with git credentials, in a
     virtual environment with only `requirements-gold-snapshot.txt` installed
     (`pip install --no-deps --only-binary=:all: -r requirements-gold-snapshot.txt`). It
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

5. **Credential revocation** (independent of the gates): revoke the fine-grained token on GitHub
   and delete the secret `rmi_github` / `gold_snapshot_dispatch_token`. Task 15 then fails closed
   with `credential_unavailable` (or `github_http_401`) and dispatches nothing; Persist (task 14)
   keeps its own token and is not affected. Use it on any suspicion of exposure; close the
   producer gate too, so the failure is not repeated every cycle.

Closing the GitHub gate does **not** preserve the snapshot: the next Pages deployment of any kind
(push to main, manual run) is built without it. To keep serving the last valid snapshot, keep the
GitHub gate open and close only the producer (action 1).
Code rollback is a revert of the merge commit; the live endpoint path is untouched throughout.

## Capacity note (measured 2026-12-07, F2; transport decision H3, 2026-12-08)
Real payload: 32,391 of 60,000 characters with 539 temporal rows (~41 B gzip per temporal row).

Levels are counted in dispatch-input characters and are unchanged:

| Level | Range |
| --- | --- |
| `OK` | < 45,000 |
| `WARNING` | >= 45,000 |
| `CRITICAL` | >= 54,000 |
| `OVER_BUDGET` | > 60,000; nothing is sent and nothing is truncated |

The offline H3 benchmark (#84, see `GOLD_SNAPSHOT_CAPACITY.md`) gives an F2-anchored estimate for
v1. This is an estimate, not a guarantee, and the contract cap stays at 1,488 rows:

| Threshold | Temporal rows (approx.) |
| --- | ---: |
| `WARNING` | ~800 |
| `CRITICAL` | ~990 |
| Budget (60,000) | ~1,110 |

Decision:
- v1 inline transport stays unchanged for activation.
- v2a is rejected.
- v2b is a conditional fallback only and is not implemented.
- Transport by reference (UC Volume + Files API) is the preferred future solution, subject to a
  separate feasibility check tracked in M2.

The first operational `WARNING` triggers a review of the transport decision, not an automatic
migration.
