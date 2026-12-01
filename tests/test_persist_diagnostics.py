import io
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts.persist_current_predictions import (
    MAX_RESPONSE,
    Client,
    OrchestrationError,
    safe_category,
    safe_path,
    safe_stage,
    safe_status,
)


def test_safe_stage_rejects_unknown():
    assert safe_stage("not-a-stage") == "internal"
    assert safe_stage("persistence") == "persistence"


def test_safe_category_rejects_unknown():
    assert safe_category("totally-unknown", 500) == "server_error"


def test_orchestration_error_preserves_original_category():
    exc = OrchestrationError("persistence", status=503, category="server_unavailable_or_timeout")
    assert exc.stage == "persistence"
    assert exc.status == 503
    assert exc.category == "server_unavailable_or_timeout"


@pytest.mark.parametrize("value", [None, [], {}, "SECRET", True, -1, 999])
def test_diagnostic_inputs_cannot_leak_or_break_classification(value):
    assert safe_path(value) is None
    assert safe_status(value) == 0
    assert safe_category(value, 503) == "server_unavailable_or_timeout"


def response_client(body, *, length=None):
    response = Mock()
    response.status = 200
    response.headers = {} if length is None else {"Content-Length": str(length)}
    response.read1.side_effect = io.BytesIO(body).read1
    response.fp = SimpleNamespace(raw=SimpleNamespace(_sock=Mock()))
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    opener = Mock()
    opener.open.return_value = response
    return Client("https://api.example.org", "x" * 32, opener=opener)


@pytest.mark.parametrize(
    ("body", "length", "category"),
    [
        (b"{}", MAX_RESPONSE + 1, "response_too_large"),
        (b"{}", 5, "truncated_response"),
        (b"[]", None, "invalid_json_shape"),
        (b"{", None, "response_parse_error"),
    ],
)
def test_request_preserves_specific_response_failure(body, length, category):
    with pytest.raises(OrchestrationError) as failure:
        response_client(body, length=length).request("/ready")
    assert failure.value.stage == "response"
    assert failure.value.path == "/ready"
    assert failure.value.status == 200
    assert failure.value.category == category


def test_main_emits_only_allowlisted_diagnostics(monkeypatch, capsys):
    from scripts import persist_current_predictions as module

    error = OrchestrationError(
        "persistence",
        path="https://private.example/SECRET",
        status=503,
        category="server_unavailable_or_timeout",
    )
    monkeypatch.setattr(module, "Client", Mock(return_value=Mock(run=Mock(side_effect=error))))
    with pytest.raises(SystemExit, match="failed: persistence"):
        module.main()
    output = capsys.readouterr()
    assert output.out == ""
    assert json.loads(output.err) == {
        "stage": "persistence",
        "status": 503,
        "category": "server_unavailable_or_timeout",
    }
    assert "SECRET" not in output.err


def test_warm_exhaustion_preserves_last_http_status():
    client = response_client(b"{}")
    client.request = Mock(return_value=(503, None))
    client.sleep = Mock()
    with pytest.raises(OrchestrationError) as failure:
        client.warm("/ready", lambda _: False, "ready")
    assert failure.value.status == 503
    assert client.last_failure["status"] == 503


def test_attempt_diagnostics_preserve_failure_and_bounded_retry(capsys):
    from tests.test_actions_scheduler import READY, client_with

    client = client_with([(200, {"status": "ok"}), (200, READY), *[(503, None)] * 3])
    with pytest.raises(OrchestrationError) as failure:
        client.run()
    assert failure.value.status == 503
    events = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert [event["attempt"] for event in events] == [1, 2, 3]
    assert [event["retry_delay_seconds"] for event in events] == [30, 60, 0]
    assert all(event["category"] == "server_unavailable_or_timeout" for event in events)
    assert all(set(event) == {
        "stage", "attempt", "status", "category", "elapsed_ms", "retry_delay_seconds",
    } for event in events)


def test_attempt_diagnostics_stop_after_eventual_idempotent_success(capsys):
    from tests.test_actions_scheduler import READY, SUMMARY, client_with

    client = client_with([
        (200, {"status": "ok"}), (200, READY), (503, None), (200, SUMMARY),
    ])
    assert client.run()["status"] == "success_idempotent"
    events = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert [event["status"] for event in events] == [503, 200]
    assert events[-1]["retry_delay_seconds"] == 0


# --- error_code / age_bucket / Step Summary (Phase 1) ---
from scripts import persist_current_predictions as module  # noqa: E402
from tests.test_actions_scheduler import KEY, READY, SUMMARY, client_with, http_error  # noqa: E402

CODES = sorted(module.SAFE_ERROR_CODES)


def coded_body(code, **extra):
    return json.dumps({"detail": {"error_code": code, "message": "SECRET-text", **extra}}).encode()


@pytest.mark.parametrize("code", CODES)
def test_request_exposes_every_allowlisted_code(code):
    client = Client("https://api.example.org", KEY, sleep=Mock())
    client.opener = Mock(open=Mock(side_effect=http_error(422, coded_body(code))))
    assert client.request("/x", method="POST") == (422, {"error_code": code})


