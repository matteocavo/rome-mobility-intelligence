"""Closed contract of the persisted retained snapshot: only fields already served publicly."""

from datetime import datetime
from typing import Literal

from pydantic import Field

from app.contracts.inference import ClosedSchema
from app.contracts.public import PredictionAggregate, PublicPrediction
from app.services.public_summary import NetworkSummary

PAYLOAD_VERSION = 1
MAX_ROWS = 20
MAX_PAYLOAD_BYTES = 262144


class RetainedBuild(ClosedSchema):
    """Identity of the single build that produced summary, rows and aggregate."""

    source_watermark: datetime
    population_generated_at: datetime
    model_version: str = Field(min_length=1, max_length=64)
    feature_contract_hash: str = Field(min_length=1, max_length=64)
    threshold: float = Field(gt=0, lt=1)


class RetainedSnapshotPayload(ClosedSchema):
    payload_version: Literal[1]
    build: RetainedBuild
    summary: NetworkSummary
    rows: list[PublicPrediction] = Field(max_length=MAX_ROWS)
    network_aggregate: PredictionAggregate
