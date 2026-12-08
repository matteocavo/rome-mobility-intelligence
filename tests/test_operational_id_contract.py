"""Operational ID contract parity between GET current and POST Persist (#94)."""

from datetime import datetime, timezone
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from app.contracts.history import HistoryRecord, PredictionRecord
from tests.test_history_api import history_api as history_api
from tests.test_inference_api import api as api

OPTIONAL_IDS = ("route_id", "vehicle_id", "target_next_stop_id")
REQUIRED_IDS = ("entity_id", "trip_id", "stop_id")
DIGEST = "a" * 64


def record(**overrides):
    values = dict(
        source_feed_timestamp=1,
        prediction_generated_at=datetime(2026, 12, 8, tzinfo=timezone.utc),
        entity_id="entity",
        route_id="route",
        trip_id="trip",
        vehicle_id="vehicle",
        stop_id="stop",
        stop_sequence=1,
        target_next_stop_id="next-stop",
        major_delay_probability=0.2,
        predicted_major_delay=False,
        model_version=DIGEST,
        feature_contract_hash=DIGEST,
        threshold=0.5,
    )
    return PredictionRecord(**{**values, **overrides})


@pytest.mark.parametrize("field", OPTIONAL_IDS)
@pytest.mark.parametrize("value,expected", [("", None), (None, None), ("valid-id", "valid-id")])
def test_record_optional_ids_empty_maps_to_none(field, value, expected):
    assert getattr(record(**{field: value}), field) == expected


@pytest.mark.parametrize("field", OPTIONAL_IDS)
@pytest.mark.parametrize("value", ["x" * 513, 0])
def test_record_optional_ids_other_invalid_values_still_rejected(field, value):
    with pytest.raises(ValidationError):
        record(**{field: value})


@pytest.mark.parametrize("field", REQUIRED_IDS)
@pytest.mark.parametrize("value", ["", None])
def test_record_required_ids_fail_closed(field, value):
    with pytest.raises(ValidationError):
        record(**{field: value})


def with_ids(api, **values):
    source = api.app.state.current_repository.latest.return_value
    for name, value in values.items():
        source[name] = value
    return source


@pytest.mark.parametrize("field", OPTIONAL_IDS)
@pytest.mark.parametrize("value,expected", [("", None), (None, None), ("valid-id", "valid-id")])
def test_get_post_parity_with_optional_ids(history_api, field, value, expected):
    api, database = history_api
    with_ids(api, vehicle_id="vehicle", target_next_stop_id="next-stop")
    with_ids(api, **{field: value})
    assert api.get("/predictions/current?limit=2").status_code == 200
    response = api.post("/predictions/current/persist?limit=2")
    assert response.status_code == 200
    assert response.json()["rows_inserted"] == 2
    assert [row[field] for row in database.rows.values()] == [expected, expected]


def test_empty_optional_ids_persist_idempotently(history_api):
    api, database = history_api
    with_ids(api, **{name: "" for name in OPTIONAL_IDS})
    first = api.post("/predictions/current/persist?limit=2")
    second = api.post("/predictions/current/persist?limit=2")
    assert first.status_code == second.status_code == 200
    assert second.json()["rows_inserted"] == 0 and second.json()["rows_existing"] == 2
    assert len(database.rows) == 2


def test_history_returns_normalized_optional_ids_as_null(history_api):
    api, database = history_api
    with_ids(api, **{name: "" for name in OPTIONAL_IDS})
    assert api.post("/predictions/current/persist?limit=2").status_code == 200
    # FakeDatabase simulates writes only: serve the stored rows as the repository would.
    now = datetime.now(timezone.utc)
    repo = Mock()
    repo.history.return_value = [
        HistoryRecord(**row, id=i, created_at=now)
        for i, row in enumerate(database.rows.values(), 1)
    ]
    api.app.state.history_repository = repo
    response = api.get("/predictions/history")
    assert response.status_code == 200
    predictions = response.json()["predictions"]
    assert len(predictions) == 2
    for prediction in predictions:
        assert all(prediction[name] is None for name in OPTIONAL_IDS)
        assert all(prediction[name] for name in ("entity_id", "trip_id", "stop_id"))


@pytest.mark.parametrize("field", REQUIRED_IDS)
@pytest.mark.parametrize("value", ["", None])
def test_post_rejects_invalid_required_ids_without_write(history_api, field, value):
    api, database = history_api
    with_ids(api, **{field: value})
    response = api.post("/predictions/current/persist?limit=2")
    assert response.status_code == 422
    assert response.json()["detail"]["error_code"] == "scoring_contract_invalid"
    assert database.rows == {}


def test_one_invalid_required_id_rejects_whole_batch(history_api):
    api, database = history_api
    source = api.app.state.current_repository.latest.return_value
    source.loc[source.index[1], "trip_id"] = ""
    assert api.post("/predictions/current/persist?limit=2").status_code == 422
    assert database.rows == {}


def test_feature_vector_unchanged_by_id_normalization(history_api):
    api, _ = history_api
    with_ids(api, **{name: "" for name in OPTIONAL_IDS})
    model = api.app.state.model
    seen = []
    original = model.predict_batch

    def spy(rows):
        seen.extend(dict(row) for row in rows)
        return original(rows)

    model.predict_batch = spy
    try:
        assert api.post("/predictions/current/persist?limit=2").status_code == 200
    finally:
        model.predict_batch = original
    # route_id is a categorical model feature: the model still receives the source value.
    assert [row["route_id"] for row in seen] == ["", ""]
