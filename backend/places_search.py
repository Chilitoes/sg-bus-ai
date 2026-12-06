"""B2: GET /api/places/search?q=... for SG Bus (proxy to OneMap search with a token).

Why: https://www.onemap.gov.sg/api/common/elastic/search now returns 401
{"message":"Unauthorized"} without an access token, so the browser can't call it
directly any more. The token comes from a free OneMap account and must stay on the server.

Setup (Homelab):
  1. Register a OneMap API account (https://www.onemap.gov.sg/apidocs/register).
  2. Set ONEMAP_EMAIL and ONEMAP_PASSWORD in the backend's environment (secret store, not git).
  3. main.py: app.include_router(places_router, prefix="/api")  (httpx is already installed)
  Per-IP limit: rate_limit.py (30/min on this route).

Response: {"results": [{"name", "address", "lat", "lng"}]} (max 5), the shape bus/app.js expects.
Failures return 503 (never 401: the front end treats 401 as "session expired" and logs the user out).
"""
import os
import time

import httpx
from fastapi import APIRouter, HTTPException, Query

router = APIRouter()

ONEMAP = "https://www.onemap.gov.sg"
_token = {"value": None, "exp": 0.0, "retry_at": 0.0}
_cache: dict[str, tuple[float, list]] = {}
CACHE_SECS = 3600
CACHE_MAX = 2000


async def _get_token(client: httpx.AsyncClient, force: bool = False) -> str:
    if not force and _token["value"] and time.time() < _token["exp"] - 300:
        return _token["value"]
    email, password = os.environ.get("ONEMAP_EMAIL"), os.environ.get("ONEMAP_PASSWORD")
    if not email or not password:
        raise HTTPException(503, "Place search unavailable")
    # After a failed login, wait a minute before asking OneMap again, so wrong credentials
    # don't turn every keystroke into a login attempt (and risk locking the account).
    if time.time() < _token["retry_at"]:
        raise HTTPException(503, "Place search unavailable")
    r = await client.post(f"{ONEMAP}/api/auth/post/getToken", json={"email": email, "password": password})
    try:
        d = r.json() if r.status_code == 200 else {}
    except ValueError:
        d = {}
    if not d.get("access_token"):
        _token["retry_at"] = time.time() + 60
        raise HTTPException(503, "Place search unavailable")
    _token["value"] = d["access_token"]
    try:  # OneMap tokens last 3 days; expiry_timestamp is in seconds when present
        _token["exp"] = float(d.get("expiry_timestamp") or 0) or time.time() + 3 * 86400
    except (TypeError, ValueError):
        _token["exp"] = time.time() + 3 * 86400
    return _token["value"]


def _shape(rows: list) -> list:
    out = []
    for s in rows:
        try:
            lat, lng = float(s.get("LATITUDE")), float(s.get("LONGITUDE"))
        except (TypeError, ValueError):
            continue
        b = s.get("BUILDING")
        out.append({"name": b if b and b != "NIL" else (s.get("ADDRESS") or s.get("SEARCHVAL") or ""),
                    "address": s.get("ADDRESS") or "", "lat": lat, "lng": lng})
        if len(out) == 5:
            break
    return out


@router.get("/places/search")
async def places_search(q: str = Query(..., min_length=2, max_length=100)):
    key = " ".join(q.lower().split())
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < CACHE_SECS:
        return {"results": hit[1]}
    params = {"searchVal": key, "returnGeom": "Y", "getAddrDetails": "Y", "pageNum": 1}
    try:
        async with httpx.AsyncClient(timeout=6) as client:
            for attempt in (0, 1):
                tok = await _get_token(client, force=attempt == 1)
                r = await client.get(f"{ONEMAP}/api/common/elastic/search", params=params,
                                     headers={"Authorization": tok})
                if r.status_code != 401:
                    break
    except httpx.HTTPError:
        raise HTTPException(503, "Place search unavailable")
    if r.status_code != 200:
        raise HTTPException(503, "Place search unavailable")
    try:
        results = _shape(r.json().get("results") or [])
    except (ValueError, AttributeError):
        raise HTTPException(503, "Place search unavailable")
    if len(_cache) >= CACHE_MAX:
        _cache.clear()
    _cache[key] = (time.time(), results)
    return {"results": results}
