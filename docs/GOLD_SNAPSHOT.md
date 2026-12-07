# Gold historical snapshot (F1–F3 preparation — offline)

Status (2026-12-07): **F1, F2 and the F3 preparation are implemented locally and tested offline;
nothing is activated or committed.** F2 was measured with two read-only dry-runs on Databricks
(no write, no publication). Architecture review: GO (ChatGPT); activation: NO-GO until the review
corrections below are verified, the independent code review (Codex, from 10 Dec) is done and the
licence/reuse gate is cleared (Roma Servizi per la Mobilità reply, Databricks Free Edition terms).
Publication is gated twice: the producer parameter `publication_enabled` (default `false`, checked
before anything is read) and the repository variable `RMI_GOLD_SNAPSHOT_ENABLED` (default unset).

## Purpose and separation

"Observed historical analytics" are served from a **static, versioned, checksummed file**
instead of a warehouse query. Public requests never start Databricks and never query a
warehouse. Three data products stay strictly separate:

| Product | Source | Where | Freshness rule |
| --- | --- | --- | --- |
| Gold historical aggregates (this document) | Gold tables, job identity | `gold-snapshot` branch → Pages `data/gold/` | 6 h / 24 h, **historical only** |
| E2 operational snapshot (Databricks optimisation) | Scoring inputs | out of scope here | 7200 s gate, unchanged |
| Neon predictions archive | Neon | `frontend/src/data/snapshot.json` (existing LKG) | unchanged |

Gold DQ gates are unchanged and re-checked on the publisher side: `quality_status=PASSED`,
`dashboard_ready=YES`, `ops_status=PINNED_INPUT_ALIGNED`, one `refresh_id`, pinned Delta versions.

## Data flow

```text
Databricks job (task 15, F2/F3)  --workflow_dispatch(payload,sha,run_id)-->  gold-snapshot.yml
   extracts Gold rows with job compute                                      decode + validate (HistoricalAnalytics)
   columnar JSON -> gzip -> base64                                          write branch `gold-snapshot` (atomic)
                                                                            if published: gh workflow run pages.yml
                                                                  pages.yml stages + re-validates -> Pages artifact
Browser: GET data/gold/observed.json(+.sha256) -> verify SHA-256 -> render with explicit status
```

Pipeline state and publication state are **distinct**: a publisher failure never invalidates a
valid Gold release and never hides its own error (workflow run fails visibly, step summary has a
structured result, the previous snapshot remains available).

## Snapshot contract (`schema_version` 1)

Files on the branch: `observed.json` (canonical JSON: sorted keys, compact, UTF-8, no
NaN/Infinity), `observed.json.sha256` (`<hex>␣␣observed.json`), `PUBLICATION.json` (sequence,
sha, ordering keys, time). Code: `app/contracts/gold_snapshot.py`.

Preserved: `refresh_id`, Delta `gold_versions`, `source_version`, `scoring_version`, operational
watermark (`source_watermark`), Gold publication (`refreshed_at`), snapshot `generated_at`,
`producer_job_run_id`, `payload_sha256`, gates, original schema/granularity, counts and
attribution. `views` holds the four existing API responses (`overview`, `routes`, `stops`,
`temporal`) reusing the same validation as the live endpoint. `temporal_source` keeps the
original-grain rows (≤31 service dates) so **custom ranges can be added later without a schema
change**; F1 UI shows the default 28 service dates and keeps the date inputs visible but
disabled with an explicit note.

## Transport budget and alternative

`workflow_dispatch` inputs are limited to 65,535 characters. Prudent budget: **60,000 characters
in total** (sum of input names + values, Base64 overhead included). If exceeded the encoder fails
closed with `PAYLOAD_TOO_LARGE`; data are never truncated, sampled or altered. The overflow
alternative (to be built only if F2 measurements need it) is a UC Volume object written by the
job, pulled by the workflow through the Files API with a read-only token, verified against the
same `payload_sha256` (same decoder, same validators).
Decompression is bounded (2,000,000 bytes), base64/sha are strict, trailing gzip data is refused.

