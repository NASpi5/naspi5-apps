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


class DayMove(Case):
    def test_cards_and_list_show_the_same_move(self):
        def fetch(url, ttl=300):  # the 5-day chart's "previous close" is the close before the first of the five days
            return chart(90.0, 110.0, [95, 100, 110]) if "range=5d" in url else chart(100.0, 110.0, [105, 110])
        self.app.fetch = fetch
        plain, cards = self.app.quote("X"), self.app.quote("X", spark=True)
        self.assertEqual(plain["chg"], 10.0)
        self.assertEqual(cards["chg"], 10.0)
        self.assertEqual(cards["spark"], [95, 100, 110])


class Holidays(Case):
    def feeds(self, failing):
        def fetch(url, ttl=300):
            cc = url.rsplit("/", 1)[1]
            if cc in failing:
                raise OSError("timed out")
            year = url.rsplit("/", 2)[1]
            return [{"date": f"{year}-05-05", "name": "Children's Day" if cc == "JP" else "Good Friday", "counties": None}]
        return fetch

    def test_a_failed_country_feed_is_fetched_again(self):
        self.app.fetch = self.feeds({"JP"})
        self.app.refresh_holidays(2031)
        c = self.app.db()
        self.assertEqual(c.execute("SELECT COUNT(*) FROM holidays WHERE exchange='TOKYO' AND date LIKE '2031-%'").fetchone()[0], 0)
        c.close()
        self.app.fetch = self.feeds(set())
        self.app._cache.clear()
        self.app.refresh_holidays(2031)
        c = self.app.db()
        got = dict(c.execute("SELECT date,name FROM holidays WHERE exchange='TOKYO'").fetchall())
        c.close()
        self.assertEqual(got.get("2031-05-05"), "Children's Day")
        self.assertEqual(got.get("2031-12-31"), "Year End")

    def test_a_failed_feed_is_not_asked_again_at_once(self):
        calls = []

        def fetch(url, ttl=300):
            calls.append(url)
            raise OSError("timed out")
        self.app.fetch = fetch
        self.app.refresh_holidays(2031)
        n = len(calls)
        self.app.refresh_holidays(2031)
        self.assertEqual(len(calls), n)


class News(Case):
    def test_the_ten_newest_are_kept_whatever_feed_they_came_from(self):
        def item(n, day):
            return f"<item><title>T{n}</title><link>https://example.com/{n}</link><pubDate>{day:02d} Jan 2026 10:00:00 +0000</pubDate></item>"

        def fetch_raw(url, ttl=300):
            if "%5EGSPC" in url:
                body = "".join(item(n, n) for n in range(1, 13))       # twelve old ones, 1 to 12 January
            else:
                body = item(99, 20)                                     # one newer, 20 January
            return f"<rss><channel>{body}</channel></rss>".encode()
        self.app.fetch_raw = fetch_raw
        titles = [i["title"] for i in self.app.news("US")["items"]]
        self.assertEqual(len(titles), 10)
        self.assertEqual(titles[0], "T99")
        self.assertEqual(titles[1:3], ["T12", "T11"])


class Ranges(Case):
    def test_an_unknown_range_is_refused(self):
        with self.assertRaises(self.app.HTTPException) as e:
            self.app.chart_url("X", "2y")
        self.assertEqual(e.exception.status_code, 400)

    def test_custom_without_both_dates_is_refused(self):
        with self.assertRaises(self.app.HTTPException):
            self.app.chart_url("X", "custom", "2026-01-01", None)

    def test_known_ranges_still_work(self):
        self.assertIn("range=1y&interval=1d", self.app.chart_url("X", "1y"))
        self.assertIn("period1=", self.app.chart_url("X", "custom", "2026-01-01", "2026-02-01"))


class Failures(Case):
    def test_a_failing_source_is_logged_once_per_kind_of_failure(self):
        def down(url, ttl=300):
            raise OSError("timed out")
        self.app.fetch = down
        with self.assertLogs("uvicorn.error", "WARNING") as logs:
            self.assertEqual(self.app.quote("X")["price"], None)
            self.app.quote("X")
        self.assertEqual(len(logs.output), 1)
        self.assertIn("quote X", logs.output[0])
        self.assertIn("timed out", logs.output[0])


class Meetings(Case):
    def test_dates_written_after_start_are_used(self):
        self.app.fetch = self.app.fetch_raw = lambda *a, **k: (_ for _ in ()).throw(OSError("offline"))
        (self.dir / "cb-meetings.json").write_text(json.dumps({"banks": {"FED": {"dates": ["2099-01-27"]}}}))
        fed = next(b for b in self.app.summary("US")["banks"] if b["bank"] == "FED")
        self.assertEqual(fed["next"], "2099-01-27")


if __name__ == "__main__":
    unittest.main()
