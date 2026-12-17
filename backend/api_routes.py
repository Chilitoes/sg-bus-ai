"""
FastAPI router.

Endpoints
---------
GET  /api/arrivals/{stop_code}       Real-time arrivals + AI predictions
GET  /api/stats/{stop_code}          Delay stats for charts (by service, hour, day)
GET  /api/stops/search               Search bus stops by code or name
GET  /api/stops/nearby               Bus stops nearest to a lat/lng coordinate
GET  /api/stops/{stop_code}          Get single bus stop info
POST /api/stops/sync                 Re-sync bus stop directory from LTA
POST /api/routes/sync                Sync full bus route graph from LTA
GET  /api/journey/plan               Plan A→B journey with live timings
GET  /api/model/status               ML model metadata
POST /api/model/retrain              Trigger an immediate model retrain
POST /api/monitor/{stop_code}        Add a stop to the background collector
DELETE /api/monitor/{stop_code}      Remove a stop from the background collector
GET  /api/monitor                    List all monitored stops
GET  /api/data                       Database overview for the Data tab
"""

import asyncio
import concurrent.futures
import hashlib
import json
import itertools
import logging
import math
import threading
import time as _time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone

# Simple in-process rate-limiter for the anonymous feedback endpoint.
# Keyed by client IP; 5 submissions per hour per IP.
_fb_attempts: dict[str, list[float]] = defaultdict(list)
_FB_WINDOW_SEC  = 60 * 60      # 1 hour
_FB_LIMIT       = 5

import httpx
import pydantic
import re as _re
from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Path, Query, Request
from pydantic import BaseModel
from sqlalchemy import case, func, text

_STOP_CODE_RE = _re.compile(r"^[A-Za-z0-9]{1,10}$")
# SG bus service numbers are short alphanumerics, e.g. "15", "858A", "NR7", "10e".
_SERVICE_NO_RE = _re.compile(r"^[A-Za-z0-9]{1,8}$")


def _check_stop_code(code: str) -> str:
    if not _STOP_CODE_RE.match(code):
        raise HTTPException(status_code=400, detail="Invalid bus stop code format.")
    return code


def _check_service_no(svc: str) -> str:
    if not _SERVICE_NO_RE.match(svc):
        raise HTTPException(status_code=400, detail="Invalid bus service number format.")
    return svc
from sqlalchemy.orm import Session

import checkpoint_scorer
from auth_routes import _client_ip, get_current_user, get_optional_user, require_admin
from config import LTA_API_KEY, LTA_ARRIVAL_ENDPOINT, LTA_BASE_URL, DATABASE_URL
from data_collector import persist_visitor_payload
from fastapi.responses import Response
from stop_search_rank import rank_stops
from database import BusArrivalRecord, BusRoute, BusStop, BusTracking, DailyActivity, Feedback, MonitoredStop, SavedJourney, SessionLocal, SystemNotification, User, UserFavourite, UserSession, collected_stop_clause, get_db, get_db_connected, token_hash
from ml_model import model as global_model

logger = logging.getLogger(__name__)
router = APIRouter()


def _inc_activity(metric: str, label: str = "") -> None:
    """Increment a daily SGT activity counter. Runs as a background task."""
    sgt_date = (datetime.utcnow() + timedelta(hours=8)).strftime("%Y-%m-%d")
    db = SessionLocal()
    try:
        db.execute(
            text(
                "INSERT OR IGNORE INTO daily_activity (date, metric, label, count) "
                "VALUES (:d, :m, :l, 0)"
            ),
            {"d": sgt_date, "m": metric, "l": label},
        )
        db.execute(
            text(
                "UPDATE daily_activity SET count = count + 1 "
                "WHERE date = :d AND metric = :m AND label = :l"
            ),
            {"d": sgt_date, "m": metric, "l": label},
        )
        db.commit()
    except Exception as exc:
        logger.debug("activity counter error: %s", exc)
        db.rollback()
    finally:
        db.close()


@router.get("/health")
def health_check():
    return {"status": "ok"}


# ── Internal helpers ─────────────────────────────────────────────

def _parse_lta_dt(iso_str: str | None) -> datetime | None:
    if not iso_str:
        return None
    try:
        return datetime.fromisoformat(iso_str).astimezone(timezone.utc).replace(tzinfo=None)
    except Exception:
        return None


