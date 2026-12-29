# API connection, source age and batch regularity

The header reports API reachability independently of the freshness of the
snapshot currently displayed. A successful coherent summary/current acquisition
sets provenance API and records the client acquisition time. A failed refresh
retains the last usable snapshot, switches its provenance to LKG, and preserves
the original successful acquisition time. The initial bundled snapshot uses its
capturedAt value. An absent capture time is shown as unknown.

| Data state | Rule |
| --- | --- |
| LIVE | Validated API snapshot, source age from zero through 120 seconds inclusive |
| DELAYED | Validated API snapshot, source age above 120 through 16,200 seconds inclusive; batch data, not real-time |
| STALE | Source age above 16,200 seconds, or retained/bundled LKG provenance |
| UNAVAILABLE | No usable source timestamp/provenance, including missing, malformed or future timestamps |

Source time later than acquisition time is invalid. Future or malformed live
source timestamps cannot replace the retained valid population. A valid empty
response retains the existing table empty state, independently of API reachability.
Historical rows keep their persisted-history origin and pagination.

The displayed source watermark determines age. A new API response or newly
generated prediction cannot reset it. Local timers update age at most every
30 seconds and also at the 120/16,200-second boundaries. These timers perform no
network polling. Focus/visibility changes reclassify a resumed tab immediately.
The UI shows the complete source time and last valid acquisition
time in Europe/Rome, with date, seconds and timezone. API success with an expired
source remains visibly STALE. API failure with usable LKG keeps data visible as
STALE while the connection indicator reports the API failure.

## Actual source freshness

The source watermark is the GTFS-RT feed timestamp preserved through the pipeline,
not the Bronze acquisition, feature preparation, inference or API refresh time.
The displayed age remains the elapsed time since that source timestamp. LIVE
still requires at most 120 seconds; the wider batch window does not make old data
LIVE. For example, a 73-minute source remains visibly 73 minutes old.

## Operational batch regularity

The DELAYED state is labelled "Dati batch · non in tempo reale" in Italian and
"Batch data · not real-time" in English. Its 4h30 window accommodates the existing
three-hour downstream interval, approximately one hour of processing, up to
20 minutes between ingestion runs and a further 10 minutes of margin including
the API cache. This is an initial operational allowance, not a latency guarantee
or a measurement of passenger usefulness. Missing cycles or longer execution
times can still exceed it. No scheduler or backend cache setting changes.

LKG remains STALE regardless of age, and invalid/future timestamps remain
UNAVAILABLE. API connection status remains independent of both source age and
batch classification. Historical rows retain their separate archive provenance.

## Temporal usefulness for a passenger

A source within the batch window can still describe events that have already
happened. A useful passenger prediction must precede its target event and satisfy
the separate model/target temporal validation requirements. DELAYED is not proof
of that validity, nor permission to persist expired operational predictions.
This frontend classification changes no model, inference or persistence guard.


## Availability and retained snapshots

API reachability, scoring update state, snapshot provenance and feed age are
separate indicators. A reachable catalog/history API does not assert that
Databricks or scoring is available. The page remains usable during initialization
using the browser snapshot, falling back to the distributed LKG. A failed refresh
retains the page's last valid data and original successful acquisition timestamp.
Provenance distinguishes API, backend-retained, browser-retained, in-page retained
and bundled LKG. All retained sources use STALE, irrespective of source age.

An explicitly retained backend response keeps the source and prediction generation
timestamps; acquisition still denotes receipt by this browser, never Bronze
acquisition. Browser records expire at 24 hours from acquisition or source time;
backend fallback is bounded by source age of 24 hours. The bundled LKG remains a
labelled historical fallback under the pre-existing policy. No TTL changes LIVE,
DELAYED, the 4h30 UI boundary or the two-hour persistence admission policy.

## Recovery of the current-population reads

Each scoring read (`/public/summary`, `/public/predictions/current`) gets at most one
retry, except the bounded build wait below:

- 503/504: the backend's `Retry-After` (whole seconds) up to the 60 s budget means a
  cache-only re-read after that delay, capped at 30 s. A larger value means the backend is building the population: the page
  re-reads `cache=only` every 10 s until that `Retry-After` (at most 150 s, the refresh
  budget) has elapsed, then ends the read. These polls never start a refresh. A missing
  or invalid header waits 30 s (the cache-only re-read is not subject to the cooldown).
- Browser timeout (50 s): wait 10 s, then re-read once, cache-only.
- Both re-reads add `cache=only`: the backend answers from memory or its retained
  snapshot and never starts a refresh, so an automatic retry cannot cause a warehouse
  query (a plain re-read could, once the first build has ended and the cooldown or the
  cache has expired). Cache-only re-reads time out after 15 s. A backend without this
  path rejects the parameter with 422, which ends the read.
