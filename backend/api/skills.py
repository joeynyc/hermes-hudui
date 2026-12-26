"""Skills endpoints."""

import hashlib

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from backend.collectors.skills import collect_skills
from .serialize import to_dict

router = APIRouter()


@router.get("/skills")
def get_skills(request: Request, grouped: bool = False):
    """All skills; ``grouped`` leaves out the flat list that ``by_category`` repeats."""
    state = collect_skills()
    result = to_dict(state)
    # These are methods, not properties, so they're not auto-serialized
    result["by_category"] = to_dict(state.by_category())
    result["category_counts"] = to_dict(state.category_counts())
    result["recently_modified"] = to_dict(state.recently_modified(10))
    if grouped:
        del result["skills"]

    # Skills rarely change between polls: the browser revalidates its copy and
    # gets an empty 304 while the body would be the same.
    response = JSONResponse(result)
    etag = f'W/"{hashlib.sha256(response.body).hexdigest()[:32]}"'
    headers = {"ETag": etag, "Cache-Control": "no-cache"}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    response.headers.update(headers)
    return response