def _lta_coord(v) -> float | None:
    """LTA sends coordinates as strings, with "0" (or "") when unknown."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return round(f, 6) if f else None


def _sgt_iso(dt: datetime | None) -> str | None:
    """UTC-naive datetime -> Singapore-time (UTC+8) ISO string."""
    return (dt + timedelta(hours=8)).isoformat() if dt else None


def _resolve_plan_time(depart_at: str | None) -> tuple[datetime, datetime, bool, str | None]:
    """Resolve the planning clock.

    `depart_at` is an SGT wall-clock string 'YYYY-MM-DDTHH:MM' (from an
    <input type="datetime-local">). When it is more than a few minutes in the
    future, plan for that time so operating-hours and schedule estimates reflect
    the future trip; otherwise fall back to the real current time.
    Returns (now_utc, sgt, is_future, planned_for_sgt_iso).
    """
    actual_now = datetime.utcnow()
    actual_sgt = actual_now + timedelta(hours=8)
    if depart_at:
        try:
            planned_sgt = datetime.fromisoformat(depart_at)
            if planned_sgt.tzinfo is not None:
                planned_sgt = planned_sgt.replace(tzinfo=None)
            if planned_sgt > actual_sgt + timedelta(minutes=3):
                return planned_sgt - timedelta(hours=8), planned_sgt, True, planned_sgt.isoformat()
        except (ValueError, TypeError):
            pass
    return actual_now, actual_sgt, False, None


def _fmt_minutes(dt: datetime | None) -> str | None:
    """Return human-readable wait string, e.g. 'Arr', '3 min', '12 min'."""
    if dt is None:
        return None
    now   = datetime.utcnow()
    secs  = (dt - now).total_seconds()
    if secs < 60:
        return "Arr"
    mins = int(secs // 60)
    return f"{mins} min"


# Short-lived in-memory cache of raw LTA payloads. The upstream feed only
# refreshes every ~30 s, so serving a cached copy for a few seconds collapses a
# burst of visitors on a popular stop into a single upstream call — lower
# latency, headroom against LTA rate limits, and less load on the box. The
# arrival timestamps are absolute, so countdowns recompute correctly against the
# current clock regardless of cache age.
_LTA_CACHE: dict[str, tuple[float, dict]] = {}
_LTA_CACHE_TTL = 12.0  # seconds

# Global safety valve on *upstream* LTA calls (cache hits don't count), protecting
# our API-key quota. The public endpoints are unauthenticated and one
# /journey/multimodal request can fan out to several stops; an attacker iterating
# distinct stop codes also bypasses the per-stop cache. Sized well above normal
# combined collector + visitor traffic so it only trips on genuine abuse/runaway.
_lta_call_times: "deque[float]" = deque()
_LTA_RATE_WINDOW = 60.0
_LTA_RATE_MAX = 250  # upstream calls per minute


def _lta_rate_guard(now: float) -> None:
    while _lta_call_times and now - _lta_call_times[0] > _LTA_RATE_WINDOW:
        _lta_call_times.popleft()
    if len(_lta_call_times) >= _LTA_RATE_MAX:
        logger.warning("LTA upstream rate cap hit (%d/min) — shedding load.", _LTA_RATE_MAX)
        raise HTTPException(status_code=503, detail="Bus data is busy right now. Try again shortly.")
    _lta_call_times.append(now)


# Shared client so cache-miss arrival fetches reuse pooled connections
# instead of paying a fresh TCP+TLS handshake to LTA on every call.
_lta_client = httpx.AsyncClient(timeout=10)


async def _call_lta(stop_code: str) -> tuple[dict, bool]:
    """Fetch a stop's raw LTA payload. Returns (payload, is_fresh); is_fresh is
    False when served from the short-lived cache (caller skips re-persisting)."""
    now = _time.monotonic()
    cached = _LTA_CACHE.get(stop_code)
    if cached is not None and (now - cached[0]) < _LTA_CACHE_TTL:
        return cached[1], False

    _lta_rate_guard(now)  # only reached on a cache miss → real upstream call
    headers = {"AccountKey": LTA_API_KEY}
    params  = {"BusStopCode": stop_code}
    try:
        resp = await _lta_client.get(LTA_ARRIVAL_ENDPOINT, headers=headers, params=params)
        resp.raise_for_status()
        data = resp.json()
    except httpx.HTTPStatusError as exc:
        # 401 means our own LTA key is bad — surface that to the admin clearly,
        # but never echo the raw upstream error (it leaks the endpoint URL and
        # request internals) to ordinary clients.
        if exc.response.status_code == 401:
            logger.error("LTA API rejected our key (401).")
            raise HTTPException(status_code=502, detail="Upstream bus data is temporarily unavailable.")
        logger.warning("LTA API error: %s: %s", type(exc).__name__, exc)
        raise HTTPException(status_code=502, detail="Upstream bus data is temporarily unavailable.")
    except Exception as exc:
        logger.warning("Could not reach LTA API: %s: %s", type(exc).__name__, exc)
        raise HTTPException(status_code=502, detail="Upstream bus data is temporarily unavailable.")

    _LTA_CACHE[stop_code] = (now, data)
    # Light prune so the cache can't grow unbounded across many distinct stops.
    if len(_LTA_CACHE) > 600:
        for k in [k for k, (ts, _) in _LTA_CACHE.items() if now - ts > _LTA_CACHE_TTL]:
            _LTA_CACHE.pop(k, None)
    return data, True


# ── Arrivals ──────────────────────────────────────────────────────

# The stop's coordinates and its 30-day per-service reliability are extras on
# top of the live LTA times. They come from the database, which can be busy (the
# collector, other visitors, a slow cold read on the HDD), so arrivals never wait
# long for them: they're computed in a small thread pool, shared by concurrent
# requests for the same stop, cached, and skipped when they take longer than
# _EXTRAS_WAIT_SEC. A skipped computation still finishes in the background and
# fills the cache for the next request.
_EXTRAS_WAIT_SEC = 1.5
_RELIABILITY_TTL = 300.0           # the collector adds data every 5 minutes
_COORDS_CACHE_MAX = 8000           # ~5,000 stops in Singapore
_reliability_cache: dict[str, tuple[float, dict[str, dict]]] = {}
_coords_cache: dict[str, tuple[float | None, float | None]] = {}
_extras_inflight: dict[str, concurrent.futures.Future] = {}
_extras_pool = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="arrival-extras")


def _stop_extras_from_db(stop_code: str, now: datetime) -> tuple[dict[str, dict], tuple[float | None, float | None]]:
    """Reliability by service and (lat, lng) for one stop, with its own session."""
    db = SessionLocal()
    try:
        # "On time" = actual arrival within 2 minutes of the LTA estimate.
        rel_rows = (
            db.query(
                BusArrivalRecord.bus_service,
                func.avg(BusArrivalRecord.delay_seconds).label("avg_delay"),
                func.avg(func.abs(BusArrivalRecord.delay_seconds)).label("mae"),
                func.count().label("n"),
                func.avg(
                    case((func.abs(BusArrivalRecord.delay_seconds) <= 120, 1.0), else_=0.0)
                ).label("on_time"),
            )
            .filter(
                BusArrivalRecord.bus_stop_code == stop_code,
                BusArrivalRecord.delay_seconds.isnot(None),
                BusArrivalRecord.collection_time >= now - timedelta(days=30),
            )
            .group_by(BusArrivalRecord.bus_service)
            .all()
        )
        reliability = {
            r.bus_service: {
                "avg_delay_sec": round(r.avg_delay, 1),
                # Mean absolute error: typical spread of actual vs LTA timing,
                # i.e. "predictions usually accurate to ±X". Unlike avg_delay,
                # early/late don't cancel out, so it reads as a confidence band.
                "mae_sec":       round(r.mae, 1),
                "on_time_pct":   round(r.on_time * 100),
                "samples":       r.n,
            }
            for r in rel_rows
            if r.n >= 20  # need enough samples to be meaningful
        }
        coords = _coords_cache.get(stop_code)
        if coords is None:
            row = db.query(BusStop.latitude, BusStop.longitude).filter_by(bus_stop_code=stop_code).first()
            coords = (row.latitude, row.longitude) if row else (None, None)
            if row and len(_coords_cache) < _COORDS_CACHE_MAX:
                _coords_cache[stop_code] = coords
        _reliability_cache[stop_code] = (_time.monotonic(), reliability)
        return reliability, coords
    finally:
        db.close()


async def _stop_extras(stop_code: str, now: datetime) -> tuple[dict[str, dict], tuple[float | None, float | None]]:
    """Cached extras, or a fresh computation if it finishes within _EXTRAS_WAIT_SEC;
    otherwise whatever is cached (possibly nothing)."""
    cached = _reliability_cache.get(stop_code)
    coords = _coords_cache.get(stop_code)
    if cached and coords and _time.monotonic() - cached[0] < _RELIABILITY_TTL:
        return cached[1], coords
    fut = _extras_inflight.get(stop_code)
    if fut is None:
        fut = _extras_pool.submit(_stop_extras_from_db, stop_code, now)
        _extras_inflight[stop_code] = fut
        fut.add_done_callback(lambda _f: _extras_inflight.pop(stop_code, None))
    try:
        # shield: a timeout here must not cancel the shared computation.
        return await asyncio.wait_for(asyncio.shield(asyncio.wrap_future(fut)), _EXTRAS_WAIT_SEC)
    except Exception as exc:  # timeout, DB busy or locked: stats are a bonus
        logger.info("Arrival extras for %s skipped: %s", stop_code, type(exc).__name__)
        return (cached[1] if cached else {}), (coords or (None, None))


@router.get("/arrivals/{stop_code}")
async def get_arrivals(
    background_tasks: BackgroundTasks,
    stop_code: str = Path(..., max_length=10),
) -> dict:
    stop_code = _check_stop_code(stop_code)
    """
    Fetch real-time arrivals from LTA and augment each bus slot with an
    AI-adjusted prediction.

    Response shape
    --------------
    {
      "bus_stop_code": "83139",
      "fetched_at": "2024-01-15T10:30:00",
      "services": [
        {
          "service_no": "15",
          "operator": "GAS",
          "buses": [
            {
              "slot": 1,
              "load": "SEA",
              "type": "SD",
              "feature": "WAB",
              "api_arrival": "2024-01-15T10:33:45",
              "api_wait_min": "3 min",
              "ai_arrival":  "2024-01-15T10:34:30",
              "ai_wait_min": "4 min",
              "ai_adjustment_sec": 45,
              "monitored": true
            },
            ...
          ]
        }
      ]
    }
    """
    data, is_fresh = await _call_lta(stop_code)
    services = data.get("Services", [])
    now      = datetime.utcnow()
    sgt      = now + timedelta(hours=8)  # model features use Singapore time

    # Passive collection: every *fresh* visitor query doubles as a training
    # snapshot, at zero extra LTA API cost. Cache hits are the same snapshot we
    # already persisted moments ago, so skip them to avoid duplicate rows.
    if is_fresh:
        background_tasks.add_task(persist_visitor_payload, stop_code, services, now)
    background_tasks.add_task(_inc_activity, "arrivals", stop_code)

    # Per-service reliability from 30 days of collected ground truth at this
    # stop, and the stop's coordinates: never waited on for long (_stop_extras).
    reliability, (stop_lat, stop_lng) = await _stop_extras(stop_code, now)

    result_services = []
    for svc in services:
        service_no = svc.get("ServiceNo", "")
        buses = []
        for slot_idx, slot_key in enumerate(["NextBus", "NextBus2", "NextBus3"], start=1):
            bus = svc.get(slot_key) or {}
            estimated = _parse_lta_dt(bus.get("EstimatedArrival"))
            # Skip empty slots and the LTA "1900-01-01" no-bus sentinel.
            if estimated is None or estimated < now - timedelta(seconds=90):
                continue

            load     = bus.get("Load", "SEA")
            bus_type = bus.get("Type", "SD")

            # How far out this bus is. Passed into the model as a feature: the
            # target is residual slip, which accrues over the journey still
            # ahead, so distance is the strongest predictor of how much
            # correction is left to apply.
            wait_sec = (estimated - now).total_seconds()

            # AI prediction — the residual slip still expected from here.
            adjustment_sec = global_model.predict(
                hour        = sgt.hour,
                day_of_week = sgt.weekday(),
                bus_load    = load,
                bus_type    = bus_type,
                service_no  = service_no,
                stop_code   = stop_code,
                wait_sec    = wait_sec,
            )

            # The old hand-rolled taper here (×0.25 under 2 min, ×0.6 under
            # 5 min) was a workaround for the model not knowing the distance.
            # It's now learned from data, so only the hard physical bound
            # remains: a correction can't pull arrival more than halfway back
            # toward now.
            if wait_sec > 0:
                adjustment_sec = max(-0.5 * wait_sec, adjustment_sec)
            else:
                adjustment_sec = 0.0

            ai_arrival = estimated + timedelta(seconds=adjustment_sec)

            buses.append({
                "slot":               slot_idx,
                "load":               load,
                "type":               bus_type,
                "feature":            bus.get("Feature"),
                "monitored":          bool(bus.get("Monitored", 0)),
                "api_arrival":        estimated.isoformat(),
                "api_arrival_sgt":    _sgt_iso(estimated),
                "api_wait_min":       _fmt_minutes(estimated),
                "ai_arrival":         ai_arrival.isoformat(),
                "ai_arrival_sgt":     _sgt_iso(ai_arrival),
                "ai_wait_min":        _fmt_minutes(ai_arrival),
                "ai_adjustment_sec":  round(adjustment_sec),
                # Live GPS position of this bus (LTA; null before it sets off or
                # when LTA has none). Drives the 3D buses on the app's map.
                "lat":                _lta_coord(bus.get("Latitude")),
                "lng":                _lta_coord(bus.get("Longitude")),
            })

        if buses:
            result_services.append({
                "service_no":  service_no,
                "operator":    svc.get("Operator", ""),
                "reliability": reliability.get(service_no),
                "buses":       buses,
            })

    return {
        "bus_stop_code":  stop_code,
        "fetched_at":     now.isoformat(),
        "fetched_at_sgt": _sgt_iso(now),
        "latitude":       stop_lat,
        "longitude":      stop_lng,
        "services":       result_services,
    }


# ── Statistics ────────────────────────────────────────────────

# Per-stop accuracy is derived from historical data + the current model. It's
# expensive (one model inference per sampled row) and barely changes between
# requests, so memoise it with a short TTL instead of recomputing on every
# /stats hit. The model retrains at most twice an hour, so a 5-min staleness is
# invisible.
_ACC_CACHE: dict[str, tuple[float, dict | None]] = {}
_ACC_CACHE_TTL = 300.0
_ACC_SAMPLE_CAP = 600  # statistically ample for a percentage; was 2000


def _stop_accuracy(stop_code: str, base_q) -> dict | None:
    """Retroactively apply the current model to recent labelled rows for a stop
    and compare ±60 s accuracy against the raw LTA estimate. Cached per stop."""
    now = _time.monotonic()
    hit = _ACC_CACHE.get(stop_code)
    if hit is not None and now - hit[0] < _ACC_CACHE_TTL:
        return hit[1]

    accuracy = None
    try:
        labeled_rows = (
            base_q
            .with_entities(
                BusArrivalRecord.bus_service,
                BusArrivalRecord.bus_stop_code,
                BusArrivalRecord.hour_of_day,
                BusArrivalRecord.day_of_week,
                BusArrivalRecord.bus_load,
                BusArrivalRecord.bus_type,
                BusArrivalRecord.delay_seconds,
                BusArrivalRecord.wait_seconds,
            )
            .limit(_ACC_SAMPLE_CAP)
            .all()
        )
        if len(labeled_rows) >= 50:
            # Head-to-head on identical rows. The label `d` is the residual —
            # how far off the raw LTA estimate turned out to be — so |d| IS the
            # raw-LTA error and |d - ai_adj| is the error left after the AI's
            # correction. Reporting both mean errors (not just a hit rate)
            # makes it obvious whether the adjustment actually earns its place.
            lta_ok = ai_ok = 0
            lta_err = ai_err = 0.0
            for row in labeled_rows:
                d = row.delay_seconds
                ai_adj = global_model.predict(
                    hour=row.hour_of_day,
                    day_of_week=row.day_of_week,
                    bus_load=row.bus_load or "SEA",
                    bus_type=row.bus_type or "SD",
                    service_no=row.bus_service,
                    stop_code=row.bus_stop_code,
                    wait_sec=row.wait_seconds,
                )
                lta_err += abs(d)
                ai_err  += abs(d - ai_adj)
                if abs(d) <= 60:
                    lta_ok += 1
                if abs(d - ai_adj) <= 60:
                    ai_ok += 1
            n = len(labeled_rows)
            lta_mae = lta_err / n
            ai_mae  = ai_err / n
            accuracy = {
                "samples":   n,
                "lta_pct":   round(lta_ok / n * 100),
                "ai_pct":    round(ai_ok  / n * 100),
                "delta_pct": round((ai_ok - lta_ok) / n * 100),
                "lta_mae_sec": round(lta_mae, 1),
                "ai_mae_sec":  round(ai_mae, 1),
                # Positive = the AI is closer to the truth than raw LTA.
                "mae_improvement_pct": round((lta_mae - ai_mae) / lta_mae * 100, 1) if lta_mae > 0 else 0.0,
            }
    except Exception:
        pass  # accuracy is a bonus, never break stats over it

    _ACC_CACHE[stop_code] = (now, accuracy)
    if len(_ACC_CACHE) > 800:
        for k in [k for k, (ts, _) in _ACC_CACHE.items() if now - ts > _ACC_CACHE_TTL]:
            _ACC_CACHE.pop(k, None)
    return accuracy


# Admin dashboard cache (Data tab: /data, /analytics, /analytics/heatmap).
# Each one aggregates over the whole, ever-growing arrivals table, which takes
# seconds on the home server, and with a plain 60 s TTL the Data tab waited for
# those recomputes on almost every visit. Now it's stale-while-revalidate: a
# cached result is always served immediately, and if it's older than the TTL a
# background thread recomputes it for next time. warm_admin_cache() (run
# periodically from main.py's lifespan) keeps entries fresh so even a first
# visit is fast. Only a cold start with nothing cached computes inline.
_admin_cache: dict[str, tuple[float, dict]] = {}
_ADMIN_CACHE_TTL = 60.0
_admin_refreshing: set[str] = set()
_admin_lock = threading.Lock()


def _admin_compute_and_store(key: str, compute, db: Session | None = None) -> dict:
    own = db is None
    if own:
        db = SessionLocal()
    try:
        value = compute(db)
    finally:
        if own:
            db.close()
    _admin_cache[key] = (_time.monotonic(), value)
    return value


def _admin_refresh_bg(key: str, compute) -> None:
    with _admin_lock:
        if key in _admin_refreshing:
            return
        _admin_refreshing.add(key)

    def run() -> None:
        try:
            _admin_compute_and_store(key, compute)
        except Exception as exc:  # noqa: BLE001 — keep serving the old value
            logger.warning("Admin cache refresh failed for %s: %s", key, exc)
        finally:
            with _admin_lock:
                _admin_refreshing.discard(key)

    threading.Thread(target=run, name=f"admin-cache-{key}", daemon=True).start()


def _admin_serve(key: str, compute, db: Session) -> dict:
    hit = _admin_cache.get(key)
    if hit is None:
        return _admin_compute_and_store(key, compute, db)
    if _time.monotonic() - hit[0] >= _ADMIN_CACHE_TTL:
        _admin_refresh_bg(key, compute)
    return hit[1]


def warm_admin_cache() -> None:
    """Recompute every admin dashboard entry. Blocking — call from a thread."""
    for key, compute in (
        ("data", _compute_data_overview),
        ("analytics", _compute_analytics),
        ("heatmap", _compute_heatmap),
    ):
        try:
            _admin_compute_and_store(key, compute)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Admin cache warm failed for %s: %s", key, exc)


@router.get("/stats/{stop_code}")
def get_stats(stop_code: str = Path(..., max_length=10), db: Session = Depends(get_db)) -> dict:
    """
    Return aggregated delay statistics for a bus stop, suitable for Chart.js.

    Covers the last 30 days of collected data.
    """
    stop_code = _check_stop_code(stop_code)
    cutoff = datetime.utcnow() - timedelta(days=30)
    base_q = (
        db.query(BusArrivalRecord)
        .filter(
            BusArrivalRecord.bus_stop_code == stop_code,
            BusArrivalRecord.delay_seconds.isnot(None),
            BusArrivalRecord.collection_time >= cutoff,
        )
    )

    total_rows = base_q.count()

    # ── By service ──────────────────────────────────────────────────────
    by_service_q = (
        base_q
        .with_entities(
            BusArrivalRecord.bus_service,
            func.avg(BusArrivalRecord.delay_seconds).label("avg_delay"),
            func.count().label("count"),
            func.avg(
                case((func.abs(BusArrivalRecord.delay_seconds) <= 60, 1.0), else_=0.0)
            ).label("on_time"),
            func.max(BusArrivalRecord.delay_seconds).label("max_delay"),
            func.min(BusArrivalRecord.delay_seconds).label("min_delay"),
        )
        .group_by(BusArrivalRecord.bus_service)
        .order_by(func.avg(BusArrivalRecord.delay_seconds).desc())
        .limit(15)
        .all()
    )
    by_service = [
        {
            "service":       r.bus_service,
            "avg_delay_sec": round(r.avg_delay, 1),
            "max_delay_sec": round(r.max_delay, 1),
            "min_delay_sec": round(r.min_delay, 1),
            "on_time_pct":   round(r.on_time * 100),
            "count":         r.count,
        }
        for r in by_service_q
    ]

    # ── By hour ─────────────────────────────────────────────────────────
    by_hour_q = (
        base_q
        .with_entities(
            BusArrivalRecord.hour_of_day,
            func.avg(BusArrivalRecord.delay_seconds).label("avg_delay"),
        )
        .group_by(BusArrivalRecord.hour_of_day)
        .order_by(BusArrivalRecord.hour_of_day)
        .all()
    )
    by_hour = {str(r.hour_of_day): round(r.avg_delay, 1) for r in by_hour_q}
    # Fill missing hours with None
    by_hour_full = [by_hour.get(str(h)) for h in range(24)]

    # ── Trend (daily average over last 14 days) ──────────────────────────────
    # Bucket by SGT calendar date (timestamps are stored naive-UTC; SQLite's
    # date() modifier shifts them) — otherwise records from 00:00–07:59 SGT
    # land on the previous day's bar, unlike every other SGT-based chart.
    sgt_date = func.date(BusArrivalRecord.collection_time, "+8 hours")
    trend_q = (
        base_q
        .filter(BusArrivalRecord.collection_time >= datetime.utcnow() - timedelta(days=14))
        .with_entities(
            sgt_date.label("day"),
            func.avg(BusArrivalRecord.delay_seconds).label("avg_delay"),
        )
        .group_by(sgt_date)
        .order_by(sgt_date)
        .all()
    )
    trend = [{"date": str(r.day), "avg_delay_sec": round(r.avg_delay, 1)} for r in trend_q]

    # ── AI vs LTA accuracy (cached per stop) ────────────────────────────
    accuracy = _stop_accuracy(stop_code, base_q)

    return {
        "bus_stop_code":  stop_code,
        "total_records":  total_rows,
        "by_service":     by_service,
        "by_hour":        by_hour_full,
        "trend":          trend,
        "accuracy":       accuracy,
    }


# ── ML model ──────────────────────────────────────────────────────────

@router.get("/model/status")
def model_status(admin: User = Depends(require_admin)) -> dict:
    return global_model.status()


@router.post("/model/retrain")
async def retrain_model(admin: User = Depends(require_admin)) -> dict:
    """Trigger an immediate model retrain from DB data. Admin only."""
    try:
        # Seconds of CPU — run in a worker thread so this async endpoint
        # doesn't freeze every other request on the event loop.
        await asyncio.to_thread(global_model.retrain_from_db)
        return {"status": "ok", **global_model.status()}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


# ── Bus stop directory ────────────────────────────────────────────────

@router.get("/stops/search")
def search_stops(
    q: str = Query(..., min_length=1, max_length=100, description="Stop code or partial name/road"),
    limit: int = Query(10, ge=1, le=30),
    db: Session = Depends(get_db),
) -> dict:
    """
    Search bus stops by code, stop name or road name, best match first:
    exact code > code prefix > name starts with the query > every query word starts a
    word of the name (any order) > ... of name + road > name contains > road contains.
    Same ranking as localStopSearch() in the front end (stop_search_rank.py).
    """
    q = q.strip()
    return {"query": q, "results": rank_stops(_stop_rows(db), q, limit)}


# The ~5k-row stop directory, kept in memory for search (refreshed every 10 minutes,
# so a stop sync shows up without a restart).
_STOP_ROWS: dict = {"at": 0.0, "rows": []}
_STOP_ROWS_TTL = 600


def _stop_rows(db: Session) -> list[dict]:
    now = _time.monotonic()
    if not _STOP_ROWS["rows"] or now - _STOP_ROWS["at"] > _STOP_ROWS_TTL:
        rows = db.query(
            BusStop.bus_stop_code, BusStop.description, BusStop.road_name,
            BusStop.latitude, BusStop.longitude,
        ).all()
        _STOP_ROWS["rows"] = [
            {
                "bus_stop_code": r.bus_stop_code,
                "description":   r.description,
                "road_name":     r.road_name,
                "latitude":      r.latitude,
                "longitude":     r.longitude,
            }
            for r in rows
        ]
        _STOP_ROWS["at"] = now
    return _STOP_ROWS["rows"]


@router.get("/stops/nearby")
def nearby_stops(
    lat: float = Query(..., ge=-90, le=90),
    lng: float = Query(..., ge=-180, le=180),
    limit: int = Query(10, ge=1, le=60),
    db: Session = Depends(get_db),
) -> dict:
    """Bus stops nearest to a coordinate, with distance in metres."""
    import math as _math

    # Coarse bounding box (~2.2 km) first, exact haversine after.
    box = 0.02
    candidates = (
        db.query(BusStop)
        .filter(
            BusStop.latitude.isnot(None),
            BusStop.latitude.between(lat - box, lat + box),
            BusStop.longitude.between(lng - box, lng + box),
        )
        .all()
    )

    def haversine_m(lat1, lng1, lat2, lng2):
        r = 6371000.0
        p1, p2 = _math.radians(lat1), _math.radians(lat2)
        dp = _math.radians(lat2 - lat1)
        dl = _math.radians(lng2 - lng1)
        a = _math.sin(dp / 2) ** 2 + _math.cos(p1) * _math.cos(p2) * _math.sin(dl / 2) ** 2
        return 2 * r * _math.asin(_math.sqrt(a))

    ranked = sorted(
        (
            (haversine_m(lat, lng, s.latitude, s.longitude), s)
            for s in candidates
        ),
        key=lambda t: t[0],
    )[:limit]

    # Attach distinct bus service numbers serving each nearby stop from local
    # BusRoute rows (single indexed SQLite query, zero external LTA calls).
    svc_map: dict[str, list[str]] = {}
    stop_codes = [s.bus_stop_code for _, s in ranked]
    if stop_codes:
        import re as _re
        def _svc_key(svc: str):
            m = _re.match(r"^(\d+)(.*)$", svc or "")
            return (0, int(m.group(1)), m.group(2)) if m else (1, 0, svc or "")
        rows = (
            db.query(BusRoute.bus_stop_code, BusRoute.service_no)
            .filter(BusRoute.bus_stop_code.in_(stop_codes))
            .distinct()
            .all()
        )
        for code, svc in rows:
            svc_map.setdefault(code, []).append(svc)
        for code in svc_map:
            svc_map[code].sort(key=_svc_key)

    return {
        "results": [
            {
                "bus_stop_code": s.bus_stop_code,
                "description":   s.description,
                "road_name":     s.road_name,
                "distance_m":    round(dist),
                "latitude":      s.latitude,
                "longitude":     s.longitude,
                "services":      svc_map.get(s.bus_stop_code, []),
            }
            for dist, s in ranked
        ],
    }


@router.get("/stops/all")
def all_stops(request: Request, db: Session = Depends(get_db)) -> Response:
    """Full bus-stop directory in compact form, for the client to cache so stop
    search and browse keep working offline (live arrivals still need network).
    Declared before /stops/{stop_code} so 'all' isn't treated as a code."""
    rows = (
        db.query(
            BusStop.bus_stop_code, BusStop.description, BusStop.road_name,
            BusStop.latitude, BusStop.longitude,
        )
        .all()
    )
    payload = {
        "count": len(rows),
        "stops": [
            {
                "bus_stop_code": r.bus_stop_code,
                "description":   r.description,
                "road_name":     r.road_name,
                "latitude":      r.latitude,
                "longitude":     r.longitude,
            }
            for r in rows
        ],
    }
    # 735 KB (135 KB gzipped): let browsers keep it for a day and revalidate cheaply.
    # Same compact JSON as FastAPI's default response. Weak ETag, since gzip changes the bytes.
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    etag = 'W/"' + hashlib.sha1(body).hexdigest()[:20] + '"'
    headers = {"Cache-Control": "public, max-age=86400", "ETag": etag}
    if etag in request.headers.get("if-none-match", ""):
        return Response(status_code=304, headers=headers)
    return Response(body, media_type="application/json", headers=headers)


