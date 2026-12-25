"""The ready-made ways of the bus services (route_lines.json)."""
import base64
import json
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import route_shapes as rs  # noqa: E402

PACKED = json.loads(rs.LINES_FILE.read_text())


def stops_of(key):
    return [(code, 0, 0) for code in json.loads(zlib.decompress(base64.b64decode(PACKED[key])))["stops"]]


class RouteLines(unittest.TestCase):
    def setUp(self):
        rs._lines = None

    def test_every_line_is_whole(self):
        self.assertGreater(len(PACKED), 700)
        for key in PACKED:
            svc, d = key.split("|")
            stops = stops_of(key)
            [way] = rs._ready_lines(svc, {int(d): stops})
            idx, coords = way["stop_index"], way["coords"]
            self.assertEqual((len(idx), idx[0], idx[-1]), (len(stops), 0, len(coords) - 1), key)
            self.assertTrue(all(a < b for a, b in zip(idx, idx[1:])), key)
            self.assertTrue(all(1.1 < la < 1.6 and 103.5 < lo < 104.2 for la, lo in coords), key)

    def test_changed_stops_are_not_used(self):
        stops = stops_of("2|1")
        self.assertTrue(rs._ready_lines("2", {1: stops}))
        self.assertEqual(rs._ready_lines("2", {1: stops[:-1]}), [])
        self.assertEqual(rs._ready_lines("2", {1: stops, 9: stops}), [])
        self.assertEqual(rs._ready_lines("NOPE", {1: stops}), [])

    def test_damaged_entry(self):
        for bad in ("%%%", "AAAA", base64.b64encode(zlib.compress(b"{no")).decode()):
            rs._lines = {"2|1": bad}
            self.assertEqual(rs._ready_lines("2", {1: stops_of("2|1")}), [])

    def test_missing_or_broken_file(self):
        with tempfile.TemporaryDirectory() as d:
            for text in (None, "{broken"):
                f = Path(d) / "lines.json"
                if text:
                    f.write_text(text)
                rs._lines = None
                with mock.patch.object(rs, "LINES_FILE", f):
                    self.assertEqual(rs._ready_lines("2", {1: [("1", 0, 0)]}), [])


if __name__ == "__main__":
    unittest.main()
