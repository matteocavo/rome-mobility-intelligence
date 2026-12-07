"""F3 offline: notebook publisher mode, 1,488-row/high-entropy budget, task config, local E2E."""

import json
import os
import random
import re
import shutil
import subprocess
import types
import urllib.error
from datetime import timedelta
from pathlib import Path

import pytest

from app.contracts.gold_snapshot import verify_snapshot_bytes
from app.services import gold_snapshot as gs
from scripts import publish_gold_snapshot as publisher
from scripts import stage_gold_snapshot as stager
from tests.test_gold_snapshot import (  # noqa: F401 (repo is a pytest fixture)
    FIXED_NOW,
    PUBLISH_NOW,
    REFRESH,
    WATERMARK,
    head,
    make_payload,
    max_payload,
    repo,
    run,
)
from tests.test_gold_snapshot_notebook import FakeSpark, load, make_dbutils, nb

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "ghp_SECRET_TOKEN_VALUE"
URL = (
    "https://api.github.com/repos/matteocavo/rome-mobility-intelligence"
    "/actions/workflows/gold-snapshot.yml/dispatches"
)


class Opener:
    def __init__(self, status=204, error=None):
        self.requests, self.status, self.error = [], status, error

    def open(self, request, timeout=None):
        self.requests.append(request)
        if self.error:
            raise self.error
        response = types.SimpleNamespace(status=self.status)
        response.__enter__ = lambda: response
        return _Ctx(response)


class _Ctx:
    def __init__(self, response):
        self.response = response

    def __enter__(self):
        return self.response

    def __exit__(self, *exc):
        return False


def tokens():
    calls = []

    def provider():
        calls.append(1)
        return TOKEN

    return provider, calls


def high_entropy(rows=1488):
    payload = max_payload()
    rng = random.Random(11)
    release = [REFRESH, 278, "reported_current_stop_arrival_delay_seconds"]
    end = WATERMARK.date()
    temporal = []
    for i in range(rows):
        day = end - timedelta(days=i % 31)
        temporal.append(
            [
                f"{day}-{i}",
                day.isoformat(),
                1 + (i // 31) % 7,
                (i // 7) % 24,
                100,
                90,
                10,
                9,
                *[rng.random() * 1e6 for _ in range(3)],
                int(WATERMARK.timestamp()) - rng.randrange(10**6),
                int(WATERMARK.timestamp()),
                *release,
            ]
        )
    payload["tables"]["temporal"]["rows"] = temporal
    return payload


# ---- publisher mode ------------------------------------------------------------------


def test_publish_sends_exactly_one_fixed_dispatch_for_an_ok_snapshot():
    payload = make_payload()
    opener, (provider, calls) = Opener(), tokens()
    report = nb.publish(FakeSpark(payload), "90339994387009", provider, opener, FIXED_NOW, True)
    assert report["status"] == "OK" and report["dispatched"] is True
    assert report["published"] is False  # publication outcome belongs to the workflow
    assert report["github_calls"] == 1 and report["dispatch_http"] == 204 and len(calls) == 1
    (request,) = opener.requests
    assert request.full_url == URL and request.get_method() == "POST"
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    body = json.loads(request.data)
    assert body["ref"] == "main" and set(body["inputs"]) == {
        "payload",
        "payload_sha256",
        "source_run_id",
    }
    # byte-identical to the validated encoder, and accepted by the backend
    expected = gs.encode_payload(payload, "90339994387009")
    assert body["inputs"] == expected
    decoded = gs.decode_payload(body["inputs"]["payload"], body["inputs"]["payload_sha256"])
    assert gs.build_snapshot(decoded, body["inputs"]["payload_sha256"], now=FIXED_NOW)
    assert TOKEN not in json.dumps(report) and body["inputs"]["payload"] not in json.dumps(report)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda p: p["manifest"].update(quality_status="FAILED"),
        lambda p: p["manifest"].update(ops_status="STALE"),
        lambda p: p["manifest"].update(gold_versions_json="{}"),
    ],
)
def test_no_dispatch_and_no_token_read_unless_every_check_passed(mutate):
    payload = make_payload()
    mutate(payload)
    opener, (provider, calls) = Opener(), tokens()
    report = nb.publish(FakeSpark(payload), "5", provider, opener, FIXED_NOW, True)
    assert report["status"] == "ABORTED" and report["dispatch"] == "NOT_ATTEMPTED"
    assert report["dispatched"] is False and not opener.requests and not calls


