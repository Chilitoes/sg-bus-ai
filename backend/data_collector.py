"""
Background data collector.

Every COLLECTION_INTERVAL_MINUTES minutes it:
  1. Reads the list of monitored stops from the DB and polls each one
     (full snapshot + ground-truth tracking).
  2. Additionally polls a small ROTATING batch of stops from the full
     Singapore directory (snapshot only, no tracking) so the model sees
     data from every stop over time without hammering the LTA API.
  3. Saves each reported bus as a BusArrivalRecord.
  4. Updates BusTracking rows to derive ground-truth delay:
       • A bus is identified by (stop, service, rounded_estimated_arrival).
       • On first sighting  → open a tracking row.
       • On subsequent sights → update last_seen / last_estimate.
       • When it disappears  → close the row and write delay_seconds
         (last_estimate − first_estimate).  Also back-fills all matching
         BusArrivalRecord rows with this delay so the ML model can use them.

Passive collection
------------------
`persist_arrival_payload` is also called (as a FastAPI background task) for
every user-facing /api/arrivals request, so every visitor query contributes
training snapshots at zero extra LTA API cost.

Ground-truth derivation
-----------------------
Because the LTA API only gives estimated arrival times (not actual),
we approximate actual arrival as the last estimate before the bus vanishes.
  delay_seconds = last_estimate − first_estimate
Positive → bus ran progressively later (late).
Negative → bus kept moving up its schedule (early).

A tracking row only produces a label if the bus was sighted at least twice
and the closing poll happened soon after the last sighting — otherwise the
row is closed unlabeled (prevents garbage 0-second labels from stops that
are polled sporadically, e.g. rotation stops or one-off user queries).

All time-of-day features (hour_of_day, day_of_week, is_peak, is_weekend)
are stored in Singapore time (SGT, UTC+8) — matching what the model and the
charts assume. Raw timestamps remain UTC.
"""

import asyncio
import logging
import os
import sys
import threading
import time
import weakref
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy.orm import Session

from config import (
    COLLECTION_INTERVAL_MINUTES,
    LTA_API_KEY,
    LTA_ARRIVAL_ENDPOINT,
    ROTATION_BATCH_SIZE,
)
from database import BusArrivalRecord, BusStop, BusTracking, MonitoredStop, SessionLocal, collected_stop_clause
from ml_model import model as global_model

logger = logging.getLogger(__name__)

# Singapore Standard Time (UTC+8)
_SGT = timezone(timedelta(hours=8))

# Re-linking a bus across polls: its estimate may move this much between
# sightings, and sightings may be at most _LINK_GAP apart. The same gap is
# required for a disappearance to count as an arrival (continuous polling).
_LINK_TOL = timedelta(seconds=240)
_LINK_GAP = timedelta(seconds=max(330, COLLECTION_INTERVAL_MINUTES * 60 + 30))
# How far before slot-1 tracking began to look for the bus's slot 2-3 sightings.
_EARLIER_SLOTS_LOOKBACK = timedelta(minutes=30)
# A bus counts as due (so its disappearance as an arrival) once its last
# estimate is within this of the closing poll.
_DUE_GRACE = timedelta(seconds=60)

# Fast tracking: monitored stops with a tracked bus due within this window
# are re-polled every FAST_POLL_SEC, so arrivals are pinned to about a minute
# instead of the 5-minute collection interval.
FAST_POLL_SEC = 60
_FAST_WINDOW = timedelta(minutes=5)

# Data hygiene: unlabeled snapshots older than this are pruned daily.
_PRUNE_UNLABELED_DAYS = 60
_PRUNE_TRACKING_DAYS = 90

# Rotation cursor (module-level; resets on restart, which is fine)
_rotation_cursor = 0


def _is_service_hours() -> bool:
    """
    Singapore bus services run roughly 05:15–00:30 SGT.
    Dead zone: 00:30–05:15 (30–315 minutes past midnight SGT).
    """
    now_sgt = datetime.now(_SGT)
    total_min = now_sgt.hour * 60 + now_sgt.minute
    return not (30 <= total_min < 315)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _round_dt(dt: datetime, minutes: int = 1) -> datetime:
    """Round a datetime to the nearest N minutes (used as a bus tracking key)."""
    discard = timedelta(minutes=minutes)
    return dt - (dt - datetime.min.replace(tzinfo=dt.tzinfo)) % discard