@router.get("/stops/{stop_code}")
def get_stop(stop_code: str = Path(..., max_length=10), db: Session = Depends(get_db)) -> dict:
    stop_code = _check_stop_code(stop_code)
    stop = db.query(BusStop).filter_by(bus_stop_code=stop_code).first()
    if not stop:
        return {"bus_stop_code": stop_code, "description": None, "road_name": None}
    return {
        "bus_stop_code": stop.bus_stop_code,
        "description":   stop.description,
        "road_name":     stop.road_name,
        "latitude":      stop.latitude,
        "longitude":     stop.longitude,
    }


@router.post("/stops/sync")
async def sync_stops(admin: User = Depends(require_admin)) -> dict:
    """Fetch the full bus stop directory from LTA and upsert into the DB. Admin only."""
    return await _sync_stops_impl()


async def _lta_pages(path: str) -> list[list[dict]]:
    """All pages of an LTA DataMall list (500 rows each)."""
    headers = {"AccountKey": LTA_API_KEY}
    url = f"{LTA_BASE_URL}/{path}"
    pages: list[list[dict]] = []
    skip = 0
    async with httpx.AsyncClient(timeout=30) as client:
        while True:
            resp = await client.get(url, headers=headers, params={"$skip": skip})
            resp.raise_for_status()
            rows = resp.json().get("value", [])
            if not rows:
                break
            pages.append(rows)
            skip += 500
            if len(rows) < 500:
                break
    return pages


def _upsert_stops(pages: list[list[dict]]) -> int:
    """Write the stop directory; runs in a worker thread (thousands of rows)."""
    total = 0
    db = SessionLocal()
    try:
        # Preload existing rows once. A per-row SELECT here is ~5,000
        # queries every startup (this runs in lifespan) — the dict lookup
        # cuts the sync from thousands of round-trips to one.
        by_code: dict[str, BusStop] = {
            b.bus_stop_code: b for b in db.query(BusStop).all()
        }
        for stops in pages:
            for s in stops:
                code = s.get("BusStopCode", "")
                if not code:
                    continue
                existing = by_code.get(code)
                if existing:
                    existing.description = s.get("Description")
                    existing.road_name   = s.get("RoadName")
                    existing.latitude    = s.get("Latitude")
                    existing.longitude   = s.get("Longitude")
                    existing.synced_at   = datetime.utcnow()
                else:
                    row = BusStop(
                        bus_stop_code = code,
                        description   = s.get("Description"),
                        road_name     = s.get("RoadName"),
                        latitude      = s.get("Latitude"),
                        longitude     = s.get("Longitude"),
                    )
                    db.add(row)
                    by_code[code] = row
                total += 1
            db.commit()
    finally:
        db.close()
    return total


async def _sync_stops_impl() -> dict:
    """Internal implementation — also called at startup without auth."""
    pages = await _lta_pages("BusStops")
    total = await asyncio.to_thread(_upsert_stops, pages)
    return {"status": "ok", "stops_synced": total}


# ── Monitored stops ──────────────────────────────────────────────────

@router.get("/monitor")
def list_monitored(admin: User = Depends(require_admin), db: Session = Depends(get_db)) -> dict:
    stops = db.query(MonitoredStop).filter_by(is_active=True).all()
    return {"stops": [s.bus_stop_code for s in stops]}


@router.post("/monitor/{stop_code}")
def add_monitored(stop_code: str = Path(..., max_length=10), admin: User = Depends(require_admin), db: Session = Depends(get_db)) -> dict:
    stop_code = _check_stop_code(stop_code)
    existing = db.query(MonitoredStop).filter_by(bus_stop_code=stop_code).first()
    if existing:
        existing.is_active = existing.pinned = True
    else:
        db.add(MonitoredStop(bus_stop_code=stop_code, pinned=True))
    db.commit()
    return {"status": "added", "bus_stop_code": stop_code}


@router.delete("/monitor/{stop_code}")
def remove_monitored(stop_code: str = Path(..., max_length=10), admin: User = Depends(require_admin), db: Session = Depends(get_db)) -> dict:
    stop_code = _check_stop_code(stop_code)
    row = db.query(MonitoredStop).filter_by(bus_stop_code=stop_code).first()
    if row:
        row.is_active = row.pinned = False
        db.commit()
    return {"status": "removed", "bus_stop_code": stop_code}


# ── Route graph & journey planner ────────────────────────────────────────

