"""Offline tests for the Gold snapshot contract, transport, publisher and Pages staging.

Synthetic fixtures live only in tests; they are never used as public substitute data.
"""

import base64
import gzip
import hashlib
import json
import os
import random
import subprocess
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.contracts.gold_snapshot import (
    CHECKSUM_FILE,
    SNAPSHOT_FILE,
    SnapshotError,
    checksum_line,
    verify_snapshot_bytes,
)
from app.services import gold_snapshot as gs
from scripts import publish_gold_snapshot as publisher
from scripts import stage_gold_snapshot as stager
from tests.workflow_utils import run_scripts

REFRESH = "3d9edaf0-69d4-4316-86f3-e759fde9af25"
WATERMARK = datetime(2026, 12, 3, 12, 29, 37, tzinfo=timezone.utc)
REFRESHED = datetime(2026, 12, 3, 12, 51, 57, tzinfo=timezone.utc)
FIXED_NOW = datetime(2026, 12, 3, 12, 53, 0, tzinfo=timezone.utc)
# Publisher clock for branch tests: after every synthetic release used below, because the
# publisher refuses refreshes/watermarks later than its own UTC reference (FUTURE_TIMESTAMP).
PUBLISH_NOW = FIXED_NOW + timedelta(days=1)
FIXTURE = Path(__file__).resolve().parents[1] / "frontend" / "tests" / "fixtures" / "gold"
METRIC = "reported_current_stop_arrival_delay_seconds"
VERSIONS = {
    "rome_transport.gold.executive_overview": 161,
    "rome_transport.gold.route_reliability": 161,
    "rome_transport.gold.stop_reliability": 165,
    "rome_transport.gold.temporal_reliability": 161,
    "rome_transport.gold.model_performance": 0,
}


def metrics(total, known, major, last, first=None, seed=1):
    return [
        total,
        known,
        total - known,
        major,
        100.5 + seed,
        90.0 + seed,
        400.25 + seed,
        int((first or last - timedelta(days=30)).timestamp()),
        int(last.timestamp()),
    ]


def make_payload(
    refresh_id=REFRESH,
    watermark=WATERMARK,
    refreshed=REFRESHED,
    run_id="90339994387009",
    quality="PASSED",
    extra_rows=0,
    source_version=278,
):
    release = [refresh_id, source_version, METRIC]
    overview_total = 5000
    overview = [["network", *metrics(overview_total, 4500, 450, watermark), *release]]
    routes = [
        [str(r), f"Line {r}", *metrics(2000 + r, 1800, 300 - r % 50, watermark, seed=r), *release]
        for r in (907, 64, 8)
    ]
    stops = [
        [f"S{s}", f"Stop {s}", *metrics(900 + s, 800, 100, watermark, seed=s), *release]
        for s in range(2)
    ]
    temporal = []
    end = watermark.date()
    for back in range(14):
        day = end - timedelta(days=back)
        for hour in range(2):
            temporal.append(
                [
                    f"{day}",
                    day.isoformat(),
                    day.isoweekday(),
                    hour,
                    *metrics(100, 90, 9, watermark, seed=hour),
                    *release,
                ]
            )
    rng = random.Random(7)
    for i in range(extra_rows):  # high-entropy rows to exceed the transport budget
        day = end - timedelta(days=i % 31)
        temporal.append(
            [
                f"{day}-x{i}",
                day.isoformat(),
                1 + i % 7,
                i % 24,
                *[rng.random() * 1e9 for _ in range(9)],
                *release,
            ]
        )
    columns = lambda view: list(gs.COLUMNS[view])  # noqa: E731
    return {
        "payload_version": 1,
        "producer": {"job_run_id": run_id, "generated_at": FIXED_NOW.isoformat()},
        "manifest": {
            "refresh_id": refresh_id,
            "refresh_timestamp": int(refreshed.timestamp()),
            "gold_versions_json": json.dumps(VERSIONS),
            "quality_status": quality,
            "dashboard_ready": "YES",
            "ops_status": "PINNED_INPUT_ALIGNED",
            "ops_source_table": "rome_transport.silver.realtime_enriched_observations",
            "ops_source_version": source_version,
            "ops_scoring_version": 340,
            "ops_latest_feed_timestamp": int(watermark.timestamp()),
            "ops_observation_count": overview_total,
        },
        "tables": {
            "overview": {"version": 161, "columns": columns("overview"), "rows": overview},
            "routes": {"version": 161, "columns": columns("routes"), "rows": routes},
            "stops": {"version": 165, "columns": columns("stops"), "rows": stops},
            "temporal": {"version": 161, "columns": columns("temporal"), "rows": temporal},
        },
    }


