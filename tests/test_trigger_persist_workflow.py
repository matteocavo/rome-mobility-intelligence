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


# --- Source admission (#93) -------------------------------------------------------------------

FEED = 1796694588
BATCH = "0b04bfef-13e2-4a61-abd2-ef838809c06c"
LIMIT = n14.ADMISSION_MAX_SOURCE_AGE_SECONDS


def contract(**overrides):
    value = {
        "schema_version": 1, "selected_feed_timestamp": FEED, "scoring_batch_id": BATCH,
        "source_silver_version": 348, "output_table_version": 91, "rows": 2330,
        "prepared_at_epoch": FEED + 600,
    }
    value.update(overrides)
    return json.dumps(value)


class FakeUtils:
    def __init__(self, raw=None, missing=False, run_id="299754792457807"):
        self.calls = []
        self.widgets = Mock(get=Mock(return_value=run_id))
        self.secrets = Mock(get=Mock(side_effect=self._secret))
        self.jobs = Mock()
        self.jobs.taskValues.get.side_effect = self._task_value
        self.raw, self.missing = raw, missing

    def _secret(self, scope, key):
        self.calls.append("secret")
        return TOKEN

    def _task_value(self, **kwargs):
        self.calls.append(("task_value", kwargs))
        if self.missing:
            raise ValueError("no task value")
        return self.raw


def test_margin_is_derived_from_client_budget_and_observed_latency_and_gate_is_unchanged():
    assert n14.CLIENT_WORST_CASE_SECONDS == 750
    assert n14.DISPATCH_MARGIN_SECONDS == 750 + 72 == 822
    assert n14.BACKEND_MAX_SOURCE_AGE_SECONDS == 7200 and LIMIT == 6378
    backend = (ROOT / "app" / "services" / "batch_scoring.py").read_text(encoding="utf-8")
    assert "PERSISTENCE_MAX_SOURCE_AGE_SECONDS = 7200" in backend


@pytest.mark.parametrize(
    ("age", "outcome"),
    [(0, "admitted"), (1377, "admitted"), (LIMIT - 1, "admitted"), (LIMIT, "admitted"),
     (LIMIT + 1, "skipped_stale_source"), (7200, "skipped_stale_source"),
     (7443, "skipped_stale_source"), (86400 * 3, "skipped_stale_source")],
)
def test_boundaries_are_computed_at_dispatch_time(age, outcome):
    decision = n14.evaluate_source(contract(prepared_at_epoch=FEED), FEED + age)
    assert decision["outcome"] == outcome and decision["source_age_seconds"] == age
    assert decision["admission_max_source_age_seconds"] == LIMIT


def test_age_uses_dispatch_clock_not_the_preparation_age_of_task_08():
    # Task 08 saw 465 s at preparation; 3 h later the same snapshot must be skipped.
    raw = contract(prepared_at_epoch=FEED + 465)
    assert n14.evaluate_source(raw, FEED + 465)["outcome"] == "admitted"
    assert n14.evaluate_source(raw, FEED + 465 + 3 * 3600)["outcome"] == "skipped_stale_source"


@pytest.mark.parametrize("raw", [None, "", "   "])
def test_missing_metadata_is_an_error_not_a_skip(raw):
    with pytest.raises(n14.SourceAdmissionError) as error:
        n14.evaluate_source(raw, FEED + 10)
    assert str(error.value) == "missing_source_metadata"


@pytest.mark.parametrize(
    "raw",
    [
        "not json", "[]", json.dumps({"selected_feed_timestamp": FEED}),
        contract(schema_version=2), contract(schema_version=True), contract(extra_field=1),
        contract(selected_feed_timestamp=None), contract(selected_feed_timestamp="1796694588"),
        contract(selected_feed_timestamp=1796694588.5), contract(selected_feed_timestamp=True),
        contract(selected_feed_timestamp=-1), contract(selected_feed_timestamp=1000),
        contract(scoring_batch_id=""), contract(scoring_batch_id="x"),
        contract(scoring_batch_id=BATCH.upper()), contract(scoring_batch_id=None),
        contract(rows=0), contract(rows=-5), contract(source_silver_version=None),
        contract(output_table_version="91"), contract(prepared_at_epoch=FEED - 1),
    ],
)
def test_invalid_or_incoherent_metadata_is_an_error(raw):
    with pytest.raises(n14.SourceAdmissionError) as error:
        n14.evaluate_source(raw, FEED + 10)
    assert str(error.value) == "invalid_source_metadata"


@pytest.mark.parametrize(
    ("prepared", "now"),
    [(FEED + 100, FEED + 99), (FEED, FEED - 1)],
    ids=["prepared_after_now", "feed_after_now"],
)
def test_future_timestamps_are_an_error_with_zero_tolerance(prepared, now):
    with pytest.raises(n14.SourceAdmissionError) as error:
        n14.evaluate_source(contract(prepared_at_epoch=prepared), now)
    assert str(error.value) == "future_source_timestamp"