class _RouteGraph:
    """In-memory graph of the Singapore bus network, lazily loaded from DB."""

    MAX_STOPS = 80  # max stops per leg when searching

    def __init__(self):
        self._loaded = False
        self._service_stops: dict[tuple, list[tuple]] = {}  # (svc,dir) -> [(seq,code,dist)]
        self._stop_routes: dict[str, list[tuple]] = {}      # code -> [(svc,dir,seq)]

    def load(self, db: Session) -> None:
        svc_stops: dict[tuple, list] = defaultdict(list)
        stop_routes: dict[str, list] = defaultdict(list)
        rows = (
            db.query(BusRoute)
            .order_by(BusRoute.service_no, BusRoute.direction, BusRoute.stop_sequence)
            .all()
        )
        for r in rows:
            key = (r.service_no, r.direction)
            svc_stops[key].append((r.stop_sequence, r.bus_stop_code, r.distance_km))
            stop_routes[r.bus_stop_code].append((r.service_no, r.direction, r.stop_sequence))
        self._service_stops = dict(svc_stops)
        self._stop_routes = dict(stop_routes)
        self._loaded = True

    def invalidate(self):
        self._loaded = False

    async def ensure_loaded(self, db: Session) -> None:
        """Load the ~26,000-row graph in a worker thread (not on the event loop)
        the first time it's needed. The session isn't used elsewhere meanwhile."""
        if not self._loaded:
            await asyncio.to_thread(self.load, db)

    def find_journeys(self, from_stop: str, to_stop: str, db: Session) -> list[dict]:
        if not self._loaded:
            self.load(db)
        if not self._service_stops:
            return []

        N = self.MAX_STOPS
        options: list[dict] = []

        # ── Direct (no transfer) ─────────────────────────────────
        for svc, dir_, from_seq in self._stop_routes.get(from_stop, []):
            for seq, code, _ in self._service_stops.get((svc, dir_), []):
                if seq <= from_seq:
                    continue
                sc = seq - from_seq
                if sc > N:
                    break
                if code == to_stop:
                    options.append({
                        "legs": [{"service": svc, "direction": dir_,
                                  "from_stop": from_stop, "to_stop": to_stop,
                                  "stops_count": sc}],
                        "transfers": 0, "total_stops": sc,
                    })

        # ── 1-transfer ───────────────────────────────────────────
        # Stops reachable from from_stop on a single leg
        reachable: dict[str, tuple] = {}
        for svc1, dir1, from_seq1 in self._stop_routes.get(from_stop, []):
            for seq, code, _ in self._service_stops.get((svc1, dir1), []):
                if seq <= from_seq1:
                    continue
                sc1 = seq - from_seq1
                if sc1 > N:
                    break
                if code not in reachable or reachable[code][2] > sc1:
                    reachable[code] = (svc1, dir1, sc1)

        # Stops that can reach to_stop on a single leg
        can_reach: dict[str, tuple] = {}
        for svc2, dir2, to_seq2 in self._stop_routes.get(to_stop, []):
            for seq, code, _ in reversed(self._service_stops.get((svc2, dir2), [])):
                if seq >= to_seq2:
                    continue
                sc2 = to_seq2 - seq
                if sc2 > N:
                    break
                if code not in can_reach or can_reach[code][2] > sc2:
                    can_reach[code] = (svc2, dir2, sc2)

        for xfer in set(reachable) & set(can_reach) - {from_stop, to_stop}:
            svc1, dir1, sc1 = reachable[xfer]
            svc2, dir2, sc2 = can_reach[xfer]
            if svc1 == svc2 and dir1 == dir2:
                continue  # same service — no real transfer
            total = sc1 + sc2
            options.append({
                "legs": [
                    {"service": svc1, "direction": dir1,
                     "from_stop": from_stop, "to_stop": xfer, "stops_count": sc1},
                    {"service": svc2, "direction": dir2,
                     "from_stop": xfer, "to_stop": to_stop, "stops_count": sc2},
                ],
                "transfers": 1, "total_stops": total,
            })

        options.sort(key=lambda o: (o["transfers"], o["total_stops"]))

        # Deduplicate by (service chain)
        seen: set[tuple] = set()
        deduped: list[dict] = []
        for opt in options:
            key = tuple(
                f"{l['service']}-{l['direction']}-{l['from_stop']}-{l['to_stop']}"
                for l in opt["legs"]
            )
            if key not in seen:
                seen.add(key)
                deduped.append(opt)

        return deduped[:5]


_route_graph = _RouteGraph()


def _upsert_routes(pages: list[list[dict]]) -> int:
    """Write the route graph; runs in a worker thread (~26,000 rows)."""
    total = 0
    db_raw = SessionLocal()
    try:
        # Preload existing rows once — the route graph is ~26,000 rows, so
        # a per-row SELECT made this endpoint take minutes.
        by_key: dict[tuple, BusRoute] = {
            (b.service_no, b.direction, b.stop_sequence): b
            for b in db_raw.query(BusRoute).all()
        }
        for rows in pages:
            for r in rows:
                svc = r.get("ServiceNo", "")
                direction = r.get("Direction", 1)
                seq = r.get("StopSequence", 0)
                code = r.get("BusStopCode", "")
                if not svc or not code:
                    continue
                existing = by_key.get((svc, direction, seq))
                if existing:
                    existing.bus_stop_code = code
                    existing.distance_km = r.get("Distance")
                    existing.synced_at = datetime.utcnow()
                else:
                    row = BusRoute(
                        service_no=svc, direction=direction,
                        stop_sequence=seq, bus_stop_code=code,
                        distance_km=r.get("Distance"),
                    )
                    db_raw.add(row)
                    by_key[(svc, direction, seq)] = row
                total += 1
            db_raw.commit()
    finally:
        db_raw.close()
    return total


@router.post("/routes/sync")
async def sync_routes(admin: User = Depends(require_admin)) -> dict:
    """Sync the full LTA bus route graph (all services × all stops) into the DB. Admin only."""
    pages = await _lta_pages("BusRoutes")
    total = await asyncio.to_thread(_upsert_routes, pages)
    _route_graph.invalidate()
    return {"status": "ok", "routes_synced": total}


@router.get("/routes/{service_no}")
def get_route_stops(service_no: str = Path(..., max_length=8), db: Session = Depends(get_db)) -> dict:
    """Return all stops for a bus service in sequence, for each direction."""
    service_no = _check_service_no(service_no)
    directions = []
    for direction in [1, 2]:
        rows = (
            db.query(BusRoute, BusStop)
            .outerjoin(BusStop, BusStop.bus_stop_code == BusRoute.bus_stop_code)
            .filter(BusRoute.service_no == service_no, BusRoute.direction == direction)
            .order_by(BusRoute.stop_sequence)
            .all()
        )
        if rows:
            directions.append({
                "direction": direction,
                "stops": [
                    {
                        "sequence":    r.BusRoute.stop_sequence,
                        "code":        r.BusRoute.bus_stop_code,
                        "name":        r.BusStop.description if r.BusStop else None,
                        "road":        r.BusStop.road_name   if r.BusStop else None,
                        "distance_km": r.BusRoute.distance_km,
                    }
                    for r in rows
                ],
            })
    if not directions:
        raise HTTPException(
            status_code=404,
            detail=f"No route data for service {service_no}. Call POST /api/routes/sync first.",
        )
    return {"service_no": service_no, "directions": directions}


@router.get("/journey/plan")
async def plan_journey(
    background_tasks: BackgroundTasks,
    from_code: str = Query(..., max_length=10, description="Origin bus stop code"),
    to_code: str = Query(..., max_length=10, description="Destination bus stop code"),
    depart_at: str | None = Query(None, max_length=40, description="Plan for a future SGT time 'YYYY-MM-DDTHH:MM'"),
    db: Session = Depends(get_db_connected),  # pool wait off the event loop
) -> dict:
    """
    Plan a journey between two bus stops.

    Returns up to 3 route options with live LTA arrival times and AI adjustments.
    Each option shows legs (bus rides), wait times, estimated ride times, and
    a last-bus warning when a service is running its final departure.
    """
    from_code = _check_stop_code(from_code)
    to_code = _check_stop_code(to_code)
    if from_code == to_code:
        raise HTTPException(status_code=400, detail="Origin and destination must be different stops.")

    route_count = db.query(func.count(BusRoute.id)).scalar() or 0
    if not route_count:
        raise HTTPException(
            status_code=503,
            detail="Route data not synced yet. Call POST /api/routes/sync first.",
        )

    def stop_info(code: str) -> dict:
        s = db.query(BusStop).filter_by(bus_stop_code=code).first()
        return {
            "code": code,
            "name": s.description if s else code,
            "road": s.road_name if s else "",
            "lat":  s.latitude  if s else None,
            "lng":  s.longitude if s else None,
        }

    from_info = stop_info(from_code)
    to_info   = stop_info(to_code)

    await _route_graph.ensure_loaded(db)
    raw_options = _route_graph.find_journeys(from_code, to_code, db)
    if not raw_options:
        return {
            "from": from_info, "to": to_info, "options": [],
            "message": "No direct or 1-transfer route found. Try nearby stops.",
        }

    now, sgt, is_future, planned_for = _resolve_plan_time(depart_at)

    # Fetch live arrivals for all unique boarding stops (concurrent). Must
    # cover the same slice that gets built below (raw_options[:5]) — a
    # narrower slice here silently leaves options 4–5 with no live data.
    unique_boards = {leg["from_stop"] for opt in raw_options[:5] for leg in opt["legs"]}

    async def _fetch(code: str) -> tuple[str, dict | None]:
        try:
            payload, _ = await _call_lta(code)
            return code, payload
        except Exception:
            return code, None

    # Live arrivals only exist for "now"; skip the fetch for future trips.
    if is_future:
        arrivals_cache: dict[str, dict | None] = {}
    else:
        fetched = await asyncio.gather(*[_fetch(c) for c in unique_boards])
        arrivals_cache = dict(fetched)

    def enrich_leg(leg: dict, earliest_board: datetime | None = None) -> dict:
        svc      = leg["service"]
        board    = leg["from_stop"]
        alight   = leg["to_stop"]
        sc       = leg["stops_count"]
        est_ride = max(2, sc * 2)  # ~2 min per stop

        wait_min         = None
        lta_arrival      = None
        lta_arrival_sgt  = None
        ai_arrival_str   = None
        ai_arrival_sgt   = None
        ai_adj_sec       = 0
        buses_available  = 0
        is_last_bus      = False
        is_transfer_wait = earliest_board is not None

        board_ref = earliest_board or now

        lta_data = arrivals_cache.get(board)
        if lta_data:
            for sv in lta_data.get("Services", []):
                if sv.get("ServiceNo") != svc:
                    continue
                # Parse all real near-future arrivals; the LTA API returns a
                # "1900-01-01T00:00:00+08:00" sentinel when no bus is scheduled,
                # so a raw truthiness check would wrongly count it as a bus.
                ests: list[tuple] = []
                for slot_key in ["NextBus", "NextBus2", "NextBus3"]:
                    b = sv.get(slot_key) or {}
                    est = _parse_lta_dt(b.get("EstimatedArrival"))
                    if est and est > now - timedelta(seconds=90):
                        ests.append((est, b))
                buses_available = len(ests)

                # First catchable bus at or after board_ref (90s grace period);
                # if none is catchable, fall back to the earliest real bus so the
                # last-bus time is still shown rather than left blank.
                chosen_bus, chosen_est = None, None
                for est, b in ests:
                    if est >= board_ref - timedelta(seconds=90):
                        chosen_bus, chosen_est = b, est
                        break
                if chosen_est is None and ests:
                    chosen_est, chosen_bus = ests[0]

                if chosen_est:
                    wait_sec = (chosen_est - board_ref).total_seconds()
                    wait_min = max(0, int(wait_sec / 60))

                    # Distance is a model feature now, so the old manual taper
                    # (×0.25 / ×0.6) is gone — it's learned from data.
                    adj = global_model.predict(
                        hour=sgt.hour, day_of_week=sgt.weekday(),
                        bus_load=chosen_bus.get("Load", "SEA"),
                        bus_type=chosen_bus.get("Type", "SD"),
                        service_no=svc, stop_code=board,
                        wait_sec=wait_sec,
                    )
                    if wait_sec > 0:
                        adj = max(-0.5 * wait_sec, adj)
                    ai_adj_sec = round(adj)

                    lta_arrival     = chosen_est.isoformat()
                    lta_arrival_sgt = _sgt_iso(chosen_est)
                    ai_arrival_str  = (chosen_est + timedelta(seconds=adj)).isoformat()
                    ai_arrival_sgt  = _sgt_iso(chosen_est + timedelta(seconds=adj))

                is_last_bus = buses_available <= 1
                break

        # service_operating: only mark False during known off-hours (1–5 am)
        # when the API confirmed no buses at that specific board stop.
        # Outside those hours, "no buses in LTA window" does NOT mean the
        # service isn't running — the board stop may differ from the user's
        # current stop, or the next bus may simply be outside the API's
        # prediction window. Showing the route with wait_min=None is better
        # than hiding a genuinely running service.
        api_responded = lta_data is not None
        if not is_future and (1 <= sgt.hour < 5) and api_responded and buses_available == 0:
            service_operating = False
        else:
            service_operating = True

        brd = db.query(BusStop).filter_by(bus_stop_code=board).first()
        alt = db.query(BusStop).filter_by(bus_stop_code=alight).first()

        # Waypoints: all intermediate bus stops along the route so the map
        # draws the actual path rather than a straight line.
        waypoints: list[dict] = []
        try:
            board_seq = db.query(BusRoute.stop_sequence).filter_by(
                service_no=svc, direction=leg["direction"], bus_stop_code=board
            ).scalar()
            alight_seq = db.query(BusRoute.stop_sequence).filter_by(
                service_no=svc, direction=leg["direction"], bus_stop_code=alight
            ).scalar()
            if board_seq is not None and alight_seq is not None:
                lo, hi = min(board_seq, alight_seq), max(board_seq, alight_seq)
                wp_rows = (
                    db.query(BusStop.latitude, BusStop.longitude)
                    .join(BusRoute, BusRoute.bus_stop_code == BusStop.bus_stop_code)
                    .filter(
                        BusRoute.service_no == svc,
                        BusRoute.direction == leg["direction"],
                        BusRoute.stop_sequence.between(lo, hi),
                    )
                    .order_by(BusRoute.stop_sequence)
                    .all()
                )
                waypoints = [
                    {"lat": r.latitude, "lng": r.longitude}
                    for r in wp_rows if r.latitude and r.longitude
                ]
        except Exception:
            pass

        return {
            "service_no":        svc,
            "direction":         leg["direction"],
            "board_stop":        {"code": board,  "name": brd.description if brd else board,  "road": brd.road_name if brd else "",
                                  "lat": brd.latitude  if brd else None, "lng": brd.longitude if brd else None},
            "alight_stop":       {"code": alight, "name": alt.description if alt else alight, "road": alt.road_name if alt else "",
                                  "lat": alt.latitude  if alt else None, "lng": alt.longitude if alt else None},
            "stops_count":       sc,
            "est_ride_min":      est_ride,
            "wait_min":          wait_min,
            "lta_arrival":       lta_arrival,
            "lta_arrival_sgt":   lta_arrival_sgt,
            "ai_arrival":        ai_arrival_str,
            "ai_arrival_sgt":    ai_arrival_sgt,
            "ai_adj_sec":        ai_adj_sec,
            "buses_available":   buses_available,
            "is_last_bus_soon":  is_last_bus,
            "is_transfer_wait":  is_transfer_wait,
            "service_operating": service_operating,
            "waypoints":         waypoints,
        }

    options = []
    unavailable: list[dict] = []
    for raw in raw_options[:5]:
        legs = []
        cumulative_mins = 0
        for i, raw_leg in enumerate(raw["legs"]):
            earliest = None if i == 0 else now + timedelta(minutes=cumulative_mins + 2)
            leg = enrich_leg(raw_leg, earliest)
            legs.append(leg)
            cumulative_mins += (leg.get("wait_min") or 5) + leg["est_ride_min"]
        dead_legs = [l for l in legs if not l.get("service_operating", True)]
        if dead_legs:
            # Collect as unavailable so the frontend can explain the gap
            services = " + ".join(l["service_no"] for l in dead_legs)
            unavailable.append({
                "transfers": raw["transfers"],
                "legs": legs,
                "unavailable_reason": f"Bus {services} not running right now",
            })
            continue
        total_min = sum(
            (l.get("wait_min") or 5) + l["est_ride_min"] for l in legs
        ) + raw["transfers"] * 3
        options.append({
            "transfers":           raw["transfers"],
            "total_est_min":       total_min,
            "has_last_bus_warning": any(l["is_last_bus_soon"] for l in legs),
            "legs":                legs,
        })

    # Drop redundant transfers: if a one-bus option already uses service X, then a
    # transfer option whose first bus is also X is pointless (you'd just stay on X).
    direct_services = {
        o["legs"][0]["service_no"] for o in options if len(o["legs"]) == 1
    }
    pruned = [
        o for o in options
        if len(o["legs"]) == 1 or o["legs"][0]["service_no"] not in direct_services
    ]
    if pruned:
        options = pruned

    background_tasks.add_task(_inc_activity, "journey_plan")
    return {"from": from_info, "to": to_info, "options": options, "unavailable": unavailable[:3],
            "is_future": is_future, "planned_for": planned_for}


