# Rome Mobility Intelligence

[🇮🇹 Italiano](README.md) | **🇬🇧 English**

A public application that estimates the probability that a Rome public transport vehicle will
arrive **at least five minutes late at the next stop**. It connects GTFS-Realtime observations
processed in Databricks, a scikit-learn classifier served by FastAPI, a PostgreSQL prediction
history and a bilingual React dashboard, on zero-recurring-cost infrastructure.

**Stack:** Python · FastAPI · scikit-learn · PostgreSQL (Neon) · Alembic · Databricks SQL · React · TypeScript · Vite · Leaflet · GitHub Actions · GitHub Pages · Render

**[Open the public dashboard](https://matteocavo.github.io/rome-mobility-intelligence/)** ·
[Architecture](docs/ARCHITECTURE.md) · [Model evaluation](docs/REAL_MODEL_EVALUATION.md) ·
[Quickstart](#quickstart)

![Static preview of the dashboard: values are historical, not current observations](https://matteocavo.github.io/images/rome-mobility-intelligence-cover-panoramica.png)

<p align="center"><em>Existing portfolio screenshot, not a live state. The Render Free backend
may take time to wake up: meanwhile the page shows the latest validated snapshot with its
source timestamp.</em></p>

> **Linked project.** Data, the lakehouse pipeline and historical analytics come from
> [Rome Public Transport Reliability](https://github.com/matteocavo/rome-public-transport-reliability)
> (RPT), the project featured in the open data showcase of
> [dati.gov.it](https://www.dati.gov.it/node/542). The publication concerns RPT;
> Rome Mobility Intelligence is an independent, separate project.

## Features

- **Current situation:** probability of a delay ≥ 5 min for the current scoring population,
  with network KPIs, highest-risk routes, and server-side search, filters and sorting.
- **Prediction history:** PostgreSQL archive of persisted predictions, with filters, pagination
  and hourly aggregates; idempotent, without duplicates.
- **Observed historical analytics:** implemented feature; delays reported at stops, aggregated
  from RPT's Gold tables and served by the backend with pinned Delta versions and quality checks.
  It is reachable only when the backend and the Databricks source are available; the static Gold
  Snapshot, which would make it independent of the warehouse, remains inactive.
- **Leaflet map** of static GTFS stops and shapes. It does not show live vehicle positions.
- **Explicit freshness:** every value carries its source timestamp; old or retained data is
  never presented as live.
- **Italian and English interface**, usable even during the backend cold start.

## Operational model

scikit-learn HistGradientBoosting with inclusion weights. The source population is RPT's
labelled dataset (Delta v12, 9,975,703 rows), from which separate samples are drawn with a
temporal split and label purging:

| Partition | Rows used | Feed period (UTC) | Purpose |
| --- | ---: | --- | --- |
| Train | 81,014 (stratified sample) | 25–30 September 2026 | Model fit, with inclusion weights |
| Validation | 25,000 (uniform sample) | 1 October 2026 | Model and threshold selection |
| TEST | 25,000 (uniform sample) | 2 October 2026 | Final evaluation, run once |

Threshold **p ≥ 0.35**, chosen on validation and never accepted from the request.

| TEST metric (evaluated once) | Value |
| --- | ---: |
| F1 | 0.7916 |
| Precision | 0.7842 |
| Recall | 0.7991 |
| ROC-AUC | 0.9717 |
| PR-AUC (average precision) | 0.8742 |
| Accuracy | 0.9565 |

Positives are 10.33% of the TEST sample. Limitations:
short temporal holdout, probability calibration not demonstrated, no equivalent comparison with
RPT's historical Spark model. Details in [real evaluation](docs/REAL_MODEL_EVALUATION.md) and
[training](docs/MODEL_TRAINING.md).

## RMI and Rome Public Transport Reliability

| Project | Role | Responsibilities |
| --- | --- | --- |
| **Rome Mobility Intelligence (RMI)**, this repository | Applied AI, ML Engineering and public application | Operational scikit-learn model, FastAPI inference, prediction persistence, frontend, freshness and serving |
| **[Rome Public Transport Reliability (RPT)](https://github.com/matteocavo/rome-public-transport-reliability)** | Data Engineering, Lakehouse, ML research and BI | GTFS/GTFS-RT ingestion, Bronze/Silver/Gold, Data Quality, feature engineering, data contracts, historical Spark ML, dashboards |

The 47-feature contract (42 numeric and 5 categorical, event `next_stop_delay_ge_300s`) is shared
and verified by hash; this repository contains no Spark notebooks or transformations. The two
repositories have independent development and versioning cycles.

## Architecture

```mermaid
%%{init: {"flowchart": {"nodeSpacing": 24, "rankSpacing": 40, "padding": 6}}}%%
flowchart TB
    T14["Task 14 RPT<br/>after the Gold refresh"]
    SCO[("Scoring input<br/>Databricks")]
    GHA["Workflow Persist<br/>GitHub Actions"]
    INF["FastAPI<br/>sklearn inference"]
    PST["FastAPI<br/>authenticated persist"]
    NEON[("Neon PostgreSQL<br/>history")]
    GOLD[("Gold<br/>Databricks")]
    PUB["FastAPI<br/>public APIs"]
    LKG["Snapshot<br/>last-known-good"]
    UI["Frontend Pages<br/>React · Leaflet"]

    T14 -- workflow_dispatch --> GHA
    SCO -- "read-only SQL" --> INF
    GHA -- "service key" --> PST
    INF --> PST
    PST -- "idempotent write" --> NEON
    INF -- "read-only" --> PUB
    NEON --> PUB
    GOLD -- "read-only SQL" --> PUB
    PUB -- GET --> UI
    LKG --> UI
    GOLD -. "Gold Snapshot<br/>not active" .-> UI
```

The dashed line marks the Gold Snapshot, prepared but not active; n8n on OCI, also not
operational, is not shown. Four flows stay separate:

- **Data:** Databricks remains the source of scoring inputs and Gold aggregates, read through a
  dedicated OAuth service principal with bounded `SELECT` queries and timeouts.
- **Inference:** the model is loaded once from a checksum-verified bundle, with the manifest pin
  held outside the bundle. The public APIs run read-only inference on the current scoring input:
  they never train and never write to PostgreSQL.
- **Persistence:** a separate, authenticated path. When the Gold refresh ends, Databricks task 14
  starts the Persist workflow, which calls the persist endpoint with the service key; only this
  path stores the current batch in Neon, atomically and idempotently.
- **Orchestration:** the workflow no longer has a cron, so its cadence follows the Databricks
  cycles and is not guaranteed. The intended low-code orchestrator is n8n Community Edition on
  OCI Always Free: deployment prepared, not yet provisioned. Only one scheduler is active at a
  time; GitHub Actions: zero-cost fallback scheduler, opt-in only.

## Freshness and last-known-good

API reachability, source age and batch regularity are separate indicators. The first render uses
a last-known-good snapshot generated from validated production data; summary and current
predictions are then updated together from consistent API responses. If a refresh fails, the
latest valid data stays visible as STALE with its original timestamp and the page offers a retry.
LIVE requires a source at most 120 seconds old; batch data is labelled as such.
[Freshness rules](docs/FRONTEND_DATA_FRESHNESS.md) · [data semantics](docs/FRONTEND_DATA_SEMANTICS.md).

## Zero-cost infrastructure

A recurring cost of 0 EUR is a design requirement (P0), not a later optimisation.

| Component | Platform |
| --- | --- |
| Frontend and static snapshots | GitHub Pages |
| FastAPI backend (Docker, private model embedded at build time) | Render Free, Auto-Deploy disabled and manual approved deploys |
| Prediction history | Neon PostgreSQL, free plan |
| Persist and CI | GitHub Actions |
| Data and scoring | Databricks Free Edition (RPT) |
| Low-code orchestration | n8n Community on OCI Always Free, prepared |

Render Free cold starts and free-plan quotas are accepted limitations: there is no real-time SLA.
[Architecture, quotas and blockers](docs/ZERO_COST_DEPLOYMENT.md) ·
[production deployment](docs/PRODUCTION_DEPLOYMENT.md) ·
[Render memory](docs/RENDER_MEMORY_VERIFICATION.md).

## Project status

Summary as of **8 December 2026**. Current version **v1.0.1**; v1.0.2 is in preparation
([#98](https://github.com/matteocavo/rome-mobility-intelligence/issues/98)). Planning is tracked in
issues and milestones.

| Status | Work |
| --- | --- |
| **Operational** | Frontend on GitHub Pages; backend on Render at the approved revision `9d81985`; scikit-learn inference; history on Neon; observed historical analytics, when the backend and Databricks are available; Persist started by Databricks task 14 after each scheduled refresh, with no continuity guarantee ([event dispatch](docs/PERSISTENCE_EVENT_DISPATCH.md)) |
| **Completed** | M1 Gold Snapshot Hardening (PRs #92 and #96) |
| **Under validation** | Operational ID contract in Persist ([#94](https://github.com/matteocavo/rome-mobility-intelligence/issues/94)); stale scoring source protection ([#93](https://github.com/matteocavo/rome-mobility-intelligence/issues/93)): task 14 rolled back after a false rejection, fix for automatic `OPTIMIZE` merged but **not deployed** |
| **Prepared, not active** | Static Gold Snapshot, which will remove warehouse queries for historical analytics: activation ([#86](https://github.com/matteocavo/rome-mobility-intelligence/issues/86)) depends on licence clearance ([#80](https://github.com/matteocavo/rome-mobility-intelligence/issues/80)); n8n on OCI: provisioning not performed, E2 Micro test **MARGINAL**, A1 Flex blocked by capacity ([test](ops/n8n/oci/E2_FIT.md)) |
| **Future** | Live vehicle monitoring ([#88](https://github.com/matteocavo/rome-mobility-intelligence/issues/88), PR #74 suspended pending licences); real-time prediction, model observability and scalability (milestones M2–M7) |

None of these activities changes the model, the ML contract or the thresholds.

## Quickstart

Python **3.11+**, no credentials needed for the tests. PowerShell example:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements-dev.lock
python -m pip install --no-deps -e .
Copy-Item .env.example .env
```

**Synthetic-only** test model, verified against an external pin and served locally:

```powershell
python -m scripts.train_model --source fixture --output artifacts/fixture-v1
$env:MODEL_ARTIFACT_PATH=(Resolve-Path artifacts/fixture-v1).Path
$env:MODEL_ARTIFACT_ROOT=(Resolve-Path artifacts).Path
$env:MODEL_ARTIFACT_MANIFEST_SHA256=(Get-FileHash "$env:MODEL_ARTIFACT_PATH/checksums.json" -Algorithm SHA256).Hash.ToLowerInvariant()
python -m scripts.validate_model_artifact $env:MODEL_ARTIFACT_PATH --trusted-root $env:MODEL_ARTIFACT_ROOT --expected-manifest-sha256 $env:MODEL_ARTIFACT_MANIFEST_SHA256
python -m uvicorn app.main:app --reload
```

With an empty `MODEL_ARTIFACT_PATH` the API stays in skeleton mode. Load only trusted local
artifacts: joblib can execute code. [`.env.example`](.env.example) lists the variables with
placeholders only; Databricks training and the real artifact are described in
[data access](docs/DATA_ACCESS.md) and [training](docs/MODEL_TRAINING.md). Frontend:
[`frontend/`](frontend/README.md).

Local checks, also run in CI on Python 3.11 and 3.12 without credentials:

```powershell
python -m compileall -q app scripts tests
pytest -q
ruff check .
python -m scripts.check_repository
git diff --check
```

## API

| Endpoint | Behaviour |
| --- | --- |
| `GET /health` | Process, service and version status |
| `GET /ready` | Trusted model loaded, integrity and identity; 503 without a model |
| `GET /model/info` | Model, contract, threshold, validation/TEST metrics and synthetic flag |
| `POST /predict` · `POST /predict/batch` | One or more observations with exactly the 47 features; batch max 100 |
| `GET /predictions/current` | Latest current scoring snapshot, read-only inference and freshness |
| `GET /predictions/history` | Persisted history, allowlisted filters, max 200 rows and 7 days |

Operational APIs require `X-RMI-Service-Key`; the frontend only uses anonymous read-only public
endpoints. Production backend: <https://rome-mobility-intelligence-matteocavo.onrender.com>.
[Contracts and errors](docs/INFERENCE_API.md) ·
[frontend contract](docs/FRONTEND_API_CONTRACT.md) · [history](docs/PREDICTION_HISTORY.md).

## Security

- Credentials, the real model and data stay server-side or private; no secrets in the frontend,
  logs or Git.
- Separate Databricks identity: OAuth M2M with `sql` scope, verified on every connection
  ([workload identity](docs/WORKLOAD_IDENTITY.md)).
- Model bundle checksum-verified against an external pin; queries with deadlines, server-side
  `LIMIT` and a single SQL worker ([runtime](docs/RUNTIME_SECURITY.md)).
- Authentication, request and body limits, exact CORS and a non-root image
  ([secure deployment](docs/SECURE_DEPLOYMENT.md)).

## Documentation

Some linked documents are written in Italian.

| Document | Content |
| --- | --- |
| [Architecture](docs/ARCHITECTURE.md) | Decisions, boundaries, contract provenance |
| [Real evaluation](docs/REAL_MODEL_EVALUATION.md) · [Training](docs/MODEL_TRAINING.md) | Dataset, split, candidates, threshold, TEST and artifact |
| [Production deployment](docs/PRODUCTION_DEPLOYMENT.md) · [Zero cost](docs/ZERO_COST_DEPLOYMENT.md) | Release status, procedures, quotas and limits |
| [Persist dispatch](docs/PERSISTENCE_EVENT_DISPATCH.md) · [Persist diagnostics](docs/PERSIST_DIAGNOSTICS.md) | Event-driven orchestration, errors and rollback |
| [Gold Snapshot](docs/GOLD_SNAPSHOT.md) · [Activation](docs/GOLD_SNAPSHOT_ACTIVATION.md) | Static distribution of historical aggregates |
| [Historical analytics](docs/HISTORICAL_ANALYTICS.md) | Contract of the observed Gold aggregates |
| [n8n](docs/N8N_CLOUD_ORCHESTRATION.md) · [OCI](ops/n8n/oci/README.md) | Prepared low-code orchestration |
| [Release notes v1.0.1](docs/RELEASE_NOTES_v1.0.1.md) · [v1.0.0](docs/RELEASE_NOTES_v1.0.0.md) | Changes by version |

## Licence and data attribution

Original source code is open source under the [Apache License 2.0](LICENSE).
Copyright 2026 Matteo Cavo.

Third-party components and public transport data remain under their applicable
upstream licences. See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for Rome
data attribution, licensing exceptions and the scope of the original work.

If you find this project useful for your own public transport analysis, consider starring the repository.