def _parse_dt(iso_str: str | None) -> datetime | None:
    if not iso_str:
        return None
    try:
        dt = datetime.fromisoformat(iso_str)
        # Normalise to UTC for DB storage
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    except Exception:
        return None


def _coord(value) -> float | None:
    """LTA sends 0 (or nothing) when it doesn't know where the bus is."""
    try:
        return round(float(value), 6) or None
    except (TypeError, ValueError):
        return None


def _is_peak(hour: int, is_weekend: bool) -> bool:
    if is_weekend:
        return False
    return (7 <= hour < 9) or (17 <= hour < 19)


# ── LTA API call ──────────────────────────────────────────────────────────────

async def fetch_arrivals(client: httpx.AsyncClient, stop_code: str) -> dict:
    """Call the LTA Bus Arrival API and return the parsed JSON."""
    headers = {"AccountKey": LTA_API_KEY}
    params  = {"BusStopCode": stop_code}
    try:
        resp = await client.get(LTA_ARRIVAL_ENDPOINT, headers=headers, params=params, timeout=10)
        resp.raise_for_status()
        return resp.json()
    except Exception as exc:
        logger.warning("LTA API error for stop %s: %s: %s", stop_code, type(exc).__name__, exc)
        return {}


# ── Tracking logic ────────────────────────────────────────────────────────────

def _upsert_tracking(
    db: Session,
    stop_code: str,
    service_no: str,
    now: datetime,
    estimated: datetime,
) -> datetime:
    """Open or update a BusTracking row for this bus; return its arrival_key.

    The same bus is re-found by tolerance, not by its exact estimate minute:
    the open row whose last estimate is within _LINK_TOL of this one, seen
    within _LINK_GAP, and not already due (a bus whose estimate passed a
    minute ago has arrived; the new slot-1 bus is the one behind it). Exact
    minute keys mistook every estimate move of ~30 s or more for an arrival.
    """
    candidates = (
        db.query(BusTracking)
        .filter_by(bus_stop_code=stop_code, bus_service=service_no, is_closed=False)
        .all()
    )
    best = None
    for row in candidates:
        if row.last_seen is None or now - row.last_seen > _LINK_GAP:
            continue
        if row.last_estimate < now - _DUE_GRACE:
            continue
        diff = abs((row.last_estimate - estimated).total_seconds())
        if diff <= _LINK_TOL.total_seconds() and (best is None or diff < best[0]):
            best = (diff, row)
    if best is not None:
        row = best[1]
        row.last_seen     = now
        row.last_estimate = estimated
        return row.arrival_key

    # arrival_key is unique per (stop, service) and only identifies the row
    # now, so step past any earlier bus that rounded to the same minute.
    key = _round_dt(estimated)
    while (
        db.query(BusTracking.id)
        .filter_by(bus_stop_code=stop_code, bus_service=service_no, arrival_key=key)
        .first()
    ):
        key += timedelta(seconds=1)
    db.add(BusTracking(
        bus_stop_code  = stop_code,
        bus_service    = service_no,
        arrival_key    = key,
        first_seen     = now,
        first_estimate = estimated,
        last_seen      = now,
        last_estimate  = estimated,
        is_closed      = False,
    ))
    db.flush()
    return key


