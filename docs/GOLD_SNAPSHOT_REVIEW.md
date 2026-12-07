# Review packet for the independent code review (Codex, from 10 Dec)

Historical review packet. The branch `feat/gold-snapshot-f1` was merged to `main` through PR #78
(merge commit `67f8c175`); the follow-up hardening is tracked in milestone M1.
Scope at review time: branch `feat/gold-snapshot-f1` (F1 + F2 + F3 preparation + review corrections). Review status:
architecture GO (ChatGPT, corrections applied locally); independent code review (Codex) pending from
10 Dec; activation NO-GO until then. Earlier diagnosis/plan are in the offline evidence folders and
are **not** to be repeated.

## Where to look (by risk)
1. `scripts/publish_gold_snapshot.py` — git plumbing, ordering, compaction/lease, deploy decision.
2. `app/services/gold_snapshot.py`, `app/contracts/gold_snapshot.py` — transport limits, gates re-use, closed schema.
3. `.github/workflows/gold-snapshot.yml`, `.github/workflows/pages.yml` — permissions, injection, gating, live/snapshot switch.
4. `frontend/src/api/goldSnapshot.ts`, `components/HistoricalAnalytics.tsx` — verification, error codes, default source.
5. `databricks/15_gold_snapshot.py` — SELECT-only guard, pinned versions, gates, measurements, no external effects.

## Invariants to challenge
- Public requests never reach Databricks/warehouse; UI stays live until a verified snapshot is staged.
- A failed or out-of-order publication never changes the served snapshot; nothing is truncated or substituted.
- Gold DQ gates and the 7200 s operational gate are untouched; 6 h/24 h thresholds are historical-only.
- Inputs reach shells only through `env:`; no secrets referenced; payload never logged.
- Notebook 15 never writes; `dry_run` (default) cannot reach the network; `publish` is closed by the
  producer gate `publication_enabled` (default false) before any read, token access or dispatch.

## Reproduce
`ruff check .`; `python -m pytest -q` (new: `tests/test_gold_snapshot*.py`); `python -m scripts.check_repository`;
`cd frontend && npm test && npm run lint && npm run build`. Fixture regeneration: `GOLD_REGENERATE_FIXTURE=1`.

## Known limits (declared, not hidden)
Never run on GitHub Actions; `publish` mode never run on Databricks (only two read-only dry-runs);
Pages staging assumes a public repository; quota not measurable via CLI; compaction is the only
force-push (see `docs/GOLD_SNAPSHOT.md`); custom date ranges not implemented; licence gate closed.
