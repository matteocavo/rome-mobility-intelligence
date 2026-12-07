"""Offline tests for databricks/15_gold_snapshot.py (F2 dry-run). Fake Spark, no network."""

import json
import re
import types
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.services import gold_snapshot as gs
from tests.test_gold_snapshot import (
    FIXED_NOW,
    VERSIONS,
    WATERMARK,
    built,
    make_payload,
)

NOTEBOOK = Path(__file__).resolve().parents[1] / "databricks" / "15_gold_snapshot.py"
TEXT = NOTEBOOK.read_text(encoding="utf-8")


def load(**injected):
    module = types.ModuleType("gold_snapshot_15")
    module.__dict__.update(injected)
    exec(compile(TEXT, str(NOTEBOOK), "exec"), module.__dict__)  # noqa: S102
    return module


nb = load()


class Row:
    def __init__(self, data):
        self.data = data

    def asDict(self):  # noqa: N802 (pyspark API)
        return dict(self.data)


class Result:
    def __init__(self, rows):
        self.rows = rows

    def collect(self):
        return [Row(r) for r in self.rows]


class FakeSpark:
    """Answers the notebook's SELECTs from a payload; records every statement."""

    def __init__(self, payload, mutate_second_manifest=None):
        self.payload, self.statements = payload, []
        self.manifest_reads, self.mutate = 0, mutate_second_manifest

    def sql(self, query):
        self.statements.append(query)
        manifest = self.payload["manifest"]
        if "analytics_refresh_metadata" in query:
            self.manifest_reads += 1
            row = dict(manifest)
            if self.mutate and self.manifest_reads > 1:
                row.update(self.mutate)
            return Result([row])
        match = re.search(r"gold\.(\w+) VERSION AS OF (\d+)", query)
        assert match, "unexpected query shape"
        table = {v: k for k, v in nb.TABLES.items()}[match[1]]
        data = self.payload["tables"][table]
        assert int(match[2]) == data["version"]  # pinned Delta version
        assert manifest["refresh_id"] in query and "ops_source_version = " in query
        rows = []
        for r in data["rows"]:
            row = dict(zip(data["columns"], r, strict=True))
            if table == "temporal":
                row["service_date"] = date.fromisoformat(row["service_date"])
            rows.append(row)
        if table == "temporal":
            low = re.search(r"service_date >= DATE'([\d-]+)'", query)[1]
            high = re.search(r"service_date <= DATE'([\d-]+)'", query)[1]
            rows = [r for r in rows if low <= r["service_date"].isoformat() <= high]
        limit = int(re.search(r"LIMIT (\d+)\s*$", query)[1])
        return Result(rows[:limit])  # the real engine honours LIMIT


def test_notebook_constants_cannot_drift_from_the_validated_contract():
    from app.contracts.gold_snapshot import SOURCE_TABLE

    assert nb.COLUMNS == {k: tuple(v) for k, v in gs.COLUMNS.items()}
    assert nb.ROW_CAPS == gs.ROW_CAPS and nb.MANIFEST_KEYS == gs.MANIFEST_KEYS
    assert nb.DISPATCH_CHAR_BUDGET == gs.DISPATCH_CHAR_BUDGET
    assert nb.PAYLOAD_VERSION == gs.PAYLOAD_VERSION and nb.SOURCE_TABLE == SOURCE_TABLE
    assert nb.PREFIX == "rome_transport.gold." and nb.TABLES.keys() == {
        "overview",
        "routes",
        "stops",
        "temporal",
    }


def test_dry_run_builds_a_payload_the_publisher_accepts_byte_for_byte():
    payload = make_payload()
    spark = FakeSpark(payload)
    report = nb.dry_run(spark, "90339994387009", now=FIXED_NOW)
    assert report["status"] == "OK" and report["fits_budget"] is True
    assert report["writes"] == 0 and report["published"] is False
    assert report["github_calls"] == 0 and report["warehouse_started"] is False
    # identical bytes/checksum as the production encoder, and the backend decodes + builds it
    inputs = gs.encode_payload(payload, "90339994387009")
    assert report["payload_sha256"] == inputs["payload_sha256"]
    assert report["base64_chars"] == len(inputs["payload"])
    assert report["dispatch_input_chars"] == sum(len(k) + len(v) for k, v in inputs.items())
    decoded = gs.decode_payload(inputs["payload"], inputs["payload_sha256"])
    snapshot = gs.build_snapshot(decoded, inputs["payload_sha256"], now=FIXED_NOW)
    assert snapshot.refresh_id == report["refresh_id"]
    assert report["gold_versions"] == {
        "overview": 161,
        "routes": 161,
        "stops": 165,
        "temporal": 161,
    }
    assert report["rows"] == {"overview": 1, "routes": 3, "stops": 2, "temporal": 28}
    for key in (
        "json_bytes",
        "gzip_bytes",
        "base64_chars",
        "dispatch_input_chars",
        "total_seconds",
    ):
        assert report[key] > 0
    assert set(report["durations_seconds"]) >= {
        "read_manifest",
        "check_gates",
        "read_overview",
        "read_routes",
        "read_stops",
        "read_temporal",
        "recheck_manifest",
        "encode",
    }
    assert json.dumps(report)  # serialisable
    assert "rows" not in report["rows_json_bytes"] and "Line 8" not in json.dumps(report)