def test_fresh_source_dispatches_exactly_once_after_reading_this_runs_task_value():
    utils, dispatcher = FakeUtils(contract()), Mock(return_value={"status": 204})
    result = n14.run(utils, clock=lambda: FEED + 1377, dispatcher=dispatcher)
    dispatcher.assert_called_once_with(TOKEN, "299754792457807")
    assert result["outcome"] == "dispatched" and result["source_age_seconds"] == 1377
    expected = {"taskKey": "scoring_input_08", "key": "persist_source_v1"}
    assert utils.calls[0] == ("task_value", expected)
    assert utils.calls[1] == "secret"


def test_stale_source_is_skipped_without_reading_the_token_or_dispatching():
    utils, dispatcher = FakeUtils(contract()), Mock()
    result = n14.run(utils, clock=lambda: FEED + 7443, dispatcher=dispatcher)
    assert result["outcome"] == "skipped_stale_source" and result["source_age_seconds"] == 7443
    dispatcher.assert_not_called()
    assert "secret" not in utils.calls


def test_source_turning_stale_between_admission_and_post_is_skipped():
    times = iter([FEED + LIMIT, FEED + LIMIT + 1])
    utils, dispatcher = FakeUtils(contract()), Mock()
    result = n14.run(utils, clock=lambda: next(times), dispatcher=dispatcher)
    assert result["outcome"] == "skipped_stale_source"
    dispatcher.assert_not_called()


@pytest.mark.parametrize(
    ("utils", "code"),
    [
        (FakeUtils(missing=True), "missing_source_metadata"),
        (FakeUtils(None), "missing_source_metadata"),
        (FakeUtils("garbage"), "invalid_source_metadata"),
        (FakeUtils(contract(prepared_at_epoch=FEED + 10**9)), "future_source_timestamp"),
        (FakeUtils(contract(), run_id="../x"), "invalid_source_run_id"),
    ],
)
def test_metadata_errors_never_read_the_token_or_dispatch(utils, code):
    dispatcher = Mock()
    with pytest.raises(n14.DispatchError) as error:
        n14.run(utils, clock=lambda: FEED + 60, dispatcher=dispatcher)
    assert str(error.value) == code
    dispatcher.assert_not_called()
    assert "secret" not in utils.calls


def test_task_value_is_read_without_any_default_fallback():
    text = NOTEBOOK.read_text(encoding="utf-8")
    assert "taskValues.get(taskKey=SOURCE_TASK_KEY, key=SOURCE_VALUE_KEY)" in text
    assert "default=" not in text and "debugValue" not in text


def test_outcomes_are_distinct_and_published_for_counting():
    text = NOTEBOOK.read_text(encoding="utf-8")
    for outcome in ('"dispatched"', '"skipped_stale_source"', '"failed"'):
        assert outcome in text
    assert "taskValues.set(key=OUTCOME_VALUE_KEY" in text and "notebook.exit(" in text


# --- A2: precision and clock ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("age", "outcome"),
    [(6378.0, "admitted"), (6377.999, "admitted"), (6378.1, "skipped_stale_source"),
     (6378.9, "skipped_stale_source"), (6378.000001, "skipped_stale_source")],
)
def test_fractional_age_is_compared_before_rounding(age, outcome):
    decision = n14.evaluate_source(contract(prepared_at_epoch=FEED), FEED + age)
    assert decision["outcome"] == outcome


@pytest.mark.parametrize("now", [float("nan"), float("inf"), float("-inf"), True, None, "1"])
def test_non_finite_or_non_numeric_clock_never_admits(now):
    with pytest.raises(n14.SourceAdmissionError) as error:
        n14.evaluate_source(contract(), now)
    assert str(error.value) == "invalid_clock"


@pytest.mark.parametrize("now", [float("nan"), float("inf")])
def test_non_finite_clock_in_run_never_reads_token_or_dispatches(now):
    utils, dispatcher = FakeUtils(contract()), Mock()
    with pytest.raises(n14.SourceAdmissionError):
        n14.run(utils, clock=lambda: now, dispatcher=dispatcher)
    dispatcher.assert_not_called()
    assert "secret" not in utils.calls


# --- A3: observability of every path ----------------------------------------------------------


def test_secret_read_failure_is_a_fixed_category_without_leaking_details():
    utils, dispatcher = FakeUtils(contract()), Mock()
    utils.secrets.get.side_effect = RuntimeError(f"scope rmi_github {TOKEN}")
    with pytest.raises(n14.DispatchError) as error:
        n14.run(utils, clock=lambda: FEED + 1000, dispatcher=dispatcher)
    assert str(error.value) == "secret_read_error" and error.value.__cause__ is None
    dispatcher.assert_not_called()


def run_main(utils, now, dispatcher):
    lines = []
    utils.jobs.taskValues.set = Mock()
    try:
        result = n14.main(utils, clock=lambda: now, dispatcher=dispatcher, out=lines.append)
        error = None
    except n14.DispatchError as exc:
        result, error = None, exc
    published = [c.kwargs for c in utils.jobs.taskValues.set.call_args_list]
    return result, error, [json.loads(x) for x in lines], published


