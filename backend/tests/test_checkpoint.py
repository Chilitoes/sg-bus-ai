"""Checkpoint traffic: scorer thresholds, migration, API and push alert.

Run from backend/:  ../.venv/bin/python -m unittest tests.test_checkpoint -v
Uses a throwaway SQLite file; never touches bus_data.db. No network.
"""
import asyncio
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

_TMP = tempfile.mkdtemp()
os.environ["DATABASE_URL"] = f"sqlite:///{_TMP}/test.db"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import checkpoint_scorer as cs                      # noqa: E402
from database import CheckpointSample, PushAlert, SessionLocal, init_db   # noqa: E402

init_db()


def _sample(db, minutes_ago, cp="woodlands", d="in", cam="2701", level=0, count=1.0, now=None):
    now = now or datetime.utcnow()
    db.add(CheckpointSample(taken_at=now - timedelta(minutes=minutes_ago), checkpoint=cp, direction=d,
                            camera=cam, count=count, level=level))


def _wipe():
    db = SessionLocal()
    db.query(CheckpointSample).delete()
    db.query(PushAlert).delete()
    db.commit()
    db.close()


class Thresholds(unittest.TestCase):
    def test_level_boundaries(self):
        t = (8, 18.5, 37.5)
        self.assertEqual([cs.level_for(c, t) for c in (0, 7.9, 8, 18.4, 18.5, 37.4, 37.5, 90)],
                         [0, 0, 1, 1, 2, 2, 3, 3])

    def test_every_zone_has_increasing_thresholds(self):
        for z in cs.ZONES:
            self.assertEqual(len(z.thresholds), 3, z)
            self.assertTrue(z.thresholds[0] < z.thresholds[1] < z.thresholds[2], z)
            self.assertIn(z.checkpoint, cs.CHECKPOINTS)
            self.assertIn(z.direction, cs.DIRECTIONS)

    def test_both_directions_covered_at_both_checkpoints(self):
        self.assertEqual({(z.checkpoint, z.direction) for z in cs.ZONES},
                         {(c, d) for c in cs.CHECKPOINTS for d in cs.DIRECTIONS})

    def test_point_in_polygon(self):
        import numpy as np
        sq = ((0, 0), (10, 0), (10, 10), (0, 10))
        got = cs._inside(np.array([5.0, 15.0, 0.5, 9.9]), np.array([5.0, 5.0, 0.5, 11.0]), sq)
        self.assertEqual(got.tolist(), [True, False, True, False])

    def test_smoothed_is_median_of_three_and_worse_of_two(self):
        self.assertEqual(cs.smoothed([3]), 3)
        self.assertEqual(cs.smoothed([1, 3]), 3)              # two readings: the worse one
        self.assertEqual(cs.smoothed([3, 2, 3]), 3)           # busy/jammed flip holds at jammed
        self.assertEqual(cs.smoothed([2, 3, 2]), 2)
        self.assertEqual(cs.smoothed([3, 0, 0]), 0)           # one spike does not move it
        self.assertEqual(cs.smoothed([0, 0, 3, 3]), 0)        # only the newest three count

    def test_tuas_in_counts_cars_not_lorries(self):
        """The 4703 zone covers lanes lorries share, so it counts cars and motorcycles only."""
        import io
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (1920, 1080)).save(buf, "JPEG")
        # (x1, y1, x2, y2, score, cls): a car and a lorry both inside 4703 and inside 4713
        fake = {"4703": [(900, 220, 960, 270, 0.9, 2), (1100, 200, 1250, 300, 0.9, 7), (950, 240, 990, 280, 0.9, 3)],
                "4713": [(1400, 400, 1460, 450, 0.9, 2), (1500, 450, 1600, 540, 0.9, 7)]}
        orig = cs.detect
        try:
            import numpy as np
            for cam, dets in fake.items():
                cs.detect = lambda img, box, d=dets: np.array(d, np.float32)
                got = {(z.checkpoint, z.direction): n for z, n in cs.zone_counts(cam, buf.getvalue()).items()}
                if cam == "4703":
                    self.assertEqual(got, {("tuas", "in"): 1.5})       # car 1 + motorcycle 0.5, lorry left out
                else:
                    self.assertEqual(got, {("tuas", "out"): 3.0})      # car 1 + lorry 2
        finally:
            cs.detect = orig

    def test_travel_minutes(self):
        rows = [{"Name": "BKE", "Direction": 2, "StartPoint": "WOODLANDS CENTRE", "EstTime": 3},
                {"Name": "AYE", "Direction": 2, "StartPoint": "TUAS CHECKPOINT", "EstTime": 1},
                {"Name": "BKE", "Direction": 1, "StartPoint": "BKE/SLE INTERCHANGE", "EstTime": 1}]
        self.assertEqual(cs.travel_minutes(rows), {("woodlands", "in"): 3, ("tuas", "in"): 1})


