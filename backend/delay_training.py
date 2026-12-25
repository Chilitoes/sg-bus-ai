"""
Nightly training of the arrival-time correction (ml_model.py). Its own process: python delay_training.py [database] [out]

1. Read the last DAYS days of arrival records by id (they are in time order), so nothing scans the whole table.
2. Follow each bus from one reading to the next until it arrives, and carry its arrival time back to every earlier
   reading. The labels in the table only cover readings within about 2 minutes of the bus's later ones, which leaves out
   exactly the readings that were far off.
3. Leave out timetable times (whole minutes): see ml_model.py.
4. Train on the older days, score on the most recent ones, switch on the wait bands that win, train again on everything.
"""

import logging
import os
import sqlite3
import sys
import time
from datetime import date, datetime, timedelta

import joblib
import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingRegressor

from ml_model import (BANDS, FEATURES, LOAD_MAP, MAX_ADJUSTMENT_SEC, MAX_CATEGORIES, MODEL_VERSION, TYPE_MAP, USUAL_DAYS,
                      day_kind, usual_offset, wait_band)

logger = logging.getLogger("delay_training")

DAYS = 35
TEST_DAYS = 6
SAMPLE = 700_000
SCORE_SAMPLE = 300_000
MIN_ROWS = 20_000
MIN_BAND_ROWS = 200
MIN_GAIN_PCT = 2.0
MIN_STOP_ROWS = 300
CHUNK = 250_000
READ_GAP = 700          # s between two readings of a stop that can still be linked
COLUMNS = "bus_stop_code, bus_service, collection_time, estimated_arrival, delay_seconds, bus_load, bus_type, slot, label_v"


# ── Reading ───────────────────────────────────────────────────────────────────

def _first_id(con: sqlite3.Connection, since: str) -> int:
    lo, hi = con.execute("SELECT min(id), max(id) FROM bus_arrival_records").fetchone()
    if lo is None:
        return 0
    while lo < hi:
        mid = (lo + hi) // 2
        t = con.execute("SELECT collection_time FROM bus_arrival_records WHERE id >= ? ORDER BY id LIMIT 1", (mid,)).fetchone()[0]
        lo, hi = (mid + 1, hi) if t < since else (lo, mid)
    return lo


def _seconds(s: pd.Series) -> np.ndarray:
    return pd.to_datetime(s, format="ISO8601").values.astype("datetime64[ms]").astype("int64") / 1000.0


def read(db: str, days: int = DAYS) -> pd.DataFrame:
    connect = lambda: sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)  # noqa: E731
    con = connect()
    a = _first_id(con, (datetime.utcnow() - timedelta(days=days)).isoformat(sep=" "))
    end = con.execute("SELECT max(id) FROM bus_arrival_records").fetchone()[0] or 0
    con.close()
    parts = []
    while a <= end:
        con = connect()         # short reads: a long one would keep the write-ahead log from being tidied
        q = pd.read_sql_query(f"SELECT {COLUMNS} FROM bus_arrival_records WHERE id >= ? AND id < ? AND slot IS NOT NULL",
                              con, params=(a, a + CHUNK))
        con.close()
        a += CHUNK
        if q.empty:
            continue
        parts.append(pd.DataFrame({
            "stop": q.bus_stop_code.astype(str).astype("category"), "svc": q.bus_service.astype(str).astype("category"),
            "t": _seconds(q.collection_time), "e": _seconds(q.estimated_arrival),
            "y0": np.where(q.label_v == 2, q.delay_seconds, np.nan).astype("float32"),
            "load": q.bus_load.map(LOAD_MAP).astype("float32"), "type": q.bus_type.map(TYPE_MAP).astype("float32"),
            "slot": q.slot.astype("int8")}))
    if not parts:
        return pd.DataFrame()
    stops = pd.api.types.union_categoricals([p.stop for p in parts])
    svcs = pd.api.types.union_categoricals([p.svc for p in parts])
    d = pd.concat([p.drop(columns=["stop", "svc"]) for p in parts], ignore_index=True)
    d["stop"], d["svc"] = stops, svcs
    # only stops that are followed long enough to see buses arrive
    n = d.stop[d.y0.notna()].value_counts()
    d = d[d.stop.isin(n[n >= 200].index) & (d.e - d.t > -120) & d.slot.between(1, 3)]
    return d.assign(stop=d.stop.cat.remove_unused_categories())


