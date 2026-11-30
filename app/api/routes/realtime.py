"""Anonymous read-only GTFS-Realtime vehicle positions (informational, on-demand)."""

import re

from fastapi import APIRouter, HTTPException, Request

from app.contracts.realtime import RealtimeStatus, RealtimeVehicles
from app.services.realtime_vehicles import RealtimeDisabled, RealtimeUnavailable

router = APIRouter(prefix="/public/realtime", tags=["Public GTFS-Realtime"])
ROUTE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")


@router.get("/vehicles", response_model=RealtimeVehicles)
async def vehicles(request: Request):
    params = request.query_params
    if set(params) - {"route_id"} or len(params.getlist("route_id")) > 1:
        raise HTTPException(422, "Only a single route_id query parameter is supported")
    route = params.get("route_id")
    if route is not None and not ROUTE.match(route):
        raise HTTPException(422, "Realtime query schema is invalid")
    try:
        return await request.app.state.realtime.vehicles(route)
    except RealtimeDisabled:
        raise HTTPException(503, "Realtime vehicle layer is disabled") from None
    except RealtimeUnavailable:
        raise HTTPException(503, "Realtime vehicle positions temporarily unavailable") from None


@router.get("/status", response_model=RealtimeStatus)
async def realtime_status(request: Request):
    if request.query_params:
        raise HTTPException(422, "Query parameters are not supported")
    return request.app.state.realtime.status()