## Publication safety

* **Concurrency**: `concurrency: gold-snapshot`, no cancellation; pushes are fast-forward only.
* **Idempotency**: same `refresh_id`/watermark/sha → `unchanged`, no commit, no deploy.
* **Out of order**: an older snapshot is `rejected_out_of_order`; the branch never moves back.
* **Atomicity**: tree + commit are built with git plumbing and published with one ref update;
  a failed push (`PUBLISH_CONFLICT`) leaves the previous commit as the live snapshot.
* **Retention**: history is compacted (orphan commit + `--force-with-lease`) after 400
  publications (`RMI_GOLD_SNAPSHOT_MAX_PUBLICATIONS`); the latest valid snapshot is always kept.
* **Pages coordination** (`GITHUB_TOKEN` pushes do not trigger workflows): the publisher
  explicitly runs `gh workflow run pages.yml --ref main` only when `status=published`.
  Pages shares `group: github-pages` (no cancel), so deployments serialise; unchanged/rejected
  runs trigger nothing (no loops, no duplicate deploys).
* **Pre-deploy validation**: `scripts/stage_gold_snapshot.py` re-verifies the branch content.
  Branch missing → nothing shipped; invalid → build fails and the previous deployment stays.
* **Security**: inputs only via `env:` (never `${{ }}` inside `run`), actions pinned to SHAs,
  `permissions: {}` by default, job-level `contents: write` + `actions: write` only, no secrets
  referenced by the workflow. The Databricks-side dispatch PAT (task 14's) needs only
  *Actions: read/write* on this repository; no payload or token is ever printed.

## Recovery and activation safety

* **Branch published, Pages dispatch failed**: the workflow run fails visibly. Re-running it (or
  the next Databricks cycle) re-submits the same payload: the publisher answers `unchanged` but
  probes the public `data/gold/observed.json.sha256` served by Pages; unless Pages serves exactly
  the branch checksum (or the probe is inconclusive) it reports `deploy_needed=true` and the
  workflow dispatches Pages again. A true duplicate with Pages in sync deploys nothing. Any push
  to `main` also re-stages the branch, which is a second recovery path.
* **UI switch only with a verified snapshot**: the UI default is the live endpoint. `pages.yml`
  sets `VITE_GOLD_SOURCE=snapshot` only when the staging step in the same build reports
  `status=staged`; otherwise (gate off, branch missing) the build keeps the live source, so merging
  F1 changes nothing for users. An invalid branch fails the build instead (previous site stays).
* **Size limits**: backend decompression bound 2,000,000 bytes applies to the *input* payload;
  the browser bound 1,000,000 bytes applies to the *output* `observed.json`. A maximal admissible
  payload (all caps, 31 dates x 48 weekday/hour rows) is tested to produce a snapshot well under
  1 MB, and `serialize` refuses (`SNAPSHOT_TOO_LARGE`) anything above it before publication.
* **Custom ranges**: `temporal_source` holds the original-grain rows (`service_date`, weekday,
  hour, counts, percentiles, feeds, release markers) losslessly; a test rebuilds the temporal
  engine from the snapshot alone and answers an arbitrary sub-range.

## Branch compaction and `--force-with-lease` — risks

Compaction replaces the branch with a single orphan commit after 400 publications and is the only
non-fast-forward operation in the design.

| Risk | Mitigation / residual |
| --- | --- |
| Concurrent publisher overwritten | `concurrency: gold-snapshot` serialises runs; `--force-with-lease=<ref>:<parent>` fails if the branch moved since it was read (`PUBLISH_CONFLICT`, previous snapshot kept) |
| Stale remote-tracking ref makes the lease meaningless | the lease names the explicit expected SHA read in the same run, not the local tracking ref |
| History (older snapshots) lost | intended: the latest valid snapshot plus the previous one (`previous/`, the rollback target) are retained; each snapshot is reproducible from Gold `VERSION AS OF`; the 400-publication threshold keeps weeks of history at one run / 3 h |
| Force push blocked by branch protection | never protect `gold-snapshot`; if a rule is added, compaction fails closed and fast-forward publications continue (growth only) |
| A reader fetching during compaction | readers (Pages build) fetch depth 1 of the tip: they see either the old or the new tip, both valid and verified |
| Wrong orphan content | the tree is built from the already round-trip-verified bytes; staging re-verifies before shipping |

## Error codes

Producer: `GATE_NOT_PASSED`, `MANIFEST_MISMATCH`, `CONTRACT_INVALID`, `PAYLOAD_INVALID`,
`PAYLOAD_TOO_LARGE`, `DECOMPRESSION_LIMIT`, `CHECKSUM_MISMATCH`, `CHECKSUM_INVALID`,
`SOURCE_RUN_INVALID`, `SOURCE_RUN_MISMATCH`, `PUBLISH_CONFLICT`, `REFRESH_ID_CONFLICT`,
`ORDERING_FLOOR_UNAVAILABLE`,
`REMOTE_UNAVAILABLE`, `SNAPSHOT_TOO_LARGE`, `INTERNAL_ERROR`; statuses
`published | unchanged | rejected_out_of_order | failed`; staging: `BRANCH_INCOMPLETE`,
`NETWORK_ERROR`, `ACCESS_ERROR`, `GITHUB_ERROR`, `REMOTE_ERROR`. Notebook statuses: `OK`,
`OVER_BUDGET`, `ABORTED`, `DISPATCH_FAILED`, `PUBLICATION_DISABLED`.
Browser: `GOLD_SNAPSHOT_MISSING`, `GOLD_SNAPSHOT_INVALID`, `GOLD_SNAPSHOT_NETWORK`; the freshness
status (`AGGIORNATO` ≤6 h, `IN RITARDO` 6–24 h, `OBSOLETO` >24 h, measured on the operational
watermark of the snapshot) is shown together with all effective dates and never replaces data.

## Frontend

`frontend/src/api/goldSnapshot.ts` fetches the two same-origin files, enforces the 1 MB cap,
verifies SHA-256 with `crypto.subtle`, re-validates the contract and each view with the existing
`parseObserved`. The legacy live endpoint `/public/analytics/observed` is kept temporarily
(compatibility and diagnostics) and is the default until `pages.yml` stages a verified snapshot and
builds with `VITE_GOLD_SOURCE=snapshot`. The section text names the source actually configured
(live endpoint or verified static snapshot). The banner recomputes the freshness status every
60 s from the operational watermark, so a page left open moves from AGGIORNATO to IN RITARDO /
OBSOLETO without a reload. **Custom date ranges are not implemented yet**: the snapshot keeps the
original grain (`temporal_source`) so they can be added without a schema change; until then the
date inputs stay visible but disabled in snapshot mode.

## Rollback and containment

Four distinct actions (suspend new publications / keep the last valid snapshot / roll back to the
previous snapshot / revoke public distribution) with exact commands are in
`docs/GOLD_SNAPSHOT_ACTIVATION.md`. Each publication keeps the prior valid snapshot under
`previous/` (also across compaction) and `scripts/rollback_gold_snapshot.py` can promote it after
re-verification. Ordinary suspension closes only the producer (GitHub gate stays open, Pages keeps
serving the last valid snapshot); rollback needs producer closed, GitHub gate open and no active or
queued publisher/workflow; full revocation closes both gates and redeploys without a snapshot.
Closing the GitHub gate alone does not preserve the snapshot in later deployments.
Code rollback: revert the merge; the live endpoint path is untouched.

## Offline tests

`tests/test_gold_snapshot.py` (contract, transport, gates, publisher on real local bare git
repositories, staging, workflow policy, cross-language fixture) and
`frontend/tests/gold-snapshot.test.mjs` (reader, thresholds, error codes, forged-checksum
snapshots, UI states). Synthetic fixtures exist **only in tests**
(`frontend/tests/fixtures/gold/`, regenerated with `GOLD_REGENERATE_FIXTURE=1`) and are never
published as substitute data.

## Notebook `databricks/15_gold_snapshot.py`

`dry_run` (default): SELECT-only access through a guarded reader, job compute (never the SQL
warehouse), the five Gold tables only, manifest-pinned `VERSION AS OF`, same gates as the API
(aborting before any data row is read), manifest re-checked after the reads, no write, no secret,
no network. It returns a data-free report: row counts, JSON/gzip/Base64 sizes, dispatch-input
characters vs the 60,000 budget with a capacity level (`WARNING` >= 45,000, `CRITICAL` >= 54,000,
`OVER_BUDGET` > 60,000: nothing sent, nothing truncated), per-operation durations and statements.
`publish` (explicit, F3): see "F3 preparation". Top-N queries (routes, stops) use the same
`LIMIT 20` as the live endpoint; the first F2 run aborted (safely) because an overflow probe had
been applied to them, which is fixed and covered by a regression test.

## F2 measurements (dry-run 2, 2026-12-07, run 376866252072880)

Release `6f1af642-…` (Delta 192/194/196/194), gates PASSED, 6 SELECT statements, no write.
Rows overview 1 / routes 20 / stops 20 / temporal 539. JSON 115,107 B, gzip 24,218 B (4.75x), Base64
32,292 chars, dispatch inputs 32,391 chars (margin 27,609 of 60,000, 54 % of budget). Notebook 7.5 s
(manifest 1.7, views 1.0 + 1.0 + 1.6 + 1.7, recheck 0.6), run wall-clock 22.7 s (setup 3 s). Quota
consumption is not exposed by the CLI: not measured. `observed.json` is not produced by the notebook;
estimated ~140 KB (1.2x payload JSON, extrapolated from a synthetic of the same shape).

## Observability: Databricks `SUCCESS` is not publication success

The notebook returns `status` (`OK | OVER_BUDGET | ABORTED`) plus `error_code` in its exit value
while the Databricks `result_state` is `SUCCESS` (the first F2 run was `SUCCESS` with `ABORTED`).
Therefore the future publisher task must (a) treat only `status == OK` as dispatchable, (b) surface
any other status as a distinct, visible signal — failing task 15 itself (it is a leaf task after the
Gold release, so a failure never changes the Gold release, Persist or the scoring gate) and writing
the code to the run output — and (c) never reuse the pipeline's result for publication state. In
GitHub the publication state is the `gold-snapshot` workflow conclusion and its step summary
(`status`, `error_code`, `deploy_needed`). The last valid snapshot stays served in every failure.

## F3 preparation (local, offline) and review corrections

`publish` mode of notebook 15: the producer-side licence gate `publication_enabled` (default
`false`) is evaluated first and returns `PUBLICATION_DISABLED` without reading Gold, reading the
token or sending anything; when open, the same checks as the dry-run run and then exactly one
`workflow_dispatch` of `gold-snapshot.yml` is sent only for `status == OK`, with no retry.
`published` is never set by the notebook: publication is the workflow's outcome. Any other non-OK
result fails the leaf task visibly. Task configuration, job backup, gate-opening order (GitHub gate
first, producer gate last), operational isolation findings and rollback are in
`docs/GOLD_SNAPSHOT_ACTIVATION.md` and `databricks/gold_snapshot_task.example.json` (not applied).

Review corrections applied (ChatGPT review of the bundle): idempotent duplicates use the checksum of
the snapshot actually on the branch; same `refresh_id` with different data/provenance is rejected
(`REFRESH_ID_CONFLICT`); a corrupt current snapshot cannot cause a temporal regression
(ordering floor in `PUBLICATION.json`; without a valid floor the publisher stops with
`ORDERING_FLOOR_UNAVAILABLE`, branch untouched); absent, incomplete and invalid branches are distinguished
in the publisher and in staging; Pages staging fails the build on any remote/network/access/GitHub
error, incomplete branch or invalid snapshot and ships nothing only for a positively absent branch;
`previous/` keeps a recoverable snapshot across compaction; capacity levels are monitored.
