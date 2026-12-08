"""
Checkpoint traffic levels from LTA's traffic cameras.

Every 5 minutes: fetch the Woodlands and Tuas camera images (the free
data.gov.sg feed, no key), count vehicles inside a hand-drawn lane polygon for
each direction, and turn the count into Clear / Moderate / Busy / Jammed.
Rows go to `checkpoint_samples`; /api/checkpoint/traffic reads the latest and
/api/checkpoint/history the weekly pattern.

Detector: YOLOX-S (Megvii, Apache-2.0) run with onnxruntime (MIT) on the CPU.
The polygons' bounding box is cut into 640 px tiles at full resolution, so
small cars far down the Causeway still register. ~1 s for all 5 zones.

Directions: "in" = into Singapore, "out" = to JB. The cameras only see the
Singapore side, so this is road traffic, not the immigration wait in JB.

Backfill (one-off, scores the archived images):
    cd backend && ../.venv/bin/python -m checkpoint_scorer backfill /mnt/hdd/staging/checkpoint-cams
"""

import asyncio
import hashlib
import io
import logging
import os
import sys
import time as _time
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)

LEVELS = ("clear", "moderate", "busy", "jammed")
SGT = timezone(timedelta(hours=8))
INTERVAL_SEC = 300


@dataclass(frozen=True)
class Zone:
    checkpoint: str                          # "woodlands" | "tuas"
    direction: str                           # "in" (into Singapore) | "out" (to JB)
    camera: str                              # LTA camera id
    polygon: tuple[tuple[int, int], ...]     # lane area, 1920x1080 pixels
    thresholds: tuple[float, float, float]   # count where moderate / busy / jammed start
    classes: tuple[int, ...] = (2, 3, 5, 7)  # COCO classes counted (see WEIGHTS)


# Polygons drawn on 1920x1080 frames. Thresholds fitted on hand-labelled frames
# from 9-25 Nov 2026 (all hours), checked on 25 more per zone from 27 Nov-7 Dec.
# Labels are the car lanes as a driver would judge them. 4703 and 2701-in were
# refitted on 8 Dec with at least 1.4x between levels, so a reading near one
# boundary does not flip Busy/Jammed; widening the others cost accuracy. The chip
# shows the median of the last 3 readings (latest_levels), not a single one.
ZONES: tuple[Zone, ...] = (
    # 2701 looks along the Causeway from Woodlands: water side = to JB, rail side = into SG.
    Zone("woodlands", "out", "2701",
         ((640, 900), (900, 760), (1100, 640), (1300, 520), (1500, 430), (1700, 330), (1820, 270),
          (1840, 340), (1700, 410), (1500, 520), (1300, 640), (1100, 770), (900, 920), (760, 1010)),
         (8, 18.5, 37.5)),
    Zone("woodlands", "in", "2701",
         ((900, 920), (1100, 770), (1300, 640), (1500, 520), (1700, 410), (1840, 340), (1900, 380),
          (1700, 490), (1500, 610), (1300, 760), (1100, 900), (1000, 980), (950, 1080), (800, 1080)),
         (9.5, 14.5, 20.5)),
    # 2702: the BKE car lanes heading to the Causeway (to JB), Singapore side.
    Zone("woodlands", "out", "2702",
         ((930, 610), (990, 600), (1560, 1080), (1240, 1080)),
         (8, 9.5, 18.5)),
    # 4703: arrival queue off the Second Link bridge (into SG), from the cones to the sea wall.
    # The lanes beyond the kerb are shared: cars on some days, lorries queueing for cargo clearance
    # on others. So this zone counts cars and motorcycles only; lorries (and the roadside cabinets
    # the detector takes for lorries) are left out. Left of the cones is the departure lane to JB.
    Zone("tuas", "in", "4703",
         ((330, 48), (640, 40), (1000, 170), (1300, 280), (1600, 360), (1900, 420), (1900, 600),
          (1700, 630), (1567, 610), (1443, 530), (1283, 478), (1125, 415), (990, 365), (809, 294),
          (716, 254), (628, 223), (491, 169), (369, 123), (316, 98)),
         (7, 11.5, 23), classes=(2, 3)),
    # 4713: departure ramp to the Second Link (to JB).
    Zone("tuas", "out", "4713",
         ((1240, 480), (1290, 370), (1360, 290), (1460, 225), (1580, 170), (1700, 140), (1750, 165),
          (1640, 270), (1620, 360), (1760, 470), (1890, 560), (1890, 700), (1650, 690), (1480, 630), (1300, 560)),
         (4.5, 16, 19)),
)
CAMERAS = tuple(dict.fromkeys(z.camera for z in ZONES))
CHECKPOINTS = ("woodlands", "tuas")
DIRECTIONS = ("in", "out")

