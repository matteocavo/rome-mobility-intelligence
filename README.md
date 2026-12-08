# Rome Mobility Intelligence

**🇮🇹 Italiano** | [🇬🇧 English](README_EN.md)

Applicazione pubblica che stima la probabilità che un mezzo del trasporto pubblico di Roma
arrivi **con almeno cinque minuti di ritardo alla fermata successiva**. Collega le osservazioni
GTFS-Realtime elaborate in Databricks, un classificatore scikit-learn servito da FastAPI, uno
storico delle predizioni su PostgreSQL e una dashboard React bilingue, su infrastruttura a costo
ricorrente zero.

**Stack:** Python · FastAPI · scikit-learn · PostgreSQL (Neon) · Alembic · Databricks SQL · React · TypeScript · Vite · Leaflet · GitHub Actions · GitHub Pages · Render

**[Apri la dashboard pubblica](https://matteocavo.github.io/rome-mobility-intelligence/)** ·
[Architettura](docs/ARCHITECTURE.md) · [Valutazione del modello](docs/REAL_MODEL_EVALUATION.md) ·
[Quickstart](#quickstart)

![Anteprima statica della dashboard: i valori sono storici, non osservazioni correnti](https://matteocavo.github.io/images/rome-mobility-intelligence-cover-panoramica.png)

<p align="center"><em>Screenshot esistente del portfolio, non uno stato live. Il backend su
Render Free può impiegare tempo a riattivarsi: nel frattempo la pagina mostra l'ultimo snapshot
validato con il suo timestamp d'origine.</em></p>

> **Progetto collegato.** I dati, la pipeline lakehouse e le analisi storiche provengono da
> [Rome Public Transport Reliability](https://github.com/matteocavo/rome-public-transport-reliability)
> (RPT), il progetto presente nella vetrina open data di
> [dati.gov.it](https://www.dati.gov.it/node/542). La pubblicazione riguarda RPT;
> Rome Mobility Intelligence è un progetto indipendente e distinto.

## Funzionalità

- **Situazione attuale:** probabilità di ritardo ≥ 5 min per la popolazione di scoring corrente,
  con KPI di rete, linee più a rischio, ricerca, filtri e ordinamento lato server.
- **Storico delle predizioni:** archivio PostgreSQL delle predizioni persistite, con filtri,
  paginazione e aggregati orari; idempotente, senza duplicati.
- **Analisi storiche osservate:** funzionalità implementata; ritardi riportati alle fermate,
  aggregati dalle tabelle Gold di RPT e serviti dal backend con versioni Delta fissate e
  controlli di qualità. È accessibile solo quando backend e sorgente Databricks sono disponibili;
  il Gold Snapshot statico, che la renderebbe indipendente dal warehouse, resta inattivo.
- **Mappa Leaflet** di fermate e geometrie GTFS statiche. Non mostra posizioni live dei veicoli.
- **Freschezza esplicita:** ogni dato riporta il timestamp della sorgente; dati vecchi o
  conservati non vengono mai presentati come live.
- **Interfaccia italiana e inglese**, utilizzabile anche durante il cold start del backend.

## Modello operativo

HistGradientBoosting scikit-learn con pesi di inclusione. La popolazione sorgente è il dataset
etichettato di RPT (Delta v12, 9.975.703 righe), da cui sono estratti campioni distinti con split
temporale e purge delle etichette:

| Partizione | Righe usate | Periodo dei feed (UTC) | Uso |
| --- | ---: | --- | --- |
| Train | 81.014 (campione stratificato) | 25–30 settembre 2026 | Fit del modello, con pesi di inclusione |
| Validation | 25.000 (campione uniforme) | 1 ottobre 2026 | Scelta del modello e della soglia |
| TEST | 25.000 (campione uniforme) | 2 ottobre 2026 | Valutazione finale, una sola volta |

Soglia **p ≥ 0.35**, scelta sul validation e mai accettata dalla richiesta.

| Metrica TEST (valutata una sola volta) | Valore |
| --- | ---: |
| F1 | 0.7916 |
| Precision | 0.7842 |
| Recall | 0.7991 |
| ROC-AUC | 0.9717 |
| PR-AUC (average precision) | 0.8742 |
| Accuracy | 0.9565 |

Nel campione di TEST i positivi sono il 10,33%. Limiti:
holdout temporale breve, calibrazione delle probabilità non dimostrata, nessun confronto
equivalente con il modello Spark storico di RPT. Dettagli in
[valutazione reale](docs/REAL_MODEL_EVALUATION.md) e [training](docs/MODEL_TRAINING.md).

## RMI e Rome Public Transport Reliability

| Progetto | Ruolo | Responsabilità |
| --- | --- | --- |
| **Rome Mobility Intelligence (RMI)**, questo repository | Applied AI, ML Engineering e applicazione pubblica | Modello operativo scikit-learn, inference FastAPI, persistenza delle predizioni, frontend, freschezza e serving |
| **[Rome Public Transport Reliability (RPT)](https://github.com/matteocavo/rome-public-transport-reliability)** | Data Engineering, Lakehouse, ricerca ML e BI | Ingestion GTFS/GTFS-RT, Bronze/Silver/Gold, Data Quality, feature engineering, contratti dati, ML Spark storico, dashboard |

Il contratto delle 47 feature (42 numeriche e 5 categoriche, evento `next_stop_delay_ge_300s`) è
condiviso e verificato tramite hash; questo repository non contiene notebook o trasformazioni Spark.
I due repository hanno cicli di sviluppo e versionamento indipendenti.

## Architettura

```mermaid
%%{init: {"flowchart": {"nodeSpacing": 24, "rankSpacing": 40, "padding": 6}}}%%
flowchart TB
    T14["Task 14 RPT<br/>dopo il refresh Gold"]
    SCO[("Input di scoring<br/>Databricks")]
    GHA["Workflow Persist<br/>GitHub Actions"]
    INF["FastAPI<br/>inference sklearn"]
    PST["FastAPI<br/>persist autenticato"]
    NEON[("Neon PostgreSQL<br/>storico")]
    GOLD[("Gold<br/>Databricks")]
    PUB["FastAPI<br/>API pubbliche"]
    LKG["Snapshot<br/>last-known-good"]
    UI["Frontend Pages<br/>React · Leaflet"]

    T14 -- workflow_dispatch --> GHA
    SCO -- "SQL read-only" --> INF
    GHA -- "chiave di servizio" --> PST
    INF --> PST
    PST -- "scrittura idempotente" --> NEON
    INF -- "sola lettura" --> PUB
    NEON --> PUB
    GOLD -- "SQL read-only" --> PUB
    PUB -- GET --> UI
    LKG --> UI
    GOLD -. "Gold Snapshot<br/>non attivo" .-> UI
```

La linea tratteggiata indica il Gold Snapshot, preparato ma non attivo; n8n su OCI, anch'esso
non operativo, non è rappresentato. Quattro flussi restano separati:

- **Dati:** Databricks resta la sorgente degli input di scoring e degli aggregati Gold, letti
  con un service principal OAuth dedicato, query `SELECT` limitate e timeout.
- **Inference:** il modello è caricato una sola volta da un bundle verificato per checksum, con
  pin del manifest esterna al bundle. Le API pubbliche eseguono inference in sola lettura
  sull'input di scoring corrente: non addestrano e non scrivono su PostgreSQL.
- **Persistenza:** percorso separato e autenticato. Al termine del refresh Gold, il task
  Databricks 14 avvia il workflow Persist, che chiama l'endpoint di persist con la chiave di
  servizio; solo questo percorso salva il batch corrente su Neon, in modo atomico e idempotente.
- **Orchestrazione:** il workflow non ha più un cron, quindi la cadenza segue i cicli Databricks e
  non è garantita. L'orchestratore low-code previsto è n8n Community Edition su OCI Always Free:
  Deployment preparato; provisioning non ancora eseguito. Un solo scheduler attivo alla volta;
  GitHub Actions: zero-cost fallback scheduler, solo con opt-in.

## Freschezza e last-known-good

Raggiungibilità dell'API, età della sorgente e regolarità dei batch sono indicatori distinti.
Il primo render usa uno snapshot last-known-good generato da dati production validati; summary e
predizioni correnti vengono poi aggiornati insieme da risposte API coerenti. Se un refresh
fallisce, gli ultimi dati validi restano visibili come STALE con il timestamp originale e la pagina
consente un nuovo tentativo. LIVE richiede una sorgente di al massimo 120 secondi; i dati batch
sono etichettati come tali. [Regole di freschezza](docs/FRONTEND_DATA_FRESHNESS.md) ·
[semantica dei dati](docs/FRONTEND_DATA_SEMANTICS.md).

## Infrastruttura a costo zero

Il costo ricorrente di 0 EUR è un requisito di progetto (P0), non un'ottimizzazione successiva.

| Componente | Piattaforma |
| --- | --- |
| Frontend e snapshot statici | GitHub Pages |
| Backend FastAPI (Docker, modello privato incluso in build) | Render Free, Auto-Deploy disattivato e deploy manuali approvati |
| Storico predizioni | Neon PostgreSQL, piano gratuito |
| Persist e CI | GitHub Actions |
| Dati e scoring | Databricks Free Edition (RPT) |
| Orchestrazione low-code | n8n Community su OCI Always Free, preparata |

Il cold start di Render Free e le quote dei piani gratuiti sono limiti accettati: non esiste uno
SLA real-time. [Architettura, quote e blocker](docs/ZERO_COST_DEPLOYMENT.md) ·
[deployment production](docs/PRODUCTION_DEPLOYMENT.md) ·
[memoria Render](docs/RENDER_MEMORY_VERIFICATION.md).

## Stato del progetto

Sintesi all'**8 dicembre 2026**. Versione corrente **v1.0.1**; la v1.0.2 è in preparazione
([#98](https://github.com/matteocavo/rome-mobility-intelligence/issues/98)). La pianificazione è
tracciata in issue e milestone.

| Stato | Attività |
| --- | --- |
| **Operativo** | Frontend su GitHub Pages; backend su Render alla revisione approvata `9d81985`; inference scikit-learn; storico su Neon; analisi storiche osservate, se backend e Databricks sono disponibili; Persist avviato dal task Databricks 14 al termine di ogni refresh pianificato, senza garanzia di continuità ([dispatch a evento](docs/PERSISTENCE_EVENT_DISPATCH.md)) |
| **Completato** | M1 Gold Snapshot Hardening (PR #92 e #96) |
| **In validazione** | Contratto degli ID operativi in Persist ([#94](https://github.com/matteocavo/rome-mobility-intelligence/issues/94)); protezione da sorgenti di scoring stale ([#93](https://github.com/matteocavo/rome-mobility-intelligence/issues/93)): task 14 riportato alla versione precedente dopo un falso rifiuto, correzione per `OPTIMIZE` automatico mergiata ma **non distribuita** |
| **Preparato, non attivo** | Gold Snapshot statico, che eliminerà le query al warehouse per le analisi storiche: attivazione ([#86](https://github.com/matteocavo/rome-mobility-intelligence/issues/86)) subordinata alla clearance delle licenze ([#80](https://github.com/matteocavo/rome-mobility-intelligence/issues/80)); n8n su OCI: provisioning non eseguito, test E2 Micro **MARGINAL**, A1 Flex bloccata dalla capacità ([test](ops/n8n/oci/E2_FIT.md)) |
| **Futuro** | Monitoraggio live dei veicoli ([#88](https://github.com/matteocavo/rome-mobility-intelligence/issues/88), PR #74 sospesa per licenze); predizione real-time, osservabilità del modello e scalabilità (milestone M2–M7) |

Nessuna di queste attività modifica il modello, il contratto ML o le soglie.

## Quickstart

Python **3.11+**, nessuna credenziale necessaria per i test. Esempio in PowerShell:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements-dev.lock
python -m pip install --no-deps -e .
Copy-Item .env.example .env
```

Modello di prova **solo sintetico**, verificato con pin esterna e servito in locale:

```powershell
python -m scripts.train_model --source fixture --output artifacts/fixture-v1
$env:MODEL_ARTIFACT_PATH=(Resolve-Path artifacts/fixture-v1).Path
$env:MODEL_ARTIFACT_ROOT=(Resolve-Path artifacts).Path
$env:MODEL_ARTIFACT_MANIFEST_SHA256=(Get-FileHash "$env:MODEL_ARTIFACT_PATH/checksums.json" -Algorithm SHA256).Hash.ToLowerInvariant()
python -m scripts.validate_model_artifact $env:MODEL_ARTIFACT_PATH --trusted-root $env:MODEL_ARTIFACT_ROOT --expected-manifest-sha256 $env:MODEL_ARTIFACT_MANIFEST_SHA256
python -m uvicorn app.main:app --reload
```

Con `MODEL_ARTIFACT_PATH` vuoto l'API resta in modalità skeleton. Caricare solo artifact locali
fidati: joblib può eseguire codice. [`.env.example`](.env.example) elenca le variabili con soli placeholder; training
su Databricks e artifact reale sono descritti in [accesso dati](docs/DATA_ACCESS.md) e
[training](docs/MODEL_TRAINING.md). Frontend: [`frontend/`](frontend/README.md).

Verifiche locali, eseguite anche in CI su Python 3.11 e 3.12 senza credenziali:

```powershell
python -m compileall -q app scripts tests
pytest -q
ruff check .
python -m scripts.check_repository
git diff --check
```

## API

| Endpoint | Comportamento |
| --- | --- |
| `GET /health` | Stato processo, servizio e versione |
| `GET /ready` | Modello trusted caricato, integrità e identità; 503 senza modello |
| `GET /model/info` | Modello, contratto, soglia, metriche validation/TEST e flag synthetic |
| `POST /predict` · `POST /predict/batch` | Una o più osservazioni con esattamente le 47 feature; batch max 100 |
| `GET /predictions/current` | Ultimo snapshot di scoring corrente, inference read-only e freschezza |
| `GET /predictions/history` | Storico persistito, filtri allowlist, max 200 righe e 7 giorni |

Le API operative richiedono `X-RMI-Service-Key`; il frontend usa solo endpoint pubblici anonimi
in sola lettura. Backend production: <https://rome-mobility-intelligence-matteocavo.onrender.com>.
[Contratti ed errori](docs/INFERENCE_API.md) ·
[contratto frontend](docs/FRONTEND_API_CONTRACT.md) · [storico](docs/PREDICTION_HISTORY.md).

## Sicurezza

- Credenziali, modello reale e dati restano lato server o privati; nessun segreto nel frontend,
  nei log o in Git.
- Identità Databricks separata: OAuth M2M con scope `sql`, verificata a ogni connessione
  ([workload identity](docs/WORKLOAD_IDENTITY.md)).
- Bundle del modello verificato per checksum contro una pin esterna; query con deadline,
  `LIMIT` lato server e un solo worker SQL ([runtime](docs/RUNTIME_SECURITY.md)).
- Autenticazione, limiti di richiesta e body, CORS esatto e immagine non-root
  ([deployment sicuro](docs/SECURE_DEPLOYMENT.md)).

## Documentazione

| Documento | Contenuto |
| --- | --- |
| [Architettura](docs/ARCHITECTURE.md) | Decisioni, confini, provenienza del contratto |
| [Valutazione reale](docs/REAL_MODEL_EVALUATION.md) · [Training](docs/MODEL_TRAINING.md) | Dataset, split, candidati, soglia, TEST e artifact |
| [Deployment production](docs/PRODUCTION_DEPLOYMENT.md) · [Costo zero](docs/ZERO_COST_DEPLOYMENT.md) | Stato del rilascio, procedure, quote e limiti |
| [Dispatch Persist](docs/PERSISTENCE_EVENT_DISPATCH.md) · [Diagnostica Persist](docs/PERSIST_DIAGNOSTICS.md) | Orchestrazione a evento, errori e rollback |
| [Gold Snapshot](docs/GOLD_SNAPSHOT.md) · [Attivazione](docs/GOLD_SNAPSHOT_ACTIVATION.md) | Distribuzione statica degli aggregati storici |
| [Analisi storiche](docs/HISTORICAL_ANALYTICS.md) | Contratto degli aggregati Gold osservati |
| [n8n](docs/N8N_CLOUD_ORCHESTRATION.md) · [OCI](ops/n8n/oci/README.md) | Orchestrazione low-code preparata |
| [Release notes v1.0.1](docs/RELEASE_NOTES_v1.0.1.md) · [v1.0.0](docs/RELEASE_NOTES_v1.0.0.md) | Modifiche per versione |

## Licenza e attribuzione dei dati

Il codice sorgente originale è open source con [Apache License 2.0](LICENSE).
Copyright 2026 Matteo Cavo.

I componenti di terze parti e i dati del trasporto pubblico restano soggetti alle rispettive
licenze upstream. Vedere [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) per l'attribuzione
dei dati di Roma, le eccezioni di licenza e il perimetro dell'opera originale.

Se il progetto ti è utile per le tue analisi sul trasporto pubblico, puoi lasciare una stella al repository.
