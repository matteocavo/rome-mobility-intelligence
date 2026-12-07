# Gold historical snapshot (F1–F3 preparation — offline)

Status (2026-12-07): **F1, F2 and the F3 preparation are merged to `main` (PR #78, merge commit
`67f8c175`) but inactive**: both gates closed, task 15 not applied, no `gold-snapshot` branch, no
real data published, UI on the live source. Pre-activation hardening (M1: correctness,
frontend resilience, credential and workflow preparation) is in progress; activation (M2) stays
blocked until M1 is merged, the licence/reuse gate is cleared (Roma Servizi per la Mobilità
reply, Databricks Free Edition terms) and each activation step is separately authorised (see
`docs/GOLD_SNAPSHOT_ACTIVATION.md`). F2 was measured with two read-only dry-runs on Databricks
(no write, no publication).
Three distinct gates apply, each checked where it lives:
- **Producer gate** (Databricks, notebook 15): job parameter `publication_enabled`, default
  `false`. Only the exact string `true` opens it (`TRUE`, `True`, ` true`, empty, `1`, `yes` keep it
  closed). It is checked before anything is read: closed means no Gold read, no secret lookup, no
  dispatch.
- **Gold quality gate** (Databricks, notebook 15, and again in the GitHub publisher): manifest
  `quality_status=PASSED`, `dashboard_ready=YES`, `ops_status=PINNED_INPUT_ALIGNED`, one
  `refresh_id`, pinned Delta versions. A miss aborts before any data row is read; no secret lookup.
- **GitHub gate** (GitHub, workflows): repository variable `RMI_GOLD_SNAPSHOT_ENABLED` (default
  unset). It is evaluated by `gold-snapshot.yml` and `pages.yml` on GitHub, not by the notebook:
  with the GitHub gate closed a dispatch that is sent is accepted (HTTP 204) but the publish job
  is skipped, so the order of opening (GitHub first, producer last) is an operating rule.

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
* **Idempotency**: same `refresh_id` and same content → `unchanged`, no commit. `unchanged`
  is not "nothing to do": `deploy_needed` is `true` unless Pages already serves exactly the branch
  checksum (or `false` only when the probe positively confirms it), so a duplicate can recover a
  missed Pages deployment. `rejected_out_of_order` always has `deploy_needed=false`.
* **Out of order**: a release with a different `refresh_id` is published only if it does not
  regress on any comparable field (`refreshed_at`, `source_watermark`, and `source_version` when
  both releases record it for the same `source_table`) **and** advances strictly on at least one.
  Anything else (older, mixed, or identical ordering values) is `rejected_out_of_order`; two
  different releases with identical ordering values are never both accepted. Metadata written
  before `source_version` was recorded is compared on timestamps only; a version is never invented.