def test_dry_run_issues_only_select_statements_and_pins_the_window():
    spark = FakeSpark(make_payload())
    report = nb.dry_run(spark, "1", now=FIXED_NOW)
    assert report["statements"] == len(spark.statements) == 6  # manifest x2 + four views
    assert all(re.match(r"\s*SELECT\b", q) for q in spark.statements)
    assert not any(
        re.search(r"\b(INSERT|UPDATE|DELETE|MERGE|CREATE|DROP|ALTER|GRANT|OPTIMIZE|VACUUM)\b", q)
        for q in spark.statements
    )
    temporal = next(q for q in spark.statements if "temporal_reliability" in q)
    end = datetime.fromtimestamp(WATERMARK.timestamp(), timezone.utc).date()
    assert f"DATE'{end}'" in temporal and f"DATE'{end - timedelta(days=30)}'" in temporal
    only_gold = {m for q in spark.statements for m in re.findall(r"rome_transport\.\w+\.\w+", q)}
    assert all(t.startswith("rome_transport.gold.") for t in only_gold)


def test_gate_failure_stops_before_any_data_row_is_read():
    for field, value in [
        ("quality_status", "FAILED"),
        ("dashboard_ready", "NO"),
        ("ops_status", "STALE"),
        ("ops_source_table", "other.table"),
    ]:
        payload = make_payload()
        payload["manifest"][field] = value
        spark = FakeSpark(payload)
        report = nb.dry_run(spark, "1", now=FIXED_NOW)
        assert report["status"] == "ABORTED" and report["error_code"] == "GATE_NOT_PASSED"
        assert len(spark.statements) == 1 and "payload_sha256" not in report


def test_manifest_and_version_problems_abort():
    payload = make_payload()
    payload["manifest"]["gold_versions_json"] = json.dumps({"rome_transport.gold.x": 1})
    assert nb.dry_run(FakeSpark(payload), "1")["error_code"] == "MANIFEST_MISMATCH"
    payload = make_payload()
    payload["manifest"]["refresh_id"] = "not-a-uuid"
    assert nb.dry_run(FakeSpark(payload), "1")["error_code"] == "MANIFEST_MISMATCH"
    spark = FakeSpark(make_payload(), mutate_second_manifest={"refresh_id": "x" * 3})
    assert nb.dry_run(spark, "1")["error_code"] == "MANIFEST_CHANGED_DURING_READ"


def test_over_budget_reports_measures_without_truncating_or_switching_transport():
    payload = make_payload(extra_rows=1400)
    total = 28 + 1400
    report = nb.dry_run(FakeSpark(payload), "90339994387009", now=FIXED_NOW)
    assert report["status"] == "OVER_BUDGET" and report["fits_budget"] is False
    assert report["rows"]["temporal"] == total  # nothing truncated
    assert report["margin_chars"] < 0 and report["dispatch_input_chars"] > 60_000
    assert len(report["alternatives"]) == 3 and report["published"] is False
    assert report["github_calls"] == 0
    assert report["rows_json_bytes"]["temporal"] > 100_000


def test_row_cap_is_an_abort_not_a_truncation():
    payload = make_payload(extra_rows=1470)  # 1498 temporal rows > cap 1488
    report = nb.dry_run(FakeSpark(payload), "1", now=FIXED_NOW)
    assert report["status"] == "ABORTED" and report["error_code"] == "ROW_CAP_EXCEEDED"


def test_reader_refuses_anything_that_is_not_a_select():
    reader = nb.Reader(FakeSpark(make_payload()))
    for sql in [
        "INSERT INTO t VALUES (1)",
        "DROP TABLE t",
        "SELECT 1; DROP TABLE t",
        "WITH x AS (SELECT 1) SELECT * FROM x",
        "GRANT SELECT ON t TO u",
        "OPTIMIZE t",
    ]:
        with pytest.raises(nb.SnapshotAbort):
            reader.select(sql)
    assert reader.statements == 0


