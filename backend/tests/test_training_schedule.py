"""When the nightly training starts, that a failed one changes nothing, and that an older database gets the new columns."""
import asyncio
import os
import sys
import tempfile
import unittest
from datetime import datetime
from unittest import mock

os.environ.setdefault("DATABASE_URL", "sqlite:///" + os.path.join(tempfile.mkdtemp(), "t.db"))
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import data_collector as dc  # noqa: E402
import database  # noqa: E402
from sqlalchemy import create_engine, inspect, text  # noqa: E402


class Schedule(unittest.TestCase):
    def due(self, hour, age, since_last=float("inf")):
        ran = []

        async def fake():
            ran.append(1)

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 1, 5, hour, 30, tzinfo=tz)

        async def go():
            await dc._keep_model_fresh()
            if dc._training:
                await dc._training
        with mock.patch.object(dc, "run_training", fake), mock.patch.object(dc, "datetime", Clock), \
             mock.patch.object(dc, "_training", None), mock.patch.object(dc, "_last_training", dc.time.monotonic() - since_last), \
             mock.patch.object(dc.global_model, "reload_if_changed", lambda: False), \
             mock.patch.object(dc.global_model, "age_hours", lambda: age):
            asyncio.run(go())
        return bool(ran)

    def test_when(self):
        self.assertTrue(self.due(3, 24))
        self.assertFalse(self.due(3, 1))            # done tonight
        self.assertFalse(self.due(14, 24))          # daytime
        self.assertTrue(self.due(14, 41))           # the server was off last night
        self.assertTrue(self.due(14, float("inf")))  # no model yet
        self.assertFalse(self.due(3, 24, since_last=3600))   # failed an hour ago

    def test_a_failed_run_is_reported_not_raised(self):
        async def bad():
            raise RuntimeError("training ended with code 1")
        with mock.patch.object(dc, "run_training", bad), self.assertLogs(dc.logger, "ERROR"):
            asyncio.run(dc._train_and_log())


class Columns(unittest.TestCase):
    def test_older_table_gets_them_and_keeps_its_rows(self):
        engine = create_engine("sqlite://", poolclass=__import__("sqlalchemy.pool", fromlist=["x"]).StaticPool)
        with engine.begin() as c:
            c.execute(text("CREATE TABLE bus_arrival_records (id INTEGER PRIMARY KEY, bus_service TEXT)"))
            c.execute(text("INSERT INTO bus_arrival_records VALUES (1, '7')"))
        with mock.patch.object(database, "engine", engine):
            database._migrate_bus_position_columns()
            database._migrate_bus_position_columns()        # a second start changes nothing
        self.assertTrue({"lat", "lng", "monitored"} <= {c["name"] for c in inspect(engine).get_columns("bus_arrival_records")})
        with engine.connect() as c:
            self.assertEqual(c.execute(text("SELECT bus_service, lat FROM bus_arrival_records")).all(), [("7", None)])

    def test_no_position(self):
        self.assertEqual([dc._coord(v) for v in ("0", "", None, "1.4181277")], [None, None, None, 1.418128])


if __name__ == "__main__":
    unittest.main()