@pytest.mark.parametrize("code", ["SECRET-code", "drop table", "", 5])
def test_request_maps_unlisted_code_to_unknown(code):
    client = Client("https://api.example.org", KEY, sleep=Mock())
    client.opener = Mock(open=Mock(side_effect=http_error(503, coded_body(code))))
    assert client.request("/x", method="POST") == (503, {"error_code": "unknown_error_code"})


@pytest.mark.parametrize("bucket,expected", [("2-6h", "2-6h"), ("weird", None)])
def test_age_bucket_is_allowlisted(bucket, expected):
    client = Client("https://api.example.org", KEY, sleep=Mock())
    client.opener = Mock(open=Mock(side_effect=http_error(
        422, coded_body("source_snapshot_stale", age_bucket=bucket))))
    _, info = client.request("/x", method="POST")
    assert info.get("age_bucket") == expected


def test_stale_422_not_retried_and_carries_code_and_bucket(capsys):
    client = client_with([(200, {"status": "ok"}), (200, READY),
                          (422, {"error_code": "source_snapshot_stale", "age_bucket": "6-24h"})])
    with pytest.raises(OrchestrationError) as caught:
        client.run()
    assert (caught.value.error_code, caught.value.age_bucket, caught.value.attempts) == (
        "source_snapshot_stale", "6-24h", 1)
    event = json.loads(capsys.readouterr().err.splitlines()[-1])
    assert event["error_code"] == "source_snapshot_stale" and event["age_bucket"] == "6-24h"


def test_retry_semantics_unchanged_for_coded_503():
    client = client_with([(200, {"status": "ok"}), (200, READY),
                          *[(503, {"error_code": "internal_error"})] * 3])
    with pytest.raises(OrchestrationError) as caught:
        client.run()
    assert client.request.call_count == 5 and caught.value.attempts == 3
    assert [c.args[0] for c in client.sleep.call_args_list] == [30, 60]


def test_error_constructor_sanitizes_code_bucket_attempts():
    e = OrchestrationError("persistence", error_code="SECRET", age_bucket="x", attempts=999)
    assert (e.error_code, e.age_bucket, e.attempts) == (None, None, None)


def test_step_summary_failure_has_no_secrets(tmp_path):
    target = tmp_path / "s.md"
    error = OrchestrationError("persistence", path="https://private.example/SECRET", status=503,
                               category="server_unavailable_or_timeout",
                               error_code="databricks_unavailable", attempts=3)
    module.write_step_summary(error=error, env={"GITHUB_STEP_SUMMARY": str(target)})
    text = target.read_text(encoding="utf-8")
    assert "databricks_unavailable" in text and "Persist attempts | 3" in text
    assert "SECRET" not in text and "private.example" not in text


def test_step_summary_uncoded_failure_not_attributed(tmp_path):
    target = tmp_path / "s.md"
    error = OrchestrationError("persistence", status=503, category="server_unavailable_or_timeout")
    module.write_step_summary(error=error, env={"GITHUB_STEP_SUMMARY": str(target)})
    text = target.read_text(encoding="utf-8")
    assert "Not determined" in text and "Databricks" not in text.replace("Databricks-", "")


def test_step_summary_success_and_absent_env(tmp_path):
    target = tmp_path / "s.md"
    module.write_step_summary(result=SUMMARY, env={"GITHUB_STEP_SUMMARY": str(target)})
    assert "success" in target.read_text(encoding="utf-8")
    module.write_step_summary(result=SUMMARY, env={})  # no-op, no error
    # a directory target raises OSError, which must be ignored
    module.write_step_summary(error=None, env={"GITHUB_STEP_SUMMARY": str(tmp_path)})


def test_main_detail_includes_code_and_writes_summary(monkeypatch, capsys, tmp_path):
    target = tmp_path / "s.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(target))
    error = OrchestrationError("persistence", status=422, category="http_4xx",
                               error_code="source_snapshot_stale", age_bucket="2-6h")
    monkeypatch.setattr(module, "Client", Mock(return_value=Mock(run=Mock(side_effect=error))))
    with pytest.raises(SystemExit):
        module.main()
    detail = json.loads(capsys.readouterr().err)
    assert detail["error_code"] == "source_snapshot_stale" and detail["age_bucket"] == "2-6h"
    assert "source_snapshot_stale" in target.read_text(encoding="utf-8")


def test_unknown_error_code_is_preserved_to_summary(tmp_path):
    error = module.OrchestrationError(
        "persist", path="/predictions/current/persist", status=503,
        error_code="unknown_error_code",
    )
    assert error.error_code == "unknown_error_code"
    target = tmp_path / "s.md"
    module.write_step_summary(error=error, env={"GITHUB_STEP_SUMMARY": str(target)})
    assert "unknown_error_code" in target.read_text(encoding="utf-8")
    assert module.OrchestrationError("persist", error_code="evil").error_code is None


def test_databricks_unavailable_note_is_not_categorical():
    note = module.ORIGIN_NOTES["databricks_unavailable"]
    assert "not quota" not in note and "not determined" in note