* **Same `refresh_id`**: idempotent (`unchanged`) when content and provenance are identical,
  `REFRESH_ID_CONFLICT` otherwise. With a corrupt current snapshot the same release may repair it
  only if both its ordering identity and its `content_digest` equal those recorded in
  `PUBLICATION.json`. `content_digest` is the SHA-256 of the canonical comparable form of the
  snapshot (everything except `generated_at`, `producer_job_run_id`, `payload_sha256` and each
  view's `query_generated_at`), so a re-run of the same release by another job run repairs it,
  while different counts, versions or provenance are `REFRESH_ID_CONFLICT`. Legacy metadata has
  no content identity: same-release repair is then refused (`RECOVERY_IDENTITY_UNAVAILABLE`) and
  the branch is repaired by the next strictly newer release.
* **Temporal anomalies**: the publisher refuses (`FUTURE_TIMESTAMP`) a release whose
  `refreshed_at` or `source_watermark` is after its own UTC clock (the GitHub runner), before the
  branch is read; the rollback script applies the same rule to the snapshot it would promote.
  `HistoricalAnalytics` keeps its own check against the wall clock.
* **Provenance**: `GOLD_SOURCE_RUN_ID` is mandatory (`SOURCE_RUN_MISSING`), a positive integer of
  at most 20 digits (`SOURCE_RUN_INVALID`) equal to `producer.job_run_id`
  (`SOURCE_RUN_MISMATCH`), all checked before the remote is contacted.
* **Remote resolution**: publisher and staging resolve the exact ref `refs/heads/gold-snapshot`
  (`ls-remote` matches by suffix, so `refs/heads/backup/gold-snapshot` is never taken for the data
  branch). A failed listing or fetch is `REMOTE_UNAVAILABLE` (publisher) or a classified remote
  error (staging); nothing is published or staged from an unverifiable remote state.
* **Checksum file**: exactly `<64 lowercase hex>`, two spaces, `observed.json` with an optional final LF
  (no CR, no extra tokens, no other file name), identical in Python (`verify_snapshot_bytes`,
  inherited by staging) and in the browser; cases are shared in
  `frontend/tests/fixtures/gold/checksum-cases.json`.
* **Atomicity**: tree + commit are built with git plumbing and published with one ref update;
  a failed push (`PUBLISH_CONFLICT`) leaves the previous commit as the live snapshot.
* **Retention**: history is compacted (orphan commit + `--force-with-lease`) after 400
  publications (`RMI_GOLD_SNAPSHOT_MAX_PUBLICATIONS`); the latest valid snapshot is always kept.
* **Pages coordination** (`GITHUB_TOKEN` pushes do not trigger workflows): the publisher
  explicitly runs `gh workflow run pages.yml --ref main` only when `deploy_needed=true`: after
  `published`, or after `unchanged` when Pages does not provably serve the branch checksum.
  Pages shares `group: github-pages` (no cancel), so deployments serialise; rejected runs and
  in-sync duplicates trigger nothing (no loops, no duplicate deploys).
* **Pre-deploy validation**: `scripts/stage_gold_snapshot.py` re-verifies the branch content.
  Branch missing → nothing shipped; invalid → build fails and the previous deployment stays.
* **Security**: inputs only via `env:` (never `${{ }}` inside `run`), actions pinned to SHAs,
  `permissions: {}` by default, job-level `contents: write` (data branch) + `actions: write`
  (dispatch of `pages.yml` in this repository, named explicitly) only, no secrets referenced by
  the workflow. Both workflows run only when `github.repository` is the authorized repository
  (a fork or copy never publishes, dispatches or deploys).
* **Dedicated dispatch credential (M1-5)**: notebook 15 reads only the secret
  `rmi_github` / `gold_snapshot_dispatch_token`, never task 14's `persist_dispatch_token`
  (refused explicitly) and never another task's secret as a fallback. It is a fine-grained token
  limited to this repository with *Actions: read and write* (plus the implicit *Metadata: read*).
  The secret is read only after the producer gate is open and the dry-run checks are `OK`, right
  before the single dispatch; missing, empty or malformed (not one opaque word) fails closed with
  `credential_unavailable` / `credential_invalid` and no dispatch. The destination URL is a
  constant (`api.github.com`, this repository, `gold-snapshot.yml`) re-checked before the
  request, redirects are refused, and no token, secret name or exception message is printed.
  Creating the secret is an M2 step; Persist (task 14) is unchanged.
* **Dependencies (M1-5)**: the publisher, rollback and staging install only
  `requirements-gold-snapshot.txt` (14 pinned packages, the reviewed pins of
  `requirements-runtime.txt`, complete with transitive dependencies) with
  `--no-deps --only-binary=:all:` followed by `pip check`; scikit-learn, scipy, pyarrow and the
  Databricks connector are no longer installed in these jobs.
* **Pages probe**: the publisher's checksum probe reads only the exact URL
  `https://matteocavo.github.io/rome-mobility-intelligence/data/gold/observed.json.sha256`
  (any other account, repository, path, scheme or query is not probed and counts as "not in
  sync") and refuses redirects (also "not in sync"), so it can only cause an extra deployment,
  never a skipped one.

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
`ORDERING_FLOOR_UNAVAILABLE`, `SOURCE_RUN_MISSING`, `FUTURE_TIMESTAMP`,
`RECOVERY_IDENTITY_UNAVAILABLE`,
`ROLLED_BACK_RELEASE_REJECTED`, `ROLLBACK_STATE_INVALID`, `PUBLICATION_META_INVALID`,
`SEQUENCE_INVALID`, `REMOTE_UNAVAILABLE`, `SNAPSHOT_TOO_LARGE`, `INTERNAL_ERROR`; rollback also
`BRANCH_ABSENT`, `NO_VALID_PREVIOUS`, `NOTHING_TO_ROLL_BACK`, `ROLLBACK_STATE_UNAVAILABLE`,
`GIT_ERROR`; statuses
`published | unchanged | rejected_out_of_order | failed`; staging: `BRANCH_INCOMPLETE`,
`NETWORK_ERROR`, `ACCESS_ERROR`, `GITHUB_ERROR`, `REMOTE_ERROR`. Notebook statuses: `OK`,
`OVER_BUDGET`, `ABORTED`, `DISPATCH_FAILED`, `PUBLICATION_DISABLED`.
Browser: `GOLD_SNAPSHOT_MISSING`, `GOLD_SNAPSHOT_HTTP`, `GOLD_SNAPSHOT_NETWORK`,
`GOLD_SNAPSHOT_TIMEOUT`, `GOLD_SNAPSHOT_TOO_LARGE`, `GOLD_SNAPSHOT_CHECKSUM`,
`GOLD_SNAPSHOT_INVALID` (plus `GOLD_VIEW_RENDER` in the UI error boundary); the freshness
status (`AGGIORNATO` ≤6 h, `IN RITARDO` 6–24 h, `OBSOLETO` >24 h, measured on the operational
watermark of the snapshot) is shown together with all effective dates and never replaces data.
`FRESCHEZZA NON VERIFICABILE` (`UNVERIFIABLE`) is shown instead when a timestamp is not a valid
instant (`INVALID_TIME`) or when the watermark or the Gold refresh is more than **300 seconds**
after the device clock (`CLOCK_SKEW`, `CLOCK_SKEW_TOLERANCE_SECONDS`). In that case no age is
computed, the snapshot is not discarded and its effective dates stay visible; it is never shown as
AGGIORNATO. Within the 300 s tolerance a slightly future watermark counts as age 0. The tolerance
concerns the browser only; the publisher has no tolerance (see Publication safety).

## Frontend

`frontend/src/api/goldSnapshot.ts` fetches the two same-origin files, enforces the 1 MB cap,
verifies SHA-256 with `crypto.subtle`, then validates the closed contract of the Python model:
exact root, view, item and bucket key sets, `attribution`, `temporal_source` (columns, row shape,
period), positive numeric `producer_job_run_id`, `gold_versions` keys, real calendar dates,
ISO-8601 instants (`T`, at most 6 fractional digits, `Z` or `±hh:mm` below 24:00), item
`weekday` 1–7 and `hour` 0–23, and
the view semantics (overview has exactly one row; routes/stops carry no buckets or period;
temporal carries buckets over a service-date period and no items). Each view is then parsed with
the existing `parseObserved`, unchanged and still shared with the live source. The overview
renderer never indexes an empty `items` array, and a view that fails to render is contained by an
error boundary in the section (other sections stay usable). The legacy live endpoint `/public/analytics/observed` is kept temporarily
(compatibility and diagnostics) and is the default until `pages.yml` stages a verified snapshot and
builds with `VITE_GOLD_SOURCE=snapshot`. The section text names the source actually configured
(live endpoint or verified static snapshot). The banner recomputes the freshness status every
60 s from the operational watermark, so a page left open moves from AGGIORNATO to IN RITARDO /
OBSOLETO without a reload. **Custom date ranges are not implemented yet**: the snapshot keeps the
original grain (`temporal_source`) so they can be added without a schema change; until then the
date inputs stay visible but disabled in snapshot mode.

Network robustness (M1-3): each attempt fetches both files with `redirect: 'error'`,
`credentials: 'omit'` and an `AbortController` timeout of 15 s (`GOLD_SNAPSHOT_TIMEOUT`); bodies
are read as a stream and cut at 1,000,000 bytes for `observed.json` (1,024 for the checksum file)
without downloading the rest (`GOLD_SNAPSHOT_TOO_LARGE`). HTTP errors (`GOLD_SNAPSHOT_HTTP`, 404 is
`GOLD_SNAPSHOT_MISSING`), network errors and redirects (`GOLD_SNAPSHOT_NETWORK`), checksum
mismatch (`GOLD_SNAPSHOT_CHECKSUM`) and schema errors (`GOLD_SNAPSHOT_INVALID`) stay distinct.
Exactly one retry, ~1 s later, follows a checksum mismatch only (a CDN edge serving the JSON of one
publication with the checksum of another): both files are fetched again with a cache-busting query.
There is no retry after a 404, an HTTP/network error, a timeout or a schema error, no loop, and
never a fallback to unverified data.

Reading and time limits, stated precisely:

- The body is read only through its `ReadableStream`. There is no fallback to
  `response.arrayBuffer()`: a response that does not expose a readable stream is refused
  (`GOLD_SNAPSHOT_NETWORK`), because it could only be read without a size bound. On a size
  overrun, a timeout or a stream error the reader is cancelled; after a complete read its lock is
  released. A body that will not be read (error status, declared oversize, redirect) is cancelled.
- The 15 s deadline of an attempt covers the requests, the body reads and the asynchronous SHA-256
  verification. It does not cover the synchronous JSON parse and contract check (at most
  1,000,000 bytes), which cannot be pre-empted in the browser main thread.
- Upper bound of the asynchronous waits: 2 × 15 s + 1 s ≈ 31 s when a checksum mismatch triggers
  the single retry, 15 s otherwise. This is a bound on timers, not a wall-clock guarantee: browsers
  can delay timers on a throttled or suspended tab.
- Whether the cache-busting retry reaches a fresh copy depends on the CDN honouring the query
  string; the real CDN behaviour is validated in M2 (activation), not here.

In snapshot mode the file is fetched and verified once; the four views stay in memory and tab
changes only switch the displayed view (no fetch, no hashing). The button becomes an explicit
"Ricarica snapshot Gold" refresh. A tab changed while loading shows the selected view when the
load completes. The freshness banner is shown only next to loaded data, never next to the idle
state. Live mode is unchanged (one request per view, on demand).

`frontend/scripts/check-production-build.mjs` checks the Gold assets of the real artifact:
`VITE_GOLD_SOURCE=snapshot` requires `data/gold/observed.json` and its canonical, matching
checksum; any other value requires that no Gold asset is present at all (revocation).

## `PUBLICATION.json` contract (`meta_version` 2)

Internal to the data branch and independent of `payload_version`. Written on every publication
and rollback with all of: `meta_version`, `sequence`, `refresh_id`, `refreshed_at`,
`source_watermark`, `source_table`, `source_version`, `sha256` (of `observed.json`),
`content_digest`, `rollback_floor` (object or `null`) and `rolled_back_releases` (list); rollback
commits add `restored` and the `replaced_*` fields. Reading an existing branch fails closed when:

* a field is missing, null or malformed (`PUBLICATION_META_INVALID`, `SEQUENCE_INVALID`);
* the metadata does not describe the snapshot at the root (`refresh_id`, `sha256` or
  `content_digest` differ) (`PUBLICATION_META_INVALID`);
* the protections are incoherent (`ROLLBACK_STATE_INVALID`): floor without list or list without
  floor, incomplete or duplicate entries, more than 100 entries, an entry above the floor, the
  root release listed as removed, or a rollback commit whose replaced release is not listed.

`meta_version` must be exactly the integer `2` (not `true`, `2.0`, `"2"` or `null`); keys
outside the contract are refused. The root identity (`refresh_id`, `refreshed_at`,
`source_watermark`, `source_table`, `source_version`, `sha256`, `content_digest`) must match the
valid snapshot at the root, otherwise `PUBLICATION_META_INVALID` and the branch is not touched.

Legacy metadata (key `meta_version` absent, as written by the first publisher) is accepted only in
the exact form that publisher produced: the keys `sequence`, `refresh_id`, `refreshed_at`,
`source_watermark`, `sha256` and nothing else, with a non-negative integer sequence, a non-empty
`refresh_id`, offset-aware instants and a lowercase SHA-256. Its root identity is checked on these
fields only. Any other key, a missing key or a wrong type is `PUBLICATION_META_INVALID`
(`SEQUENCE_INVALID` for the sequence); a legacy rollback commit (`restored`,
`replaced_refresh_id`) cannot prove a floor and is `ROLLBACK_STATE_INVALID` (manual decision
required, M2). The next publication rewrites it as `meta_version` 2. No data branch
has been created yet, so no legacy file exists in practice.

## Rollback protection (persistent)

`PUBLICATION.json` holds two separate structures, written by the rollback script and carried
forward unchanged by every later publication, rollback and compaction:

* `rolled_back_releases`: the explicit list of removed releases (`refresh_id`, `refreshed_at`,
  `source_watermark`, `source_table`, `source_version`), bounded to the latest 100 entries. A new
  dispatch of any of them fails with `ROLLED_BACK_RELEASE_REJECTED`.
* `rollback_floor`: the field-wise maximum of every removed release. A new release must be
  strictly ahead of it (same rule as ordering), otherwise it is `rejected_out_of_order` with
  `reason: ROLLBACK_FLOOR`. This also blocks older or intermediate releases and keeps covering
  entries that fall out of the bounded list.

A corrective release computed on the same feed (same watermark, later Gold refresh) passes the
floor and is published; accepting it never shrinks either structure. The only release exempt from
the floor is a verified repair of the release already registered at the branch root (for
example the release restored by a rollback, whose snapshot later became corrupt): it must match
the recorded ordering identity and `content_digest`, and it leaves the floor and the list
unchanged.

Bounded list guarantee: when more than 100 releases have been rolled back, the oldest entries
leave `rolled_back_releases`. Their original payloads stay refused, because the floor is merged
before the list is trimmed and every removed release is at or below it on all comparable fields;
they are reported as `rejected_out_of_order` / `ROLLBACK_FLOOR` instead of
`ROLLED_BACK_RELEASE_REJECTED`. What is lost for them is only the specific error code and the
per-release record in the metadata. The guarantee concerns the **replay of the original
payload** (and any release not strictly ahead of the floor); it is not a permanent uniqueness
registry of identifiers: an expelled `refresh_id` is not remembered as such. Each rollback also records
`replaced_refresh_id`, `replaced_refreshed_at`, `replaced_source_watermark` and
`replaced_source_version`. When the current snapshot is corrupt, the identity of the removed
release comes from the floor in `PUBLICATION.json`; if neither is usable the rollback stops with
`ROLLBACK_STATE_UNAVAILABLE`. Unreadable protections (`ROLLBACK_STATE_INVALID`), a missing or
unparseable `PUBLICATION.json` on an existing branch (`PUBLICATION_META_INVALID`) and a sequence
that is not a non-negative integer (`SEQUENCE_INVALID`, booleans included) all fail closed with
the branch untouched.

## Rollback and containment

Five distinct actions (suspend new publications / keep the last valid snapshot / roll back to the
previous snapshot / revoke public distribution / revoke the dedicated dispatch credential) with
exact commands are in `docs/GOLD_SNAPSHOT_ACTIVATION.md`.
Each publication keeps the prior valid snapshot under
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

Actual behaviour of `databricks/15_gold_snapshot.py` (verified on the code, not executed in
publish mode):

* `mode=dry_run`: the report (`status` `OK | OVER_BUDGET | ABORTED` plus `error_code`) is printed
  and returned as the notebook exit value; the Databricks `result_state` is `SUCCESS` whatever the
  status (the first F2 run was `SUCCESS` with `ABORTED`).
* `mode=publish`: the report is printed to the run output first; then any status other than `OK`
  or `PUBLICATION_DISABLED` (`OVER_BUDGET`, `ABORTED`, `DISPATCH_FAILED`) raises `SnapshotAbort`
  with the `error_code` (or the status) as its only message, so task 15 ends **FAILED** and no exit
  value is returned. `OK` means the dispatch was accepted (HTTP 204) by GitHub, **not** that the
  snapshot was published (`published` stays `false`). Task 15 is a leaf task after the Gold
  release: its failure never changes the Gold release, Persist or the scoring gate.

The pipeline result is never reused as publication state. In
GitHub the publication state is the `gold-snapshot` workflow conclusion and its step summary
(`status`, `error_code`, `deploy_needed`). The last valid snapshot stays served in every failure.

## F3 preparation (local, offline) and review corrections

`publish` mode of notebook 15: the producer-side licence gate `publication_enabled` (default
`false`; opened only by the exact string `true`) is evaluated first and returns `PUBLICATION_DISABLED` without reading Gold, reading the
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
