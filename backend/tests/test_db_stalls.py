"""Regression tests for the bus-arrival stalls: a drained connection pool must not
freeze the event loop, the collector must cap its DB connections, and slow
requests must be logged."""
import asyncio
import logging
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone

import httpx
import uvicorn
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import api_routes  # noqa: E402
import data_collector  # noqa: E402
import main  # noqa: E402
from database import Base, SessionLocal  # noqa: E402

_SGT = timezone(timedelta(hours=8))


def _lta_payload(stop_code: str) -> dict:
    eta = (datetime.now(_SGT) + timedelta(minutes=5)).isoformat(timespec="seconds")
    bus = {"EstimatedArrival": eta, "Load": "SEA", "Type": "SD", "Feature": "WAB",
           "Latitude": "1.3", "Longitude": "103.8", "VisitNumber": "1"}
    return {"BusStopCode": stop_code,
            "Services": [{"ServiceNo": "15", "Operator": "GAS", "NextBus": bus}]}


class _DbTestCase(unittest.TestCase):
    """Points the app's shared SessionLocal at a throwaway SQLite file."""
    pool = {}

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="kerb-test-")
        self.engine = create_engine(f"sqlite:///{self.tmp}/t.db",
                                    connect_args={"check_same_thread": False}, **self.pool)
        Base.metadata.create_all(self.engine)
        self._old_bind = SessionLocal.kw["bind"]
        SessionLocal.configure(bind=self.engine)
        for name in ("_reliability_cache", "_coords_cache"):
            getattr(api_routes, name, {}).clear()

    def tearDown(self):
        SessionLocal.configure(bind=self._old_bind)
        self.engine.dispose()
        shutil.rmtree(self.tmp, ignore_errors=True)


class ExhaustedPoolTest(_DbTestCase):
    """(a)/(b): every pool connection is held elsewhere. Before the fix the arrivals
    endpoint waited the full pool timeout (30 s) on the event loop, freezing every
    other request with it."""
    pool = {"pool_size": 1, "max_overflow": 0, "pool_timeout": 30}

    def setUp(self):
        super().setUp()
        self._old_lta = api_routes._call_lta

        async def fake_lta(stop_code):
            return _lta_payload(stop_code), True
        api_routes._call_lta = fake_lta

        self.release = threading.Event()
        held = threading.Event()

        def hold():
            with self.engine.connect():
                held.set()
                self.release.wait(60)
        self.holder = threading.Thread(target=hold, daemon=True)
        self.holder.start()
        held.wait(5)

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.server = uvicorn.Server(uvicorn.Config(
            main.app, host="127.0.0.1", port=self.port, lifespan="off", log_level="critical",
            timeout_graceful_shutdown=5))
        self.server_thread = threading.Thread(target=self.server.run, daemon=True)
        self.server_thread.start()
        deadline = time.monotonic() + 10
        while not self.server.started and time.monotonic() < deadline:
            time.sleep(0.05)

    def tearDown(self):
        self.release.set()
        self.holder.join(5)
        self.server.should_exit = True
        self.server_thread.join(15)
        api_routes._call_lta = self._old_lta
        super().tearDown()

    def _timed_get(self, path, out):
        t0 = time.monotonic()
        try:
            r = httpx.get(f"http://127.0.0.1:{self.port}{path}", timeout=35)
            out[path] = (r.status_code, time.monotonic() - t0, r.json())
        except httpx.HTTPError as exc:
            out[path] = (type(exc).__name__, time.monotonic() - t0, None)

    def test_arrivals_and_health_stay_fast_with_pool_exhausted(self):
        out = {}
        arrivals = threading.Thread(target=self._timed_get, args=("/api/arrivals/83139", out))
        arrivals.start()
        time.sleep(0.3)  # let the arrivals request reach the database first
        self._timed_get("/api/health", out)
        arrivals.join(40)

        a_status, a_sec, a_body = out["/api/arrivals/83139"]
        h_status, h_sec, _ = out["/api/health"]
        print(f"\narrivals: {a_status} in {a_sec:.2f}s   health: {h_status} in {h_sec:.2f}s")
        self.assertEqual(a_status, 200, f"arrivals: {a_status} after {a_sec:.1f}s")
        self.assertLess(a_sec, 2.5, f"arrivals took {a_sec:.1f}s")
        self.assertEqual(h_status, 200, f"health: {h_status} after {h_sec:.1f}s")
        self.assertLess(h_sec, 1.0, f"health took {h_sec:.1f}s")
        self.assertEqual([s["service_no"] for s in a_body["services"]], ["15"])
        self.assertIsNone(a_body["services"][0]["reliability"])