def _close_stale_tracking(db: Session, stop_code: str, service_no: str,
                          active_keys: set[datetime], now: datetime) -> None:
    """
    Close tracking rows that were NOT re-found in the current API response.

    Quality guard: only write a delay label if the bus was sighted at least
    twice, the closing poll came soon after the last sighting, AND the bus
    was actually due by now. A bus that vanished while still minutes away
    was dropped from the feed or re-planned, not arrived — closed unlabeled.
    """
    open_rows = (
        db.query(BusTracking)
        .filter_by(bus_stop_code=stop_code, bus_service=service_no, is_closed=False)
        .all()
    )
    for row in open_rows:
        if row.arrival_key in active_keys:
            continue
        row.is_closed = True

        sighted_twice = row.last_seen and row.last_seen > row.first_seen
        fresh_close = row.last_seen and (now - row.last_seen) <= _LINK_GAP
        was_due = row.last_estimate <= now + _DUE_GRACE
        if not (sighted_twice and fresh_close and was_due):
            continue  # closed, unlabeled

        # The last estimate before the bus vanished is our best proxy for when
        # it actually arrived.
        actual = row.last_estimate
        # Lifetime drift, kept on the tracking row for reporting.
        delay = (actual - row.first_estimate).total_seconds()
        row.delay_seconds = delay

        # Label each snapshot of this bus with its OWN residual — how much
        # further that particular estimate still had to slip:
        #     residual_i = actual − estimated_arrival_i
        # Snapshots are found by time sighted plus the range its estimate
        # moved through, since the estimate can drift minutes over a journey.
        # The time window reaches back before first_seen to pick up the same
        # bus's earlier sightings in slots 2-3 (only slot 1 is tracked) — the
        # far-out readings, where LTA's error is largest.
        lo = min(row.first_estimate, row.last_estimate) - timedelta(minutes=2)
        hi = max(row.first_estimate, row.last_estimate) + timedelta(minutes=2)
        pending = (
            db.query(BusArrivalRecord)
            .filter(
                BusArrivalRecord.bus_stop_code == stop_code,
                BusArrivalRecord.bus_service   == service_no,
                BusArrivalRecord.estimated_arrival.between(lo, hi),
                BusArrivalRecord.collection_time.between(
                    row.first_seen - _EARLIER_SLOTS_LOOKBACK, row.last_seen),
                BusArrivalRecord.delay_seconds.is_(None),
            )
            .all()
        )
        for rec in pending:
            rec.delay_seconds = (actual - rec.estimated_arrival).total_seconds()
            rec.label_v = 2
        logger.debug("Closed tracking %s/%s  drift=%.0fs  labelled %d snapshot(s)",
                     stop_code, service_no, delay, len(pending))


# ── Snapshot persistence (shared by collector + passive user queries) ─────────

def persist_arrival_payload(
    stop_code: str,
    services: list[dict],
    now: datetime,
    track: bool = True,
    snapshots: bool = True,
) -> int:
    """
    Persist one LTA arrival payload as BusArrivalRecord rows and (optionally)
    update ground-truth tracking. snapshots=False only updates tracking (the
    fast arrival polls, which would otherwise multiply the table's growth). Creates and closes its own DB session, so it
    is safe to run as a FastAPI background task or from the collector loop.

    track=False is used for rotation-scan stops, which are sampled too
    sparsely for the disappearance method to produce valid labels.
    """
    # An empty payload still matters when tracking: it means every previously
    # sighted bus is gone (e.g. service ended for the night), which is exactly
    # when their tracking rows should close and produce labels.
    if not services and not track:
        return 0

    sgt = now + timedelta(hours=8)
    is_wkend = sgt.weekday() >= 5

    db = SessionLocal()
    saved = 0
    try:
        active_keys_by_service: dict[str, set[datetime]] = {}

        for svc in services:
            service_no = svc.get("ServiceNo", "")
            active_keys_by_service.setdefault(service_no, set())

            for slot_idx, slot_key in enumerate(["NextBus", "NextBus2", "NextBus3"], start=1):
                bus = svc.get(slot_key) or {}
                estimated = _parse_dt(bus.get("EstimatedArrival"))
                if estimated is None:
                    continue

                if snapshots:
                    db.add(BusArrivalRecord(
                        bus_stop_code     = stop_code,
                        bus_service       = service_no,
                        collection_time   = now,
                        estimated_arrival = estimated,
                        wait_seconds      = (estimated - now).total_seconds(),
                        hour_of_day       = sgt.hour,
                        day_of_week       = sgt.weekday(),
                        is_peak           = _is_peak(sgt.hour, is_wkend),
                        is_weekend        = is_wkend,
                        bus_load          = bus.get("Load"),
                        bus_type          = bus.get("Type"),
                        slot              = slot_idx,
                        lat               = _coord(bus.get("Latitude")),
                        lng               = _coord(bus.get("Longitude")),
                        monitored         = bool(bus["Monitored"]) if "Monitored" in bus else None,
                    ))
                    saved += 1

                # Only track the next bus (slot 1) to derive clean ground truth
                if track and slot_idx == 1:
                    active_keys_by_service[service_no].add(
                        _upsert_tracking(db, stop_code, service_no, now, estimated))

        if track:
            # Close open rows for EVERY service with tracking at this stop,
            # not just services present in this payload. A service that
            # vanished from the response entirely (last bus of the night) is
            # precisely the case where ground truth should be written — only
            # iterating payload services would leave those rows open until
            # the labelling window expired.
            open_services = {
                s for (s,) in db.query(BusTracking.bus_service)
                .filter_by(bus_stop_code=stop_code, is_closed=False)
                .distinct()
            }
            for service_no in open_services:
                _close_stale_tracking(
                    db, stop_code, service_no,
                    active_keys_by_service.get(service_no, set()), now,
                )

        db.commit()
    except Exception as exc:
        logger.error("DB error persisting stop %s: %s", stop_code, exc)
        db.rollback()
        saved = 0
    finally:
        db.close()

    return saved


