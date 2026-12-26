"""Cache management endpoints."""

from fastapi import APIRouter

from backend.cache import get_cache_stats, clear_cache
from backend.collectors.patterns import clear_memo

router = APIRouter()


@router.get("/cache/stats")
def cache_stats():
    """Get cache statistics for monitoring."""
    return get_cache_stats()


@router.post("/cache/clear")
def cache_clear():
    """Clear all caches. Returns count of entries cleared."""
    count = clear_cache()
    clear_memo()
    return {"cleared": count}