class CollectorConcurrencyTest(_DbTestCase):
    """(c): a 48-stop collection cycle (18 monitored + 30 rotation) never holds more
    than COLLECTOR_DB_SLOTS connections and never blocks the event loop."""
    pool = {"pool_size": 10, "max_overflow": 40, "pool_timeout": 30}

    def test_cycle_caps_connections(self):
        state = {"now": 0, "max": 0}
        lock = threading.Lock()

        def on_checkout(*_):
            with lock:
                state["now"] += 1
                state["max"] = max(state["max"], state["now"])
            time.sleep(0.05)  # hold each connection a little, so overlap shows

        def on_checkin(*_):
            with lock:
                state["now"] -= 1
        event.listen(self.engine, "checkout", on_checkout)
        event.listen(self.engine, "checkin", on_checkin)

        old_fetch = data_collector.fetch_arrivals

        async def fake_fetch(client, stop_code):
            await asyncio.sleep(0.01)
            return _lta_payload(stop_code)
        data_collector.fetch_arrivals = fake_fetch
        try:
            async def cycle():
                lag = {"max": 0.0}
                stop = asyncio.Event()

                async def heartbeat():
                    while not stop.is_set():
                        t0 = time.monotonic()
                        await asyncio.sleep(0.01)
                        lag["max"] = max(lag["max"], time.monotonic() - t0 - 0.01)
                hb = asyncio.create_task(heartbeat())
                now = datetime.now(timezone.utc).replace(tzinfo=None)
                codes = [f"{10000 + i}" for i in range(48)]
                results = await asyncio.gather(
                    *[data_collector.collect_stop(None, c, now, track=i < 18)
                      for i, c in enumerate(codes)], return_exceptions=True)
                stop.set()
                await hb
                return results, lag["max"]
            results, lag = asyncio.run(cycle())
        finally:
            data_collector.fetch_arrivals = old_fetch

        cap = getattr(data_collector, "COLLECTOR_DB_SLOTS", 4)
        print(f"\nmax connections held: {state['max']} (cap {cap}), max loop lag {lag * 1000:.0f} ms")
        self.assertEqual([r for r in results if isinstance(r, BaseException)], [])
        self.assertTrue(all(r > 0 for r in results), results)
        self.assertLessEqual(state["max"], cap)
        self.assertLess(lag, 0.2)

    def test_visitor_snapshot_skipped_while_stop_is_saved(self):
        payload = _lta_payload("20001")["Services"]
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        with data_collector._stop_lock("20001"):
            self.assertEqual(data_collector.persist_visitor_payload("20001", payload, now), 0)
        self.assertGreater(data_collector.persist_visitor_payload("20001", payload, now), 0)


class SavedCarparksTest(_DbTestCase):
    """saved-carparks reads the user's rows in a worker thread (the user object
    was expired by get_current_user's commit, so even user.id needs the DB)."""

    def test_saved_carparks_lists_rows(self):
        import carpark_routes
        from database import SavedCarpark, User, UserSession, token_hash
        db = SessionLocal()
        user = User(username="t", password_hash="x")
        db.add(user)
        db.flush()
        db.add(UserSession(token_hash=token_hash("tok"), user_id=user.id))
        db.add(SavedCarpark(user_id=user.id, carpark_id="A1", name="Home"))
        db.commit()
        db.close()
        old = carpark_routes._carparks

        async def no_live():
            return {}, None, True
        carpark_routes._carparks = no_live
        try:
            r = TestClient(main.app).get("/api/saved-carparks", headers={"Authorization": "Bearer tok"})
        finally:
            carpark_routes._carparks = old
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual([(c["id"], c["saved_name"]) for c in r.json()["results"]], [("A1", "Home")])


class SlowRequestLogTest(_DbTestCase):
    """(d): requests of 1 s or more are logged at WARNING with the route template."""

    def test_slow_request_logged(self):
        old_lta = api_routes._call_lta

        async def slow_lta(stop_code):
            await asyncio.sleep(1.1)
            return _lta_payload(stop_code), False
        api_routes._call_lta = slow_lta
        try:
            with self.assertLogs("kerbside.timing", level="DEBUG") as logs:
                client = TestClient(main.app)
                self.assertEqual(client.get("/api/arrivals/83139").status_code, 200)
                self.assertEqual(client.get("/api/health").status_code, 200)
        finally:
            api_routes._call_lta = old_lta
        print("\n" + "\n".join(logs.output))
        slow = [r for r in logs.records if r.levelno == logging.WARNING]
        self.assertEqual(len(slow), 1, logs.output)
        self.assertRegex(slow[0].getMessage(), r"^GET /api/arrivals/\{stop_code\} 200 1\d{3} ms$")
        fast = [r.getMessage() for r in logs.records if r.levelno == logging.DEBUG]
        self.assertTrue(any(m.startswith("GET /api/health 200 ") for m in fast), fast)


if __name__ == "__main__":
    unittest.main()