# ── Following each bus ────────────────────────────────────────────────────────

def follow(d: pd.DataFrame) -> pd.DataFrame:
    """Adds y (seconds between LTA's time and the real arrival), the gaps, the timetable mark, and day columns."""
    d = d.assign(s=d.stop.cat.codes.astype("int32"), v=d.svc.cat.codes.astype("int32"))
    d = d.sort_values(["s", "v", "t", "slot"], kind="stable").reset_index(drop=True)
    d = d[~d.duplicated(["s", "v", "t", "slot"])].reset_index(drop=True)
    n = len(d)
    s, v, t, e, slot = (d[c].to_numpy() for c in ("s", "v", "t", "e", "slot"))
    k = slot.astype(int) - 1
    first = np.r_[True, (s[1:] != s[:-1]) | (v[1:] != v[:-1]) | (t[1:] != t[:-1])]
    g = np.cumsum(first) - 1
    start = np.flatnonzero(first)
    G = len(start)
    row = np.full((G, 3), -1)
    row[g, k] = np.arange(n)
    est = np.where(row >= 0, e[np.maximum(row, 0)], np.nan)
    pad = np.column_stack([np.full(G, np.nan), est, np.full(G, np.nan)])
    gap_prev, gap_next = e - pad[g, k], pad[g, k + 2] - e

    # Reading i -> reading i+1 of the same service: buses keep their order, so either nobody left or the first 1-2 did.
    gt, gs, gv = t[start], s[start], v[start]
    i = np.flatnonzero((gs[1:] == gs[:-1]) & (gv[1:] == gv[:-1]) & (gt[1:] - gt[:-1] <= READ_GAP))
    a, b, now = est[i], est[i + 1], gt[i + 1]
    costs = []
    for left in range(3):
        move = np.abs(a[:, left:] - b[:, :3 - left])
        seen = np.isfinite(move).sum(1)
        c = np.where(seen > 0, np.nansum(np.minimum(move, 900), axis=1) / np.maximum(seen, 1), 1e6)
        for q in range(left):                                   # a bus that left has to have been due
            c += np.nan_to_num(np.clip(a[:, q] - now - 30, 0, 2000))
        c += np.nan_to_num(np.clip(now - a[:, left] - 30, 0, 900)) * .5   # a bus that stayed should not be long overdue
        costs.append(c)
    costs = np.array(costs)
    best, good = costs.argmin(0), costs.min(0) < 400
    nxt = np.full(n, -1)
    for left in range(3):
        m = i[good & (best == left)]
        for q in range(left, 3):
            x, y = row[m, q], row[m + 1, q - left]
            ok = (x >= 0) & (y >= 0)
            x, y = x[ok], y[ok]
            ok = np.abs(e[x] - e[y]) < 600
            nxt[x[ok]] = y[ok]

    # The collector knows when the bus was last seen before it arrived (it reads every minute then); carry it back.
    y0 = d.y0.to_numpy(dtype=float)
    last = (nxt < 0) & np.isfinite(y0) & (k == 0) & (e - t < 420)
    actual = np.where(last, e + y0, np.nan)
    for _ in range(14):
        m = (nxt >= 0) & np.isnan(actual)
        actual[m] = actual[nxt[m]]

    local = t + 8 * 3600
    day = (local // 86400).astype(int)
    kinds = {x: day_kind(date.fromordinal(date(1970, 1, 1).toordinal() + int(x))) for x in np.unique(day)}
    return d.assign(y=actual - e, gap_prev=gap_prev, gap_next=gap_next, timetable=(np.round(e) % 60) == 0, day=day,
                    minute=(local % 86400) // 60, weekday=(day + 3) % 7, kind=pd.Series(day).map(kinds).to_numpy(),
                    tod=(e + 8 * 3600) % 86400, actual=actual)


# ── The usual pattern of each service at each stop ────────────────────────────

def arrivals_by_day(d: pd.DataFrame) -> dict:
    """(s, v) -> [(day, kind, sorted seconds of the day)], oldest day first."""
    a = d[(d.slot == 1) & ~d.timetable & np.isfinite(d.actual)]
    local = a.actual.to_numpy() + 8 * 3600
    a = pd.DataFrame({"s": a.s.to_numpy(), "v": a.v.to_numpy(), "day": (local // 86400).astype(int), "tod": local % 86400})
    a["same"] = (a.tod // 45).astype(int)
    a = a.drop_duplicates(["s", "v", "day", "same"]).sort_values(["s", "v", "day", "tod"])
    kinds = {x: day_kind(date.fromordinal(date(1970, 1, 1).toordinal() + int(x))) for x in a.day.unique()}
    out: dict = {}
    for (s, v, day), x in a.groupby(["s", "v", "day"], sort=True).tod:
        out.setdefault((s, v), []).append((day, kinds[day], x.to_numpy(dtype="float32")))
    return out


def add_usual(d: pd.DataFrame, table: dict) -> pd.DataFrame:
    """For every row only days before its own count, as it would have been at the time."""
    med, sd = np.full(len(d), np.nan), np.full(len(d), np.nan)
    tod, kind = d.tod.to_numpy(), d.kind.to_numpy()
    for (s, v, day), ix in d.groupby(["s", "v", "day"]).indices.items():
        days = [x for q, w, x in table.get((s, v), []) if q < day and w == kind[ix[0]]][-USUAL_DAYS:]
        if len(days) >= 2:
            med[ix], sd[ix] = usual_offset(days, tod[ix])
    return d.assign(usual=med, usual_sd=sd)


# ── Fitting and scoring ───────────────────────────────────────────────────────

def _codes(names: pd.Series) -> dict[str, int]:
    return {str(x): i for i, x in enumerate(names.value_counts().index[:MAX_CATEGORIES])}


def _matrix(d: pd.DataFrame, svcs: dict, stops: dict) -> np.ndarray:
    return np.column_stack([d.minute, d.weekday, d.kind, d.load, d.type, np.minimum(60.0, (d.e - d.t) / 60), d.slot, d.gap_prev,
                            d.gap_next, d.usual, d.usual_sd, d.svc.astype(str).map(svcs), d.stop.astype(str).map(stops)]).astype(float)


def _fit(d: pd.DataFrame, seeds: int):
    svcs, stops = _codes(d.svc.astype(str)), _codes(d.stop.astype(str))
    X, y = _matrix(d, svcs, stops), np.clip(d.y.to_numpy(), -1200, 1200)
    models = [HistGradientBoostingRegressor(
        loss="absolute_error", max_iter=300, learning_rate=0.08, max_leaf_nodes=63, l2_regularization=1.0, early_stopping=False,
        categorical_features=[FEATURES.index("svc_cat"), FEATURES.index("stop_cat")], random_state=i).fit(X, y)
        for i in range(seeds)]
    return models, svcs, stops


def _sample(d: pd.DataFrame, n: int, seed: int = 0) -> pd.DataFrame:
    return d if len(d) <= n else d.iloc[np.sort(np.random.RandomState(seed).choice(len(d), n, replace=False))]


def train(d: pd.DataFrame, history: list | None = None) -> dict:
    d = follow(d)
    table = arrivals_by_day(d)
    use = add_usual(d[np.isfinite(d.y) & ~d.timetable & (d.e > d.t)], table)
    if len(use) < MIN_ROWS:
        raise SystemExit(f"Only {len(use)} usable rows: keeping the model there is.")
    cut = (use.day.max() - TEST_DAYS + 1) * 86400 - 8 * 3600
    test = _sample(use[use.t >= cut], SCORE_SAMPLE)
    models, svcs, stops = _fit(_sample(use[use.actual + 400 < cut], SAMPLE), 1)
    wait, y = (test.e - test.t).to_numpy(), test.y.to_numpy()
    pred = np.clip(np.maximum(models[0].predict(_matrix(test, svcs, stops)), -.5 * wait), -MAX_ADJUSTMENT_SEC, MAX_ADJUSTMENT_SEC)

    band, enabled, report = wait_band(wait), set(), {}
    for b in range(BANDS):
        m = band == b
        if not m.any():
            continue
        lta, ai = float(np.abs(y[m]).mean()), float(np.abs(y[m] - pred[m]).mean())
        gain = (lta - ai) / lta * 100 if lta else 0.0
        report[b] = {"rows": int(m.sum()), "lta_mae": round(lta, 1), "ai_mae": round(ai, 1), "gain_pct": round(gain, 1)}
        if m.sum() >= MIN_BAND_ROWS and gain >= MIN_GAIN_PCT:
            enabled.add(b)
    err0, err = np.abs(y), np.abs(y - np.where(np.isin(band, list(enabled)), pred, 0.0))   # what people get to see
    by_stop = {}
    for code, x in pd.DataFrame({"stop": test.stop.astype(str).to_numpy(), "a": err0, "b": err}).groupby("stop"):
        if len(x) >= MIN_STOP_ROWS:
            lta, ai, p, q = x.a.mean(), x.b.mean(), (x.a <= 60).mean() * 100, (x.b <= 60).mean() * 100
            by_stop[code] = {"samples": len(x), "lta_pct": round(p), "ai_pct": round(q), "delta_pct": round(q - p),
                             "lta_mae_sec": round(float(lta), 1), "ai_mae_sec": round(float(ai), 1),
                             "mae_improvement_pct": round(float((lta - ai) / lta * 100), 1) if lta else 0.0}
    final, svcs, stops = _fit(_sample(use, SAMPLE), 2)
    names = d.stop.cat.categories, d.svc.cat.categories
    usual = {(str(names[0][s]), str(names[1][v])): {w: [x for _, q, x in days if q == w][-USUAL_DAYS:] for w in (0, 1, 2)}
             for (s, v), days in table.items()}
    base, mae = float(err0.mean()), float(err.mean())
    result = {"version": MODEL_VERSION, "features": FEATURES, "models": final, "svc_vocab": svcs, "stop_vocab": stops,
              "usual": usual, "last_trained": datetime.utcnow(), "rows": len(use), "mae": mae, "baseline_mae": base,
              "improvement_pct": (base - mae) / base * 100, "residual_p90": float(np.percentile(err, 90)),
              "enabled_bands": enabled, "band_report": report, "stop_report": by_stop}
    result["history"] = (history or [])[-119:] + [{"date": str(date.today()), "lta": round(base, 1), "ai": round(mae, 1)}]
    return result


def main(argv: list[str]) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s")
    from config import DATABASE_URL, MODEL_PATH
    db = argv[0] if argv else DATABASE_URL.removeprefix("sqlite:///")
    out = argv[1] if len(argv) > 1 else MODEL_PATH
    t0 = time.time()
    try:
        history = joblib.load(out).get("history", [])
    except Exception:
        history = []
    d = read(db)
    if d.empty:
        raise SystemExit("No arrival records: keeping the model there is.")
    logger.info("Read %d records in %.0fs", len(d), time.time() - t0)
    r = train(d, history)
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    joblib.dump(r, out + ".new", compress=3)
    os.replace(out + ".new", out)
    logger.info("Trained in %.0fs  rows=%d  error %.1fs, LTA alone %.1fs (%+.1f%%)  bands=%s  %s", time.time() - t0, r["rows"],
                r["mae"], r["baseline_mae"], r["improvement_pct"], sorted(r["enabled_bands"]), r["band_report"])


if __name__ == "__main__":
    main(sys.argv[1:])