class Migration(unittest.TestCase):
    def test_init_db_adds_table_to_existing_db_and_keeps_data(self):
        path = f"{_TMP}/old.db"
        con = sqlite3.connect(path)   # a pre-feature database with one alert in it
        con.execute("CREATE TABLE push_alerts (id VARCHAR(40) PRIMARY KEY, kind VARCHAR(10) NOT NULL, "
                    "endpoint VARCHAR(1000) NOT NULL, p256dh VARCHAR(200) NOT NULL, auth VARCHAR(100) NOT NULL, "
                    "service_no VARCHAR(8) NOT NULL, watch_stop VARCHAR(10) NOT NULL, board_stop VARCHAR(10), "
                    "dest_stop VARCHAR(10), title_stop VARCHAR(120), skip_until DATETIME, bus_lat FLOAT, "
                    "bus_lng FLOAT, phase VARCHAR(10), created_at DATETIME NOT NULL, expires_at DATETIME NOT NULL)")
        con.execute("INSERT INTO push_alerts (id, kind, endpoint, p256dh, auth, service_no, watch_stop, created_at, "
                    "expires_at) VALUES ('a1','arrive','https://fcm.googleapis.com/x','k','a','858','46211',"
                    "'2026-12-08 00:00:00','2026-12-08 03:00:00')")
        con.commit(); con.close()
        code = ("import database; database.init_db(); database.init_db(); print('ok')")
        import subprocess
        r = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).resolve().parent.parent,
                           env={**os.environ, "DATABASE_URL": f"sqlite:///{path}"}, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        con = sqlite3.connect(path)
        cols = {row[1] for row in con.execute("PRAGMA table_info(checkpoint_samples)")}
        idx = {row[1] for row in con.execute("PRAGMA index_list(checkpoint_samples)")}
        kept = con.execute("SELECT id, client_ip FROM push_alerts").fetchall()
        con.close()
        self.assertTrue({"taken_at", "checkpoint", "direction", "camera", "count", "level", "travel_min"} <= cols)
        self.assertIn("ix_checkpoint_samples_cp_time", idx)
        self.assertEqual(kept, [("a1", None)])   # existing alert kept, column migration still ran

    def test_duplicate_sample_is_skipped(self):
        _wipe()
        t = datetime(2026, 12, 8, 1, 0)
        row = {"taken_at": t, "checkpoint": "tuas", "direction": "in", "camera": "4703", "count": 3.0,
               "level": 0, "travel_min": None}
        self.assertEqual(cs.save_rows([row, dict(row)]), 1)
        self.assertEqual(cs.save_rows([row]), 0)