def test_main_success_prints_and_publishes_dispatched_as_http_204():
    utils = FakeUtils(contract())
    dispatcher = Mock(return_value={"status": 204})
    result, error, lines, published = run_main(utils, FEED + 1000, dispatcher)
    assert error is None and result["outcome"] == "dispatched" and result["status"] == 204
    assert lines == [result]
    expected = json.dumps(result, sort_keys=True)
    assert published == [{"key": "persist_dispatch_outcome", "value": expected}]


def test_main_skip_prints_and_publishes_skip():
    utils, dispatcher = FakeUtils(contract()), Mock()
    result, error, lines, published = run_main(utils, FEED + 7443, dispatcher)
    assert error is None and lines[0]["outcome"] == "skipped_stale_source"
    assert json.loads(published[0]["value"])["outcome"] == "skipped_stale_source"
    dispatcher.assert_not_called()


@pytest.mark.parametrize(
    ("utils", "dispatcher", "code"),
    [
        (FakeUtils(missing=True), Mock(), "missing_source_metadata"),
        (FakeUtils("garbage"), Mock(), "invalid_source_metadata"),
        (FakeUtils(contract()), Mock(side_effect=n14.DispatchError("github_http_403")),
         "github_http_403"),
        (FakeUtils(contract()), Mock(side_effect=ValueError(f"leak {TOKEN}")),
         "internal_error:ValueError"),
    ],
)
def test_main_failure_prints_publishes_and_raises_the_same_fixed_category(utils, dispatcher, code):
    result, error, lines, published = run_main(utils, FEED + 1000, dispatcher)
    assert result is None and str(error) == code
    assert lines == [{"outcome": "failed", "error": code}]
    assert json.loads(published[0]["value"]) == {"outcome": "failed", "error": code}
    assert TOKEN not in json.dumps(lines) and TOKEN not in str(error)


def test_secret_failure_is_observable_through_main():
    utils = FakeUtils(contract())
    utils.secrets.get.side_effect = PermissionError("denied SECRET")
    _, error, lines, _ = run_main(utils, FEED + 1000, Mock())
    assert str(error) == "secret_read_error" and lines[0]["error"] == "secret_read_error"


def test_outcome_publication_failure_never_masks_the_original_error():
    utils, lines = FakeUtils(missing=True), []
    utils.jobs.taskValues.set = Mock(side_effect=RuntimeError("task values down"))
    with pytest.raises(n14.SourceAdmissionError) as error:
        n14.main(utils, clock=lambda: FEED, dispatcher=Mock(), out=lines.append)
    assert str(error.value) == "missing_source_metadata"
    assert json.loads(lines[0]) == {"outcome": "failed", "error": "missing_source_metadata"}
    assert json.loads(lines[1]) == {"outcome_task_value_published": False}


def test_outcome_publication_failure_keeps_a_successful_dispatch_successful():
    utils, lines = FakeUtils(contract()), []
    utils.jobs.taskValues.set = Mock(side_effect=RuntimeError("down"))
    dispatcher = Mock(return_value={"status": 204})
    result = n14.main(utils, clock=lambda: FEED + 1000, dispatcher=dispatcher, out=lines.append)
    assert result["outcome"] == "dispatched"


# --- Unpublished marker from task 08 (retry/repair protection) ---------------------------------

MARKER = json.dumps({"status": "unpublished"})


def test_unpublished_marker_is_recognised_explicitly():
    with pytest.raises(n14.SourceAdmissionError) as error:
        n14.evaluate_source(MARKER, FEED + 1000)
    assert str(error.value) == "unpublished_source_metadata"


@pytest.mark.parametrize(
    "raw", [json.dumps({"status": "unpublished", "x": 1}), json.dumps({"status": "published"})]
)
def test_marker_lookalikes_are_invalid_not_unpublished(raw):
    with pytest.raises(n14.SourceAdmissionError) as error:
        n14.evaluate_source(raw, FEED + 1000)
    assert str(error.value) == "invalid_source_metadata"


def test_marker_fails_without_reading_the_token_or_dispatching():
    utils, dispatcher = FakeUtils(MARKER), Mock()
    _, error, lines, published = run_main(utils, FEED + 1000, dispatcher)
    assert str(error) == "unpublished_source_metadata"
    assert lines == [{"outcome": "failed", "error": "unpublished_source_metadata"}]
    assert json.loads(published[0]["value"])["error"] == "unpublished_source_metadata"
    dispatcher.assert_not_called()
    assert "secret" not in utils.calls


def test_published_contract_still_dispatches_normally():
    utils, dispatcher = FakeUtils(contract()), Mock(return_value={"status": 204})
    result, error, _, _ = run_main(utils, FEED + 1000, dispatcher)
    assert error is None and result["outcome"] == "dispatched"
    dispatcher.assert_called_once()
