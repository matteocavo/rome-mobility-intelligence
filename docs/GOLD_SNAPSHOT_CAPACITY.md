# Gold Snapshot — payload capacity and transport decision (H3)

Issue #84 (M1-4, finding R-01). Offline analysis on baseline `7cf83ec` (merge of PR #92).
Decision approved by the maintainer on 2026-12-08. This document records measurements, the decision,
its limits and the conditions for revisiting it. It does not change code, workflows, gates or Databricks.

## Decision

| Option | Decision |
| --- | --- |
| v1: current inline transport (canonical JSON, gzip level 9 with `mtime=0`, Base64 in `workflow_dispatch`) | **Kept unchanged** for the future M2 activation. |
| v2a: lossless deduplication of constant and duplicated columns | **Rejected.** It adds about 6–7% capacity, because gzip already removes repetition. |
| v2b: v2a plus columnar layout and lossless delta encoding of integer and ISO-date columns | **Conditional fallback only.** It adds about 42–47% capacity but does not cover the contractual 1,488 rows in every scenario. It is not implemented. |
| Transport by reference (Unity Catalog Volume plus Files API, with only the reference and SHA-256 in the dispatch) | **Preferred future structural solution.** It depends on a feasibility check and is tracked separately in M2; development has not started. |

Operational thresholds are unchanged. They are measured in dispatch-input characters:

| Level | Range |
| --- | --- |
| `OK` | < 45,000 |
| `WARNING` | >= 45,000 |
| `CRITICAL` | >= 54,000 |
| `OVER_BUDGET` | > 60,000; nothing is sent |

There is no truncation, no reduction of granularity, no rounding and no partial dispatch.

## Method

- **v1 under test is the production code itself.** `encode_payload`, `decode_payload` and
  `validate_payload_shape` were loaded from `app/services/gold_snapshot.py` at the baseline. The
  benchmark's v1 transport is byte-identical to `encode_payload`.
- **Synthetic datasets.** Temporal row counts were 539, 1,000, 1,200 and 1,488, with seeds 11, 23,
  37, 41 and 53. The rows follow the baseline contract: `COLUMNS`, the `view_sql` ordering, and the
  per-table constant `ops_release_id`, `ops_source_version` and `ops_metric_definition`. Three
  profiles were used:
  - `realistic_feed_per_row` gives per-slot `first_feed`/`last_feed` and is the closest to the real F2
    measurement: JSON +0.0%, gzip −6.3%.
  - `realistic_feed_window` uses constant feed bounds and is optimistic: gzip −25.8% against F2.
  - `high_entropy` uses random counts, full-precision floats and timestamps. It serves as the upper
    bound: gzip +40.1% against F2.
- **Dispatch size** uses the same formula as `capacity_report`: the sum of `len(name)` and
  `len(value)` over `payload`, `payload_sha256` and `source_run_id`, with a 15-digit run id.
- **F2-anchored projection.** Linear slope and intercept come from the `realistic_feed_per_row`
  profile, scaled by the real/synthetic gzip ratio at 539 rows. It reproduces the real F2 value
  within +0.07%: 32,413 against 32,391 characters. This projection is an estimate.

## Measurements

Dispatch characters, mean of 5 seeds, worst level across seeds:

| Profile | Temporal rows | v1 | v2a | v2b |
| --- | ---: | --- | --- | --- |
| realistic_feed_per_row | 539 | 30,378 OK | 28,928 OK | 23,582 OK |
| | 1,000 | 50,693 WARNING | 47,870 WARNING | 37,642 OK |
| | 1,200 | 59,759 CRITICAL | 56,388 CRITICAL | 43,737 OK |
| | 1,488 | 73,221 OVER | 68,897 OVER | 51,880 WARNING |
| realistic_feed_window | 539 | 24,083 OK | 22,710 OK | 20,168 OK |
| | 1,000 | 39,138 OK | 36,355 OK | 31,695 OK |
| | 1,200 | 46,129 WARNING | 42,817 OK | 36,835 OK |
| | 1,488 | 56,221 CRITICAL | 52,091 WARNING | 43,824 OK |
| high_entropy | 539 | 45,347 WARNING | 43,553 OK | 39,969 OK |
| | 1,000 | 79,220 OVER | 75,473 OVER | 68,062 OVER |
| | 1,200 | 93,770 OVER | 89,304 OVER | 80,075 OVER |
| | 1,488 | 114,909 OVER | 109,214 OVER | 97,124 OVER |