def test_measurement_path_has_no_external_effect():
    """Everything above the PUBLISHER marker (the whole dry-run path) cannot reach the network."""
    head = TEXT.split("# PUBLISHER")[0]
    code = chr(10).join(
        line for line in head.splitlines() if not line.startswith(("# MAGIC", "import ", "from "))
    )
    for forbidden in (
        "urllib",
        "requests",
        "http",
        "socket",
        "/dispatches",
        "dbutils.secrets",
        "token",
        "api.github",
        "saveAsTable",
        "write.",
        "overwrite",
        "subprocess",
        "os.environ",
        "open(",
    ):
        assert forbidden not in code.replace("github_calls", "").replace(
            "github_hard_limit_chars", ""
        ).replace("dispatch_input_chars", ""), forbidden
    assert "warehouse" in TEXT and "sql_warehouse" not in TEXT.lower().replace("sql warehouse", "")


class Widgets:
    def __init__(self, values):
        self.values = values

    def text(self, name, default):
        self.values.setdefault(name, default)

    def get(self, name):
        return self.values[name]


def make_dbutils(values, exits, secret="ghp_SECRET_TOKEN_VALUE"):
    secrets = types.SimpleNamespace(get=lambda scope, key: secret)
    return types.SimpleNamespace(
        widgets=Widgets(values), notebook=types.SimpleNamespace(exit=exits.append), secrets=secrets
    )


def test_entrypoint_defaults_to_dry_run_and_returns_a_data_free_report():
    payload = make_payload()
    exits = []
    # no `mode` widget value supplied => dry_run (the default)
    load(dbutils=make_dbutils({"source_run_id": "123"}, exits), spark=FakeSpark(payload))
    report = json.loads(exits[0])
    assert report["mode"] == "DRY_RUN" and report["status"] == "OK" and report["github_calls"] == 0
    for bad in ("false", "DRY", "", "publish2"):
        with pytest.raises(Exception, match="MODE_INVALID"):
            load(
                dbutils=make_dbutils({"mode": bad, "source_run_id": "1"}, []),
                spark=FakeSpark(payload),
            )
    with pytest.raises(Exception, match="SOURCE_RUN_ID_INVALID"):
        load(
            dbutils=make_dbutils({"mode": "dry_run", "source_run_id": "1; x"}, []),
            spark=FakeSpark(payload),
        )


def test_values_are_converted_without_loss():
    from decimal import Decimal

    assert nb.plain(Decimal("12")) == 12 and isinstance(nb.plain(Decimal("12")), int)
    assert nb.plain(Decimal("12.5")) == 12.5
    assert nb.plain(date(2026, 12, 3)) == "2026-12-03"
    assert nb.plain(float("nan")) is None and nb.plain("x") == "x" and nb.plain(7) == 7
    _ = built  # cross-check helper imported for the equivalence tests above
    _ = (VERSIONS, FIXED_NOW)


def test_ranking_views_use_the_same_top_n_limit_as_the_live_endpoint():
    """Regression for the F2 run: eligible routes/stops exceed 20, LIMIT 20 must be enough."""
    payload = make_payload()
    base = payload["tables"]["routes"]["rows"][0]
    payload["tables"]["routes"]["rows"] = [[str(i), *base[1:]] for i in range(35)]
    payload["tables"]["stops"]["rows"] = [
        [f"S{i}", *payload["tables"]["stops"]["rows"][0][1:]] for i in range(35)
    ]
    spark = FakeSpark(payload)
    report = nb.dry_run(spark, "1", now=FIXED_NOW)
    assert report["status"] == "OK" and report["rows"]["routes"] == 20 == report["rows"]["stops"]
    for view in ("route_reliability", "stop_reliability"):
        query = next(q for q in spark.statements if view in q)
        assert query.rstrip().endswith("LIMIT 20")
    temporal = next(q for q in spark.statements if "temporal_reliability" in q)
    assert temporal.rstrip().endswith("LIMIT 1489")  # overflow probe only where no top-N exists


# ---- parity with the live endpoint and value fidelity ---------------------------------


def live_sql(view, manifest, start=None, end=None):
    """Capture the exact statement the live GoldRepository would send (no network)."""
    from app.data.gold_repository import GoldRepository

    captured = {}
    repository = object.__new__(GoldRepository)

    def select(query, parameters=None, *, rows):
        captured.update(query=query, params=parameters, rows=rows)
        return None

    repository.select = select
    version = 7
    repository.read(
        view, version, manifest["refresh_id"], int(manifest["ops_source_version"]), start, end
    )
    return captured


def normal(sql):
    return re.sub(r"\s+", " ", sql).strip()