# ── Database concurrency ──────────────────────────────────────────────────────
# All database work here runs in worker threads, never on the event loop (a
# blocked loop freezes every API request). It is also capped, so the collector
# and visitors can't drain the connection pool between them: SQLite has a single
# writer, so more parallel writers only queue on its lock anyway.
COLLECTOR_DB_SLOTS = 4        # collector writes at once; LTA fetches stay fully parallel
VISITOR_PERSIST_SLOTS = 3     # visitor snapshots being saved at once; extras are dropped
_collector_slots: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = weakref.WeakKeyDictionary()
_visitor_slots = threading.BoundedSemaphore(VISITOR_PERSIST_SLOTS)
# One save per stop at a time (striped locks): a visitor snapshot and the collector
# saving the same stop together both insert the same tracking row and one fails.
_stop_locks = [threading.Lock() for _ in range(64)]


def _stop_lock(stop_code: str) -> threading.Lock:
    return _stop_locks[hash(stop_code) % len(_stop_locks)]


def _collector_slot() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    sem = _collector_slots.get(loop)
    if sem is None:
        sem = _collector_slots[loop] = asyncio.Semaphore(COLLECTOR_DB_SLOTS)
    return sem


def _persist_locked(stop_code: str, services: list[dict], now: datetime, **kw) -> int:
    with _stop_lock(stop_code):
        return persist_arrival_payload(stop_code, services, now, **kw)


async def _persist_in_thread(stop_code: str, services: list[dict], now: datetime, **kw) -> int:
    async with _collector_slot():
        return await asyncio.to_thread(_persist_locked, stop_code, services, now, **kw)


def persist_visitor_payload(stop_code: str, services: list[dict], now: datetime) -> int:
    """persist_arrival_payload for a visitor's arrivals request (a background
    task, so already in a worker thread). Bounded and coalesced: while the same
    stop is being saved, or all VISITOR_PERSIST_SLOTS are busy, this one is
    skipped. It's spare training data, never worth a queue of waiting threads."""
    if not _visitor_slots.acquire(blocking=False):
        logger.debug("Visitor snapshot for %s skipped (busy)", stop_code)
        return 0
    try:
        lock = _stop_lock(stop_code)
        if not lock.acquire(blocking=False):
            logger.debug("Visitor snapshot for %s skipped (stop being saved)", stop_code)
            return 0
        try:
            return persist_arrival_payload(stop_code, services, now)
        finally:
            lock.release()
    finally:
        _visitor_slots.release()


# ── Per-stop collection ───────────────────────────────────────────────────────

async def collect_stop(
    client: httpx.AsyncClient, stop_code: str, now: datetime, track: bool = True
) -> int:
    """Fetch arrivals for one stop and persist. Returns rows saved."""
    data = await fetch_arrivals(client, stop_code)
    if "Services" not in data:
        # Failed fetch, not an empty stop: closing every tracked bus on an API
        # hiccup would label them all as arrived.
        return 0
    return await _persist_in_thread(stop_code, data["Services"], now, track=track)