F2-anchored projection (estimate) of the maximum number of temporal rows under each threshold:

| Variant | Chars at 539 rows | Chars at 1,488 rows | `WARNING` at | `CRITICAL` at | Budget at |
| --- | ---: | ---: | ---: | ---: | ---: |
| v1 | 32,413 (real: 32,391) | 78,126 | ~800 | ~987 | ~1,111 |
| v2a | 30,866 | 73,513 | ~853 | ~1,053 | ~1,187 |
| v2b | 25,162 | 55,356 | ~1,162 | ~1,445 | ~1,633 |

Capacities above 1,488 rows that appear in the offline evidence describe theoretical transport
capacity. They do **not** extend the production contract (`ROW_CAPS["temporal"] = 1488`).

## Verification

- **Lossless equivalence: 180/180 checks** (3 profiles × 5 seeds × 4 sizes × 3 variants). Each check
  runs the full round trip Base64 → gzip → JSON → decode. In every case the reconstructed canonical
  bytes and their SHA-256 are identical to v1. In the 120 cases within budget, re-encoding with the
  production `encode_payload` gives the same dispatch inputs as v1, and the production
  `decode_payload` and `validate_payload_shape` accept them. In the 60 cases over budget, the
  production encoder refuses with `PAYLOAD_TOO_LARGE`.
- **Edge cases: 34/34**, byte-identical and type-strict, with floats compared bit for bit. The cases
  cover:
  - `int` against `float` with the same value, `bool` against `int`, `-0.0` against `0.0`;
  - nulls in integer columns, all-null columns, integers beyond 2^53, negative integers;
  - extreme floats;
  - unicode names;
  - `key` different from `service_date`, an invalid ISO date, a varying metric definition;
  - empty and single-row tables.
- **Determinism.** The digest of all outputs is identical across two in-process runs and three
  subprocesses with `PYTHONHASHSEED` set to 0, 1 and 4242. This was verified only on CPython 3.12.10
  on Windows. Cross-platform equivalence has not been tested and is not claimed.
- **No rounding.** Floats pass through unchanged; delta encoding applies only to integers and dates,
  using exact integer arithmetic.

## Limits

1. Synthetic results are not a guarantee of production capacity.
2. The F2 calibration relies on a single real data point: 539 temporal rows, 32,391 characters.
3. The real growth of the temporal row count is unknown. 539 rows over 31 days is about 17 rows per
   day.
4. The projection assumes linear growth and the same relative error as the synthetic profile.

## Conditions for revisiting the decision

- **The first operational `WARNING` triggers a review of this transport decision, not an automatic
  migration.** `capacity_level` is already reported and annotated on each run.
- Any change of payload contract, row caps or the temporal window also triggers a review.

## Future transport by reference: prerequisites

This proposal is tracked separately in M2 and has not been started. It may be adopted only if all of
the following hold:

- a dedicated least-privilege credential (read access to a single volume), with no owner token in
  GitHub Actions;
- no SQL Warehouse or compute start for the download;
- zero additional cost, not merely negligible cost;
- SHA-256 integrity, a maximum size, and validation of the reference (path, size, hash);
- defined retention, cleanup, immutability, ordering and rollback semantics;
- compliance with the licence gate, which stays closed.

Documentation review is read-only. Any real upload or download test requires separate authorisation.

## Offline evidence and reproducibility

The full evidence package is kept outside the repository, in the maintainer's local offline-evidence
folder `gold-snapshot-capacity-h3`. It contains `CAPACITY_ANALYSIS.md`, the scripts, the complete
per-seed tables, the equivalence and edge-case results, and `SHA256SUMS.txt`. It holds no real data,
only synthetic payloads.

| File | SHA-256 |
| --- | --- |
| `scripts/h3_capacity_bench.py` | `dda4bf19a64c25c498ddb98991edb2bdd16fa782fbc1b2929e1d9cba4b69f956` |
| `results/summary.json` | `e8f4549603152c97eb33867d65774f67faf3bd001fcbe2a98722dbef51c95407` |
| `results/measurements.json` | `ac56da22f5dee9387954dd5578ab10e274a9f5054817bca86c8585ae9579cf2f` |

To reproduce from a checkout of `7cf83ec` (no network, no Databricks):

```
python scripts/h3_capacity_bench.py --repo <checkout-of-7cf83ec> --out results
python scripts/render_tables.py results
```

The v2a and v2b codecs exist only in that offline script, as an analysis prototype. No v2 code is
part of this repository.