@pytest.mark.parametrize("view", ["overview", "routes", "stops", "temporal"])
def test_notebook_queries_match_the_live_endpoint_semantics(view):
    manifest = make_payload()["manifest"]
    start, end = date(2026, 11, 3), date(2026, 12, 3)
    live = live_sql(view, manifest, start, end)
    mine = normal(nb.view_sql(view, 7, manifest, start, end))
    text = normal(live["query"])
    # same projection, source version pin and ordering/tie-break
    assert mine.split(" FROM ")[0] == text.split(" FROM ")[0]
    assert (
        mine.split(" FROM ")[1].split(" WHERE ")[0] == text.split(" FROM ")[1].split(" WHERE ")[0]
    )
    assert (
        mine.split(" ORDER BY ")[1].split(" LIMIT ")[0]
        == text.split(" ORDER BY ")[1].split(" LIMIT ")[0]
    )
    # same filters once the bound parameters are substituted
    where_live = text.split(" WHERE ")[1].split(" ORDER BY ")[0]
    where_live = where_live.replace(":release", f"'{manifest['refresh_id']}'")
    where_live = where_live.replace(":source", str(int(manifest["ops_source_version"])))
    where_live = where_live.replace(":start", f"DATE'{start}'").replace(":end", f"DATE'{end}'")
    assert mine.split(" WHERE ")[1].split(" ORDER BY ")[0] == where_live
    # same LIMIT for top-N rankings and overview; temporal keeps the overflow probe (cap + 1)
    assert mine.split(" LIMIT ")[1] == text.split(" LIMIT ")[1] or view == "temporal"
    if view == "temporal":
        assert int(mine.split(" LIMIT ")[1]) == nb.ROW_CAPS["temporal"] + 1


def test_ranking_filters_and_tie_break_are_exactly_the_live_ones():
    manifest = make_payload()["manifest"]
    for view, key in (("routes", "route_id"), ("stops", "stop_id")):
        sql = normal(nb.view_sql(view, 7, manifest))
        assert "ops_ranking_eligible = true" in sql
        assert (
            f"ORDER BY ops_major_delay_rate DESC, ops_known_delay_count DESC, {key} LIMIT 20" in sql
        )
        assert "VERSION AS OF 7" in sql


def test_spark_value_types_survive_serialisation_without_changing_meaning():
    from decimal import Decimal

    cases = [
        (Decimal("0.1"), 0.1),
        (Decimal("123456789012"), 123456789012),
        (Decimal("-5"), -5),
        (Decimal("90.25"), 90.25),
        (None, None),
        (float("nan"), None),
        (0, 0),
        (-0.5, -0.5),
        (date(2026, 12, 3), "2026-12-03"),
        (datetime(2026, 12, 3, 12, 29, 37, tzinfo=timezone.utc), "2026-12-03T12:29:37+00:00"),
        (datetime(2026, 12, 3, 12, 29, 37), "2026-12-03T12:29:37"),
        ("2026-12-03", "2026-12-03"),
        (True, True),
    ]
    for value, expected in cases:
        got = nb.plain(value)
        assert got == expected and type(got) is type(expected), (value, got)
    with pytest.raises(nb.SnapshotAbort):
        nb.plain(float("inf"))
    assert 2**53 + 1 == nb.plain(2**53 + 1)  # bigint counters are never rounded through float


def test_null_metrics_roundtrip_through_the_whole_pipeline():
    payload = make_payload()
    for row in payload["tables"]["routes"]["rows"]:
        row[5:8] = [None, None, None]  # mean/median/p90 NULL (no known delay)
        row[2:5] = [100, 0, 100]  # total, known, missing  -> columns shifted below
    # rebuild consistent rows: known=0 => major=0 and no delay statistics
    for row in payload["tables"]["routes"]["rows"]:
        row[2:7] = [100, 0, 100, 0, None]
        row[7:9] = [None, None]
    report = nb.dry_run(FakeSpark(payload), "1", now=FIXED_NOW)
    assert report["status"] == "OK"
    inputs = gs.encode_payload(payload, "1")
    decoded = gs.decode_payload(inputs["payload"], inputs["payload_sha256"])
    assert decoded["tables"]["routes"]["rows"] == payload["tables"]["routes"]["rows"]


def test_temporal_extract_keeps_the_grain_needed_for_custom_ranges():
    payload = make_payload()
    spark = FakeSpark(payload)
    nb_payload = {}

    class Capture(nb.Timer):
        pass

    manifest = nb.read_manifest(nb.Reader(spark))
    built_payload = nb.build_payload(
        nb.Reader(spark), manifest, nb.check_gates(manifest), "1", Capture(), FIXED_NOW
    )
    nb_payload.update(built_payload)
    temporal = built_payload["tables"]["temporal"]
    assert temporal["columns"][:4] == ["key", "service_date", "weekday", "hour"]
    assert temporal["rows"] == payload["tables"]["temporal"]["rows"]  # per date x weekday x hour
    assert len({r[1] for r in temporal["rows"]}) == 14  # service dates, not pre-aggregated