def test_over_budget_with_1488_high_entropy_rows_is_reported_never_truncated_or_sent():
    payload = high_entropy(1488)
    opener, (provider, calls) = Opener(), tokens()
    report = nb.publish(FakeSpark(payload), "5", provider, opener, FIXED_NOW, True)
    assert report["status"] == "OVER_BUDGET" and report["fits_budget"] is False
    assert report["rows"]["temporal"] == 1488  # nothing truncated
    assert (
        report["dispatch_input_chars"]
        > 60_000
        > report["dispatch_input_chars"] - report["margin_chars"] - 1
        or report["margin_chars"] < 0
    )
    assert report["dispatch"] == "NOT_ATTEMPTED" and not opener.requests and not calls
    assert len(report["alternatives"]) == 3
    # the backend would equally refuse the same bytes
    with pytest.raises(Exception, match="PAYLOAD_TOO_LARGE"):
        gs.encode_payload(payload, "5")


def test_1488_realistic_rows_are_measured_and_still_within_the_ceiling_or_flagged():
    payload = max_payload()  # 31 dates x 48 slots, regular values (realistic compressibility)
    report = nb.dry_run(FakeSpark(payload), "5", now=FIXED_NOW)
    assert report["rows"]["temporal"] == 1488
    assert report["status"] in {"OK", "OVER_BUDGET"}
    assert (report["status"] == "OK") == report["fits_budget"]
    assert (report["margin_chars"] >= 0) == report["fits_budget"]
    print("1488 regular rows:", report["dispatch_input_chars"], "chars", report["status"])


@pytest.mark.parametrize(
    "opener, code",
    [
        (Opener(status=200), "unexpected_status_200"),
        (Opener(error=urllib.error.HTTPError(URL, 403, "x", {}, None)), "github_http_403"),
        (Opener(error=urllib.error.HTTPError(URL, 422, "x", {}, None)), "github_http_422"),
        (Opener(error=urllib.error.URLError("dns")), "egress_or_network_error"),
        (Opener(error=TimeoutError()), "egress_or_network_error"),
    ],
)
def test_dispatch_failure_is_observable_without_retry_or_leaks(opener, code):
    provider, _ = tokens()
    report = nb.publish(FakeSpark(make_payload()), "5", provider, opener, FIXED_NOW, True)
    assert report["status"] == "DISPATCH_FAILED" and report["error_code"] == code
    assert report["dispatched"] is False and report["published"] is False
    assert len(opener.requests) == 1  # no retry
    assert TOKEN not in json.dumps(report)


def test_missing_token_or_internal_error_never_leaks_a_message():
    def broken():
        raise RuntimeError(f"secret lookup failed for {TOKEN}")

    report = nb.publish(FakeSpark(make_payload()), "5", broken, Opener(), FIXED_NOW, True)
    assert report["status"] == "DISPATCH_FAILED" and report["error_code"] == "INTERNAL_ERROR"
    assert report["error_type"] == "RuntimeError" and TOKEN not in json.dumps(report)
    report = nb.publish(FakeSpark(make_payload()), "5", lambda: "  ", Opener(), FIXED_NOW, True)
    assert report["error_code"] == "missing_token"


def test_entrypoint_dry_run_never_touches_secrets_or_network():
    exits = []
    dbutils = make_dbutils({"mode": "dry_run", "source_run_id": "9"}, exits)
    dbutils.secrets = types.SimpleNamespace(
        get=lambda *a: (_ for _ in ()).throw(AssertionError("secret read in dry_run"))
    )
    load(dbutils=dbutils, spark=FakeSpark(make_payload()))
    assert json.loads(exits[0])["github_calls"] == 0


def test_entrypoint_publish_fails_the_leaf_task_visibly_on_any_non_ok_status(monkeypatch):
    # OK path but the dispatch is refused => the task must raise (visible), after printing
    monkeypatch.setattr(
        nb.urllib.request, "build_opener", lambda *a: Opener(error=urllib.error.URLError("x"))
    )
    module = None
    with pytest.raises(Exception, match="egress_or_network_error"):
        module = load(
            dbutils=make_dbutils(
                {"mode": "publish", "source_run_id": "7", "publication_enabled": "true"}, []
            ),
            spark=FakeSpark(make_payload()),
        )
    assert module is None
    gate_closed = make_payload()
    gate_closed["manifest"]["dashboard_ready"] = "NO"
    with pytest.raises(Exception, match="GATE_NOT_PASSED"):
        load(
            dbutils=make_dbutils(
                {"mode": "publish", "source_run_id": "7", "publication_enabled": "true"}, []
            ),
            spark=FakeSpark(gate_closed),
        )
    with pytest.raises(Exception, match="SOURCE_RUN_ID_INVALID"):
        load(
            dbutils=make_dbutils(
                {"mode": "publish", "source_run_id": "0", "publication_enabled": "true"}, []
            ),
            spark=FakeSpark(make_payload()),
        )


