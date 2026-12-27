"""Cache management endpoints."""

from fastapi import APIRouter

from backend.cache import get_cache_stats, clear_cache
from backend.collectors.patterns import clear_memo
from backend.collectors.profiles import clear_profile_cache, profile_cache_entries

router = APIRouter()


@router.get("/cache/stats")
def cache_stats():
    """Get cache statistics for monitoring."""
    stats = get_cache_stats()
    entries = stats["entries"] + profile_cache_entries()
    entries.sort(key=lambda entry: entry["age_seconds"], reverse=True)
    return {"total_entries": len(entries), "entries": entries}


@router.post("/cache/clear")
def cache_clear():
    """Clear all caches. Returns count of entries cleared."""
    count = clear_cache() + clear_profile_cache()
    clear_memo()
    return {"cleared": count}
