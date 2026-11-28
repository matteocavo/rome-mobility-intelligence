"""Explicit browser allowlist. No model artifacts, lineage IDs or raw feature vectors."""

from datetime import datetime
from math import ceil
from typing import Literal

from pydantic import Field, field_validator, model_validator

from app.contracts.inference import ClosedSchema


class PublicPrediction(ClosedSchema):
    trip_id: str | None = Field(default=None, max_length=512)
    vehicle_id: str | None = Field(default=None, max_length=512)
    route_type: int | None = None
    route_short_name: str | None = None
    stop_name: str | None = None
    stop_lat: float | None = Field(default=None, ge=-90, le=90)
    stop_lon: float | None = Field(default=None, ge=-180, le=180)
    vehicle_lat: float | None = None
    vehicle_lon: float | None = None
    observation_id: str
    route_id: str | None = Field(default=None, max_length=512)
    stop_id: str = Field(min_length=1, max_length=512)
    stop_sequence: int = Field(ge=0)
    target_next_stop_id: str | None = Field(default=None, max_length=512)
    observed_current_delay_seconds: float | None = None
    major_delay_probability: float = Field(ge=0, le=1)
    predicted_major_delay: bool
    threshold: float = Field(gt=0, lt=1)
    source_watermark: datetime
    prediction_generated_at: datetime


class FilterQuery(ClosedSchema):
    """Filters shared by paged reads and server-side aggregates."""

    route: str | None = Field(default=None, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")
    stop: str | None = Field(default=None, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")
    query: str = Field(default="", max_length=100, pattern=r"^[^\x00-\x1f\x7f]*$")
    mode: Literal["all", "bus", "tram"] = "all"
    risk_class: Literal["all", "major", "moderate", "regular"] = "all"
    from_at: datetime | None = Field(default=None, alias="from")
    to_at: datetime | None = Field(default=None, alias="to")

    @model_validator(mode="after")
    def validate_range(self):
        for value in (self.from_at, self.to_at):
            if value is not None and value.utcoffset() is None:
                raise ValueError("Timezone required")
        if self.from_at and self.to_at and self.from_at > self.to_at:
            raise ValueError("Invalid time range")
        return self


class AggregateQuery(FilterQuery):
    pass


class PageQuery(FilterQuery):
    page: int = Field(default=1, ge=1, le=100000)
    page_size: Literal[10, 20, 50] = 20
    sort: Literal["risk_desc", "delay_desc", "route_asc", "time_desc"] = "risk_desc"

    @field_validator("page_size", mode="before")
    @classmethod
    def parse_page_size(cls, value):
        return int(value) if isinstance(value, str) and value.isdecimal() else value


class ProbabilityBin(ClosedSchema):
    lower: float = Field(ge=0, le=1)
    upper: float = Field(ge=0, le=1)
    count: int = Field(ge=0)
    percentage: float = Field(ge=0, le=100)


class HourlyBucket(ClosedSchema):
    hour: datetime
    count: int = Field(ge=0)
    major_count: int = Field(ge=0)


class PredictionAggregate(ClosedSchema):
    """Aggregates over the full filtered population, never over a visible page."""

    snapshot_state: Literal["available", "retained"] = "available"

    coverage: Literal["current_scoring_population", "persisted_prediction_history"]
    total: int = Field(ge=0)
    major_count: int = Field(ge=0)
    observed_delay_count: int | None = Field(default=None, ge=0)
    average_probability: float | None = Field(default=None, ge=0, le=1)
    max_observed_delay_seconds: float | None = None
    probability_bins: list[ProbabilityBin] = Field(default_factory=list, max_length=10)
    hourly: list[HourlyBucket] = Field(default_factory=list, max_length=72)
    source_watermark: datetime | None = None
    query_generated_at: datetime


BIN_EDGES = [i / 10 for i in range(1, 10)]


def probability_bins(counts):
    total = sum(counts)
    return [
        ProbabilityBin(
            lower=i / 10,
            upper=(i + 1) / 10,
            count=count,
            percentage=round(100 * count / total, 2) if total else 0.0,
        )
        for i, count in enumerate(counts)
    ]


class PredictionPage(ClosedSchema):
    population_summary: dict | None = None
    snapshot_state: Literal["available", "retained"] = "available"
    coverage: Literal["current_scoring_population", "persisted_prediction_history"]
    total: int = Field(ge=0)
    page: int = Field(ge=1)
    page_size: Literal[10, 20, 50]
    total_pages: int = Field(ge=1)
    source_watermark: datetime | None
    source_age_seconds: float | None
    query_generated_at: datetime
    items: list[PublicPrediction]
    population_generated_at: datetime | None = None
    source_route_count: int | None = Field(default=None, ge=0)


def page_response(
    query, *, total, items, coverage, watermark, now, generated=None, source_route_count=None
):
    return PredictionPage(
        coverage=coverage,
        total=total,
        page=query.page,
        page_size=query.page_size,
        total_pages=max(1, ceil(total / query.page_size)),
        source_watermark=watermark,
        source_age_seconds=(now - watermark).total_seconds() if watermark else None,
        query_generated_at=now,
        items=items,
        population_generated_at=generated,
        source_route_count=source_route_count,
    )


class CatalogRoute(ClosedSchema):
    route_id: str
    route_short_name: str
    route_long_name: str
    route_type: int


class RouteCatalog(ClosedSchema):
    source: str
    sha256: str
    total: int
    items: list[CatalogRoute]


class RouteMapQuery(ClosedSchema):
    route: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")
    trip: str = Field(min_length=1, max_length=512, pattern=r"^[^\x00-\x1f\x7f]*$")


class RouteGeometry(ClosedSchema):
    source: Literal["verified_static_gtfs"] = "verified_static_gtfs"
    route_id: str
    trip_id: str
    shape_id: str | None = None
    coordinates: list[tuple[float, float]] = Field(default_factory=list, max_length=5000)
    available: bool
