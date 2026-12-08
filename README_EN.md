# Rome Mobility Intelligence

[🇮🇹 Italiano](README.md) | **🇬🇧 English**

Rome Mobility Intelligence estimates the probability that a Rome public transport vehicle will
reach **its next stop at least five minutes late**. It connects GTFS/GTFS-Realtime observations,
a scikit-learn classifier, a FastAPI service and an interactive dashboard. The map shows static
GTFS stops and shapes, not live vehicle positions.

Current version: **v1.0.1**. v1.0.2 is in preparation and has not been released yet
([current status and roadmap](#current-status-and-roadmap)).

**[Open the dashboard](https://matteocavo.github.io/rome-mobility-intelligence/)** —
the API on Render Free may take a while to wake up. The initial view uses a validated
production snapshot (last-known-good) with its original timestamp shown: an API that responds
does not imply fresh data, and there is no real-time SLA.
[Freshness rules](docs/FRONTEND_DATA_FRESHNESS.md) ·
[Setup](#local-setup) · [Architecture](docs/ARCHITECTURE.md) ·
[Model evaluation and limits](docs/REAL_MODEL_EVALUATION.md)

![Static dashboard preview: values are historical, not current observations](https://matteocavo.github.io/images/rome-mobility-intelligence-cover-panoramica.png)

The preview is an existing portfolio screenshot, not a live state.
The sklearn test on a 25,000-row sample and its limits (short temporal holdout, probability
calibration not demonstrated, no like-for-like comparison with Spark) are in the
[recorded evaluation](docs/REAL_MODEL_EVALUATION.md). The
[Rome Public Transport Reliability](https://github.com/matteocavo/rome-public-transport-reliability)
repository holds the lakehouse and Data/ML pipeline; detailed setup, security, operational
evidence and architecture follow below.

## Featured on Italy's national open data portal

Rome Public Transport Reliability, the companion Data Engineering and historical analytics
project behind Rome Mobility Intelligence, is featured in the open data reuse showcase of
dati.gov.it, Italy's national open data portal run by the Agency for Digital Italy (AgID).

[See the official project page on dati.gov.it](https://www.dati.gov.it/node/542)

Rome Mobility Intelligence is an independent project, separate from Rome Public Transport
Reliability, which is the project the dati.gov.it listing refers to.

## Current status and roadmap

This section separates what is running from what is only prepared or planned.
Planning lives in the repository's issues and milestones.

**Running (v1.0.1)**

- GitHub Pages frontend and FastAPI backend on Render Free, with server-side sklearn inference,
  Databricks current scoring and prediction history on Neon.
- Event-driven Persist of the current population: when the downstream refresh completes,
  Databricks task 14 sends a `workflow_dispatch` to `persist-current-predictions.yml`. The
  workflow no longer has a cron; manual dispatch remains available.
  [Activation order, failure semantics and rollback](docs/PERSISTENCE_EVENT_DISPATCH.md).
- Render backend: Docker service on the Free plan, built from `Dockerfile.zero-cost` with the
  private model baked in at build time, **Auto-Deploy Off**: every deploy is manual and
  explicitly approved.

**Completed**

- M1 — Gold Snapshot Hardening: milestone closed (PRs #92 and #96).
- Render backend aligned with the approved revision `9d81985`: controlled manual deploy
  succeeded on 8 December 2026, with `/health` and `/ready` returning HTTP 200. Auto-Deploy stays Off.
- Operational ID contract in Persist: PR #95 merged but **not yet validated in
  production**. Operational validation (#94) is waiting for the next natural Persist run.

**In preparation for v1.0.2** (tracking: [#98](https://github.com/matteocavo/rome-mobility-intelligence/issues/98))

- #93: Persist is not dispatched when the source snapshot is already stale. Under
  implementation, not yet operational.
- Release notes in `docs/RELEASE_NOTES_v1.0.2.md`, as for v1.0.0 and v1.0.1.

**Prepared but inactive**

- Gold Snapshot (static historical aggregates): code merged, gates closed. Activation (#86)
  depends on licence clearance (#80) and needs separate approvals.
  [Activation runbook](docs/GOLD_SNAPSHOT_ACTIVATION.md).
- n8n orchestration on OCI: deployment prepared, not provisioned (see next section).

**Future, not running**

- Live vehicle monitoring (#88): depends on licence clearance; PR #74 is on hold.
- Real-time prediction, model quality and observability, infrastructure and scalability:
  milestones M2–M7 are open.

None of this work changes the model, the ML contract or the thresholds.

## Operational status and infrastructure evidence

**Optional OCI orchestration — deployment prepared; provisioning not yet done.**
A1 Flex on OCI Always Free remains the preferred target and is currently blocked by host capacity.
A real-container test on GitHub Actions rates E2 Micro as **MARGINAL**:
functional checks pass with no OOM or swap, but start and restart under constrained CPU
take about 213 and 194 seconds. This result does not authorise provisioning.
[E2 Micro test and simulation limits](ops/n8n/oci/E2_FIT.md) ·
[OCI deployment and backup runbook](ops/n8n/oci/README.md).
**Only one scheduler active at a time**; GitHub Actions remains the opt-in fallback.

**Companion project:** [Rome Public Transport Reliability & Delay Prediction](https://github.com/matteocavo/rome-public-transport-reliability),
the Data/ML repository that feeds this application runtime.

Public **FastAPI + scikit-learn** application for operational ML on Rome's public transport.
Status: **v1.0.1 — GitHub Pages frontend and Render Free backend live, Neon prediction history active**.
HistGradientBoosting with inclusion weights, validation threshold 0.35; TEST evaluated once.
No real-time SLA. Application: <https://matteocavo.github.io/rome-mobility-intelligence/>.
Backend: <https://rome-mobility-intelligence-matteocavo.onrender.com>. [Results and limits](docs/REAL_MODEL_EVALUATION.md).

**P0: EUR 0 recurring infrastructure.**
**Planned primary low-code orchestrator: n8n Community Edition on OCI Always Free**. The project keeps a real,
meaningful low-code/no-code layer, as the primary one if it is technically sustainable at zero cost.
**GitHub Actions: zero-cost fallback scheduler**, temporary and best-effort, opt-in only.
The Persist workflow no longer runs on a cron: Databricks task 14 starts it after the downstream
refresh, so its cadence follows the Databricks cycles and is not guaranteed.
[Event dispatch](docs/PERSISTENCE_EVENT_DISPATCH.md) ·
[historical cron limits and diagnostics](docs/ZERO_COST_DEPLOYMENT.md#schedule-and-failure-semantics).
n8n: the chosen low-code integration is prepared but not yet installed on OCI.
A paid n8n Cloud subscription cannot be a hard requirement.
Private model delivery on Render and the v1.0.1 production checks are complete under the
observed load; [memory measurements and limits](docs/RENDER_MEMORY_VERIFICATION.md).
The E2 Micro test does not cover VM OS/Docker overhead or OCI burst behaviour.
[Architecture, quotas and blockers](docs/ZERO_COST_DEPLOYMENT.md).

The [Data/ML repository](https://github.com/matteocavo/rome-public-transport-reliability)
remains the source for GTFS/GTFS-RT ingestion, Bronze/Silver, enrichment, feature engineering,
Gold, data quality and dashboards. Spark ML is a historical reference. This repository holds
the target sklearn/FastAPI application runtime, with no notebooks or Spark transformations.

## Architecture and contract

```text
Databricks -> labelled dataset v12 / versioned scoring input
           -> bounded, reproducible SELECT export
           -> sklearn: preprocessing + model + revalidated threshold
           -> immutable trusted bundle -> FastAPI inference and metadata
```

47 raw features: 42 numeric and 5 categorical (`route_id`, `route_type`, `direction_id`,
`agency_id`, `current_status`). `trip_progress_ratio` is excluded. Event `next_stop_delay_ge_300s`:
realised delay at the next stop **>=300 seconds**. The canonical input hash remains
`11682b3cc1ab5c1d8440af4f6294e932e815126c3dd86ab609f4d5f8f35c41a5`.
The historical Spark probability threshold is not inherited: it is chosen on the validation set.

Only the contract JSON is embedded, unmodified, from core revision
`7d263629b533f57af46ffaadcb56e4fcc0f296a7`; it is not a copy of the Databricks repository.
The upstream hash covers historical Spark preprocessing and records input provenance;
it does not prove equivalence with sklearn. The bundle also carries a digest of the full contract.

## Local setup

Python **3.11+**; isolated environment, no credentials needed for the tests:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements-dev.lock
python -m pip install --no-deps -e .
Copy-Item .env.example .env
```

`.env.example` contains placeholders only; `.env`, exports and runtime artifacts are ignored.
Configure `DATABRICKS_SERVER_HOSTNAME`, `DATABRICKS_HTTP_PATH`,
`DATABRICKS_CLIENT_ID`, `DATABRICKS_CLIENT_SECRET` or `DATABRICKS_CREDENTIAL_TARGET`,
`DATABRICKS_CATALOG`, `DATABRICKS_SCHEMA`, `TRAINING_TABLE`,
`INFERENCE_TABLE`, `MODEL_ARTIFACT_PATH`, `ENVIRONMENT`. No secrets in logs or Git.
Leave `MODEL_ARTIFACT_PATH` empty for skeleton mode.

## Fixture training and artifacts

Run from the repository root with dependencies installed:

```powershell
python -m scripts.train_model --source fixture --output artifacts/fixture-v1
# Fixture just produced by trusted local code: keep the pin outside the bundle.
$env:MODEL_ARTIFACT_PATH=(Resolve-Path artifacts/fixture-v1).Path
$env:MODEL_ARTIFACT_ROOT=(Resolve-Path artifacts).Path
$env:MODEL_ARTIFACT_MANIFEST_SHA256=(Get-FileHash "$env:MODEL_ARTIFACT_PATH/checksums.json" -Algorithm SHA256).Hash.ToLowerInvariant()
python -m scripts.validate_model_artifact $env:MODEL_ARTIFACT_PATH --trusted-root $env:MODEL_ARTIFACT_ROOT --expected-manifest-sha256 $env:MODEL_ARTIFACT_MANIFEST_SHA256
python -m uvicorn app.main:app --reload
```

The fixture is **synthetic only**, flagged in its metadata and in `/model/info`. The bundle contains
the joblib pipeline, JSON metadata, the full contract and checksums. It never overwrites existing bundles.
Load only trusted local artifacts: joblib can execute code, and the manifest pin must come from trusted configuration outside the bundle.
Never derive the pin from a downloaded, unreviewed bundle: doing so would endorse an attacker's substitution.
The loader rejects symlinks/reparse points and deserialises the same verified bytes without reopening the file. It also requires the same sklearn version.

## Databricks training

```powershell
python -m scripts.train_model --source databricks --plan data_exports/private-plan.json --output artifacts/model-v1
```

Requires private configuration, an explicit training version **12**, frozen time boundaries,
a budget and pilot capacity measurements. No fallback to latest or to historical v8.
The first real export and training run were completed on v12; artifacts and data stay local,
outside Git. [Real evaluation](docs/REAL_MODEL_EVALUATION.md). See
[data access](docs/DATA_ACCESS.md) and [training/evaluation](docs/MODEL_TRAINING.md).

## API

| Endpoint | Behaviour |
| --- | --- |
| `GET /health` | Process status, service and version |
| `GET /ready` | Trusted model loaded, integrity and identity configuration; 503 without a model |
| `GET /model/info` | Model type, timestamp, contract hash/version, threshold, validation/TEST metrics and synthetic flag; 503 without a model |
| `POST /predict` | One observation with exactly the 47 features |
| `POST /predict/batch` | List of observations; max 100, can be lowered by configuration |
| `GET /predictions/current?limit=50` | Latest available current scoring snapshot, read-only inference and freshness |

The model is loaded once at startup through the trusted loader. The threshold comes from the metadata
(0.35 for the current real model), never from the request. Synthetic fixtures are rejected by the
inference endpoints outside `ENVIRONMENT=test`. `/ready` runs no SQL queries.
[Contracts, errors, synthetic examples and limits](docs/INFERENCE_API.md).
PostgreSQL prediction history is optional and disabled by default.

## Public frontend — v1.0.1

Production URL: <https://matteocavo.github.io/rome-mobility-intelligence/>.
The React/Vite frontend is served by GitHub Pages and calls only the anonymous read-only APIs of
the Render backend; service, Databricks and Neon credentials and the model artifact stay on the
server. The backend reads operational data from Databricks and history from Neon.
The production bundle contains no mocks or synthetic fallbacks. The first render uses the
validated last-known-good snapshot built from production data; summary and current are then
updated together from consistent API responses. If a refresh fails, the last valid data stay
visible as LKG/STALE with their original watermark and the connection error, and the
interface offers a retry.

The frontend is published by GitHub Actions from `main`; frontend and backend are live and the
public endpoints have been verified on real data. The Render backend does not update on merge:
Auto-Deploy is off and every deploy is manual.
The Render Free service can sleep and cold-start; real-time updates are not
guaranteed. Geography and shapes come from the static GTFS catalogue;
no live or simulated vehicle positions are shown.

Infrastructure keeps the EUR 0 recurring target within free-tier limits. Render stays on the
existing Free plan. Source code is Apache-2.0; the real model stays private and is not included
in the repository or in the static site.
Details, status and blockers: [production deployment](docs/PRODUCTION_DEPLOYMENT.md).

## PostgreSQL prediction history

`POST /predictions/current/persist?limit=50` enables the manual trigger only with
`ENABLE_PREDICTION_PERSISTENCE=true` and a private `DATABASE_URL`. The current batch is stored
atomically with a unique constraint and ON CONFLICT; an identical second batch adds no rows.
`GET /predictions/history` queries history with allowlisted filters, at most 200 rows and
ranges of at most 7 days. Preview and POST /predict stay stateless. No writes to Databricks.
The schema is managed by `alembic upgrade head` and never created automatically at startup.
[Setup, idempotency, security and native PostgreSQL validation](docs/PREDICTION_HISTORY.md).

## n8n Community orchestration

Planned primary: n8n Community on OCI Always Free, with importable, inactive workflows in [ops/n8n](ops/n8n/README.md).
30-minute schedule, bounded cold-start wait/retry and compact summaries; separate webhook with Header Auth.
The server-side FastAPI client uses only a configured HTTPS URL, an explicitly trusted host,
a private secret and a minimal payload. No n8n Admin API/key; OCI Compose prepared,
real-container test run on GitHub Actions, no OCI VM provisioned yet.
[Import, authentication and boundaries](docs/N8N_CLOUD_ORCHESTRATION.md).
The production backend is reachable over HTTPS; the n8n workflow smoke test remains a separate, optional check.
No public deploy or tunnel has been approved or created.

## Checks

Operational APIs require `X-RMI-Service-Key`, configured privately as
`N8N_SERVICE_API_KEY` and distinct from the webhook secret. `/health` stays public, anonymous
`/ready` is reduced, and details require the key. This credential never reaches the frontend.
[Secure deployment](docs/SECURE_DEPLOYMENT.md): auth, rate/body limits, CORS/host, non-root
image without a bundled model, a single worker and HTTPS/secret-manager requirements.
The original statement of this check, "No public deployment has been carried out",
described the pre-release phase. Production configuration remains fail-closed; release
status is documented in [PRODUCTION_DEPLOYMENT.md](docs/PRODUCTION_DEPLOYMENT.md).

```powershell
python -m compileall -q app scripts tests
pytest -q
ruff check .
python -m scripts.check_repository
git diff --check
```

GitHub Actions CI runs on push/PR for Python 3.11 and 3.12, without Databricks credentials.
Tests cover the contract, read-only SQL and budgets, preprocessing, purging, threshold,
TEST isolation, endpoints and persistence/reload in a new process.
Mypy is deferred: current checks rely on ruff and functional tests to avoid noisy overrides
of the pandas/sklearn APIs; full static coverage is not claimed.

## Local real artifact

To start only metadata/readiness with the validated bundle, which exists only on the training machine:

```powershell
# The local .env points to the protected copy and includes the external root/pin.
python -m uvicorn app.main:app
```

The Git clone does not include the model. Without a configured artifact the service stays in skeleton mode.
Do not rerun training against the same TEST set to tune it. The actual training run uses commit
`f9dbf187185a2c9426970b42f2dfa9748615f45d`; later documentation changes do not retrain the model.

## Separate Databricks identity

The application channel uses OAuth M2M for a service principal with `sql` scope, with no fallback
to the personal CLI profile or to `DATABRICKS_TOKEN`. The local secret is stored in Windows
Credential Manager; `.env` holds only the client ID, endpoint and name of the protected entry.
Each connection checks `current_user()` against the configured client ID before querying.
Runtime permissions and checks: [workload identity](docs/WORKLOAD_IDENTITY.md).

## Runtime security boundaries

An absolute artifact path under MODEL_ARTIFACT_ROOT and an external MODEL_ARTIFACT_MANIFEST_SHA256
are required whenever a model is configured. The copy in artifacts/ is historical staging; the
locally served copy lives outside OneDrive, on storage with restrictive ACLs. A clone includes
neither the pin nor the model. Queries: deadline 120 s, maximum queue wait 1 s, a single SQL worker
per warehouse/process, session STATEMENT_TIMEOUT and server-side LIMIT. [Details and limits](docs/RUNTIME_SECURITY.md).

## Frontend dashboard

The React/Vite dashboard is isolated in [`frontend/`](frontend/README.md), with an IT/EN
interface and a Leaflet map. It uses the public read-only APIs for the current scoring population
and persisted predictions, with no authenticated endpoints and no automatic fallback to mocks.
Frontend build and deploy are independent of the FastAPI backend. Current geography and mode
limits are documented in the frontend contract.

## Static last-known-good snapshot (v1.0.1)

The public dashboard uses a static last-known-good snapshot, generated exclusively from previously
acquired production data, to provide an immediate first render on GitHub Pages. The frontend then
hydrates automatically from the live API once the Render backend is available. Snapshot values
keep their original observation timestamp and are never presented as newly acquired live data.
The snapshot is validated before replacement; a failed refresh leaves the previous valid snapshot
untouched. This remains compatible with the zero-cost GitHub Pages + Render Free deployment model.

Snapshot refresh PRs use a stable branch and require the normal frontend/backend checks before
human merge; `GITHUB_TOKEN` cannot bypass branch protection.

The manual `refresh-snapshot.yml` workflow runs only from `main`, keeps the validated candidate
across the branch switch and updates `snapshot-refresh` without force-pushing.
It reuses the open PR; a change limited to `capturedAt` produces no commit.
A conflict while merging `main` stops the process without publishing anything.
The `quality.yml` and `frontend.yml` workflows are started explicitly through
`workflow_dispatch` on the PR branch, before human merge. The job token needs
`contents: write`, `pull-requests: write` and `actions: write`; no PAT is required.
Actions settings must allow GitHub Actions to create pull requests.
Before treating the automation as verified, run a trial on GitHub:
check the PR number across two runs, the SHA of the checks, that `main` protection is
respected and the Pages deploy after any authorised merge.
Local tests simulate Git/GitHub CLI and do not replace this remote check.

## Licence and data attribution

Original source code is open source under the [Apache License 2.0](LICENSE).
Copyright 2026 Matteo Cavo.

Third-party components and public transport data remain under their applicable
upstream licences. See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for Rome
data attribution, licensing exceptions and the scope of the original work.

If you find this project useful for your own public transport analysis, consider starring the repository.