# ── Multimodal journey planner ───────────────────────────────────────────────

@router.get("/journey/multimodal")
async def plan_multimodal(
    background_tasks: BackgroundTasks,
    from_lat:  float = Query(..., ge=-90,   le=90),
    from_lng:  float = Query(..., ge=-180,  le=180),
    to_lat:    float = Query(..., ge=-90,   le=90),
    to_lng:    float = Query(..., ge=-180,  le=180),
    from_name: str   = Query("Origin", max_length=200),
    to_name:   str   = Query("Destination", max_length=200),
    depart_at: str | None = Query(None, max_length=40, description="Plan for a future SGT time 'YYYY-MM-DDTHH:MM'"),
    db: Session = Depends(get_db_connected),  # pool wait off the event loop
) -> dict:
    """
    Plan a journey between two coordinates using bus and/or MRT.

    Bus options try multiple origin/destination stops within walking distance
    so the best alighting stop is chosen, not just the nearest to the pin.
    If the nearest MRT station is >600 m away, a bus feeder leg is inserted.
    Walk speed assumed 80 m/min.
    """
    import math as _math
    from mrt_data import nearest_station, find_mrt_path, mrt_wait_min, STATIONS

    WALK_MPS         = 80.0   # m/min
    MRT_FEEDER_THRESHOLD = 600  # m — beyond this, try a bus to the station

    def _hav(lat1, lng1, lat2, lng2) -> float:
        r = 6371000.0
        p1, p2 = _math.radians(lat1), _math.radians(lat2)
        dp = _math.radians(lat2 - lat1)
        dl = _math.radians(lng2 - lng1)
        a = _math.sin(dp / 2) ** 2 + _math.cos(p1) * _math.cos(p2) * _math.sin(dl / 2) ** 2
        return 2 * r * _math.asin(_math.sqrt(a))

    def _stops_within(lat, lng, max_m: float, limit: int = 10) -> list[tuple]:
        """Return [(BusStop, dist_m)] sorted by distance, within max_m metres."""
        box = max(0.006, max_m / 80000)
        cands = db.query(BusStop).filter(
            BusStop.latitude.isnot(None),
            BusStop.latitude.between(lat - box, lat + box),
            BusStop.longitude.between(lng - box, lng + box),
        ).all()
        scored = sorted(
            [(s, _hav(lat, lng, s.latitude, s.longitude)) for s in cands],
            key=lambda x: x[1],
        )
        return [(s, d) for s, d in scored if d <= max_m][:limit]

    def _walk_leg(from_n: str, to_n: str, dist_m: float,
                  from_lat=None, from_lng=None, to_lat=None, to_lng=None) -> dict:
        return {
            "type": "walk",
            "from_name":  from_n,
            "to_name":    to_n,
            "distance_m": round(dist_m),
            "walk_min":   max(1, round(dist_m / WALK_MPS)),
            "from_lat": from_lat, "from_lng": from_lng,
            "to_lat":   to_lat,   "to_lng":   to_lng,
        }

    now, sgt, is_future, planned_for = _resolve_plan_time(depart_at)
    route_count = db.query(func.count(BusRoute.id)).scalar() or 0

    if route_count:
        await _route_graph.ensure_loaded(db)

    # ── Phase 1: collect raw route plans ─────────────────────
    # Bus: try top-4 origin stops × all dest stops within 900 m
    origin_stops = _stops_within(from_lat, from_lng, 500, 4)
    dest_stops   = _stops_within(to_lat,   to_lng,   900, 10)

    MAX_DEST_WALK_M = 1200  # Don't suggest a route whose final walk exceeds this

    raw_bus_plans: list[tuple] = []  # (raw_opt, o_stop, o_dist, d_stop, d_dist)
    seen_keys: set[tuple] = set()
    if route_count and origin_stops and dest_stops:
        for (o_stop, o_dist), (d_stop, d_dist) in itertools.product(origin_stops, dest_stops):
            if len(raw_bus_plans) >= 6:
                break
            for raw in _route_graph.find_journeys(o_stop.bus_stop_code, d_stop.bus_stop_code, db)[:2]:
                key = tuple(f"{l['service']}-{l['direction']}" for l in raw["legs"])
                if key not in seen_keys:
                    seen_keys.add(key)
                    raw_bus_plans.append((raw, o_stop, o_dist, d_stop, d_dist))

    # MRT: find nearest station; if walk too far, find bus feeder to station
    origin_mrt = nearest_station(from_lat, from_lng, max_m=2000)
    dest_mrt   = nearest_station(to_lat,   to_lng,   max_m=2000)
    # (feeder_raw, o_stop, o_walk_m, mrt_adj_stop, mrt_adj_walk_m)
    mrt_feeder: tuple | None = None
    # Destination-side feeder: (feeder_raw, mrt_adj_stop, mrt_adj_walk_m, d_stop, d_walk_m)
    dest_feeder: tuple | None = None

    if origin_mrt and route_count:
        o_code, o_dist_mrt = origin_mrt
        if o_dist_mrt > MRT_FEEDER_THRESHOLD and origin_stops:
            mrt_lat = STATIONS[o_code]["lat"]
            mrt_lng = STATIONS[o_code]["lng"]
            mrt_adj = _stops_within(mrt_lat, mrt_lng, 350, 6)
            for (o_stop, o_walk) in origin_stops:
                for (mrt_stop, mrt_walk) in mrt_adj:
                    feeders = _route_graph.find_journeys(
                        o_stop.bus_stop_code, mrt_stop.bus_stop_code, db
                    )
                    direct = [f for f in feeders if f["transfers"] == 0]
                    if direct:
                        mrt_feeder = (direct[0], o_stop, o_walk, mrt_stop, mrt_walk)
                        break
                if mrt_feeder:
                    break

    if dest_mrt and route_count:
        d_code, d_dist_mrt = dest_mrt
        if d_dist_mrt > MRT_FEEDER_THRESHOLD and dest_stops:
            mrt_lat = STATIONS[d_code]["lat"]
            mrt_lng = STATIONS[d_code]["lng"]
            mrt_adj = _stops_within(mrt_lat, mrt_lng, 350, 6)
            # Board a bus near the destination MRT, ride to a stop near the destination.
            for (mrt_stop, mrt_walk) in mrt_adj:
                for (d_stop, d_walk) in dest_stops:
                    feeders = _route_graph.find_journeys(
                        mrt_stop.bus_stop_code, d_stop.bus_stop_code, db
                    )
                    direct = [f for f in feeders if f["transfers"] == 0]
                    if direct:
                        dest_feeder = (direct[0], mrt_stop, mrt_walk, d_stop, d_walk)
                        break
                if dest_feeder:
                    break

    # ── Phase 2: fetch LTA arrivals for all boarding stops ───
    # Insertion-ordered dedup (dict keys) so best-first plans keep priority when
    # the fan-out is capped below.
    unique_boards: dict[str, None] = {}
    # Same slice as the option-build loop below (raw_bus_plans[:4]) so every
    # returned option has live arrivals available.
    for raw, *_ in raw_bus_plans[:4]:
        for leg in raw["legs"]:
            unique_boards[leg["from_stop"]] = None
    if mrt_feeder:
        for leg in mrt_feeder[0]["legs"]:
            unique_boards[leg["from_stop"]] = None
    if dest_feeder:
        for leg in dest_feeder[0]["legs"]:
            unique_boards[leg["from_stop"]] = None

    async def _fetch(c):
        try: return c, (await _call_lta(c))[0]
        except: return c, None

    # Cap the upstream fan-out per request so a single multimodal query can't
    # amplify into many LTA calls. The boarding stops of the chosen options come
    # first (raw_bus_plans is best-first), so the cap only drops marginal extras.
    _MAX_BOARD_FETCH = 8
    boards = list(unique_boards)[:_MAX_BOARD_FETCH]

    # Live arrivals only exist for "now" — for a future trip there is nothing to
    # fetch, so leg waits degrade to schedule-based estimates (wait_min = None).
    arr_cache: dict[str, dict | None] = {} if is_future else dict(
        await asyncio.gather(*[_fetch(c) for c in boards])
    )

    # ── enrich_bus_leg (uses arr_cache closure) ───────────────
    def enrich_bus_leg(raw_leg: dict, earliest_board=None) -> dict:
        svc    = raw_leg["service"]
        board  = raw_leg["from_stop"]
        alight = raw_leg["to_stop"]
        sc     = raw_leg["stops_count"]
        board_ref = earliest_board or now
        wait_min = None; lta_arr = None; ai_arr_s = None
        lta_arr_sgt = None; ai_arr_sgt = None
        ai_adj = 0; buses_avail = 0; last_bus = False
        next_wait_min = None

        lta_data = arr_cache.get(board)
        if lta_data:
            for sv in lta_data.get("Services", []):
                if sv.get("ServiceNo") != svc: continue
                # Parse all real near-future arrivals; ignore the LTA
                # "1900-01-01T00:00:00+08:00" no-bus sentinel.
                ests: list[tuple] = []
                for sk in ["NextBus", "NextBus2", "NextBus3"]:
                    b = sv.get(sk) or {}
                    e = _parse_lta_dt(b.get("EstimatedArrival"))
                    if e and e > now - timedelta(seconds=90):
                        ests.append((e, b))
                buses_avail = len(ests)
                chosen_b, chosen_e = None, None
                for e, b in ests:
                    if e >= board_ref - timedelta(seconds=90):
                        chosen_b, chosen_e = b, e; break
                if chosen_e is None and ests:
                    chosen_e, chosen_b = ests[0]
                if chosen_e:
                    ws = (chosen_e - board_ref).total_seconds()
                    wait_min = max(0, int(ws / 60))
                    # Distance is a model feature now — no manual taper needed.
                    adj = global_model.predict(
                        hour=sgt.hour, day_of_week=sgt.weekday(),
                        bus_load=chosen_b.get("Load", "SEA"),
                        bus_type=chosen_b.get("Type", "SD"),
                        service_no=svc, stop_code=board,
                        wait_sec=ws,
                    )
                    if ws > 0: adj = max(-0.5 * ws, adj)
                    ai_adj = round(adj)
                    lta_arr     = chosen_e.isoformat()
                    lta_arr_sgt = _sgt_iso(chosen_e)
                    ai_arr_s    = (chosen_e + timedelta(seconds=adj)).isoformat()
                    ai_arr_sgt  = _sgt_iso(chosen_e + timedelta(seconds=adj))
                    # The bus after the chosen one — used for "if you miss it" info
                    later = [e for e, _ in ests if e > chosen_e]
                    if later:
                        next_wait_min = max(0, int((later[0] - board_ref).total_seconds() / 60))
                last_bus = buses_avail <= 1; break

        api_responded = lta_data is not None
        if not is_future and (1 <= sgt.hour < 5) and api_responded and buses_avail == 0:
            service_operating = False
        else:
            service_operating = True

        brd = db.query(BusStop).filter_by(bus_stop_code=board).first()
        alt = db.query(BusStop).filter_by(bus_stop_code=alight).first()

        waypoints: list[dict] = []
        try:
            board_seq = db.query(BusRoute.stop_sequence).filter_by(
                service_no=svc, direction=raw_leg["direction"], bus_stop_code=board
            ).scalar()
            alight_seq = db.query(BusRoute.stop_sequence).filter_by(
                service_no=svc, direction=raw_leg["direction"], bus_stop_code=alight
            ).scalar()
            if board_seq is not None and alight_seq is not None:
                lo, hi = min(board_seq, alight_seq), max(board_seq, alight_seq)
                wp_rows = (
                    db.query(BusStop.latitude, BusStop.longitude)
                    .join(BusRoute, BusRoute.bus_stop_code == BusStop.bus_stop_code)
                    .filter(
                        BusRoute.service_no == svc,
                        BusRoute.direction == raw_leg["direction"],
                        BusRoute.stop_sequence.between(lo, hi),
                    )
                    .order_by(BusRoute.stop_sequence)
                    .all()
                )
                waypoints = [
                    {"lat": r.latitude, "lng": r.longitude}
                    for r in wp_rows if r.latitude and r.longitude
                ]
        except Exception:
            pass

        return {
            "type": "bus",
            "service_no": svc, "direction": raw_leg["direction"],
            "board_stop":  {"code": board,  "name": brd.description if brd else board,
                            "lat": brd.latitude  if brd else None, "lng": brd.longitude if brd else None},
            "alight_stop": {"code": alight, "name": alt.description if alt else alight,
                            "lat": alt.latitude  if alt else None, "lng": alt.longitude if alt else None},
            "stops_count": sc, "est_ride_min": max(2, sc * 2),
            "wait_min": wait_min, "lta_arrival": lta_arr,
            "lta_arrival_sgt": lta_arr_sgt,
            "ai_arrival": ai_arr_s, "ai_arrival_sgt": ai_arr_sgt,
            "ai_adj_sec": ai_adj,
            "buses_available": buses_avail, "is_last_bus_soon": last_bus,
            "next_wait_min": next_wait_min,
            "is_transfer_wait": earliest_board is not None,
            "service_operating": service_operating,
            "waypoints": waypoints,
        }

    def _catch_verdict(legs: list[dict]) -> dict | None:
        """'Should I run?' — compare the walk to the first stop against the live
        bus wait. Only meaningful when the option starts with walk → bus."""
        if len(legs) < 2 or legs[0].get("type") != "walk" or legs[1].get("type") != "bus":
            return None
        first_bus = legs[1]
        if first_bus.get("wait_min") is None:
            return None
        margin = first_bus["wait_min"] - legs[0]["walk_min"]
        if margin >= 2:
            status = "make"
        elif margin >= 0:
            status = "tight"
        else:
            status = "miss"
        return {
            "status": status,
            "margin_min": margin,
            "walk_min": legs[0]["walk_min"],
            "service_no": first_bus["service_no"],
            "next_wait_min": first_bus.get("next_wait_min"),
        }

    # ── Phase 3: build options ────────────────────────────────
    options: list[dict] = []
    unavailable: list[dict] = []

    # Bus options (up to 3)
    for raw, o_stop, o_dist, d_stop, d_dist in raw_bus_plans[:4]:
        walk_in  = _walk_leg(from_name, o_stop.description or o_stop.bus_stop_code, o_dist,
                              from_lat=from_lat, from_lng=from_lng,
                              to_lat=o_stop.latitude, to_lng=o_stop.longitude)
        walk_out = _walk_leg(d_stop.description or d_stop.bus_stop_code, to_name, d_dist,
                              from_lat=d_stop.latitude, from_lng=d_stop.longitude,
                              to_lat=to_lat, to_lng=to_lng)
        legs: list[dict] = [walk_in]
        cum = walk_in["walk_min"]
        for i, rl in enumerate(raw["legs"]):
            earliest = None if i == 0 else now + timedelta(minutes=cum + 2)
            bl = enrich_bus_leg(rl, earliest)
            legs.append(bl)
            cum += (bl.get("wait_min") or 5) + bl["est_ride_min"]
        legs.append(walk_out)
        dead_legs = [l for l in legs if l.get("type") == "bus" and not l.get("service_operating", True)]
        if dead_legs:
            services = " + ".join(l["service_no"] for l in dead_legs)
            unavailable.append({
                "mode": "bus",
                "transfers": raw["transfers"],
                "legs": legs,
                "unavailable_reason": f"Bus {services} not running right now",
            })
            continue
        total = (
            walk_in["walk_min"]
            + sum((l.get("wait_min") or 5) + l["est_ride_min"] for l in legs if l["type"] == "bus")
            + walk_out["walk_min"]
            + raw["transfers"] * 3
        )
        options.append({
            "mode": "bus",
            "transfers": raw["transfers"],
            "total_est_min": total,
            "has_last_bus_warning": any(l.get("is_last_bus_soon") for l in legs if l["type"] == "bus"),
            "train_alert": False,
            "catch": _catch_verdict(legs),
            "legs": legs,
        })

    # MRT option (with bus feeder if applicable)
    # Skip entirely during the hours MRT is definitely not running (1am–5am SGT)
    mrt_running = not (1 <= sgt.hour <= 4)
    if origin_mrt and dest_mrt and not mrt_running:
        unavailable.append({
            "mode": "mrt",
            "transfers": 0,
            "legs": [],
            "unavailable_reason": "MRT not running (resumes ~5:30am)",
        })
    if origin_mrt and dest_mrt and mrt_running:
        o_code, o_dist_mrt = origin_mrt
        d_code, d_dist_mrt = dest_mrt
        mrt_legs = find_mrt_path(o_code, d_code)

        if mrt_legs is not None:
            enriched_mrt: list[dict] = []
            for i, ml in enumerate(mrt_legs):
                wait = mrt_wait_min(ml["line"], sgt.hour, sgt.weekday()) if i == 0 else 3
                enriched_mrt.append({**ml, "wait_min": wait})

            train_alerts: set[str] = set()
            try:
                async with httpx.AsyncClient(timeout=5) as hc:
                    r = await hc.get(
                        f"{LTA_BASE_URL}/TrainServiceAlerts",
                        headers={"AccountKey": LTA_API_KEY},
                    )
                    if r.status_code == 200:
                        for msg in r.json().get("value", {}).get("AffectedSegments", []):
                            train_alerts.add(msg.get("Line", ""))
            except Exception:
                pass

            lines_used = {l["line"] for l in enriched_mrt}

            # ── Origin side: bus feeder → MRT, or a direct walk to the station ──
            in_legs: list[dict] = []
            in_xfers = 0
            if mrt_feeder:
                f_raw, f_o, f_o_walk, f_board, f_board_walk = mrt_feeder
                walk_in_f = _walk_leg(from_name, f_o.description or f_o.bus_stop_code, f_o_walk)
                walk_xfr  = _walk_leg(
                    f_board.description or f_board.bus_stop_code,
                    f"{STATIONS[o_code]['name']} MRT", f_board_walk,
                )
                feeder_legs: list[dict] = []
                cum = walk_in_f["walk_min"]
                for i, rl in enumerate(f_raw["legs"]):
                    earliest = None if i == 0 else now + timedelta(minutes=cum + 2)
                    bl = enrich_bus_leg(rl, earliest)
                    feeder_legs.append(bl)
                    cum += (bl.get("wait_min") or 5) + bl["est_ride_min"]
                first_feeder = feeder_legs[0] if feeder_legs else None
                if first_feeder is None or first_feeder.get("service_operating", True):
                    in_legs = [walk_in_f] + feeder_legs + [walk_xfr]
                    in_xfers = len(feeder_legs)
            if not in_legs:
                in_legs = [_walk_leg(from_name, f"{STATIONS[o_code]['name']} MRT", o_dist_mrt,
                                     from_lat=from_lat, from_lng=from_lng,
                                     to_lat=STATIONS[o_code]["lat"], to_lng=STATIONS[o_code]["lng"])]

            # ── Destination side: MRT → bus feeder → destination, or a walk ──
            out_legs: list[dict] = []
            out_xfers = 0
            out_walk_m = d_dist_mrt
            if dest_feeder:
                g_raw, g_board, g_board_walk, g_d, g_d_walk = dest_feeder
                walk_xfr2 = _walk_leg(
                    f"{STATIONS[d_code]['name']} MRT",
                    g_board.description or g_board.bus_stop_code, g_board_walk,
                )
                dfeeder_legs: list[dict] = []
                for i, rl in enumerate(g_raw["legs"]):
                    # Board ~ a few minutes after alighting the MRT; live timing is
                    # approximate here, so just nudge the first leg forward a little.
                    earliest = now + timedelta(minutes=8 + i * 5)
                    bl = enrich_bus_leg(rl, earliest)
                    dfeeder_legs.append(bl)
                first_dfeeder = dfeeder_legs[0] if dfeeder_legs else None
                if first_dfeeder is None or first_dfeeder.get("service_operating", True):
                    walk_out2 = _walk_leg(g_d.description or g_d.bus_stop_code, to_name, g_d_walk)
                    out_legs = [walk_xfr2] + dfeeder_legs + [walk_out2]
                    out_xfers = len(dfeeder_legs)
                    out_walk_m = max(g_board_walk, g_d_walk)
            if not out_legs:
                out_legs = [_walk_leg(f"{STATIONS[d_code]['name']} MRT", to_name, d_dist_mrt,
                                      from_lat=STATIONS[d_code]["lat"], from_lng=STATIONS[d_code]["lng"],
                                      to_lat=to_lat, to_lng=to_lng)]

            all_legs = in_legs + enriched_mrt + out_legs
            xfers = in_xfers + out_xfers + max(0, len(enriched_mrt) - 1)
            total = max(0, (
                sum((l.get("wait_min") or 0) + (l.get("walk_min") or l.get("est_ride_min") or 0)
                    for l in all_legs)
                + xfers * 5  # 5-min penalty per MRT transfer to discourage roundabout paths
            ))

            # Only mark unavailable if even WITH a feeder the final walk is too long
            # (i.e. no destination bus could get us close enough).
            if out_walk_m > MAX_DEST_WALK_M:
                unavailable.append({
                    "mode": "mrt",
                    "transfers": xfers,
                    "legs": all_legs,
                    "unavailable_reason": (
                        f"Nearest MRT ({STATIONS[d_code]['name']}) is "
                        f"{round(d_dist_mrt / 100) * 100:.0f} m from destination — "
                        "try a bus instead"
                    ),
                })
            else:
                options.append({
                    "mode": "mrt",
                    "transfers": xfers,
                    "total_est_min": total,
                    "has_last_bus_warning": any(
                        l.get("is_last_bus_soon") for l in all_legs if l.get("type") == "bus"
                    ),
                    "train_alert": bool(train_alerts & lines_used),
                    "catch": _catch_verdict(all_legs),
                    "legs": all_legs,
                })

    # ── Phase 4: prune redundant / poor options ──────────────
    def _bus_legs(opt):
        return [l for l in opt["legs"] if l.get("type") == "bus"]

    def _max_walk(opt):
        return max((l["distance_m"] for l in opt["legs"] if l.get("type") == "walk"),
                   default=0)

    # Services that get there on a single bus (no transfer).
    direct_services = {
        _bus_legs(o)[0]["service_no"]
        for o in options
        if o["mode"] == "bus" and len(_bus_legs(o)) == 1
    }

    def _is_redundant_transfer(opt):
        bl = _bus_legs(opt)
        # A transfer whose first bus already reaches the destination on its own
        # (e.g. ride 860 then change to 167, when 860 itself goes there).
        return len(bl) >= 2 and bl[0]["service_no"] in direct_services

    pruned = [o for o in options if not _is_redundant_transfer(o)]
    if pruned:
        options = pruned

    # Drop options that need an excessively long single walk when a shorter
    # alternative exists (e.g. a bus route ending in a long walk when another
    # option drops you much closer).
    short_walk = [o for o in options if _max_walk(o) <= MAX_DEST_WALK_M]
    if short_walk:
        options = short_walk

    options.sort(key=lambda o: (o["total_est_min"], o.get("transfers", 0)))

    background_tasks.add_task(_inc_activity, "multimodal_plan")
    return {
        "from": {"name": from_name, "lat": from_lat, "lng": from_lng},
        "to":   {"name": to_name,   "lat": to_lat,   "lng": to_lng},
        "options": options[:3],
        "unavailable": unavailable[:3],
        "is_future": is_future,
        "planned_for": planned_for,
    }