def encoded(payload):
    inputs = gs.encode_payload(payload, payload["producer"]["job_run_id"])
    return {
        "GOLD_PAYLOAD": inputs["payload"],
        "GOLD_PAYLOAD_SHA256": inputs["payload_sha256"],
        "GOLD_SOURCE_RUN_ID": inputs["source_run_id"],
    }


def built(payload=None):
    payload = payload or make_payload()
    inputs = gs.encode_payload(payload, payload["producer"]["job_run_id"])
    # gzip bytes (hence their digest) vary with the zlib build: pin a platform-independent
    # digest of the canonical JSON so the cross-language fixture is reproducible everywhere
    stable_digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    snapshot = gs.build_snapshot(
        gs.decode_payload(inputs["payload"], inputs["payload_sha256"]),
        stable_digest,
        now=FIXED_NOW,
    )
    return snapshot, *gs.serialize(snapshot)


# ---- transport -------------------------------------------------------------------------


def test_payload_roundtrip_and_budget_margin():
    payload = make_payload()
    inputs = gs.encode_payload(payload, "90339994387009")
    assert sum(len(k) + len(v) for k, v in inputs.items()) < gs.DISPATCH_CHAR_BUDGET < 65535
    assert gs.decode_payload(inputs["payload"], inputs["payload_sha256"]) == payload


def test_oversized_payload_fails_closed_without_truncation():
    with pytest.raises(SnapshotError) as error:
        gs.encode_payload(make_payload(extra_rows=1400), "90339994387009")
    assert error.value.code == "PAYLOAD_TOO_LARGE"


def test_decode_rejects_tampering_bombs_and_malformed_input():
    inputs = gs.encode_payload(make_payload(), "1")
    good, digest = inputs["payload"], inputs["payload_sha256"]
    cases = {
        "PAYLOAD_INVALID": [("not base64 !!", digest)],
        "CHECKSUM_MISMATCH": [(good, "0" * 64)],
        "CHECKSUM_INVALID": [(good, "xyz")],
        "PAYLOAD_TOO_LARGE": [("A" * 60_001, digest)],
    }
    for code, args in cases.items():
        for payload_b64, sha in args:
            with pytest.raises(SnapshotError) as error:
                gs.decode_payload(payload_b64, sha)
            assert error.value.code == code
    bomb = gzip.compress(b"0" * 3_000_000)
    with pytest.raises(SnapshotError) as error:
        gs.decode_payload(base64.b64encode(bomb).decode(), hashlib.sha256(bomb).hexdigest())
    assert error.value.code == "DECOMPRESSION_LIMIT"
    trailing = gzip.compress(b"{}") + b"junk"
    with pytest.raises(SnapshotError):
        gs.decode_payload(base64.b64encode(trailing).decode(), hashlib.sha256(trailing).hexdigest())
    nan = gzip.compress(b'{"a": NaN}')
    with pytest.raises(SnapshotError):
        gs.decode_payload(base64.b64encode(nan).decode(), hashlib.sha256(nan).hexdigest())


@pytest.mark.parametrize(
    "mutate",
    [
        lambda p: p.update(extra=1),
        lambda p: p["tables"].pop("stops"),
        lambda p: p["tables"]["overview"].update(rows=[[0] * 3]),
        lambda p: p["tables"]["routes"].update(columns=["key"]),
        lambda p: p["tables"]["overview"]["rows"].extend([p["tables"]["overview"]["rows"][0]] * 2),
        lambda p: p["producer"].update(job_run_id="12; rm -rf"),
        lambda p: p["manifest"].pop("refresh_id"),
    ],
)
def test_payload_shape_is_closed(mutate):
    payload = make_payload()
    mutate(payload)
    with pytest.raises(SnapshotError) as error:
        gs.validate_payload_shape(payload)
    assert error.value.code == "PAYLOAD_INVALID"


