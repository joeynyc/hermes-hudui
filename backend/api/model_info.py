"""Model-info endpoint."""

import dataclasses
from typing import Annotated

from fastapi import APIRouter, Query

from backend.collectors.model_analytics import collect_model_analytics
from backend.collectors.model_info import collect_model_info
from .serialize import to_dict

router = APIRouter()

# What the Models tab shows for a session.
_SESSION_ROW = (
    "id", "title", "source", "started_at", "messages",
    "total_tokens", "duration_seconds", "estimated_cost_usd", "actual_cost_usd",
)


def _session_rows(sessions) -> list[dict]:
    return [{name: to_dict(getattr(s, name)) for name in _SESSION_ROW} for s in sessions]


@router.get("/model-info")
def get_model_info():
    return to_dict(collect_model_info())


@router.get("/model-analytics")
def get_model_analytics(days: int = 30, recent: Annotated[int | None, Query(ge=0)] = None):
    """Per-model usage. ``recent`` keeps only the newest N session rows per model."""
    state = collect_model_analytics(days=None if days <= 0 else days)
    if recent is None:
        return to_dict(state)
    # Copies: the collector result is shared through the cache.
    models = [
        dataclasses.replace(m, session_details=_session_rows(m.session_details[:recent]))
        for m in state.models
    ]
    return to_dict(dataclasses.replace(state, models=models))


@router.get("/model-analytics/sessions")
def get_model_analytics_sessions(model: str, provider: str = "", days: int = 30):
    """All session rows of one model, newest first."""
    state = collect_model_analytics(days=None if days <= 0 else days)
    return next(
        (_session_rows(m.session_details) for m in state.models
         if (m.model, m.provider) == (model, provider)),
        [],
    )
