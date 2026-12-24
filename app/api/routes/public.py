"""Anonymous read-only boundary: complete current population and paginated history."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import ValidationError

from app.contracts.public import (
    AggregateQuery,
    PageQuery,
    PredictionAggregate,
    PredictionPage,
    RouteCatalog,
    RouteGeometry,
    RouteMapQuery,
)
from app.data.databricks_client import QueryTimeoutError
from app.persistence.database import DatabaseTimeout
from app.services.public_summary import NetworkSummary

router = APIRouter(prefix="/public", tags=["Public persisted data"])


# `cache=only` marks an automatic client re-read on the current-population routes:
# served from memory or the retained snapshot, never a new refresh. It is outside the
# filter/page schema, so retained-snapshot and pagination rules are unchanged. Older
# backends reject it with 422, which the client treats as final (fail-safe).
CACHE_ONLY = "cache"


# `cache=prefer` marks the first browser read of a visit: a valid retained snapshot is
# returned at once (declared as `snapshot_state=retained`), otherwise it is a normal read.
# Older backends reject it with 422; the client then repeats the read without it.
def _cache_mode(request: Request) -> str | None:
    values = request.query_params.getlist(CACHE_ONLY)
    if not values:
        return None
    if values not in (["only"], ["prefer"]):
        raise HTTPException(422, "Public query schema is invalid")
    return values[0]


def _cache_only(request: Request) -> bool:
    return _cache_mode(request) == "only"


def _prefer(request: Request) -> bool:
    return _cache_mode(request) == "prefer"


def _validated(request: Request, schema, *, cache_param=False):
    if any(len(request.query_params.getlist(k)) != 1 for k in request.query_params):
        raise HTTPException(422, "Duplicate query parameters are not supported")
    params = dict(request.query_params)
    if cache_param:
        _cache_mode(request)
        params.pop(CACHE_ONLY, None)
    try:
        return schema.model_validate(params)
    except ValidationError:
        raise HTTPException(422, "Public query schema is invalid") from None


def parameters(request: Request) -> PageQuery:
    return _validated(request, PageQuery)


def current_parameters(request: Request) -> PageQuery:
    return _validated(request, PageQuery, cache_param=True)


def aggregate_parameters(request: Request) -> AggregateQuery:
    return _validated(request, AggregateQuery)


def current_aggregate_parameters(request: Request) -> AggregateQuery:
    return _validated(request, AggregateQuery, cache_param=True)


def no_parameters(request: Request):
    if request.query_params:
        raise HTTPException(422, "Query parameters are not supported")


def network_parameters(request: Request) -> str | None:
    if any(key != CACHE_ONLY for key in request.query_params):
        raise HTTPException(422, "Query parameters are not supported")
    return _cache_mode(request)


RETRY_AFTER_MAX_SECONDS = 150


def _retry_headers(service):
    """Retry-After only from the current-population service's own state.

    Anything other than a whole number of seconds within bounds is dropped, so a
    missing or malformed value never reaches the browser.
    """
    probe = getattr(service, "retry_after", None)
    try:
        value = probe() if callable(probe) else None
    except Exception:
        return None
    if type(value) is not int or not 1 <= value <= RETRY_AFTER_MAX_SECONDS:
        return None
    return {"Retry-After": str(value)}


def network_read(request, mode=None):
    service = None
    try:
        service = request.app.state.public_population
        if mode == "only":
            return service.summary(True)
        if mode == "prefer":
            return service.summary(prefer=True)
        return service.summary()
    except QueryTimeoutError:
        raise HTTPException(
            504, "Current scoring summary timeout", headers=_retry_headers(service)
        ) from None
    except Exception:
        raise HTTPException(
            503,
            "Current scoring summary temporarily unavailable",
            headers=_retry_headers(service),
        ) from None


@router.get("/status", response_model=NetworkSummary, dependencies=[Depends(no_parameters)])
def status(request: Request):
    return network_read(request)


@router.get("/summary", response_model=NetworkSummary)
def summary(request: Request, mode: Annotated[str | None, Depends(network_parameters)]):
    return network_read(request, mode)


@router.get("/predictions/current", response_model=PredictionPage)
def current(request: Request, query: Annotated[PageQuery, Depends(current_parameters)]):
    return page_read(
        request, "current", query, cache_only=_cache_only(request), prefer=_prefer(request)
    )


@router.get("/predictions/history", response_model=PredictionPage)
def history(request: Request, query: Annotated[PageQuery, Depends(parameters)]):
    return page_read(request, "history", query)


@router.get("/predictions/current/aggregate", response_model=PredictionAggregate)
def current_aggregate(
    request: Request, query: Annotated[AggregateQuery, Depends(current_aggregate_parameters)]
):
    return page_read(
        request,
        "current",
        query,
        "aggregate",
        cache_only=_cache_only(request),
        prefer=_prefer(request),
    )


@router.get("/predictions/history/aggregate", response_model=PredictionAggregate)
def history_aggregate(
    request: Request, query: Annotated[AggregateQuery, Depends(aggregate_parameters)]
):
    return page_read(request, "history", query, "aggregate")


def page_read(request, kind, query, operation="page", cache_only=False, prefer=False):
    service = None

    def retry():
        # History keeps its own short read slot and client-side pause: no Retry-After.
        return _retry_headers(service) if kind == "current" else None

    try:
        service = (
            request.app.state.public_population
            if kind == "current"
            else request.app.state.public_history
        )
        method = getattr(service, operation)
        if cache_only:
            return method(query, cache_only=True)
        if prefer:
            return method(query, prefer=True)
        return method(query)
    except (DatabaseTimeout, QueryTimeoutError):
        raise HTTPException(504, "Public data query timeout", headers=retry()) from None
    except ValueError:
        raise HTTPException(422, "Public query or source contract is invalid") from None
    except Exception:
        raise HTTPException(503, "Public data temporarily unavailable", headers=retry()) from None


@router.get("/routes", response_model=RouteCatalog, dependencies=[Depends(no_parameters)])
def routes(request: Request):
    return request.app.state.public_history.geography.catalog


@router.get("/route-map", response_model=RouteGeometry)
def route_map(request: Request):
    if any(len(request.query_params.getlist(key)) != 1 for key in request.query_params):
        raise HTTPException(422, "Duplicate query parameters are not supported")
    try:
        query = RouteMapQuery.model_validate(dict(request.query_params))
    except ValidationError:
        raise HTTPException(422, "Public map query schema is invalid") from None
    try:
        return request.app.state.public_history.geography.route_map(query.route, query.trip)
    except Exception:
        raise HTTPException(503, "Static GTFS map temporarily unavailable") from None