# ---- build / gates ---------------------------------------------------------------------


def test_build_preserves_provenance_counts_gates_and_original_grain():
    snapshot, data, digest = built()
    assert snapshot.refresh_id == REFRESH and snapshot.source_watermark == WATERMARK
    assert snapshot.refreshed_at == REFRESHED and snapshot.source_version == 278
    assert snapshot.scoring_version == 340 and snapshot.producer_job_run_id == "90339994387009"
    assert snapshot.quality_status == "PASSED" and snapshot.dashboard_ready == "YES"
    assert snapshot.ops_status == "PINNED_INPUT_ALIGNED"
    assert snapshot.gold_versions["rome_transport.gold.stop_reliability"] == 165
    assert "rome_transport.gold.model_performance" not in snapshot.gold_versions
    overview = snapshot.views["overview"].items[0]
    assert (overview.total, overview.known, overview.missing, overview.major) == (
        5000,
        4500,
        500,
        450,
    )
    assert (
        len(snapshot.views["temporal"].daily) == 14 and len(snapshot.views["temporal"].hourly) == 2
    )
    assert len(snapshot.temporal_source.rows) == 28 and snapshot.temporal_source.period_to == date(
        2026, 12, 3
    )
    assert hashlib.sha256(data).hexdigest() == digest
    verify_snapshot_bytes(data, checksum_line(digest))
    assert b"payload" not in data.replace(b"payload_sha256", b"")


def test_build_is_deterministic_for_the_same_payload():
    assert built()[1] == built()[1]


@pytest.mark.parametrize(
    ("mutate", "code"),
    [
        (lambda p: p["manifest"].update(quality_status="FAILED"), "GATE_NOT_PASSED"),
        (lambda p: p["manifest"].update(ops_status="STALE"), "GATE_NOT_PASSED"),
        (lambda p: p["manifest"].update(dashboard_ready="NO"), "GATE_NOT_PASSED"),
        (lambda p: p["tables"]["routes"]["rows"][0].__setitem__(-2, 1), "MANIFEST_MISMATCH"),
        (lambda p: p["tables"]["overview"]["rows"][0].__setitem__(1, 4999), "CONTRACT_INVALID"),
        (lambda p: p["tables"]["temporal"]["rows"][0].__setitem__(5, 99), "CONTRACT_INVALID"),
        (lambda p: p["tables"]["stops"].update(version=1), "MANIFEST_MISMATCH"),
    ],
)
def test_gates_and_contract_violations_are_rejected_with_stable_codes(mutate, code):
    payload = make_payload()
    mutate(payload)
    inputs = gs.encode_payload(payload, "90339994387009")
    with pytest.raises(SnapshotError) as error:
        gs.build_snapshot(payload, inputs["payload_sha256"], now=FIXED_NOW)
    assert error.value.code == code


def test_verify_detects_tampering_schema_drift_and_nonfinite_values():
    _, data, digest = built()
    with pytest.raises(SnapshotError) as error:
        verify_snapshot_bytes(data.replace(b"Line", b"Lina", 1), checksum_line(digest))
    assert error.value.code == "CHECKSUM_MISMATCH"
    extra = json.loads(data)
    extra["unexpected"] = 1
    forged = json.dumps(extra).encode()
    with pytest.raises(SnapshotError) as error:
        verify_snapshot_bytes(forged, checksum_line(hashlib.sha256(forged).hexdigest()))
    assert error.value.code == "SNAPSHOT_INVALID"
    nan = data.replace(b'"mean_seconds":101.5', b'"mean_seconds":NaN', 1)
    assert nan != data
    with pytest.raises(SnapshotError):
        verify_snapshot_bytes(nan, checksum_line(hashlib.sha256(nan).hexdigest()))
    with pytest.raises(SnapshotError) as error:
        verify_snapshot_bytes(data, "not-a-checksum")
    assert error.value.code == "CHECKSUM_INVALID"