# LTA EstTravelTimes segments for the Singapore-side stretch of each direction.
TRAVEL_SEGMENTS = {
    ("woodlands", "out"): (("BKE", 1, "BKE/SLE INTERCHANGE"), ("BKE", 1, "WOODLANDS AVE 3")),
    ("woodlands", "in"):  (("BKE", 2, "WOODLANDS CENTRE"),),
    ("tuas", "out"): (("AYE", 1, "AYE/PIE INTERCHANGE"), ("AYE", 1, "TUAS WEST RD"), ("AYE", 1, "TUAS WEST DRIVE")),
    ("tuas", "in"):  (("AYE", 2, "TUAS CHECKPOINT"),),
}


def level_for(count: float, thresholds: tuple[float, float, float]) -> int:
    """Index into LEVELS: how many thresholds the count reaches."""
    return sum(count >= t for t in thresholds)


def travel_minutes(rows: list[dict]) -> dict[tuple[str, str], int]:
    """Sum EstTime over each direction's segments; skip a direction with any missing."""
    by_start = {(r.get("Name"), r.get("Direction"), r.get("StartPoint")): r.get("EstTime") for r in rows}
    out = {}
    for key, segs in TRAVEL_SEGMENTS.items():
        vals = [by_start.get(s) for s in segs]
        if all(isinstance(v, int) and v >= 0 for v in vals):
            out[key] = sum(vals)
    return out


# ── Detector ─────────────────────────────────────────────────────────────────

MODEL_PATH = Path(__file__).resolve().parent.parent / "models" / "yolox_s.onnx"
MODEL_URL = "https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_s.onnx"
MODEL_SHA256 = "c5c2d13e59ae883e6af3b45daea64af4833a4951c92d116ec270d9ddbe998063"
TILE = 640
OVERLAP = 96
MIN_SCORE = 0.15   # low on purpose: packed queues and night glare give weak boxes
# COCO class → how much road it takes, in cars.
WEIGHTS = {2: 1.0, 3: 0.5, 5: 2.0, 7: 2.0}   # car, motorcycle, bus, truck

_session = None


_model_fail_at = 0.0
_MODEL_RETRY_SEC = 3600   # after a failed download, wait an hour (each try is ~35 MB)
_model_verified = False


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _ensure_model() -> Path:
    global _model_fail_at, _model_verified
    if MODEL_PATH.exists():
        if not _model_verified:
            if _sha256_file(MODEL_PATH) != MODEL_SHA256:
                raise RuntimeError("yolox_s.onnx on disk fails its checksum; replace models/yolox_s.onnx")
            _model_verified = True
        return MODEL_PATH
    if _time.time() - _model_fail_at < _MODEL_RETRY_SEC:
        raise RuntimeError("yolox_s.onnx download failed recently; retrying later")
    MODEL_PATH.parent.mkdir(parents=True, exist_ok=True)
    logger.info("Downloading %s …", MODEL_URL)
    try:
        data = urllib.request.urlopen(MODEL_URL, timeout=120).read()
        if hashlib.sha256(data).hexdigest() != MODEL_SHA256:
            raise RuntimeError("yolox_s.onnx checksum mismatch")
    except Exception:
        _model_fail_at = _time.time()
        raise
    tmp = MODEL_PATH.with_suffix(".part")
    tmp.write_bytes(data)
    os.replace(tmp, MODEL_PATH)
    _model_verified = True
    return MODEL_PATH


def _get_session():
    global _session
    if _session is None:
        import onnxruntime as ort
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 4   # leave cores for the API and the collectors
        opts.inter_op_num_threads = 1
        _session = ort.InferenceSession(str(_ensure_model()), opts, providers=["CPUExecutionProvider"])
    return _session


def _grids() -> tuple[np.ndarray, np.ndarray]:
    grids, strides = [], []
    for s in (8, 16, 32):
        n = TILE // s
        yv, xv = np.meshgrid(np.arange(n), np.arange(n), indexing="ij")
        grids.append(np.stack((xv, yv), 2).reshape(-1, 2))
        strides.append(np.full((n * n, 1), s))
    return np.concatenate(grids).astype(np.float32), np.concatenate(strides).astype(np.float32)


_GRID, _STRIDE = _grids()