- When the summary was recovered this way, the reads that depend on it in the same
  load (current page, network and filtered aggregates) are also sent with `cache=only`
  and are not retried, so they cannot start the build the recovery avoided. The page
  still checks that summary and rows share source watermark and generation time.
  Organic loads, where the summary was read normally, are unchanged.
- Gateway 502: one `cache=only` re-read after 10 s (until #106 a plain re-read, the one
  exception to the cache-only guarantee; a first read that never reached the app is now
  re-read by the page under its own limits). History keeps its single 1.5 s re-read and
  ignores `Retry-After`.
- 429, network errors and cancellation are not retried by the client (see the bounded
  page-level re-reads under "First visit with a cold backend"). Unmounting the page cancels
  the request and any pending wait. A language change or section navigation does not.

Nominal maximum per read: 50 s + 10 s + 15 s = 75 s (gateway path 50 + 10 + 15 s;
build wait 150 s of 10 s polls).
Automatic reads of the page are additionally cut by the wall-clock limits below.

The backend sends `Retry-After` only on the current-population routes, derived from
its existing 30 s cooldown and 150 s refresh budget (values unchanged), and exposes it
through CORS. The page keeps the last failure as a fixed label (`timeout`, `network`,
`unavailable`, `dependency_timeout`, `gateway`, `rate_limited`, `inconsistent`, ...)
in `data-last-failure`, without bodies, headers or network details.

## First visit with a cold backend (issue #106)

- **Retained first (`cache=prefer`):** the first scoring reads of a visit (summary,
  default first page, unfiltered network aggregate) carry `cache=prefer`. The backend
  answers at once from the in-memory cache or a valid retained snapshot (24 h window,
  declared `snapshot_state: "retained"`); without one it reads normally. Filtered
  queries ignore the parameter. Refreshes never send it.
- **Live follow-up:** a retained first answer is followed by exactly one normal
  background read, which runs the organic build and replaces the data without a
  reload; meanwhile the page shows "Snapshot conservato dal backend" and the source
  age. If the follow-up fails, the retained data stay visible and declared as such.
- **Historical snapshot, whatever the origin:** whenever the source feed shown is older
  than 24 h (bundled, browser, backend-retained or live API data alike), the hero,
  charts and current-situation table replace "corrente"/"attuale" wording with
  "snapshot storico", and API/backend data carry a non-dismissible notice with the feed
  time. The "data update" counter shows minutes and seconds under 1 h, hours and minutes
  under 24 h, then days and hours.
- **Archive, never "current":** data older than 24 h that did not come from the backend
  (bundled, browser or page copy) are shown under an explicit "Dati recenti non
  disponibili" notice (`role="alert"`, `data-archive="true"`), not as current data.
- An older backend rejects `cache=prefer` with 422; the page repeats the read once
  without it, so the release order of frontend and backend does not matter.