def test_order_comparison_never_moves_backwards():
    old = built()[0]
    newer = built(
        make_payload(
            refresh_id="aaaaaaaa-69d4-4316-86f3-e759fde9af25",
            watermark=WATERMARK + timedelta(hours=3),
            refreshed=REFRESHED + timedelta(hours=3),
        )
    )[0]
    mixed = built(
        make_payload(
            refresh_id="bbbbbbbb-69d4-4316-86f3-e759fde9af25",
            watermark=WATERMARK - timedelta(hours=3),
            refreshed=REFRESHED + timedelta(hours=3),
        )
    )[0]
    assert gs.compare_order(newer, None) == "NEWER" and gs.compare_order(old, old) == "SAME"
    assert gs.compare_order(newer, old) == "NEWER" and gs.compare_order(old, newer) == "NOT_NEWER"
    assert gs.compare_order(mixed, old) == "NOT_NEWER"


# ---- publisher (real git, local bare remote) -------------------------------------------


def run(*args, cwd, check=True):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=check, text=True)


@pytest.fixture
def repo(tmp_path):
    remote = tmp_path / "remote.git"
    run("init", "--bare", "-q", str(remote), cwd=tmp_path)
    work = tmp_path / "work"
    run("clone", "-q", str(remote), str(work), cwd=tmp_path)
    return work, remote


def later(hours):
    return make_payload(
        refresh_id=f"{hours:08d}-69d4-4316-86f3-e759fde9af25",
        watermark=WATERMARK + timedelta(hours=hours),
        refreshed=REFRESHED + timedelta(hours=hours),
    )


def head(remote):
    out = run("rev-parse", "--verify", "-q", "refs/heads/gold-snapshot", cwd=remote, check=False)
    return out.stdout.strip() or None


def test_first_publication_creates_branch_with_verified_files(repo):
    work, remote = repo
    result = publisher.publish(encoded(make_payload()), repo=str(work), now=PUBLISH_NOW)
    assert result["status"] == "published" and result["sequence"] == 1
    assert "GOLD_PAYLOAD" not in json.dumps(result)
    tree = run("ls-tree", "--name-only", "refs/heads/gold-snapshot", cwd=remote).stdout.split()
    assert sorted(tree) == sorted(["PUBLICATION.json", CHECKSUM_FILE, SNAPSHOT_FILE])
    data = subprocess.run(
        ["git", "cat-file", "-p", f"refs/heads/gold-snapshot:{SNAPSHOT_FILE}"],
        cwd=remote,
        capture_output=True,
        check=True,
    ).stdout
    assert hashlib.sha256(data).hexdigest() == result["sha256"]


def test_idempotent_and_out_of_order_publications_leave_branch_untouched(repo):
    work, remote = repo
    publisher.publish(encoded(later(3)), repo=str(work), now=PUBLISH_NOW)
    tip = head(remote)
    assert (
        publisher.publish(encoded(later(3)), repo=str(work), now=PUBLISH_NOW)["status"]
        == "unchanged"
    )
    assert publisher.publish(encoded(make_payload()), repo=str(work), now=PUBLISH_NOW)[
        "status"
    ] == ("rejected_out_of_order")
    assert head(remote) == tip


def test_newer_publication_fast_forwards_and_increments_sequence(repo):
    work, remote = repo
    publisher.publish(encoded(make_payload()), repo=str(work), now=PUBLISH_NOW)
    first = head(remote)
    result = publisher.publish(encoded(later(3)), repo=str(work), now=PUBLISH_NOW)
    assert result["status"] == "published" and result["sequence"] == 2
    assert (
        run("merge-base", "--is-ancestor", first, head(remote), cwd=remote, check=False).returncode
        == 0
    )


