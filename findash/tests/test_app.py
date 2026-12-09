"""Run from findash/ with the app's own dependencies installed (fastapi):  python3 -m unittest discover tests

Nothing here goes to the network: fetch() and fetch_raw() are replaced in every test."""
import importlib.util
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parent.parent


class Case(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="findash-test-"))
        self.addCleanup(shutil.rmtree, self.dir)
        os.environ["DB_PATH"] = str(self.dir / "findash.db")
        os.environ["FRED_API_KEY"] = "test"
        spec = importlib.util.spec_from_file_location("findash_app", APP / "app.py")
        self.app = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.app)

        def no_network(*a, **k):
            raise AssertionError("a test reached the network")
        self.app.fetch = self.app.fetch_raw = no_network
        self.app.urllib.request.urlopen = no_network


def chart(prev, price, closes):
    return {"chart": {"result": [{"meta": {"regularMarketPrice": price, "chartPreviousClose": prev, "shortName": "X"},
                                   "timestamp": list(range(len(closes))), "indicators": {"quote": [{"close": closes}]}}]}}


class Rates(Case):
    def test_fred_reports_the_previous_different_rate(self):
        obs = [{"date": "2026-03-03", "value": "4.25"}, {"date": "2026-03-02", "value": "4.25"},
               {"date": "2026-03-01", "value": "."}, {"date": "2026-02-28", "value": "4.5"}]
        self.app.fetch = lambda url, ttl=300: {"observations": obs}
        self.assertEqual(self.app.fred_latest("X"),
                         {"rate": 4.25, "prev": 4.5, "changed": "2026-03-02", "bp": -25, "asof": "2026-03-03"})

    def test_boe_reports_the_previous_different_rate(self):
        csv = b"DATE,IUDBEDR\n01 Jan 2026,4.00\n02 Jan 2026,3.75\n05 Jan 2026,3.75\n"
        self.app.fetch_raw = lambda url, ttl=300: csv
        self.assertEqual(self.app.boe_latest(),
                         {"rate": 3.75, "prev": 4.0, "changed": "2026-01-02", "bp": -25, "asof": "2026-01-05"})


if __name__ == "__main__":
    unittest.main()