def _nms(boxes: np.ndarray, scores: np.ndarray, iou: float = 0.45) -> list[int]:
    x1, y1, x2, y2 = boxes.T
    area = (x2 - x1) * (y2 - y1)
    order, keep = scores.argsort()[::-1], []
    while order.size:
        i = order[0]
        keep.append(i)
        xx1 = np.maximum(x1[i], x1[order[1:]]); yy1 = np.maximum(y1[i], y1[order[1:]])
        xx2 = np.minimum(x2[i], x2[order[1:]]); yy2 = np.minimum(y2[i], y2[order[1:]])
        inter = np.clip(xx2 - xx1, 0, None) * np.clip(yy2 - yy1, 0, None)
        order = order[1:][inter / (area[i] + area[order[1:]] - inter + 1e-9) < iou]
    return keep


def detect(img: np.ndarray, box: tuple[int, int, int, int]) -> np.ndarray:
    """Vehicles inside `box` (x0, y0, x1, y1) of an RGB image → (N, 6): x1 y1 x2 y2 score cls."""
    sess = _get_session()
    x0, y0, x1, y1 = box
    xs = list(range(x0, max(x0 + 1, x1 - OVERLAP), TILE - OVERLAP))
    ys = list(range(y0, max(y0 + 1, y1 - OVERLAP), TILE - OVERLAP))
    found = []
    for ty in ys:
        for tx in xs:
            tile = img[ty:min(ty + TILE, y1), tx:min(tx + TILE, x1), ::-1]   # model wants BGR
            pad = np.full((TILE, TILE, 3), 114, np.float32)
            pad[:tile.shape[0], :tile.shape[1]] = tile
            out = sess.run(None, {sess.get_inputs()[0].name: pad.transpose(2, 0, 1)[None]})[0][0]
            xy = (out[:, :2] + _GRID) * _STRIDE
            wh = np.exp(out[:, 2:4]) * _STRIDE
            cls = out[:, 5:].argmax(1)
            score = out[:, 4] * out[np.arange(len(out)), 5 + cls]
            ok = (score >= MIN_SCORE) & np.isin(cls, list(WEIGHTS))
            if ok.any():
                b = np.concatenate([xy[ok] - wh[ok] / 2, xy[ok] + wh[ok] / 2], 1) + [tx, ty, tx, ty]
                found.append(np.column_stack([b, score[ok], cls[ok]]))
    if not found:
        return np.zeros((0, 6), np.float32)
    dets = np.concatenate(found)
    return dets[_nms(dets[:, :4], dets[:, 4])]


def _inside(px: np.ndarray, py: np.ndarray, poly: tuple[tuple[int, int], ...]) -> np.ndarray:
    """Even-odd point-in-polygon for arrays of points."""
    res = np.zeros(px.shape, bool)
    j = len(poly) - 1
    for i in range(len(poly)):
        (xi, yi), (xj, yj) = poly[i], poly[j]
        cross = ((yi > py) != (yj > py)) & (px < (xj - xi) * (py - yi) / ((yj - yi) or 1e-9) + xi)
        res ^= cross
        j = i
    return res


def zone_counts(camera: str, jpeg: bytes) -> dict[Zone, float]:
    """Weighted vehicle count for each of the camera's zones."""
    from PIL import Image
    im = Image.open(io.BytesIO(jpeg), formats=("JPEG",))
    if im.size != (1920, 1080):   # checked before decoding the pixels
        raise ValueError(f"camera {camera}: unexpected size {im.size[0]}x{im.size[1]}")
    img = np.asarray(im.convert("RGB"))
    zones = [z for z in ZONES if z.camera == camera]
    pts = np.array([p for z in zones for p in z.polygon])
    box = (int(pts[:, 0].min()), int(pts[:, 1].min()), int(pts[:, 0].max()), int(pts[:, 1].max()))
    dets = detect(img, box)
    # The point a vehicle touches the road: bottom centre, nudged up a little.
    px = (dets[:, 0] + dets[:, 2]) / 2
    py = dets[:, 3] - 0.15 * (dets[:, 3] - dets[:, 1])
    w = np.array([WEIGHTS[int(c)] for c in dets[:, 5]])
    return {z: round(float(w[_inside(px, py, z.polygon) & np.isin(dets[:, 5], z.classes)].sum()), 1)
            for z in zones}


# ── Collection ───────────────────────────────────────────────────────────────

FEED_URL = "https://api.data.gov.sg/v1/transport/traffic-images"
UA = {"User-Agent": "Mozilla/5.0 (Kerbside checkpoint traffic)"}


