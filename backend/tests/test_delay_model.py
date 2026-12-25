"""The prediction model: following buses, the usual pattern, timetable times, a missing or damaged file, and a whole
training run on made-up buses that are always late by the same rule."""
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta

import joblib
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import delay_training as training  # noqa: E402
from ml_model import BusDelayModel, usual_offset  # noqa: E402


def make_db(path: str, days: int = 18) -> None:
    """Two services at three stops, a bus every 12 minutes. LTA is 60 s too early per 10 minutes of waiting."""
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE bus_arrival_records (id INTEGER PRIMARY KEY, bus_stop_code TEXT, bus_service TEXT, collection_time TEXT,"
                " estimated_arrival TEXT, delay_seconds REAL, bus_load TEXT, bus_type TEXT, slot INTEGER, label_v INTEGER)")
    start = (datetime.utcnow() - timedelta(days=days)).replace(hour=22, minute=0, second=0, microsecond=0)
    rng, rows = np.random.RandomState(1), []
    for day in range(days):
        for s in ("10001", "10002", "10003"):
            for v in ("7", "8"):
                arrive = [720 * i + 37 + rng.randint(-20, 21) for i in range(90)]
                for k in range(3, 200):
                    now = k * 300
                    ahead = [a for a in arrive if a > now][:3]
                    for slot, a in enumerate(ahead, 1):
                        wait = (a - now) / 1.1                      # what LTA says: too early
                        t = start + timedelta(days=day, seconds=now)
                        e = t + timedelta(seconds=round(wait))
                        if e.second == 0:
                            e += timedelta(seconds=1)
                        d = (start + timedelta(days=day, seconds=a) - e).total_seconds() if slot == 1 and a - now <= 300 else None
                        rows.append((s, v, t.isoformat(" "), e.isoformat(" "), d, "SEA", "SD", slot, 2 if d is not None else None, t))
    rows.sort(key=lambda r: r[-1])
    con.executemany("INSERT INTO bus_arrival_records VALUES (NULL,?,?,?,?,?,?,?,?,?)", [r[:-1] for r in rows])
    con.commit()
    con.close()


class TrainingRun(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory()
        cls.db, cls.out = os.path.join(cls.dir.name, "bus.db"), os.path.join(cls.dir.name, "m.joblib")
        make_db(cls.db)
        cls.result = training.train(training.read(cls.db))
        joblib.dump(cls.result, cls.out)

    @classmethod
    def tearDownClass(cls):
        cls.dir.cleanup()

    def test_every_reading_gets_its_buss_arrival(self):
        d = training.follow(training.read(self.db))
        y, wait = d.y.to_numpy(), (d.e - d.t).to_numpy()
        ok = np.isfinite(y)
        self.assertGreater(ok.mean(), .9)
        self.assertLess(np.abs(y[ok] - wait[ok] * .1).max(), 3)      # far-out buses too, which the table never labelled
        self.assertGreater(wait[ok].max(), 1500)

    def test_it_learns_the_rule_and_is_scored_on_unseen_days(self):
        r = self.result
        self.assertGreater(r["improvement_pct"], 60)
        self.assertTrue({2, 3, 4} <= r["enabled_bands"])
        self.assertEqual(set(r["stop_report"]), {"10001", "10002", "10003"})

    def _bus(self, now, minutes, slot=1, svc="7", **kw):
        return {"service_no": svc, "slot": slot, "estimated": now + timedelta(minutes=minutes, seconds=7), "load": "SEA",
                "type": "SD", "monitored": True, **kw}

    def test_serving(self):
        m = BusDelayModel(self.out)
        self.assertTrue(m.reload_if_changed())
        self.assertFalse(m.reload_if_changed())
        now = datetime.utcnow().replace(hour=4, minute=0, second=20, microsecond=0)
        a = m.predict_stop("10001", now, [self._bus(now, 10), self._bus(now, 21, 2)])
        self.assertTrue(25 < a[0] < 100 and 70 < a[1] < 190, a)
        whole = (now + timedelta(minutes=10)).replace(second=0)
        self.assertEqual(m.predict_stop("10001", now, [self._bus(now, 10, estimated=whole, monitored=False)]), [0.0])
        self.assertNotEqual(m.predict_stop("10001", now, [self._bus(now, 10, estimated=whole)]), [0.0])   # tracked, :00 by chance
        self.assertEqual(m.predict_stop("10001", now, [self._bus(now, -1)]), [0.0])
        b = m.predict_stop("99999", now, [self._bus(now, 10, svc="NEW", load=None, type="??")])           # nothing known
        self.assertTrue(abs(b[0]) <= 300)

    def test_live_inputs_equal_training_inputs(self):
        d = training.follow(training.read(self.db))
        table = training.arrivals_by_day(d)
        today = d.day.max()
        x = training.add_usual(d[(d.day == today) & (d.e > d.t)], table)
        t0 = x.t.iloc[len(x) // 2]
        x = x[(x.t == t0) & (x.stop.astype(str) == "10002")]
        m = BusDelayModel(self.out)
        m.reload_if_changed()
        seen = []

        class Spy:
            def predict(self, X):
                seen.append(X.copy())
                return np.zeros(len(X))
        usual = {k: {w: [z for q, kind, z in v if kind == w and q < today][-training.USUAL_DAYS:] for w in (0, 1, 2)} for k, v in table.items()}
        names = d.stop.cat.categories, d.svc.cat.categories
        m._d = {**m._d, "models": [Spy()], "enabled_bands": set(range(6)), "usual": {(names[0][a], names[1][b]): u for (a, b), u in usual.items()}}
        now = datetime(1970, 1, 1) + timedelta(seconds=float(t0))
        m.predict_stop("10002", now, [{"service_no": str(r.svc), "slot": int(r.slot), "load": "SEA", "type": "SD", "monitored": True,
                                       "estimated": datetime(1970, 1, 1) + timedelta(seconds=float(r.e))} for r in x.itertuples()])
        want = training._matrix(x, m._d["svc_vocab"], m._d["stop_vocab"])
        np.testing.assert_allclose(seen[0], want, atol=.01)

    def test_a_missing_or_damaged_file_changes_nothing(self):
        gone = BusDelayModel(os.path.join(self.dir.name, "none"))
        self.assertFalse(gone.reload_if_changed())
        now = datetime.utcnow()
        self.assertEqual(gone.predict_stop("10001", now, [self._bus(now, 10)]), [0.0])
        self.assertFalse(gone.status()["trained"])
        path = os.path.join(self.dir.name, "copy")
        joblib.dump(self.result, path)
        m = BusDelayModel(path)
        m.reload_if_changed()
        with open(path, "wb") as f:
            f.write(b"broken")
        os.utime(path, (1, 1))
        self.assertFalse(m.reload_if_changed())
        self.assertTrue(m.status()["trained"])


class UsualPattern(unittest.TestCase):
    def test_nearest_arrival_and_missing_days(self):
        days = [np.array([100., 1000.]), np.array([140., 1100.]), np.array([5000.])]
        med, sd = usual_offset(days, np.array([120., 5000.]))
        self.assertAlmostEqual(med[0], 0)
        self.assertAlmostEqual(sd[0], 20)
        self.assertTrue(np.isnan(med[1]))           # only one day had a bus around then
        self.assertTrue(np.isnan(usual_offset([], np.array([5.]))[0][0]))


if __name__ == "__main__":
    unittest.main()