class Api(unittest.TestCase):
    def setUp(self):
        _wipe()

    def test_latest_levels_worse_camera_wins_and_stale_is_none(self):
        db = SessionLocal()
        now = datetime(2026, 12, 8, 2, 0)
        _sample(db, 3, d="out", cam="2701", level=1, now=now)
        _sample(db, 4, d="out", cam="2702", level=3, now=now)
        _sample(db, 3, d="in", cam="2701", level=0, now=now)
        _sample(db, 45, cp="tuas", d="in", cam="4703", level=3, now=now)   # too old
        db.commit()
        got = cs.latest_levels(db, now=now)
        db.close()
        self.assertEqual(got["woodlands"]["out"]["level"], "jammed")
        self.assertEqual(got["woodlands"]["in"]["level"], "clear")
        self.assertEqual(got["woodlands"]["in"]["measured_at"], "2026-12-08T01:57:00Z")
        self.assertIsNone(got["tuas"]["in"])
        self.assertIsNone(got["tuas"]["out"])

    def test_latest_levels_smooths_flips(self):
        db = SessionLocal()
        now = datetime(2026, 12, 8, 2, 0)
        for m, lvl in ((1, 2), (6, 3), (11, 2), (16, 3)):            # newest first: busy, jammed, busy, jammed
            _sample(db, m, cp="tuas", d="in", cam="4703", level=lvl, now=now)
        for m, lvl in ((1, 3), (6, 0), (11, 0)):                      # one jammed spike after two clear
            _sample(db, m, cp="tuas", d="out", cam="4713", level=lvl, now=now)
        db.commit()
        got = cs.latest_levels(db, now=now)
        db.close()
        self.assertEqual(got["tuas"]["in"]["level"], "busy")
        self.assertEqual(got["tuas"]["in"]["measured_at"], "2026-12-08T01:59:00Z")
        self.assertEqual(got["tuas"]["out"]["level"], "clear")

    def test_history_grid_and_ready_flag(self):
        db = SessionLocal()
        now = datetime(2026, 12, 8, 2, 0)            # Tue 10:00 SGT
        # Monday 18:00-18:29 SGT (10:00 UTC), three weeks: jammed, jammed, moderate -> median jammed
        for weeks, lvl in ((1, 3), (2, 3), (3, 1)):
            t = datetime(2026, 12, 7, 10, 10) - timedelta(weeks=weeks - 1)
            db.add(CheckpointSample(taken_at=t, checkpoint="woodlands", direction="out", camera="2701",
                                    count=40, level=lvl))
        db.commit()
        g = cs.history_grid(db, "woodlands", now=now)
        self.assertEqual(g["grid"]["out"][0][36], 3)          # Mon, slot 36 = 18:00
        self.assertIsNone(g["grid"]["out"][0][35])
        self.assertIsNone(g["grid"]["in"][0][36])
        self.assertEqual(len(g["grid"]["in"]), 7)
        self.assertEqual(len(g["grid"]["in"][0]), 48)
        self.assertFalse(g["ready"])                          # first sample 16 Nov -> 21.7 days
        self.assertEqual(g["since"], "2026-11-23T10:10:00Z")
        db.add(CheckpointSample(taken_at=now - timedelta(days=29), checkpoint="woodlands", direction="in",
                                camera="2701", count=1, level=0))
        db.commit()
        self.assertTrue(cs.history_grid(db, "woodlands", now=now)["ready"])
        db.close()

    def test_endpoints(self):
        import api_routes
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        class _Resp:
            status_code = 200
            def __init__(self, body): self._b = body
            def json(self): return self._b

        class _Client:   # stands in for data.gov.sg
            def __init__(self, *a, **k): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False
            async def get(self, url, **k):
                if "traffic-images" in url:
                    return _Resp({"items": [{"cameras": [{"camera_id": "2701", "image": "https://x/1.jpg",
                                  "timestamp": "2026-12-08T10:00:00+08:00",
                                  "location": {"latitude": 1.45, "longitude": 103.77}}]}]})
                return _Resp({"items": []})

        db = SessionLocal()
        _sample(db, 2, d="in", cam="2701", level=2)
        db.commit(); db.close()
        real = api_routes.httpx.AsyncClient
        api_routes.httpx.AsyncClient = _Client
        api_routes._cp_cache = None
        try:
            app = FastAPI(); app.include_router(api_routes.router, prefix="/api")
            c = TestClient(app)
            r = c.get("/api/checkpoint/traffic").json()
            self.assertEqual(r["woodlands"]["levels"]["in"]["level"], "busy")
            self.assertIsNone(r["woodlands"]["levels"]["out"])
            self.assertEqual(r["tuas"]["levels"], {"in": None, "out": None})
            self.assertEqual(r["woodlands"]["cameras"][0]["id"], "2701")
            h = c.get("/api/checkpoint/history?checkpoint=tuas")
            self.assertEqual(h.status_code, 200)
            self.assertEqual(set(h.json()["grid"]), {"in", "out"})
            self.assertEqual(c.get("/api/checkpoint/history?checkpoint=johor").status_code, 422)
        finally:
            api_routes.httpx.AsyncClient = real


