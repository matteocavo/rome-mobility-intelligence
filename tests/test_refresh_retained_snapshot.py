"""B1 client: one non-blocking request after Persist, fixed-vocabulary output only."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from scripts import refresh_retained_snapshot as module
from scripts.persist_current_predictions import Client

KEY = "k" * 40


def client(status, data):
    instance = Client("https://example.com", KEY)
    instance.request = Mock(return_value=(status, data))
    return instance


def test_single_post_with_bounded_timeout_and_no_retry():
    instance = client(200, {"outcome": "written", "source_watermark": "x", "duration_ms": 48192})
    event = module.refresh(instance)
    instance.request.assert_called_once_with(
        "/predictions/current/retained-snapshot", method="POST", timeout=170
    )
    assert event["outcome"] == "written" and event["build_ms"] == 48192
    assert "source_watermark" not in event


def test_unknown_outcome_and_error_codes_are_sanitized():
    assert module.refresh(client(200, {"outcome": "PRIVATE"}))["outcome"] == "unknown"
    event = module.refresh(client(503, {"error_code": "databricks_unavailable"}))
    assert event["error_code"] == "databricks_unavailable" and event["status"] == 503
    assert module.refresh(client(503, None)).get("error_code") is None
    assert module.refresh(client(503, {"error_code": "PRIVATE"}))["error_code"] == (
        "unknown_error_code"
    )


@pytest.mark.parametrize("outcome", ["busy", "not_built", "failed", "rejected_contract"])
def test_main_exits_non_zero_when_no_current_snapshot_was_stored(monkeypatch, capsys, outcome):
    monkeypatch.setenv("RMI_API_BASE_URL", "https://example.com")
    monkeypatch.setenv("RMI_SERVICE_API_KEY", KEY)
    monkeypatch.setattr(Client, "request", Mock(return_value=(200, {"outcome": outcome})))
    with pytest.raises(SystemExit):
        module.main()
    err = capsys.readouterr().err
    assert json.loads(err)["outcome"] == outcome and KEY not in err


def test_main_succeeds_and_prints_no_secret(monkeypatch, capsys):
    monkeypatch.setenv("RMI_API_BASE_URL", "https://example.com")
    monkeypatch.setenv("RMI_SERVICE_API_KEY", KEY)
    monkeypatch.setattr(Client, "request", Mock(return_value=(200, {"outcome": "written"})))
    module.main()
    out = capsys.readouterr()
    assert out.out == "" and KEY not in out.err and "example.com" not in out.err


def test_invalid_configuration_is_reported_without_request(monkeypatch, capsys):
    monkeypatch.setenv("RMI_API_BASE_URL", "http://insecure")
    monkeypatch.setenv("RMI_SERVICE_API_KEY", KEY)
    request = Mock()
    monkeypatch.setattr(Client, "request", request)
    with pytest.raises(SystemExit):
        module.main()
    request.assert_not_called()
    assert json.loads(capsys.readouterr().err)["failed_stage"] == "configuration"


def test_workflow_step_is_separate_gated_and_non_blocking():
    text = Path(".github/workflows/persist-current-predictions.yml").read_text(encoding="utf-8")
    persist = text.index("python3 -m scripts.persist_current_predictions")
    step = text.index("name: Refresh retained public snapshot (non-blocking)")
    assert persist < step, "runs after the Persist step"
    block = text[step:]
    assert "if: success() && vars.RMI_RETAINED_REFRESH_ENABLED == 'true'" in block
    assert "continue-on-error: true" in block and "timeout-minutes: 4" in block
    assert "python3 -m scripts.refresh_retained_snapshot" in block