def test_failed_push_keeps_previous_valid_snapshot(repo, monkeypatch):
    work, remote = repo
    publisher.publish(encoded(make_payload()), repo=str(work), now=PUBLISH_NOW)
    tip = head(remote)
    original = publisher.git

    def failing(args, **kwargs):
        if args[0] == "push":
            return subprocess.CompletedProcess(args, 1, b"", b"rejected")
        return original(args, **kwargs)

    monkeypatch.setattr(publisher, "git", failing)
    with pytest.raises(SnapshotError) as error:
        publisher.publish(encoded(later(3)), repo=str(work), now=PUBLISH_NOW)
    assert error.value.code == "PUBLISH_CONFLICT" and head(remote) == tip


def test_invalid_payloads_never_touch_the_branch(repo):
    work, remote = repo
    publisher.publish(encoded(make_payload()), repo=str(work), now=PUBLISH_NOW)
    tip = head(remote)
    bad = make_payload(
        refresh_id="cccccccc-69d4-4316-86f3-e759fde9af25",
        quality="FAILED",
        watermark=WATERMARK + timedelta(hours=3),
        refreshed=REFRESHED + timedelta(hours=3),
    )
    with pytest.raises(SnapshotError) as error:
        publisher.publish(encoded(bad), repo=str(work), now=PUBLISH_NOW)
    assert error.value.code == "GATE_NOT_PASSED" and head(remote) == tip
    env = encoded(make_payload())
    for patch, code in [
        ({"GOLD_SOURCE_RUN_ID": "1; echo"}, "SOURCE_RUN_INVALID"),
        ({"GOLD_SOURCE_RUN_ID": "42"}, "SOURCE_RUN_MISMATCH"),
    ]:
        with pytest.raises(SnapshotError) as error:
            publisher.publish({**env, **patch}, repo=str(work), now=PUBLISH_NOW)
        assert error.value.code == code
    assert head(remote) == tip


def test_retention_compacts_history_but_keeps_the_latest_valid_snapshot(repo):
    work, remote = repo
    for hours in (0, 3, 6):
        publisher.publish(
            encoded(later(hours)), repo=str(work), max_publications=2, now=PUBLISH_NOW
        )
    count = run("rev-list", "--count", "refs/heads/gold-snapshot", cwd=remote).stdout.strip()
    assert count == "1"
    data = run("cat-file", "-p", f"refs/heads/gold-snapshot:{SNAPSHOT_FILE}", cwd=remote).stdout
    assert json.loads(data)["refresh_id"] == later(6)["manifest"]["refresh_id"]


def test_corrupt_current_branch_is_repaired_by_a_valid_newer_snapshot(repo):
    work, remote = repo
    publisher.publish(encoded(make_payload()), repo=str(work), now=PUBLISH_NOW)
    clone = remote.parent / "tamper"
    run("clone", "-q", "-b", "gold-snapshot", str(remote), str(clone), cwd=remote.parent)
    (clone / SNAPSHOT_FILE).write_text("corrupt")
    run("-c", "user.name=t", "-c", "user.email=t@example.org", "commit", "-qam", "x", cwd=clone)
    run("push", "-q", "origin", "gold-snapshot", cwd=clone)
    result = publisher.publish(encoded(later(3)), repo=str(work), now=PUBLISH_NOW)
    assert result["status"] == "published" and result["warning"].startswith("CURRENT_INVALID")


def test_cli_returns_structured_error_without_leaking_inputs(monkeypatch, capsys):
    monkeypatch.setenv("GOLD_PAYLOAD", "not-base64!!")
    monkeypatch.setenv("GOLD_PAYLOAD_SHA256", "0" * 64)
    monkeypatch.setenv("GOLD_SOURCE_RUN_ID", "7")
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    assert publisher.main() == 2
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "failed" and out["error_code"] == "PAYLOAD_INVALID"
    assert "not-base64" not in json.dumps(out)
    monkeypatch.delenv("GOLD_SOURCE_RUN_ID")  # mandatory provenance, checked first
    assert publisher.main() == 2
    assert json.loads(capsys.readouterr().out)["error_code"] == "SOURCE_RUN_MISSING"


# ---- Pages staging ---------------------------------------------------------------------