class PushAlertFiring(unittest.TestCase):
    SUB = {"endpoint": "https://fcm.googleapis.com/fcm/send/abc", "keys": {"p256dh": "k", "auth": "a"}}

    def setUp(self):
        _wipe()
        import push_routes
        self.pr = push_routes
        self.sent = []
        self._real = (push_routes._send, push_routes.push_enabled)
        push_routes._send = lambda a, title, body: self.sent.append((a.watch_stop, a.service_no, title)) or True
        push_routes.push_enabled = lambda: True
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        app = FastAPI(); app.include_router(push_routes.router, prefix="/api")
        self.c = TestClient(app)

    def tearDown(self):
        self.pr._send, self.pr.push_enabled = self._real

    def _create(self, **over):
        body = {"subscription": self.SUB, "checkpoint": "woodlands", "direction": "in", **over}
        return self.c.post("/api/push/checkpoint-alerts", json=body)

    def _run(self):
        return asyncio.run(self.pr.run_once())

    def test_validation_and_allowlist(self):
        self.assertEqual(self._create(checkpoint="johor").status_code, 422)
        self.assertEqual(self._create(direction="up").status_code, 422)
        bad = {**self.SUB, "endpoint": "https://evil.example/\\@fcm.googleapis.com/x"}
        self.assertEqual(self._create(subscription=bad).status_code, 400)
        self.assertEqual(self._create().status_code, 200)
        self.assertEqual(self._create().status_code, 200)    # same one again replaces, not stacks
        db = SessionLocal(); n = db.query(PushAlert).count(); db.close()
        self.assertEqual(n, 1)

    def test_bus_alert_path_unchanged_by_shared_caps(self):
        from database import BusStop
        db = SessionLocal()
        if not db.query(BusStop).filter_by(bus_stop_code="46211").first():
            db.add(BusStop(bus_stop_code="46211", description="Woodlands Int"))
            db.commit()
        db.close()
        body = {"subscription": self.SUB, "kind": "arrive", "service_no": "950", "stop": "46211"}
        self.assertEqual(self.c.post("/api/push/alerts", json=body).status_code, 200)
        self.assertEqual(self.c.post("/api/push/alerts", json=body).status_code, 200)   # replaces
        self.assertEqual(self._create().status_code, 200)                                # other kind stacks
        db = SessionLocal()
        kinds = sorted(k for (k,) in db.query(PushAlert.kind).all())
        db.close()
        self.assertEqual(kinds, ["arrive", "checkpoint"])
        self.assertEqual(self.c.post("/api/push/alerts", json={**body, "stop": "99999"}).status_code, 400)

    def test_fires_once_after_two_good_readings(self):
        self.assertEqual(self._create().status_code, 200)
        db = SessionLocal()
        a = db.query(PushAlert).one()
        start = a.created_at
        db.add(CheckpointSample(taken_at=start - timedelta(minutes=5), checkpoint="woodlands", direction="in",
                                camera="2701", count=2, level=0))           # before the alert: ignored
        db.add(CheckpointSample(taken_at=start + timedelta(minutes=1), checkpoint="woodlands", direction="in",
                                camera="2701", count=30, level=3))
        db.add(CheckpointSample(taken_at=start + timedelta(minutes=6), checkpoint="woodlands", direction="in",
                                camera="2701", count=9, level=1))
        db.add(CheckpointSample(taken_at=start + timedelta(minutes=6), checkpoint="woodlands", direction="out",
                                camera="2701", count=1, level=0))          # other direction: ignored
        db.commit()
        self.assertEqual(self._run(), 0)          # only one good reading so far
        db.add(CheckpointSample(taken_at=start + timedelta(minutes=11), checkpoint="woodlands", direction="in",
                                camera="2701", count=3, level=0))
        db.commit()
        self.assertEqual(self._run(), 1)
        self.assertEqual(self.sent, [("woodlands", "in", "Woodlands into Singapore: now Clear")])
        chip = cs.latest_levels(db, now=start + timedelta(minutes=12))["woodlands"]["in"]
        self.assertLessEqual(chip["level_index"], 1)   # the chip agrees when the alert fires
        self.assertEqual(self._run(), 0)          # gone after firing
        self.assertEqual(db.query(PushAlert).count(), 0)
        db.close()

    def test_no_fire_while_other_camera_still_jammed(self):
        self.assertEqual(self._create(checkpoint="woodlands", direction="out").status_code, 200)
        db = SessionLocal()
        a = db.query(PushAlert).one()
        start = a.created_at
        for m in (-6, -1):    # 2702 jammed just before the alert, then stops reporting
            db.add(CheckpointSample(taken_at=start + timedelta(minutes=m), checkpoint="woodlands",
                                    direction="out", camera="2702", count=30, level=3))
        for m in (1, 6):      # 2701 moderate twice after the alert
            db.add(CheckpointSample(taken_at=start + timedelta(minutes=m), checkpoint="woodlands",
                                    direction="out", camera="2701", count=9, level=1))
        db.commit()
        self.assertEqual(cs.latest_levels(db)["woodlands"]["out"]["level"], "jammed")
        self.assertEqual(self._run(), 0)      # chip still says Jammed: hold the alert
        self.assertEqual(self.sent, [])
        self.assertEqual(db.query(PushAlert).count(), 1)
        db.close()

    def test_busy_reading_blocks_and_alert_expires(self):
        self.assertEqual(self._create(checkpoint="tuas", direction="out").status_code, 200)
        db = SessionLocal()
        a = db.query(PushAlert).one()
        for m, lvl in ((1, 1), (6, 2)):
            db.add(CheckpointSample(taken_at=a.created_at + timedelta(minutes=m), checkpoint="tuas",
                                    direction="out", camera="4713", count=10, level=lvl))
        db.commit()
        self.assertEqual(self._run(), 0)
        a.expires_at = datetime.utcnow() - timedelta(seconds=1)
        db.commit()
        self._run()
        self.assertEqual(db.query(PushAlert).count(), 0)
        self.assertEqual(self.sent, [])
        db.close()


if __name__ == "__main__":
    unittest.main()