# ── Data overview ────────────────────────────────────────────────────────

@router.get("/data")
def get_data_overview(admin: User = Depends(require_admin), db: Session = Depends(get_db)) -> dict:
    """
    Returns a full database overview for the Data tab:
    - DB type (PostgreSQL or SQLite)
    - Row counts per table
    - Recent 20 arrival records
    - Closed tracking rows with computed delays
    - Monitored stops
    - ML model status
    """
    return _admin_serve("data", _compute_data_overview, db)


def _compute_data_overview(db: Session) -> dict:
    db_type = "PostgreSQL" if DATABASE_URL.startswith("postgresql") else "SQLite"

    # Table counts
    arrival_count  = db.query(func.count(BusArrivalRecord.id)).scalar() or 0
    tracking_count = db.query(func.count(BusTracking.id)).scalar() or 0
    stops_count    = db.query(func.count(BusStop.bus_stop_code)).scalar() or 0
    labeled_count  = db.query(func.count(BusArrivalRecord.id)).filter(
        BusArrivalRecord.delay_seconds.isnot(None)).scalar() or 0

    # Records collected since midnight SGT (UTC+8)
    _SGT = timezone(timedelta(hours=8))
    today_sgt_start = datetime.now(_SGT).replace(hour=0, minute=0, second=0, microsecond=0)
    today_utc_start = today_sgt_start.astimezone(timezone.utc).replace(tzinfo=None)
    records_today = db.query(func.count(BusArrivalRecord.id)).filter(
        BusArrivalRecord.collection_time >= today_utc_start
    ).scalar() or 0

    # Recent 20 arrival records with a known delay (arrived early or late)
    recent_rows = (
        db.query(BusArrivalRecord)
        .filter(BusArrivalRecord.delay_seconds.isnot(None))
        .order_by(BusArrivalRecord.collection_time.desc())
        .limit(20)
        .all()
    )
    recent = [
        {
            "id":               r.id,
            "bus_stop_code":    r.bus_stop_code,
            "bus_service":      r.bus_service,
            "collection_time":  r.collection_time.isoformat() if r.collection_time else None,
            "wait_seconds":     round(r.wait_seconds, 0) if r.wait_seconds else None,
            "delay_seconds":    round(r.delay_seconds, 1) if r.delay_seconds is not None else None,
            "hour_of_day":      r.hour_of_day,
            "day_of_week":      r.day_of_week,
            "bus_load":         r.bus_load,
            "bus_type":         r.bus_type,
            "is_peak":          r.is_peak,
        }
        for r in recent_rows
    ]

    # Recent closed tracking rows (ground-truth delays)
    closed_rows = (
        db.query(BusTracking)
        .filter_by(is_closed=True)
        .order_by(BusTracking.last_seen.desc())
        .limit(10)
        .all()
    )
    tracking = [
        {
            "bus_stop_code": t.bus_stop_code,
            "bus_service":   t.bus_service,
            "first_seen":    t.first_seen.isoformat() if t.first_seen else None,
            "delay_seconds": round(t.delay_seconds, 1) if t.delay_seconds is not None else None,
        }
        for t in closed_rows
    ]

    # Monitored stops (the ones the collector actually polls)
    monitored = [code for (code,) in db.query(MonitoredStop.bus_stop_code).filter(collected_stop_clause())]

    # ── Leaderboards (last 30 days, min 20 observations) ─────────────────
    thirty_days_ago = datetime.utcnow() - timedelta(days=30)

    top_buses_q = (
        db.query(
            BusArrivalRecord.bus_service,
            func.avg(BusArrivalRecord.delay_seconds).label("avg_delay"),
            func.count(BusArrivalRecord.id).label("n"),
        )
        .filter(
            BusArrivalRecord.delay_seconds.isnot(None),
            BusArrivalRecord.collection_time >= thirty_days_ago,
        )
        .group_by(BusArrivalRecord.bus_service)
        .having(func.count(BusArrivalRecord.id) >= 20)
        .order_by(func.avg(BusArrivalRecord.delay_seconds).desc())
        .limit(10)
        .all()
    )
    top_buses = [
        {"service": r.bus_service, "avg_delay_sec": round(r.avg_delay, 1), "n": r.n}
        for r in top_buses_q
    ]

    top_stops_q = (
        db.query(
            BusArrivalRecord.bus_stop_code,
            func.avg(BusArrivalRecord.delay_seconds).label("avg_delay"),
            func.count(BusArrivalRecord.id).label("n"),
        )
        .filter(
            BusArrivalRecord.delay_seconds.isnot(None),
            BusArrivalRecord.collection_time >= thirty_days_ago,
        )
        .group_by(BusArrivalRecord.bus_stop_code)
        .having(func.count(BusArrivalRecord.id) >= 20)
        .order_by(func.avg(BusArrivalRecord.delay_seconds).desc())
        .limit(10)
        .all()
    )
    # Enrich with stop names
    stop_codes = [r.bus_stop_code for r in top_stops_q]
    stop_name_map = {
        s.bus_stop_code: s.description
        for s in db.query(BusStop).filter(BusStop.bus_stop_code.in_(stop_codes)).all()
    }
    top_stops = [
        {
            "stop_code": r.bus_stop_code,
            "stop_name": stop_name_map.get(r.bus_stop_code, r.bus_stop_code),
            "avg_delay_sec": round(r.avg_delay, 1),
            "n": r.n,
        }
        for r in top_stops_q
    ]

    return {
        "database": {
            "type":           db_type,
            "arrival_records": arrival_count,
            "labeled_records": labeled_count,
            "tracking_rows":   tracking_count,
            "bus_stops":       stops_count,
            "records_today":   records_today,
        },
        "model":       global_model.status(),
        "monitored_stops": monitored,
        "leaderboard": {
            "top_buses": top_buses,
            "top_stops": top_stops,
        },
        "recent_records":  recent,
        "recent_tracking": tracking,
    }