def test_future_task_config_is_a_isolated_leaf_with_no_retry_and_no_other_dependency():
    task = json.loads((ROOT / "databricks/gold_snapshot_task.example.json").read_text())
    assert task["_note"].startswith("NOT APPLIED")
    assert task["task_key"] == "gold_snapshot_15" and task["run_if"] == "ALL_SUCCESS"
    assert task["depends_on"] == [{"task_key": "operational_gold_13"}]  # not 14: parallel leaf
    assert task["max_retries"] == 0 and task["timeout_seconds"] <= 300
    params = task["notebook_task"]["base_parameters"]
    assert params == {
        "mode": "publish",
        "source_run_id": "{{job.run_id}}",
        "publication_enabled": "false",  # producer-side licence gate closed by default
    }
    assert "token" not in json.dumps(task).lower()
    trigger = json.loads((ROOT / "databricks/trigger_persist_task.example.json").read_text())
    assert trigger["depends_on"] == [{"task_key": "operational_gold_13"}]  # untouched


# ---- local end-to-end with synthetic fixtures ------------------------------------------


def test_local_end_to_end_notebook_to_browser_reader(repo, tmp_path):  # noqa: F811
    """synthetic Gold -> notebook publish -> captured dispatch -> publisher -> stage -> browser."""
    work, remote = repo
    payload = make_payload()
    opener, (provider, _) = Opener(), tokens()
    report = nb.publish(FakeSpark(payload), "90339994387009", provider, opener, FIXED_NOW, True)
    assert report["status"] == "OK"
    inputs = json.loads(opener.requests[0].data)["inputs"]
    env = {
        "GOLD_PAYLOAD": inputs["payload"],
        "GOLD_PAYLOAD_SHA256": inputs["payload_sha256"],
        "GOLD_SOURCE_RUN_ID": inputs["source_run_id"],
    }
    first = publisher.publish(env, repo=str(work), now=PUBLISH_NOW)
    assert first["status"] == "published" and first["deploy_needed"] is True
    # duplicate dispatch with Pages not yet serving it => recovery path asks for a deploy
    again = publisher.publish(env, repo=str(work), now=PUBLISH_NOW, pages_probe=lambda: None)
    assert again["status"] == "unchanged" and again["deploy_needed"] is True
    run("fetch", "-q", "origin", "gold-snapshot:refs/remotes/origin/gold-snapshot", cwd=work)
    out = tmp_path / "site" / "data" / "gold"
    staged = stager.stage("refs/remotes/origin/gold-snapshot", out, repo=str(work))
    assert staged["status"] == "staged"
    snapshot = verify_snapshot_bytes(
        (out / "observed.json").read_bytes(), (out / "observed.json.sha256").read_text()
    )
    assert snapshot.refresh_id == REFRESH and head(remote)
    # same duplicate once Pages serves the staged checksum => nothing to deploy
    served = (out / "observed.json.sha256").read_text()
    synced = publisher.publish(env, repo=str(work), now=PUBLISH_NOW, pages_probe=lambda: served)
    assert synced["deploy_needed"] is False
    # and the real browser reader (node) verifies the very same bytes
    node = shutil.which("node")
    if node and (ROOT / "frontend/node_modules").exists():
        result = subprocess.run(
            [node, "--test", "tests/gold-snapshot.test.mjs"],
            cwd=ROOT / "frontend",
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=240,
            env={
                **os.environ,
                "GOLD_E2E_DIR": str(out),
                "GOLD_E2E_REFRESH_ID": REFRESH,
                "GOLD_E2E_SHA256": first["sha256"],
                "GOLD_E2E_NOW": (WATERMARK + timedelta(hours=1)).isoformat(),
            },
        )
        assert result.returncode == 0, result.stdout[-2000:]
        assert re.search(r"fail 0", result.stdout) and re.search(r"skipped 0", result.stdout)
