"""Manual/internal persistence trigger and bounded, read-only application history."""

import logging
import time
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import ValidationError

from app.api.routes.inference import ERRORS, CurrentQuery, current_query, operational_model
from app.contracts.history import HistoryQuery, HistoryResponse, PersistSummary
from app.data.databricks_client import (
    DataAccessError,
    DataQuotaExhaustedError,
    QueryTimeoutError,
)
from app.persistence.database import DatabaseTimeout, DatabaseUnavailable
from app.services.batch_scoring import BatchScoringService, PersistenceFreshnessError
from app.services.current_scoring import CurrentScoringService
from app.services.model_service import ModelService

router = APIRouter()
logger = logging.getLogger(__name__)


def persist_error(status, code, message, **extra):
    """Fixed, allowlisted error_code + fixed message; never exception text."""
    return HTTPException(status, {"error_code": code, "message": message, **extra})


async def persistence_enabled(request: Request):
    if not request.app.state.settings.enable_prediction_persistence:
        raise persist_error(503, "persistence_disabled", "Prediction persistence is disabled")
    if not request.app.state.database.configured:
        raise persist_error(
            503, "database_not_configured", "Application database is not configured"
        )
    async for chunk in request.stream():
        if chunk:
            raise HTTPException(422, "Only a bounded limit query parameter is accepted")


@router.post(
    "/predictions/current/persist",
    response_model=PersistSummary,
    responses=ERRORS,
    dependencies=[Depends(persistence_enabled)],
    description="Manual/local/internal trigger. Disabled by default; not Internet-ready.",
    openapi_extra={
        "parameters": [
            {
                "name": "limit",
                "in": "query",
                "required": False,
                "schema": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
            }
        ]
    },
)
def persist_current(
    request: Request,
    query: Annotated[CurrentQuery, Depends(current_query)],
    model: Annotated[ModelService, Depends(operational_model)],
):
    service = BatchScoringService(
        CurrentScoringService(request.app.state.current_repository, model),
        request.app.state.history_repository,
        request.app.state.settings,
    )
    try:
        return service.run(query.limit)
    except DatabaseTimeout:
        logger.warning("persistence_query_timeout error_code=%s", "neon_timeout")
        raise persist_error(
            504, "neon_timeout", "Prediction persistence query timeout"
        ) from None
    except QueryTimeoutError:
        logger.warning(
            "persistence_query_timeout error_code=%s", "databricks_query_timeout"
        )
        raise persist_error(
            504, "databricks_query_timeout", "Prediction persistence query timeout"
        ) from None
    except DataQuotaExhaustedError:
        logger.warning(
            "persistence_quota_exhausted error_code=%s", DataQuotaExhaustedError.error_code
        )
        raise HTTPException(
            503,
            {"error_code": DataQuotaExhaustedError.error_code,
             "message": DataQuotaExhaustedError.public_message},
        ) from None
    except DatabaseUnavailable:
        logger.warning("persistence_unavailable error_code=%s", "neon_unavailable")
        raise persist_error(
            503, "neon_unavailable", "Prediction persistence temporarily unavailable"
        ) from None
    except DataAccessError:
        logger.warning("persistence_unavailable error_code=%s", "databricks_unavailable")
        raise persist_error(
            503, "databricks_unavailable", "Prediction persistence temporarily unavailable"
        ) from None
    except PersistenceFreshnessError as error:
        logger.warning(
            "persistence_source_age_rejected error_code=%s", f"source_snapshot_{error.reason}"
        )
        extra = {"age_bucket": error.age_bucket} if error.age_bucket else {}
        raise persist_error(
            422,
            f"source_snapshot_{error.reason}",
            "Source snapshot must be between 0 and 7200 seconds old",
            **extra,
        ) from None
    except (ValueError, TypeError, KeyError):
        logger.warning(
            "persistence_contract_rejected error_code=%s", "scoring_contract_invalid"
        )
        raise persist_error(
            422, "scoring_contract_invalid", "Current scoring contract is invalid"
        ) from None
    except Exception:
        logger.error("persistence_unavailable error_code=%s", "internal_error")
        raise persist_error(
            503, "internal_error", "Prediction persistence temporarily unavailable"
        ) from None


