"""
Arrival-time correction: how much further will LTA's estimate move before the bus arrives?

This file only loads and applies the model. It is trained once a night by delay_training.py, in its own process, so that
reading the arrival records never competes with people using the app.

What the model sees (FEATURES): minute of the day, kind of day, crowding, bus type, how far out the bus is, which of the
next three buses it is, the gaps to the bus ahead and behind, and the service's usual pattern at this stop: how far
LTA's time is from the nearest real arrival on up to ten earlier days of the same kind (usual_offset).

Timetable times: before a bus sets off, LTA shows its timetable time (whole minute, not monitored). Those are never
corrected and never counted as proof: at interchanges the record would only compare the timetable with itself.

The correction is used per wait band only where it beat LTA's own time on days the model had not seen.
"""

import logging
import os
import threading
from datetime import date, datetime, timedelta
from typing import Any

import joblib
import numpy as np

logger = logging.getLogger(__name__)

LOAD_MAP = {"SEA": 0, "SDA": 1, "LSD": 2}
TYPE_MAP = {"SD": 0, "DD": 1, "BD": 2}
FEATURES = ["minute", "weekday", "day_kind", "load", "type", "wait_min", "slot", "gap_prev", "gap_next",
            "usual", "usual_sd", "svc_cat", "stop_cat"]
MODEL_VERSION = 3
MAX_CATEGORIES = 250            # HistGradientBoosting takes at most 255
MAX_ADJUSTMENT_SEC = 300.0
USUAL_DAYS = 10                 # earlier days of the same kind to look at
USUAL_MAX_OFF = 420.0           # an arrival further away than this is another bus
BAND_EDGES = (120, 300, 600, 900, 1800)      # seconds until the bus
BANDS = len(BAND_EDGES) + 1
# Public holidays with a fixed date or already announced: buses run to the Sunday timetable.
HOLIDAYS = {date(2026, 12, 25), date(2027, 1, 1), date(2027, 2, 6), date(2027, 2, 7), date(2027, 2, 8), date(2027, 3, 26),
            date(2027, 5, 1), date(2027, 8, 9), date(2027, 12, 25)}


def day_kind(d: date) -> int:
    """0 weekday, 1 Saturday, 2 Sunday or public holiday."""
    return 2 if d in HOLIDAYS or d.weekday() == 6 else 1 if d.weekday() == 5 else 0


def wait_band(wait_sec) -> np.ndarray:
    return np.searchsorted(BAND_EDGES, wait_sec, side="right")