def test_stage_ships_only_verified_files_and_fails_closed_on_corruption(repo, tmp_path):
    work, remote = repo
    publisher.publish(encoded(make_payload()), repo=str(work), now=PUBLISH_NOW)
    run("fetch", "-q", "origin", "gold-snapshot:refs/remotes/origin/gold-snapshot", cwd=work)
    out = tmp_path / "out"
    result = stager.stage("refs/remotes/origin/gold-snapshot", out, repo=str(work))
    assert result["status"] == "staged" and (out / SNAPSHOT_FILE).exists()
    verify_snapshot_bytes((out / SNAPSHOT_FILE).read_bytes(), (out / CHECKSUM_FILE).read_text())
    assert not list(out.glob("*.tmp"))
    assert stager.stage("refs/remotes/origin/absent", tmp_path / "none", repo=str(work)) == {
        "status": "missing"
    }
    clone = tmp_path / "tamper"
    run("clone", "-q", "-b", "gold-snapshot", str(remote), str(clone), cwd=tmp_path)
    (clone / SNAPSHOT_FILE).write_text("{}")
    run("-c", "user.name=t", "-c", "user.email=t@example.org", "commit", "-qam", "x", cwd=clone)
    run("push", "-q", "origin", "gold-snapshot", cwd=clone)
    run(
        "fetch",
        "-q",
        "origin",
        "gold-snapshot:refs/remotes/origin/gold-snapshot",
        cwd=work,
        check=False,
    )
    run(
        "fetch",
        "-q",
        "--force",
        "origin",
        "+gold-snapshot:refs/remotes/origin/gold-snapshot",
        cwd=work,
    )
    with pytest.raises(SnapshotError):
        stager.stage("refs/remotes/origin/gold-snapshot", tmp_path / "bad", repo=str(work))
    assert not (tmp_path / "bad" / SNAPSHOT_FILE).exists()


# ---- cross-language fixture (consumed by the frontend tests) ---------------------------


def test_frontend_fixture_matches_the_builder_output():
    _, data, digest = built()
    expected = {SNAPSHOT_FILE: data, CHECKSUM_FILE: checksum_line(digest).encode()}
    if os.environ.get("GOLD_REGENERATE_FIXTURE") == "1":
        FIXTURE.mkdir(parents=True, exist_ok=True)
        for name, content in expected.items():
            (FIXTURE / name).write_bytes(content)
    for name, content in expected.items():
        assert (FIXTURE / name).read_bytes() == content, "run with GOLD_REGENERATE_FIXTURE=1"


# ---- workflow policy -------------------------------------------------------------------

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


def test_publish_workflow_is_gated_least_privilege_and_injection_safe():
    text = (WORKFLOWS / "gold-snapshot.yml").read_text(encoding="utf-8")
    assert "vars.RMI_GOLD_SNAPSHOT_ENABLED == 'true'" in text
    assert "github.ref == 'refs/heads/main'" in text
    assert "group: gold-snapshot" in text and "cancel-in-progress: false" in text
    assert text.count("permissions: {}") == 1  # workflow default is none
    assert "contents: write" in text and "actions: write" in text
    assert "secrets." not in text and "pull_request" not in text and "pages: write" not in text
    # inputs reach the shell only through env: never interpolated into a run script
    scripts = run_scripts(text)  # inline and multi-line `run: |` blocks alike
    assert scripts and not any("${{" in script for script in scripts)
    assert "inputs.payload }}" in text and "GOLD_PAYLOAD: ${{ inputs.payload }}" in text
    assert "steps.publish.outputs.deploy == 'true'" in text
    assert "gh workflow run pages.yml --ref main" in text
    assert "echo" not in text.replace("echo '{", "")  # nothing prints inputs
    for line in text.splitlines():
        if "uses:" in line:
            assert len(line.split("@")[1].split()[0]) == 40  # pinned to a commit SHA


def test_pages_workflow_stages_snapshot_behind_the_gate_and_fails_closed():
    text = (WORKFLOWS / "pages.yml").read_text(encoding="utf-8")
    assert text.count("vars.RMI_GOLD_SNAPSHOT_ENABLED == 'true'") == 3
    assert "scripts.stage_gold_snapshot" in text and "group: github-pages" in text
    assert "cancel-in-progress: false" in text and "secrets." not in text
    assert text.index("stage_gold_snapshot") < text.index("npm run build")
    assert "contents: read" in text and "contents: write" not in text


