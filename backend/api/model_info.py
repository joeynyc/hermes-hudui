"""Model-info endpoint."""

import dataclasses

from fastapi import APIRouter, Query

from backend.collectors.model_analytics import collect_model_analytics
from backend.collectors.model_info import collect_model_info
from .serialize import to_dict

router = APIRouter()


@router.get("/model-info")
def get_model_info():
    return to_dict(collect_model_info())


@router.get("/model-analytics")
def get_model_analytics(days: int = 30, summary: bool = False):
    """Per-model totals. ``summary`` leaves ``session_details`` empty."""
    period = None if days <= 0 else days
    state = collect_model_analytics(days=period)
    if summary:
        # Copies: the collector result is shared through the cache.
        state = dataclasses.replace(
            state,
            models=[dataclasses.replace(m, session_details=[]) for m in state.models],
        )
    return to_dict(state)


@router.get("/model-analytics/sessions")
def get_model_analytics_sessions(
    model: str,
    provider: str = "",
    days: int = 30,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    """One page of a model's sessions, in ``session_details`` order."""
    period = None if days <= 0 else days
    state = collect_model_analytics(days=period)
    sessions = next(
        (m.session_details for m in state.models if (m.model, m.provider) == (model, provider)),
        [],
    )
    # The list can shrink between polls; fall back to the last page that exists.
    offset = min(offset, max(len(sessions) - 1, 0) // limit * limit)
    return {
        "sessions": to_dict(sessions[offset:offset + limit]),
        "total": len(sessions),
        "offset": offset,
    }
