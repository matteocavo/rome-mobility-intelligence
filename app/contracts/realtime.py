"""Public GTFS-Realtime Vehicle Positions contracts: informational, bounded, strict."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

ATTRIBUTION = "Roma Servizi per la Mobilità"
DISCLAIMER = (
    "Posizioni dei veicoli a titolo informativo e di supporto al viaggio: "
    "possono essere incomplete o in ritardo. Non sono previsioni del modello ML."
)
Freshness = Literal["fresh", "stale"]


class RealtimeVehicle(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(max_length=64)
    route_id: str | None = Field(default=None, max_length=32)
    trip_id: str | None = Field(default=None, max_length=64)
    direction_id: int | None = Field(default=None, ge=0, le=1)
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    bearing: float | None = Field(default=None, ge=0, le=360)
    speed_mps: float | None = Field(default=None, ge=0, le=100)
    stop_id: str | None = Field(default=None, max_length=32)
    timestamp: datetime | None = None


class RealtimeVehicles(BaseModel):
    model_config = ConfigDict(extra="forbid")
    state: Freshness
    stale: bool
    fetched_at: datetime
    feed_timestamp: datetime | None
    age_seconds: int = Field(ge=0)
    total_vehicles: int = Field(ge=0)
    returned_vehicles: int = Field(ge=0)
    route_ids: list[str] = Field(max_length=1000)
    vehicles: list[RealtimeVehicle] = Field(max_length=5000)
    attribution: str = ATTRIBUTION
    disclaimer: str = DISCLAIMER
    source_kind: Literal["gtfs-realtime-vehicle-positions"] = "gtfs-realtime-vehicle-positions"


class RealtimeStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")
    state: Literal["disabled", "idle", "fresh", "stale", "unavailable"]
    enabled: bool
    ttl_seconds: int
    last_success_at: datetime | None
    feed_timestamp: datetime | None
    age_seconds: int | None
    vehicle_count: int
    consecutive_failures: int
    retry_in_seconds: int
    attribution: str = ATTRIBUTION
    disclaimer: str = DISCLAIMER