def test_runtime_pins_used_by_the_publisher_workflow_exist():
    lock = (Path(__file__).resolve().parents[1] / "requirements-runtime.txt").read_text()
    for package in ("pandas==", "numpy==", "pydantic==", "pydantic-core=="):
        assert package in lock


# ---- F1 closure: size compatibility, recovery, gating, temporal granularity ------------


def max_payload():
    """Largest payload the contract admits: caps on every view, 31 dates x 48 weekday/hour rows."""
    payload = make_payload()
    release = [REFRESH, 278, METRIC]
    end = WATERMARK.date()
    rows = []
    for back in range(31):
        day = end - timedelta(days=back)
        for slot in range(48):
            weekday = day.isoweekday() if slot < 24 else (day + timedelta(days=1)).isoweekday()
            rows.append(
                [
                    f"{day}",
                    day.isoformat(),
                    weekday,
                    slot % 24,
                    *metrics(100, 90, 9, WATERMARK, seed=slot),
                    *release,
                ]
            )
    payload["tables"]["temporal"]["rows"] = rows
    payload["tables"]["routes"]["rows"] = [
        [str(r), f"Line {r}", *metrics(2000 + r, 1800, 300, WATERMARK, seed=r), *release]
        for r in range(20)
    ]
    payload["tables"]["stops"]["rows"] = [
        [f"S{s}", f"Stop {s}", *metrics(900 + s, 800, 100, WATERMARK, seed=s), *release]
        for s in range(20)
    ]
    return payload


def test_backend_2mb_and_frontend_1mb_limits_are_compatible():
    from app.contracts.gold_snapshot import MAX_SNAPSHOT_BYTES

    payload = max_payload()
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    assert len(raw) < gs.MAX_DECOMPRESSED  # a maximal admissible payload fits the 2 MB bound
    snapshot, data, _ = built(payload)
    assert len(data) <= MAX_SNAPSHOT_BYTES  # ... and its snapshot fits the browser's 1 MB bound
    assert MAX_SNAPSHOT_BYTES == 1_000_000
    frontend = (Path(__file__).resolve().parents[1] / "frontend/src/api/goldSnapshot.ts").read_text(
        encoding="utf-8"
    )
    assert "MAX_SNAPSHOT_BYTES = 1_000_000" in frontend
    assert len(snapshot.temporal_source.rows) == 31 * 48


def test_snapshot_larger_than_the_browser_limit_is_refused_before_publication(monkeypatch):
    from app.contracts import gold_snapshot as contract

    snapshot, _, _ = built()
    monkeypatch.setattr(contract, "MAX_SNAPSHOT_BYTES", 1_000)
    with pytest.raises(SnapshotError) as error:
        gs.serialize(snapshot)
    assert error.value.code == "SNAPSHOT_TOO_LARGE"


def test_pages_recovery_after_branch_published_but_dispatch_failed(repo):
    work, remote = repo
    first = publisher.publish(encoded(make_payload()), repo=str(work), now=PUBLISH_NOW)
    assert first["status"] == "published" and first["deploy_needed"] is True
    digest = first["sha256"]
    again = lambda probe: publisher.publish(  # noqa: E731
        encoded(make_payload()), repo=str(work), now=PUBLISH_NOW, pages_probe=probe
    )
    # re-run after a failed dispatch: Pages still serves the old/no checksum => deploy again
    assert again(lambda: "0" * 64 + "  observed.json\n")["deploy_needed"] is True
    assert again(lambda: None)["deploy_needed"] is True
    assert again(None)["deploy_needed"] is True

    def broken():
        raise OSError("offline")

    assert again(broken)["deploy_needed"] is True  # unknown => deploy (harmless duplicate)
    # a genuine duplicate with Pages already in sync does not redeploy
    assert again(lambda: f"{digest}  observed.json\n")["deploy_needed"] is False
    assert head(remote)  # the branch was never rewritten by duplicates