# ── Checkpoint traffic ────────────────────────────────────────────────────────

_CHECKPOINTS = {
    "woodlands": {
        "name": "Woodlands Causeway",
        # Specific LTA camera IDs: checkpoint overhead, causeway SG side, approach road
        "camera_ids": ["2702", "2701", "2704"],
        "speed_radius_km": 10.0,
        "lat": 1.4476, "lng": 103.7679,
    },
    "tuas": {
        "name": "Tuas Second Link",
        # Specific LTA camera IDs: three closest to Tuas checkpoint
        "camera_ids": ["4713", "4703", "4712"],
        "speed_radius_km": 10.0,
        "lat": 1.3440, "lng": 103.6366,
    },
}
_cp_cache: dict | None = None
_cp_cache_ts: float = 0.0
_CP_CACHE_SEC = 60


def _haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    R = 6371.0
    φ1, φ2 = math.radians(lat1), math.radians(lat2)
    dφ = math.radians(lat2 - lat1)
    dλ = math.radians(lng2 - lng1)
    a = math.sin(dφ / 2) ** 2 + math.cos(φ1) * math.cos(φ2) * math.sin(dλ / 2) ** 2
    return R * 2 * math.asin(min(1.0, math.sqrt(a)))


def _cp_levels() -> dict:
    db = SessionLocal()
    try:
        return checkpoint_scorer.latest_levels(db)
    except Exception as exc:  # noqa: BLE001 — levels are extra; never fail the cameras
        logger.warning("checkpoint levels unavailable: %s", exc)
        return {}
    finally:
        db.close()


@router.get("/checkpoint/traffic")
async def checkpoint_traffic() -> dict:
    """Live LTA camera feeds, the scored traffic level per direction
    (`levels`: in = into Singapore, out = to JB; null = no reading in the last
    20 min) and the Marsiling carpark, for both checkpoints."""
    global _cp_cache, _cp_cache_ts
    now_ts = _time.time()
    if _cp_cache and (now_ts - _cp_cache_ts) < _CP_CACHE_SEC:
        return _cp_cache

    cameras_raw: list[dict] = []
    carpark_data: dict | None = None
    async with httpx.AsyncClient(timeout=15) as client:
        img_r, cp_r = await asyncio.gather(
            client.get("https://api.data.gov.sg/v1/transport/traffic-images"),
            client.get("https://api.data.gov.sg/v1/transport/carpark-availability"),
            return_exceptions=True,
        )
    # Each provider parse is guarded independently: gather's return_exceptions
    # only covers transport errors — a 200 with an HTML/garbage body (JSON
    # decode error), an empty carpark_info list, or string lot counts ("")
    # would otherwise 500 the whole endpoint (and, uncached, keep 500ing).
    if not isinstance(img_r, Exception) and img_r.status_code == 200:
        try:
            items = img_r.json().get("items", [])
            if items:
                for cam in items[0].get("cameras", []):
                    loc = cam.get("location", {})
                    cameras_raw.append({
                        "CameraID":  cam.get("camera_id", ""),
                        "ImageLink": cam.get("image", ""),
                        "Timestamp": cam.get("timestamp", ""),  # when LTA took the photo (SGT, ISO)
                        "Latitude":  loc.get("latitude", 0),
                        "Longitude": loc.get("longitude", 0),
                    })
        except Exception as exc:
            logger.warning("traffic-images payload unparseable: %s", exc)
    if not isinstance(cp_r, Exception) and cp_r.status_code == 200:
        try:
            items = cp_r.json().get("items", [])
            if items:
                for cp_entry in items[0].get("carpark_data", []):
                    if cp_entry.get("carpark_number") == "W11M":
                        infos = cp_entry.get("carpark_info") or [{}]
                        info = infos[0]
                        carpark_data = {
                            "id":         "W11M",
                            "name":       "Blk 29A Marsiling Dr MSCP",
                            "available":  int(info.get("lots_available") or 0),
                            "total":      int(info.get("total_lots") or 0),
                            "updated_at": cp_entry.get("update_datetime", ""),
                        }
                        break
        except Exception as exc:
            logger.warning("carpark-availability payload unparseable: %s", exc)

    out: dict = {"carpark": carpark_data}

    # Build a lookup dict: camera_id → normalised camera record
    cam_by_id = {c["CameraID"]: c for c in cameras_raw}
    levels = await asyncio.to_thread(_cp_levels)

    for key, cp in _CHECKPOINTS.items():
        # Pick only the explicitly configured camera IDs, in order
        cameras: list[dict] = []
        for cid in cp["camera_ids"]:
            c = cam_by_id.get(cid)
            if c:
                try:
                    d = _haversine_km(cp["lat"], cp["lng"], float(c["Latitude"]), float(c["Longitude"]))
                except (TypeError, ValueError):
                    d = 0.0
                cameras.append({"id": cid, "url": c["ImageLink"], "dist_km": round(d, 1),
                                "taken_at": c.get("Timestamp") or None})

        out[key] = {
            "name":    cp["name"],
            "cameras": cameras,
            "levels":  levels.get(key, {"in": None, "out": None}),
        }

    out["fetched_at"] = datetime.utcnow().isoformat()
    _cp_cache = out
    _cp_cache_ts = now_ts
    return out


_cp_hist_cache: dict[str, tuple[float, dict]] = {}


@router.get("/checkpoint/history")
def checkpoint_history(checkpoint: str = Query(..., pattern="^(woodlands|tuas)$"),
                       db: Session = Depends(get_db)) -> dict:
    """Typical traffic level per weekday × 30-min slot (SGT) for each direction,
    from the last 8 weeks of samples; `ready` once 28 days exist."""
    hit = _cp_hist_cache.get(checkpoint)
    if hit and _time.time() - hit[0] < 600:
        return hit[1]
    out = checkpoint_scorer.history_grid(db, checkpoint)
    _cp_hist_cache[checkpoint] = (_time.time(), out)
    return out


# ── Feedback ──────────────────────────────────────────────────────────────────

