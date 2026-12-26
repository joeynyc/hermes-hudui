"""Skills endpoints."""

from fastapi import APIRouter

from backend.collectors.skills import collect_skills
from .serialize import to_dict

router = APIRouter()


@router.get("/skills")
def get_skills(summary: bool = False):
    """All skills, or with ``summary`` only the counts and recent changes."""
    state = collect_skills()
    if summary:
        return {
            "total": state.total,
            "custom_count": state.custom_count,
            "category_counts": state.category_counts(),
            "recently_modified": to_dict(state.recently_modified(10)),
        }
    result = to_dict(state)
    # These are methods, not properties, so they're not auto-serialized
    result["by_category"] = to_dict(state.by_category())
    result["category_counts"] = to_dict(state.category_counts())
    result["recently_modified"] = to_dict(state.recently_modified(10))
    return result


@router.get("/skills/category")
def get_skills_in_category(name: str):
    """Skills of one category, in the order ``by_category`` lists them."""
    return to_dict([s for s in collect_skills().skills if s.category == name])