- **Visible wait, 40 s (29/12/2026, issue #106):** while the first live read is pending
  and only archive data (older than 24 h) are available, the page shows a compact
  `role="status"` message with a small spinning icon (`motion-safe:animate-spin`, so it
  stops under `prefers-reduced-motion`): "Aggiornamento dei dati in corso. L'avvio del
  servizio può richiedere alcuni minuti; la pagina si aggiorna da sola." No progress
  bar, no seconds counter. Only the current-data blocks wait; navigation, history,
  analytics and technology stay usable. At most 40 s after page start the page shows the
  archive data under the non-dismissible archive notice, which says that recovery is
  still running ("la pagina riprova in automatico e si aggiorna da sola"); live data
  replace them as soon as they arrive.
- **Background recovery (`src/api/liveRetry.js`):** after a transient failure
  (`network`, `timeout`, `gateway`, `unavailable`, `dependency_timeout`) the page runs
  the live read again after 10, 15, 20, then every 30 s. No wait exceeds 30 s. The cycle
  has a wall-clock budget of 240 s from its first read, request time included: no
  re-read starts after it, and an automatic read still running then is cancelled. The
  notice then drops "retrying" and points to the Refresh button. No polling, no
  keep-alive. A manual refresh ends the cycle; unmounting cancels it.
- **Warehouse limit:** re-reads are `cache=only` (never a build), except at most one per
  visit: a `cache=prefer` re-read, 2 s later, after the application's own 503 without
  `Retry-After`. That answer is recognised by its exact JSON `detail` ("Current scoring
  summary temporarily unavailable" / "Public data temporarily unavailable"), and it is
  readable only because the application adds CORS headers; a proxy error page has
  neither and reaches the page as a network error. It proves the backend is alive, has no
  data, is not building and is not cooling down, so nobody builds unless asked: this
  covers a first read lost while the container starts. Network errors never earn a
  prefer re-read: the next cache-only re-read either succeeds or produces that answer.
  Per visit, therefore, at most two builds: the organic one (unchanged) and this one,
  only if the organic build never started or failed. The contract is pinned by
  `tests/test_public_retry_after.py` (backend) and `frontend/tests/public-recovery.test.mjs`.
- **Return re-read:** after the cycle ends, the tab becoming visible again or the
  browser's `online` event triggers exactly one more live read, with the same prefer
  allowance (never spent twice), cancelled after 75 s. It is not armed again until a
  read succeeds.
- **Client waits:** the first scoring read times out after 50 s (a dropped connection does
  not stop a synchronous backend build; the cache-only re-read after 10 s then gets the
  completed cache). A `Retry-After` up to 60 s is waited at most 30 s before the
  cache-only re-read, which the backend's failure cooldown does not affect.
- **Catalog and history after start-up:** their reads time out (15 s) while the
  container starts. When the live read then succeeds, each of them that failed is read
  once more (GTFS catalog and Neon history: no warehouse query). While the live read is
  still waiting, those timeouts do not set the header to "service unavailable".

## Persisted retained snapshot (M3-3 part B)

The backend's retained snapshot also survives a restart, in the application PostgreSQL
database (table `public_current_snapshot`, one row). It does not replace E2 (#87): the
scoring source and the Warehouse stay as they are. With the post-Persist refresh enabled
(below) the first visitor after a spin-down is served from it at once; otherwise it
depends on an earlier successful visit within 24 h.

- **Producer:** only the organic build that already happens. After it publishes the
  in-memory cache and releases the population lock, the backend writes the top 20 rows,
  the summary and the unfiltered network aggregate of that same build, computed from
  the full population (never from the 20 rows). No warm-up, keep-alive or background
  thread.
- **Post-Persist refresh (B1, issue #106):** when the repository variable
  `RMI_RETAINED_REFRESH_ENABLED` is `true`, the Persist workflow runs a separate step
  after a successful Persist: one authenticated `POST
  /predictions/current/retained-snapshot` (service key, no body, no query) that runs the
  same build on the feed Persist just read, ignoring the 300 s in-memory cache, and
  stores the snapshot. One attempt, no retry, 170 s client timeout, 4 min step timeout,
  `continue-on-error`: it can neither fail nor delay Persist. It never runs alongside
  another build (`busy`). Fixed outcome labels only (`retained_refresh outcome=...`).
  Rollback: unset the variable.
- **Writes:** one statement, only when the source watermark is strictly greater than
  the stored one (enforced by the database: older, equal or same-feed rebuilds with
  another model are not written). Watermarks more than 300 s in the future are rejected.
  The process also skips feeds it has already written or read, so a same-feed rebuild
  opens no connection.
- **Reads:** on the failure, cooldown, concurrent-refresh, `cache=only` and
  `cache=prefer` paths, when memory has no retained snapshot; a failed or empty read is
  tried again only on a later access, at least 30 s later. (D1-a, 10/12, limited reads
  to the first four paths; `cache=prefer` was added on 24/12 for the first visit.)
- **Validation, fail-closed:** payload version, size (256 KiB), SHA-256 of the exact
  stored text, closed contract (no extra fields, at most 20 rows, no NaN/Infinity),
  header columns, model identity (manifest digest, feature contract, threshold),
  same-build coherence of summary, rows and aggregate, and the unchanged 24 h window.
  Any failure means "no persisted snapshot", which is today's behaviour.
- **Budgets:** read statement 1000 ms, write statement 1500 ms, lock 500 ms (`SET LOCAL`),
  existing pool. At most one snapshot operation per process. Failures are logged with
  fixed labels (`public_snapshot_store operation=... outcome=...`) and counted
  (attempts, writes, monotonic conflicts, invalid, unavailable).
- **Served from it:** summary, the default first page (`total` is the full population of
  the build) and the unfiltered network aggregate, all with `snapshot_state: "retained"`.
  Other pages, sorts, filters, search and filtered aggregates stay 503, as before.

Database not configured, migration not applied or runtime grants missing: the store
fails closed and serving is today's. Migration `0002_public_current_snapshot` and the
runtime grant (`GRANT SELECT, INSERT, UPDATE ON public.public_current_snapshot`, no
DELETE, no DDL) are explicit operator steps, see `PREDICTION_HISTORY.md`.

## Last-known-good snapshot refresh

The manual `refresh-snapshot.yml` workflow starts only from `main`, keeps the validated
candidate while switching branches and updates the stable `snapshot-refresh` branch without
force push. It reuses the open PR; a change limited to `capturedAt` does not create a commit. A
conflict while merging `main` stops the process without publication. `quality.yml` and
`frontend.yml` are started explicitly through `workflow_dispatch` on the PR branch before the
human merge; `GITHUB_TOKEN` cannot bypass branch protection. The job token needs
`contents: write`, `pull-requests: write` and `actions: write`; no PAT is required, but the
Actions setting that allows PR creation must be enabled.

Before treating the automation as verified, run a trial on GitHub: check the PR number across
two runs, the SHA of the checks, `main` protection and the Pages deploy after an authorised
merge. Local tests simulate Git/GitHub CLI and do not replace this remote check.
