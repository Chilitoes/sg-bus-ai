"""Tests for bus service previews returned by /api/stops/nearby."""
import os
import sys
import unittest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from database import Base, BusStop, BusRoute  # noqa: E402
from api_routes import nearby_stops  # noqa: E402


class NearbyServicesTest(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        db = self.Session()
        db.add(BusStop(bus_stop_code="53061", description="Bef Windsor Pk Rd", road_name="Upp Thomson Rd", latitude=1.3572, longitude=103.8288))
        db.add(BusStop(bus_stop_code="53069", description="Aft Windsor Pk Rd", road_name="Upp Thomson Rd", latitude=1.3578, longitude=103.8289))
        # Unsorted + duplicate directions should deduplicate and sort naturally
        for svc, direction, seq in [("163", 1, 1), ("52", 1, 2), ("162M", 1, 3), ("162", 1, 4), ("52", 2, 5), ("CT8", 1, 6)]:
            db.add(BusRoute(bus_stop_code="53061", service_no=svc, direction=direction, stop_sequence=seq))
        db.commit()
        db.close()

    def test_nearby_includes_sorted_unique_services(self):
        db = self.Session()
        try:
            res = nearby_stops(lat=1.3572, lng=103.8288, limit=5, db=db)
            by_code = {r["bus_stop_code"]: r for r in res["results"]}
            self.assertEqual(by_code["53061"]["services"], ["52", "162", "162M", "163", "CT8"])
            self.assertEqual(by_code["53069"]["services"], [])
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