def usual_offset(days: list[np.ndarray], tod: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """For each time of day (seconds): the middle value, and the spread, of the distance to the nearest real arrival on
    each of *days* (sorted seconds of the day). NaN where fewer than two days had a bus around then."""
    tod = np.atleast_1d(np.asarray(tod, dtype=float))
    off = np.full((max(len(days), 1), len(tod)), np.nan)
    for i, a in enumerate(days):
        if not len(a):
            continue
        p = np.searchsorted(a, tod)
        after, before = a[np.minimum(p, len(a) - 1)] - tod, a[np.maximum(p - 1, 0)] - tod
        z = np.where(np.abs(before) < np.abs(after), before, after).astype(float)
        z[np.abs(z) > USUAL_MAX_OFF] = np.nan
        off[i] = z
    med, sd = np.full(len(tod), np.nan), np.full(len(tod), np.nan)
    ok = np.isfinite(off).sum(0) >= 2
    if ok.any():
        med[ok], sd[ok] = np.nanmedian(off[:, ok], axis=0), np.nanstd(off[:, ok], axis=0)
    return med, sd


class BusDelayModel:
    def __init__(self, model_path: str | None = None) -> None:
        from config import MODEL_PATH
        self.model_path = model_path or MODEL_PATH
        self._d: dict[str, Any] | None = None      # everything from the file, swapped in one go
        self._mtime = 0.0
        self._lock = threading.Lock()

    # ── Loading ───────────────────────────────────────────────────────────────

    def reload_if_changed(self) -> bool:
        """Take over the file when training has written a new one. A missing or damaged file leaves things as they are."""
        with self._lock:
            try:
                mtime = os.path.getmtime(self.model_path)
                if mtime == self._mtime:
                    return False
                d = joblib.load(self.model_path)
                if d.get("version") != MODEL_VERSION or d.get("features") != FEATURES:
                    raise ValueError("made by another version")
            except FileNotFoundError:
                return False
            except Exception as exc:
                logger.error("Prediction model not loaded (%s): %s", self.model_path, exc)
                return False
            self._d, self._mtime = d, mtime
        logger.info("Prediction model loaded  rows=%d  error %.1fs, LTA alone %.1fs  bands=%s",
                    d["rows"], d["mae"], d["baseline_mae"], sorted(d["enabled_bands"]))
        return True

    def age_hours(self) -> float:
        d = self._d
        return (datetime.utcnow() - d["last_trained"]).total_seconds() / 3600 if d else float("inf")

    # ── Using it ──────────────────────────────────────────────────────────────

    def predict_stop(self, stop_code: str, now: datetime, buses: list[dict]) -> list[float]:
        """Seconds to add to each LTA time at one stop. *buses*: service_no, slot, estimated (naive UTC, like *now*),
        load, type, monitored. All of a service's buses have to be in the list: the gaps between them matter."""
        d, out = self._d, [0.0] * len(buses)
        if d is None or not buses:
            return out
        try:
            sgt = now + timedelta(hours=8)
            kind = day_kind(sgt.date())
            est = np.array([(b["estimated"] - now).total_seconds() for b in buses])
            band = wait_band(est)
            by_slot = {(b["service_no"], b["slot"]): e for b, e in zip(buses, est)}
            X = np.full((len(buses), len(FEATURES)), np.nan)
            use = np.zeros(len(buses), bool)
            midnight = datetime(sgt.year, sgt.month, sgt.day)
            for i, b in enumerate(buses):
                svc, slot = b["service_no"], b["slot"]
                timetable = b["estimated"].second == 0 and not b.get("monitored")
                if est[i] <= 0 or timetable or int(band[i]) not in d["enabled_bands"]:
                    continue
                use[i] = True
                prev, nxt = by_slot.get((svc, slot - 1)), by_slot.get((svc, slot + 1))
                tod = ((b["estimated"] + timedelta(hours=8) - midnight).total_seconds()) % 86400
                med, sd = usual_offset(d["usual"].get((stop_code, svc), {}).get(kind, []), tod)
                X[i] = [sgt.hour * 60 + sgt.minute, sgt.weekday(), kind,
                        LOAD_MAP.get(b.get("load"), np.nan), TYPE_MAP.get(b.get("type"), np.nan),
                        min(60.0, est[i] / 60), slot,
                        np.nan if prev is None else est[i] - prev, np.nan if nxt is None else nxt - est[i],
                        med[0], sd[0], d["svc_vocab"].get(svc, np.nan), d["stop_vocab"].get(stop_code, np.nan)]
            if use.any():
                adj = np.mean([m.predict(X[use]) for m in d["models"]], axis=0)
                # Never more than halfway back towards now, never more than five minutes.
                adj = np.clip(np.maximum(adj, -0.5 * est[use]), -MAX_ADJUSTMENT_SEC, MAX_ADJUSTMENT_SEC)
                for i, a in zip(np.flatnonzero(use), adj):
                    out[i] = float(a)
        except Exception:
            logger.exception("Prediction failed for stop %s; showing LTA's times", stop_code)
            return [0.0] * len(buses)
        return out

    def stop_accuracy(self, stop_code: str) -> dict | None:
        """AI against LTA at this stop, on days the model had not seen."""
        return self._d["stop_report"].get(stop_code) if self._d else None

    def status(self) -> dict[str, Any]:
        d = self._d
        r = lambda k: round(d[k], 1) if d and d.get(k) is not None else None  # noqa: E731
        return {
            "trained": d is not None,
            "last_trained": d["last_trained"].isoformat() if d else None,
            "training_rows": d["rows"] if d else 0,
            "real_rows": d["rows"] if d else 0,
            # Tracked buses only, on the most recent days, which the scored model had not seen.
            "mae_seconds": r("mae"),
            "baseline_mae_seconds": r("baseline_mae"),
            "improvement_pct": r("improvement_pct"),
            "residual_p90_seconds": r("residual_p90"),
            "adjusting_wait_bands": sorted(d["enabled_bands"]) if d else [],
            "band_report": {str(k): v for k, v in d["band_report"].items()} if d else {},
            "history": d.get("history", []) if d else [],
            "target": "further movement of LTA's estimate until the bus arrives",
            "features": FEATURES,
        }


# Singleton used by the rest of the application
model = BusDelayModel()