IMAGE_PREFIX = "https://images.data.gov.sg/"
MAX_BYTES = 5 * 1024 * 1024


def _get(url: str, headers: dict | None = None, timeout: int = 20) -> bytes:
    if not url.startswith("https://"):
        raise ValueError(f"refusing non-https URL: {url[:60]}")
    req = urllib.request.Request(url, headers={**UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("response over 5 MB")
    return data


def fetch_frames() -> dict[str, tuple[datetime, bytes]]:
    """Latest image per camera: {camera: (taken_at UTC naive, jpeg)}."""
    import json
    feed = json.loads(_get(FEED_URL))
    out = {}
    for cam in feed["items"][0]["cameras"]:
        cid = cam.get("camera_id")
        if cid in CAMERAS:
            try:
                taken = datetime.fromisoformat(cam["timestamp"]).astimezone(timezone.utc).replace(tzinfo=None)
                url = str(cam.get("image") or "")
                if not url.startswith(IMAGE_PREFIX):
                    raise ValueError(f"unexpected image host: {url[:60]}")
                data = _get(url)
                if len(data) > 10_000:   # smaller = error page or blank frame
                    out[cid] = (taken, data)
            except Exception as exc:  # noqa: BLE001 — skip this camera this round
                logger.warning("checkpoint camera %s: %s", cid, exc)
    return out


def fetch_travel_rows() -> list[dict]:
    import json
    from config import LTA_API_KEY, LTA_BASE_URL
    if not LTA_API_KEY:
        return []
    try:
        return json.loads(_get(f"{LTA_BASE_URL}/EstTravelTimes",
                               {"AccountKey": LTA_API_KEY, "accept": "application/json"}))["value"]
    except Exception as exc:  # noqa: BLE001
        logger.warning("EstTravelTimes failed: %s", exc)
        return []


def score_frames(frames: dict[str, tuple[datetime, bytes]], travel: dict[tuple[str, str], int]) -> list[dict]:
    """Rows for checkpoint_samples, one per zone whose camera image scored."""
    rows = []
    for cam, (taken, jpeg) in frames.items():
        try:
            counts = zone_counts(cam, jpeg)
        except Exception as exc:  # noqa: BLE001 — a bad frame skips one camera
            logger.warning("checkpoint camera %s unscorable: %s", cam, exc)
            continue
        for z, n in counts.items():
            rows.append({"taken_at": taken, "checkpoint": z.checkpoint, "direction": z.direction,
                         "camera": cam, "count": n, "level": level_for(n, z.thresholds),
                         "travel_min": travel.get((z.checkpoint, z.direction))})
    return rows


def save_rows(rows: list[dict]) -> int:
    """Insert rows, skipping any (camera, direction, taken_at) already stored."""
    from database import CheckpointSample, SessionLocal
    db = SessionLocal()
    try:
        seen = set()
        for r in rows:
            key = (r["camera"], r["direction"], r["taken_at"])
            if key in seen or db.query(CheckpointSample.id).filter_by(
                    camera=r["camera"], direction=r["direction"], taken_at=r["taken_at"]).first():
                continue
            seen.add(key)
            db.add(CheckpointSample(**r))
        db.commit()
        return len(seen)
    finally:
        db.close()


def collect_once() -> int:
    frames = fetch_frames()
    travel = travel_minutes(fetch_travel_rows())
    return save_rows(score_frames(frames, travel))


# ── Reading it back ──────────────────────────────────────────────────────────

FRESH = timedelta(minutes=20)          # older than this = no current reading
SLOT_MIN = 30                          # heatmap slot
HISTORY_DAYS = 56                      # heatmap looks back 8 weeks
READY_DAYS = 28                        # heatmap shown once this much exists


SMOOTH_N = 3                           # chip = median of this many latest readings per camera


def smoothed(levels: list[int]) -> int:
    """Median of the latest readings (newest first); with two, the worse one.
    One odd reading never moves the chip on its own."""
    lv = sorted(levels[:SMOOTH_N])
    return lv[len(lv) // 2]


def latest_levels(db, now: datetime | None = None) -> dict:
    """{checkpoint: {direction: {"level", "level_index", "measured_at"} | None}}.
    Each camera's level is smoothed() over its fresh readings; a direction with
    two cameras takes the worse camera."""
    from database import CheckpointSample
    now = now or datetime.utcnow()
    rows = (db.query(CheckpointSample)
            .filter(CheckpointSample.taken_at >= now - FRESH)
            .order_by(CheckpointSample.taken_at.desc()).all())
    recent: dict[tuple[str, str, str], list[CheckpointSample]] = {}
    for r in rows:                                           # newest first
        recent.setdefault((r.checkpoint, r.direction, r.camera), []).append(r)
    out = {cp: {d: None for d in DIRECTIONS} for cp in CHECKPOINTS}
    for (cp, d, _), rs in recent.items():
        lvl, cur = smoothed([r.level for r in rs]), out[cp][d]
        if cur is None or lvl > cur["level_index"]:
            out[cp][d] = {"level": LEVELS[lvl], "level_index": lvl,
                          "measured_at": rs[0].taken_at.isoformat() + "Z"}
    return out


def history_grid(db, checkpoint: str, now: datetime | None = None) -> dict:
    """Typical level per weekday (0 = Mon) and 30-min slot, SGT, per direction:
    the median of 5-minute readings (worse camera wins), None where no data."""
    from database import CheckpointSample
    from sqlalchemy import func
    now = now or datetime.utcnow()
    first = db.query(func.min(CheckpointSample.taken_at)).filter_by(checkpoint=checkpoint).scalar()
    rows = (db.query(CheckpointSample.taken_at, CheckpointSample.direction, CheckpointSample.level)
            .filter(CheckpointSample.checkpoint == checkpoint,
                    CheckpointSample.taken_at >= now - timedelta(days=HISTORY_DAYS)).all())
    worst: dict[tuple[str, datetime], int] = {}
    for t, d, lvl in rows:
        k = (d, t.replace(minute=t.minute - t.minute % 5, second=0, microsecond=0))
        worst[k] = max(worst.get(k, 0), lvl)
    cells: dict[tuple[str, int, int], list[int]] = {}
    for (d, t), lvl in worst.items():
        local = t + timedelta(hours=8)
        cells.setdefault((d, local.weekday(), (local.hour * 60 + local.minute) // SLOT_MIN), []).append(lvl)
    slots = 24 * 60 // SLOT_MIN
    grid = {d: [[None] * slots for _ in range(7)] for d in DIRECTIONS}
    for (d, wd, slot), lv in cells.items():
        grid[d][wd][slot] = int(np.median(lv) + 0.5) if lv else None   # half rounds up (to the worse level)
    days = (now - first).total_seconds() / 86400 if first else 0.0
    return {"checkpoint": checkpoint, "levels": list(LEVELS), "slot_minutes": SLOT_MIN,
            "since": first.isoformat() + "Z" if first else None,
            "days": round(days, 1), "ready": days >= READY_DAYS, "grid": grid}


async def checkpoint_watcher() -> None:
    """Background loop started from main.py."""
    await asyncio.sleep(45)
    while True:
        try:
            n = await asyncio.to_thread(collect_once)
            logger.info("Checkpoint traffic: %d samples", n)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Checkpoint traffic pass failed: %s", exc)
        await asyncio.sleep(INTERVAL_SEC)


# ── Backfill ─────────────────────────────────────────────────────────────────

def backfill(root: str) -> int:
    """Score every archived image under root/YYYY-MM-DD/<camera>/<HHMMSS>.jpg (read-only)."""
    import json
    total = 0
    for day in sorted(Path(root).glob("20??-??-??")):
        travel_by_t: list[tuple[datetime, dict]] = []
        tt = day / "travel-times.jsonl"
        if tt.exists():
            for line in tt.read_text().splitlines():
                try:
                    d = json.loads(line)
                    t = datetime.fromisoformat(d["t"]).astimezone(timezone.utc).replace(tzinfo=None)
                    travel_by_t.append((t, travel_minutes(d["rows"])))
                except (ValueError, KeyError):
                    continue
        for cam in CAMERAS:
            rows = []
            for jpg in sorted((day / cam).glob("*.jpg")):
                local = datetime.strptime(day.name + jpg.stem, "%Y-%m-%d%H%M%S").replace(tzinfo=SGT)
                taken = local.astimezone(timezone.utc).replace(tzinfo=None)
                near = min(travel_by_t, key=lambda x: abs((x[0] - taken).total_seconds()), default=None)
                travel = near[1] if near and abs((near[0] - taken).total_seconds()) <= 600 else {}
                rows += score_frames({cam: (taken, jpg.read_bytes())}, travel)
            total += save_rows(rows)
            print(f"{day.name} {cam}: {len(rows)} rows", flush=True)
    return total


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    if len(sys.argv) == 3 and sys.argv[1] == "backfill":
        from database import init_db
        init_db()
        print(f"added {backfill(sys.argv[2])} samples")
    else:
        print(__doc__)
        sys.exit(2)