@router.post("/feedback")
def submit_feedback(
    request: Request,
    rating:  int | None = Query(None, ge=1, le=5),
    message: str | None = Query(None, max_length=2000),
    context: str | None = Query(None, max_length=50),
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> dict:
    """Accept feedback from app users. Auth optional — username captured if logged in."""
    if not rating and not message:
        raise HTTPException(status_code=422, detail="Provide at least a rating or a message.")

    # Rate-limit anonymous submissions: 5 per hour per IP. Must use the
    # XFF-aware helper: behind the local reverse proxy the raw socket peer is
    # 127.0.0.1 for every visitor, which would make this one shared bucket
    # for the whole site (and store a useless IP on the feedback row).
    ip = _client_ip(request)
    now_ts = _time.time()
    _fb_attempts[ip] = [t for t in _fb_attempts[ip] if now_ts - t < _FB_WINDOW_SEC]
    if len(_fb_attempts[ip]) >= _FB_LIMIT:
        raise HTTPException(status_code=429, detail="Too many feedback submissions. Try again later.")
    _fb_attempts[ip].append(now_ts)
    if len(_fb_attempts) > 5000:
        cutoff = now_ts - _FB_WINDOW_SEC
        for stale in [k for k, v in _fb_attempts.items() if not v or v[-1] < cutoff]:
            del _fb_attempts[stale]

    # Resolve username from token if present (best-effort, never blocks submission)
    username: str | None = None
    if authorization and authorization.startswith("Bearer "):
        token = authorization.removeprefix("Bearer ").strip()
        session = db.query(UserSession).filter_by(token_hash=token_hash(token)).first()
        if session:
            u = db.query(User).filter_by(id=session.user_id).first()
            if u:
                username = u.username
    ua = (request.headers.get("user-agent") or "")[:300] or None
    row = Feedback(rating=rating, message=message, context=context,
                   username=username, ip_address=ip, user_agent=ua)
    db.add(row)
    db.commit()
    return {"ok": True}


@router.get("/feedback")
def list_feedback(
    limit: int = Query(100, ge=1, le=500),
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict:
    """Return recent feedback entries. Admin only."""
    rows = (
        db.query(Feedback)
        .order_by(Feedback.submitted_at.desc())
        .limit(limit)
        .all()
    )
    # Enrich with email from the users table where available
    username_to_email: dict[str, str] = {}
    usernames = {r.username for r in rows if r.username}
    if usernames:
        users = db.query(User).filter(User.username.in_(usernames)).all()
        username_to_email = {u.username: u.email for u in users if u.email}

    return {
        "count": len(rows),
        "items": [
            {
                "id":           r.id,
                "rating":       r.rating,
                "message":      r.message,
                "context":      r.context,
                "username":     r.username,
                "email":        username_to_email.get(r.username) if r.username else None,
                "ip_address":   r.ip_address,
                "user_agent":   r.user_agent,
                "submitted_at": r.submitted_at.isoformat(),
            }
            for r in rows
        ],
    }


@router.delete("/feedback/{feedback_id}")
def delete_feedback(
    feedback_id: int,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict:
    """Delete a feedback entry. Admin only."""
    row = db.query(Feedback).filter_by(id=feedback_id).first()
    if row:
        db.delete(row)
        db.commit()
    return {"status": "deleted", "id": feedback_id}


# ── System notifications ───────────────────────────────────────────────────────

class NotificationIn(BaseModel):
    title: str = pydantic.Field(..., max_length=120)
    body: str | None = pydantic.Field(None, max_length=2000)
    level: str = pydantic.Field("info", pattern="^(info|warning|update)$")


@router.post("/notifications")
def create_notification(
    body: NotificationIn,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict:
    """Create a system notification broadcast to all users. Admin only."""
    notif = SystemNotification(title=body.title, body=body.body, level=body.level)
    db.add(notif)
    db.commit()
    db.refresh(notif)
    return {
        "id": notif.id,
        "title": notif.title,
        "body": notif.body,
        "level": notif.level,
        "created_at": notif.created_at.isoformat(),
    }


@router.delete("/notifications/{notif_id}")
def delete_notification(
    notif_id: int,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict:
    """Delete a system notification. Admin only."""
    row = db.query(SystemNotification).filter_by(id=notif_id).first()
    if row:
        db.delete(row)
        db.commit()
    return {"status": "deleted", "id": notif_id}


@router.get("/notifications")
def list_notifications(
    user: User | None = Depends(get_optional_user),
    db: Session = Depends(get_db),
) -> dict:
    """Return all system notifications, newest first, with unread count.

    Open to guests too: when not logged in the server has no read state, so
    everything comes back unread and the client tracks read/unread locally."""
    notifs = (
        db.query(SystemNotification)
        .order_by(SystemNotification.created_at.desc())
        .limit(50)
        .all()
    )
    seen_at = user.notifications_seen_at if user else None
    unread = sum(1 for n in notifs if seen_at is None or n.created_at > seen_at)
    return {
        "unread": unread,
        "items": [
            {
                "id":         n.id,
                "title":      n.title,
                "body":       n.body,
                "level":      n.level,
                "created_at": n.created_at.isoformat(),
                "popup_at":   n.popup_at.isoformat() if n.popup_at else None,
                "read":       seen_at is not None and n.created_at <= seen_at,
            }
            for n in notifs
        ],
    }


@router.post("/notifications/{notif_id}/popup")
def promote_notification_popup(
    notif_id: int,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict:
    """Re-broadcast a notification as a popup. Stamps popup_at = now so every
    client surfaces it once on next open, even if already read. Admin only."""
    n = db.query(SystemNotification).filter_by(id=notif_id).first()
    if not n:
        raise HTTPException(status_code=404, detail="Notification not found")
    n.popup_at = datetime.utcnow()
    db.commit()
    return {"status": "ok", "popup_at": n.popup_at.isoformat()}


@router.post("/notifications/mark-read")
def mark_notifications_read(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """Mark all notifications as read for the current user."""
    user.notifications_seen_at = datetime.utcnow()
    db.commit()
    return {"status": "ok"}


# ── Usage analytics ────────────────────────────────────────────────────────────

@router.get("/analytics")
def get_analytics(
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict:
    """Usage dashboard data. Admin only."""
    return _admin_serve("analytics", _compute_analytics, db)


def _compute_analytics(db: Session) -> dict:
    sgt_now = datetime.utcnow() + timedelta(hours=8)
    today     = sgt_now.strftime("%Y-%m-%d")
    yesterday = (sgt_now - timedelta(days=1)).strftime("%Y-%m-%d")
    cutoff_30d = (sgt_now - timedelta(days=29)).strftime("%Y-%m-%d")
    cutoff_7d  = (sgt_now - timedelta(days=6)).strftime("%Y-%m-%d")

    # ── Daily query totals (last 30 days) ─────────────────────────────────────
    daily_rows = (
        db.query(
            DailyActivity.date,
            func.sum(DailyActivity.count).label("total"),
        )
        .filter(DailyActivity.date >= cutoff_30d)
        .group_by(DailyActivity.date)
        .all()
    )
    daily_map: dict[str, int] = {r.date: int(r.total) for r in daily_rows}

    # Fill every day in the 30-day window (zeros for quiet days)
    series = []
    for i in range(29, -1, -1):
        d = (sgt_now - timedelta(days=i)).strftime("%Y-%m-%d")
        series.append({"date": d, "count": daily_map.get(d, 0)})

    today_queries     = daily_map.get(today, 0)
    yesterday_queries = daily_map.get(yesterday, 0)
    week_avg = (
        sum(daily_map.get((sgt_now - timedelta(days=i)).strftime("%Y-%m-%d"), 0) for i in range(1, 8))
        // 7
    )

    # ── Breakdown today by metric ──────────────────────────────────────────────
    today_breakdown_rows = (
        db.query(DailyActivity.metric, func.sum(DailyActivity.count).label("n"))
        .filter(DailyActivity.date == today)
        .group_by(DailyActivity.metric)
        .all()
    )
    today_breakdown = {r.metric: int(r.n) for r in today_breakdown_rows}

    # ── Top stops (last 7 days) ────────────────────────────────────────────────
    top_stops_rows = (
        db.query(
            DailyActivity.label,
            func.sum(DailyActivity.count).label("n"),
        )
        .filter(
            DailyActivity.metric == "arrivals",
            DailyActivity.date >= cutoff_7d,
            DailyActivity.label != "",
        )
        .group_by(DailyActivity.label)
        .order_by(func.sum(DailyActivity.count).desc())
        .limit(10)
        .all()
    )
    codes = [r.label for r in top_stops_rows]
    name_map = {
        s.bus_stop_code: s.description
        for s in db.query(BusStop).filter(BusStop.bus_stop_code.in_(codes)).all()
    }
    top_stops = [
        {"stop_code": r.label, "name": name_map.get(r.label, r.label), "count": int(r.n)}
        for r in top_stops_rows
    ]

    # ── Query totals by metric (today / 7d / 30d / all-time) ───────────────────
    def _metric_sum(metric: str, since: str | None = None, exact: str | None = None) -> int:
        qq = db.query(func.coalesce(func.sum(DailyActivity.count), 0)).filter(
            DailyActivity.metric == metric
        )
        if exact is not None:
            qq = qq.filter(DailyActivity.date == exact)
        elif since is not None:
            qq = qq.filter(DailyActivity.date >= since)
        return int(qq.scalar() or 0)

    metric_labels = {
        "arrivals":        "Arrival lookups",
        "journey_plan":    "Journey plans (stop→stop)",
        "multimodal_plan": "Journey plans (map)",
    }
    query_totals = [
        {
            "metric": m,
            "label":  label,
            "today":  _metric_sum(m, exact=today),
            "d7":     _metric_sum(m, since=cutoff_7d),
            "d30":    _metric_sum(m, since=cutoff_30d),
            "all":    _metric_sum(m),
        }
        for m, label in metric_labels.items()
    ]

    # ── Users ──────────────────────────────────────────────────────────────────
    total_users = db.query(func.count(User.id)).scalar() or 0
    active_sessions_30d = (
        db.query(func.count(UserSession.token_hash))
        .filter(UserSession.last_used >= datetime.utcnow() - timedelta(days=30))
        .scalar() or 0
    )
    # New sign-ups in the last 7 / 30 days
    new_7d = (
        db.query(func.count(User.id))
        .filter(User.created_at >= datetime.utcnow() - timedelta(days=7))
        .scalar() or 0
    )
    new_30d = (
        db.query(func.count(User.id))
        .filter(User.created_at >= datetime.utcnow() - timedelta(days=30))
        .scalar() or 0
    )
    by_provider_rows = (
        db.query(User.auth_provider, func.count(User.id))
        .group_by(User.auth_provider)
        .all()
    )
    by_provider = {(p or "password"): int(n) for p, n in by_provider_rows}

    # Per-user detail (newest first, capped). Favourites / saved journeys / last
    # active are joined in via cheap grouped lookups rather than N+1 queries.
    user_rows = db.query(User).order_by(User.created_at.desc()).limit(200).all()
    fav_counts = dict(
        db.query(UserFavourite.user_id, func.count(UserFavourite.id))
        .group_by(UserFavourite.user_id).all()
    )
    journey_counts = dict(
        db.query(SavedJourney.user_id, func.count(SavedJourney.id))
        .group_by(SavedJourney.user_id).all()
    )
    last_seen = dict(
        db.query(UserSession.user_id, func.max(UserSession.last_used))
        .group_by(UserSession.user_id).all()
    )
    users_list = [
        {
            "username":      u.username,
            "email":         u.email,
            "auth_provider": u.auth_provider or "password",
            "created_at":    u.created_at.isoformat() if u.created_at else None,
            "last_seen":     last_seen[u.id].isoformat() if last_seen.get(u.id) else None,
            "favourites":    int(fav_counts.get(u.id, 0)),
            "journeys":      int(journey_counts.get(u.id, 0)),
            "is_admin":      bool(getattr(u, "is_admin", False)),
        }
        for u in user_rows
    ]

    # ── Feedback ──────────────────────────────────────────────────────────────
    total_feedback = db.query(func.count(Feedback.id)).scalar() or 0
    avg_rating_raw = (
        db.query(func.avg(Feedback.rating))
        .filter(Feedback.rating.isnot(None))
        .scalar()
    )
    avg_rating = round(float(avg_rating_raw), 1) if avg_rating_raw else None

    return {
        "queries": {
            "today":     today_queries,
            "yesterday": yesterday_queries,
            "week_avg":  week_avg,
            "breakdown": today_breakdown,
            "series":    series,
            "totals":    query_totals,
        },
        "users": {
            "total":               total_users,
            "active_sessions_30d": active_sessions_30d,
            "new_7d":              new_7d,
            "new_30d":             new_30d,
            "by_provider":         by_provider,
            "list":                users_list,
        },
        "feedback": {
            "total":      total_feedback,
            "avg_rating": avg_rating,
        },
        "top_stops": top_stops,
    }


@router.get("/analytics/heatmap")
def get_punctuality_heatmap(
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict:
    """Average measured delay by day-of-week × hour-of-day, from 90 days of
    ground-truth records. Admin only — powers the punctuality heatmap that
    surfaces real value over the raw LTA feed (which hour/day buses run late).
    """
    return _admin_serve("heatmap", _compute_heatmap, db)


def _compute_heatmap(db: Session) -> dict:
    cutoff = datetime.utcnow() - timedelta(days=90)
    rows = (
        db.query(
            BusArrivalRecord.day_of_week,
            BusArrivalRecord.hour_of_day,
            func.avg(BusArrivalRecord.delay_seconds).label("avg_delay"),
            func.count().label("n"),
        )
        .filter(
            BusArrivalRecord.delay_seconds.isnot(None),
            BusArrivalRecord.collection_time >= cutoff,
        )
        .group_by(BusArrivalRecord.day_of_week, BusArrivalRecord.hour_of_day)
        .all()
    )
    # grid[day][hour]; day 0 = Mon … 6 = Sun. None = no data for that cell.
    grid: list[list[dict | None]] = [[None] * 24 for _ in range(7)]
    total = 0
    for r in rows:
        d, h = r.day_of_week, r.hour_of_day
        if d is None or h is None or not (0 <= d <= 6) or not (0 <= h <= 23):
            continue
        n = int(r.n)
        grid[d][h] = {"avg": round(r.avg_delay, 1), "n": n}
        total += n
    return {"grid": grid, "total_records": total, "days": 90}