RETAINED_OUTCOMES = frozenset(
    {
        "written",
        "monotonic_conflict",
        "skipped_not_newer",
        "skipped_busy",
        "busy",
        "not_built",
        "no_data",
        "not_saved",
        "disabled",
        "unavailable",
        "failed",
        "rejected_future",
        "rejected_size",
        "rejected_contract",
    }
)


async def no_body_or_query(request: Request):
    if request.query_params:
        raise HTTPException(422, "Query parameters are not supported")
    async for chunk in request.stream():
        if chunk:
            raise HTTPException(422, "Request body is not supported")


@router.post(
    "/predictions/current/retained-snapshot",
    dependencies=[Depends(no_body_or_query)],
    description=(
        "Internal trigger, called once after a successful Persist cycle: rebuilds the "
        "current population from the latest feed and stores the retained snapshot. "
        "Returns only a fixed outcome label."
    ),
)
def refresh_retained_snapshot(request: Request):
    service = request.app.state.public_population
    started = time.perf_counter()
    try:
        outcome, watermark = service.refresh_retained()
    except QueryTimeoutError:
        logger.warning("retained_refresh error_code=%s", "databricks_query_timeout")
        raise persist_error(
            504, "databricks_query_timeout", "Retained snapshot refresh timeout"
        ) from None
    except DataQuotaExhaustedError:
        logger.warning("retained_refresh error_code=%s", DataQuotaExhaustedError.error_code)
        raise HTTPException(
            503,
            {"error_code": DataQuotaExhaustedError.error_code,
             "message": DataQuotaExhaustedError.public_message},
        ) from None
    except Exception:
        logger.warning("retained_refresh error_code=%s", "databricks_unavailable")
        raise persist_error(
            503, "databricks_unavailable", "Retained snapshot refresh unavailable"
        ) from None
    if outcome not in RETAINED_OUTCOMES:
        outcome = (
            "rejected_contract" if str(outcome).startswith("rejected_") else "failed"
        )
    duration_ms = round((time.perf_counter() - started) * 1000)
    logger.info("retained_refresh outcome=%s duration_ms=%d", outcome, duration_ms)
    return {
        "outcome": outcome,
        "source_watermark": watermark.isoformat() if watermark is not None else None,
        "duration_ms": duration_ms,
    }


def history_query(request: Request) -> HistoryQuery:
    if any(len(request.query_params.getlist(k)) != 1 for k in request.query_params):
        raise HTTPException(422, "Duplicate query parameters are not supported")
    try:
        query = HistoryQuery.model_validate(dict(request.query_params))
    except ValidationError:
        raise HTTPException(422, "History filter schema is invalid") from None
    maximum = request.app.state.settings.history_max_rows
    if "limit" not in request.query_params:
        query.limit = min(50, maximum)
    if query.limit > maximum:
        raise HTTPException(422, "History row limit exceeded")
    try:
        query.bounded_range(request.app.state.settings.history_max_range_days)
    except OverflowError:
        raise HTTPException(413, "History time range exceeds configured maximum") from None
    except ValueError:
        raise HTTPException(400, "History start must precede end") from None
    return query


@router.get(
    "/predictions/history",
    response_model=HistoryResponse,
    responses=ERRORS,
    openapi_extra={
        "parameters": [
            {"name": "route_id", "in": "query", "schema": {"type": "string"}},
            {"name": "from", "in": "query", "schema": {"type": "string", "format": "date-time"}},
            {"name": "to", "in": "query", "schema": {"type": "string", "format": "date-time"}},
            {
                "name": "limit",
                "in": "query",
                "schema": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
            },
            {"name": "predicted_major_delay", "in": "query", "schema": {"type": "boolean"}},
        ]
    },
)
def history(request: Request, query: Annotated[HistoryQuery, Depends(history_query)]):
    try:
        records = request.app.state.history_repository.history(query)
    except DatabaseTimeout:
        logger.warning("history_query_timeout")
        raise HTTPException(504, "History query timeout") from None
    except Exception:
        logger.warning("history_database_unavailable")
        raise HTTPException(503, "History database temporarily unavailable") from None
    return HistoryResponse(
        rows=len(records), query_generated_at=datetime.now(timezone.utc), predictions=records
    )