def test_out_of_order_never_requests_a_deploy(repo):
    work, _ = repo
    publisher.publish(encoded(later(3)), repo=str(work), now=PUBLISH_NOW)
    result = publisher.publish(encoded(make_payload()), repo=str(work), now=PUBLISH_NOW)
    assert result["status"] == "rejected_out_of_order" and result["deploy_needed"] is False


def test_cli_exposes_deploy_decision_to_the_workflow(repo, monkeypatch, tmp_path):
    work, _ = repo
    out = tmp_path / "gh_output"
    for name, value in {**encoded(make_payload()), "GITHUB_OUTPUT": str(out)}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.delenv("GOLD_PAGES_CHECKSUM_URL", raising=False)
    monkeypatch.chdir(work)
    assert publisher.main() == 0
    assert out.read_text().splitlines() == ["status=published", "deploy=true"]
    assert publisher.probe_pages("http://insecure.example/x") is None  # https only


def test_stage_script_reports_status_for_the_ui_switch(repo, tmp_path, monkeypatch):
    work, _ = repo
    publisher.publish(encoded(make_payload()), repo=str(work), now=PUBLISH_NOW)
    run("fetch", "-q", "origin", "gold-snapshot:refs/remotes/origin/gold-snapshot", cwd=work)
    out = tmp_path / "gh_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.chdir(work)
    assert (
        stager.main(
            ["x", "--ref", "refs/remotes/origin/gold-snapshot", "--out", str(tmp_path / "o")]
        )
        == 0
    )
    assert (
        stager.main(["x", "--ref", "refs/remotes/origin/none", "--out", str(tmp_path / "o2")]) == 0
    )
    assert out.read_text().splitlines() == ["status=staged", "status=missing"]


def test_ui_stays_on_the_live_source_until_a_verified_snapshot_is_staged():
    root = Path(__file__).resolve().parents[1]
    component = (root / "frontend/src/components/HistoricalAnalytics.tsx").read_text(
        encoding="utf-8"
    )
    assert "VITE_GOLD_SOURCE !== 'snapshot'" in component  # default (unset) = live
    pages = (WORKFLOWS / "pages.yml").read_text(encoding="utf-8")
    assert "id: gold" in pages and "--remote" in pages and "git fetch" not in pages
    assert (
        "VITE_GOLD_SOURCE: ${{ steps.gold.outputs.status == 'staged' && 'snapshot' || 'live' }}"
        in pages
    )
    publish = (WORKFLOWS / "gold-snapshot.yml").read_text(encoding="utf-8")
    assert "steps.publish.outputs.deploy == 'true'" in publish


def test_temporal_source_is_lossless_and_supports_custom_ranges():
    payload = make_payload()
    snapshot, _, _ = built(payload)
    source = snapshot.temporal_source
    assert list(source.columns) == list(gs.COLUMNS["temporal"])
    assert [list(r) for r in source.rows] == payload["tables"]["temporal"]["rows"]
    # rebuild a repository from the snapshot alone and answer a range the snapshot never showed
    rebuilt = json.loads(json.dumps(payload))
    rebuilt["tables"]["temporal"]["rows"] = [list(r) for r in source.rows]
    from app.contracts.analytics import AnalyticsQuery
    from app.services.historical_analytics import HistoricalAnalytics

    start, end = date(2026, 11, 25), date(2026, 11, 27)
    query = AnalyticsQuery.model_validate(
        {"view": "temporal", "from": start.isoformat(), "to": end.isoformat()}
    )
    answer = HistoricalAnalytics(gs.FrozenGoldRepository(rebuilt)).get(query)
    assert answer.period_from == start and answer.period_to == end
    assert [b.key for b in answer.daily] == ["2026-11-25", "2026-11-26", "2026-11-27"]
    keys = {b.key for b in answer.daily}
    expected_total = sum(r[4] for r in payload["tables"]["temporal"]["rows"] if r[1] in keys)
    assert sum(b.total for b in answer.daily) == expected_total
    assert len(answer.hourly) == 2 and answer.heatmap  # hour and weekday x hour kept
