"""Offline tests for the Databricks task 14 dispatcher and the event-driven workflow.

No network, no Databricks: the notebook module is loaded with `dbutils` absent.
"""
import importlib.util
import io
import json
import urllib.error
from pathlib import Path
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
NOTEBOOK = ROOT / "databricks" / "14_trigger_persist_workflow.py"
WORKFLOW = ROOT / ".github" / "workflows" / "persist-current-predictions.yml"
TOKEN = "ghp_SECRET_VALUE_123"
URL = (
    "https://api.github.com/repos/matteocavo/rome-mobility-intelligence"
    "/actions/workflows/persist-current-predictions.yml/dispatches"
)

spec = importlib.util.spec_from_file_location("trigger_persist_14", NOTEBOOK)
n14 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(n14)


def opener_returning(status):
    response = Mock(status=status)
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    opener = Mock()
    opener.open.return_value = response
    return opener


def test_single_post_to_fixed_endpoint_with_traceable_body():
    opener = opener_returning(204)
    result = n14.dispatch(TOKEN, "1081497523061086", opener=opener)
    assert opener.open.call_count == 1
    request = opener.open.call_args.args[0]
    assert request.get_method() == "POST" and request.full_url == URL
    assert json.loads(request.data) == {
        "ref": "main",
        "inputs": {"source_run_id": "1081497523061086"},
    }
    assert request.get_header("Authorization") == f"Bearer {TOKEN}"
    assert TOKEN not in request.full_url and TOKEN not in json.dumps(result)
    assert opener.open.call_args.kwargs["timeout"] == 20


@pytest.mark.parametrize("status", [200, 201, 202, 301])
def test_only_204_is_success_and_never_retried(status):
    opener = opener_returning(status)
    with pytest.raises(n14.DispatchError) as error:
        n14.dispatch(TOKEN, "1", opener=opener)
    assert opener.open.call_count == 1 and TOKEN not in str(error.value)


@pytest.mark.parametrize("code", [401, 403, 404, 422, 500])
def test_http_errors_are_visible_sanitised_and_not_retried(code):
    opener = Mock()
    opener.open.side_effect = urllib.error.HTTPError(
        "u", code, "SECRET body", {}, io.BytesIO(b"x")
    )
    with pytest.raises(n14.DispatchError) as error:
        n14.dispatch(TOKEN, "1", opener=opener)
    assert str(error.value) == f"github_http_{code}" and opener.open.call_count == 1


@pytest.mark.parametrize(
    "exc", [urllib.error.URLError("dns SECRET"), TimeoutError("t"), OSError("o")]
)
def test_network_or_egress_failure_is_visible_and_sanitised(exc):
    opener = Mock()
    opener.open.side_effect = exc
    with pytest.raises(n14.DispatchError) as error:
        n14.dispatch(TOKEN, "1", opener=opener)
    assert str(error.value) == "egress_or_network_error"


@pytest.mark.parametrize(
    ("token", "run_id"),
    [("", "1"), ("  ", "1"), (None, "1"), (TOKEN, ""), (TOKEN, "1; DROP"), (TOKEN, "../x")],
)
def test_invalid_inputs_never_reach_the_network(token, run_id):
    opener = Mock()
    with pytest.raises(n14.DispatchError):
        n14.dispatch(token, run_id, opener=opener)
    opener.open.assert_not_called()


def test_redirects_are_not_followed_and_notebook_has_no_retry_or_secret_print():
    assert n14._NoRedirect().redirect_request(Mock(), Mock(), 302, "m", {}, "http://x") is None
    text = NOTEBOOK.read_text(encoding="utf-8")
    forbidden_parts = (
        "while ", "for attempt", "time.sleep", "print(token", "print(_dbutils.secrets",
    )
    for forbidden in forbidden_parts:
        assert forbidden not in text


def test_example_task_runs_only_after_gold_succeeds_and_passes_the_run_id():
    task = json.loads((ROOT / "databricks" / "trigger_persist_task.example.json").read_text())
    assert task["depends_on"] == [{"task_key": "operational_gold_13"}]
    assert task["run_if"] == "ALL_SUCCESS"
    assert task["notebook_task"]["base_parameters"] == {"source_run_id": "{{job.run_id}}"}


def test_workflow_is_event_only_so_cron_and_event_cannot_double_trigger():
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "schedule:" not in text and "- cron:" not in text
    assert "workflow_dispatch:" in text and "source_run_id:" in text
    assert "source run ${{ inputs.source_run_id || 'manual' }}" in text


def test_workflow_keeps_minimal_permissions_gating_and_reviewed_client():
    text = WORKFLOW.read_text(encoding="utf-8")
    for required in (
        "contents: read",
        "RMI_ORCHESTRATION_ENABLED == 'true'",
        "github.ref == 'refs/heads/main'",
        "cancel-in-progress: false",
        "timeout-minutes: 15",
        "${{ secrets.RMI_API_BASE_URL }}",
        "${{ secrets.RMI_SERVICE_API_KEY }}",
        "python3 -m scripts.persist_current_predictions",
    ):
        assert required in text
    assert "write" not in text
    assert not any(s in text.lower() for s in ("databricks", "postgres", "printenv", "pip install"))


def test_default_opener_keeps_environment_proxies_like_the_probe_but_blocks_redirects():
    text = NOTEBOOK.read_text(encoding="utf-8")
    assert "ProxyHandler({})" not in text
    assert "build_opener(_NoRedirect())" in text