def _fast_stops(now: datetime) -> list[str]:
    db = SessionLocal()
    try:
        return [
            code for (code,) in db.query(BusTracking.bus_stop_code)
            .join(MonitoredStop, MonitoredStop.bus_stop_code == BusTracking.bus_stop_code)
            .filter(
                collected_stop_clause(),
                BusTracking.is_closed.is_(False),
                BusTracking.last_seen >= now - _LINK_GAP,
                BusTracking.last_estimate <= now + _FAST_WINDOW,
            )
            .distinct()
        ]
    finally:
        db.close()


async def start_fast_tracking() -> None:
    """Re-poll monitored stops every FAST_POLL_SEC while a tracked bus there is
    due within _FAST_WINDOW (tracking only, no snapshots). The 5-minute cycle
    alone can only place an arrival somewhere in a 5-minute gap."""
    async with httpx.AsyncClient() as client:
        while True:
            await asyncio.sleep(FAST_POLL_SEC)
            if not _is_service_hours():
                continue
            try:
                now = datetime.now(timezone.utc).replace(tzinfo=None)
                stops = await asyncio.to_thread(_fast_stops, now)
                for code in stops:
                    data = await fetch_arrivals(client, code)
                    if "Services" in data:
                        await _persist_in_thread(code, data["Services"], now,
                                                 track=True, snapshots=False)
            except Exception:
                logger.exception("Fast tracking cycle failed")


# ── Rotation scan ─────────────────────────────────────────────────────────────

def _rotation_batch(db: Session, exclude: set[str]) -> list[str]:
    """
    Return the next ROTATION_BATCH_SIZE stop codes from the full directory,
    advancing a module-level cursor so successive cycles sweep all of
    Singapore's ~5,000 stops over the course of the day.
    """
    global _rotation_cursor
    if ROTATION_BATCH_SIZE <= 0:
        return []
    codes = [
        c for (c,) in db.query(BusStop.bus_stop_code).order_by(BusStop.bus_stop_code).all()
        if c not in exclude
    ]
    if not codes:
        return []
    start = _rotation_cursor % len(codes)
    batch = (codes[start:] + codes[:start])[:ROTATION_BATCH_SIZE]
    _rotation_cursor = (start + ROTATION_BATCH_SIZE) % len(codes)
    return batch


# ── Data hygiene ──────────────────────────────────────────────────────────────

_PRUNE_LOOKBACK_DAYS = 30
_PRUNE_BATCH = 1000


def _prune_old_data() -> None:
    """Drop unlabeled snapshots and stale tracking rows so the SQLite file
    doesn't grow without bound (rotation + passive collection add volume).

    Looks the rows up first and deletes them in small steps: one big delete locked the
    database for a minute or more, and the readings of that minute were lost."""
    now = datetime.utcnow()
    cutoff_records  = now - timedelta(days=_PRUNE_UNLABELED_DAYS)
    cutoff_tracking = now - timedelta(days=_PRUNE_TRACKING_DAYS)
    rec, trk = BusArrivalRecord, BusTracking
    db = SessionLocal()
    try:
        done = []
        for table, *where in (
            # Runs daily, so anything older than the look-back is already gone.
            (rec, rec.delay_seconds.is_(None), rec.collection_time < cutoff_records,
             rec.collection_time >= cutoff_records - timedelta(days=_PRUNE_LOOKBACK_DAYS)),
            (trk, trk.is_closed.is_(True), trk.first_seen < cutoff_tracking),
            # Open rows that never closed (one-off passive queries, discontinued
            # services, deactivated stops) would otherwise accumulate forever.
            (trk, trk.is_closed.is_(False), trk.last_seen < cutoff_tracking),
        ):
            ids = [i for (i,) in db.query(table.id).filter(*where)]
            db.rollback()       # ends the read, so the write-ahead log can be tidied
            for k in range(0, len(ids), _PRUNE_BATCH):
                db.query(table).filter(table.id.in_(ids[k:k + _PRUNE_BATCH])).delete(synchronize_session=False)
                db.commit()
                time.sleep(0.05)    # let waiting writers in
            done.append(len(ids))
        if any(done):
            logger.info("Pruned %d unlabeled records, %d closed + %d stale-open tracking rows", *done)
    except Exception as exc:
        logger.error("Prune failed: %s", exc)
        db.rollback()
    finally:
        db.close()


# ── Training ──────────────────────────────────────────────────────────────────

# At night, once the last buses are in. If the server was off then: as soon as the model is this old.
_TRAIN_HOURS = range(2, 5)
_TRAIN_AGE_H = 18
_TRAIN_LATE_H = 40
_TRAIN_RETRY_H = 3
_TRAIN_LIMIT_S = 1800
_training: asyncio.Task | None = None
_last_training = float("-inf")


async def run_training() -> None:
    """delay_training.py in its own process, at the lowest priority, so nobody using the app waits for it."""
    here = os.path.dirname(os.path.abspath(__file__))
    proc = await asyncio.create_subprocess_exec(
        "nice", "-n", "19", sys.executable, os.path.join(here, "delay_training.py"),
        cwd=here, env={**os.environ, "OMP_NUM_THREADS": "4"})
    try:
        code = await asyncio.wait_for(proc.wait(), _TRAIN_LIMIT_S)
    except BaseException:
        if proc.returncode is None:
            proc.kill()
        raise
    if code:
        raise RuntimeError(f"training ended with code {code}")
    await asyncio.to_thread(global_model.reload_if_changed)


async def _train_and_log() -> None:
    try:
        await run_training()
    except Exception:
        logger.exception("Training failed; the model there is stays in use")


async def _keep_model_fresh() -> None:
    """Take over a newly trained model, and start tonight's training when it is due."""
    global _training, _last_training
    await asyncio.to_thread(global_model.reload_if_changed)
    if _training is not None and not _training.done():
        return
    age, hour = global_model.age_hours(), datetime.now(_SGT).hour
    if not ((hour in _TRAIN_HOURS and age > _TRAIN_AGE_H) or age > _TRAIN_LATE_H):
        return
    if time.monotonic() - _last_training < _TRAIN_RETRY_H * 3600:
        return
    _last_training = time.monotonic()
    _training = asyncio.create_task(_train_and_log())


# ── Main loop ─────────────────────────────────────────────────────────────────

def _cycle_stops() -> tuple[list[str], list[str]]:
    db = SessionLocal()
    try:
        monitored = [
            code for (code,) in
            db.query(MonitoredStop.bus_stop_code).filter(collected_stop_clause())
        ]
        return monitored, _rotation_batch(db, exclude=set(monitored))
    finally:
        db.close()


async def start_data_collection() -> None:
    """
    Infinite async loop.  Runs every COLLECTION_INTERVAL_MINUTES minutes.
    Also starts the nightly training of the prediction model and a daily data prune.
    """
    interval_sec  = COLLECTION_INTERVAL_MINUTES * 60
    last_prune    = 0.0

    logger.info(
        "Data collector started  interval=%dm  rotation_batch=%d",
        COLLECTION_INTERVAL_MINUTES, ROTATION_BATCH_SIZE,
    )

    async with httpx.AsyncClient() as client:
        while True:
            await _keep_model_fresh()
            if not _is_service_hours():
                sgt_hour = datetime.now(_SGT).hour
                logger.info("Outside service hours (SGT %02d:xx) — skipping collection", sgt_hour)
                await asyncio.sleep(interval_sec)
                continue

            # One bad cycle (e.g. "database is locked" outlasting the busy
            # timeout while a retrain or big admin query holds the lock) must
            # never kill this task for good — it would silently stop all data
            # collection until the service is manually restarted.
            try:
                now = datetime.now(timezone.utc).replace(tzinfo=None)
                monitored, rotation = await asyncio.to_thread(_cycle_stops)

                tasks = (
                    [collect_stop(client, code, now, track=True) for code in monitored]
                    + [collect_stop(client, code, now, track=False) for code in rotation]
                )
                if tasks:
                    results = await asyncio.gather(*tasks, return_exceptions=True)
                    total   = sum(r for r in results if isinstance(r, int))
                    logger.info(
                        "Collected %d records  (%d monitored + %d rotation stops)",
                        total, len(monitored), len(rotation),
                    )
            except Exception:
                logger.exception("Collection cycle failed; retrying next interval")

            # Daily prune
            if time.monotonic() - last_prune >= 24 * 3600:
                last_prune = time.monotonic()
                await asyncio.to_thread(_prune_old_data)

            await asyncio.sleep(interval_sec)
