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

    # As the feed has them: date, English name, local name
    US_2027 = [("2027-01-01", "New Year's Day", "New Year's Day"),
               ("2027-01-18", "Martin Luther King, Jr. Day", "Martin Luther King, Jr. Day"),
               ("2027-02-15", "Presidents Day", "Washington's Birthday"),
               ("2027-03-26", "Good Friday", "Good Friday"),
               ("2027-05-31", "Memorial Day", "Memorial Day"),
               ("2027-06-18", "Juneteenth National Independence Day", "Juneteenth National Independence Day"),
               ("2027-07-05", "Independence Day", "Independence Day"),
               ("2027-09-06", "Labour Day", "Labor Day"),
               ("2027-10-11", "Columbus Day", "Columbus Day"),
               ("2027-11-11", "Veterans Day", "Veterans Day"),
               ("2027-11-25", "Thanksgiving Day", "Thanksgiving Day"),
               ("2027-12-24", "Christmas Day", "Christmas Day")]
    GB_2027 = [("2027-03-26", "Holy Friday", "Good Friday")]  # made up: only the English names change
    DE_2027 = [("2027-01-01", "New Year's Day", "Neujahr"),
               ("2027-03-26", "Good Friday", "Karfreitag"),
               ("2027-03-29", "Easter Monday", "Ostermontag"),
               ("2027-05-01", "Labour Day", "Tag der Arbeit"),
               ("2027-05-06", "Ascension Day", "Christi Himmelfahrt"),
               ("2027-05-17", "Whit Monday", "Pfingstmontag"),
               ("2027-10-03", "German Unity Day", "Tag der Deutschen Einheit"),
               ("2027-12-25", "Christmas Day", "Erster Weihnachtstag"),
               ("2027-12-26", "St. Stephen's Day", "Zweiter Weihnachtstag")]
    IT_2027 = [("2027-01-01", "New Year's Day", "Capodanno"),
               ("2027-01-06", "Epiphany", "Epifania"),
               ("2027-03-29", "Easter Monday", "Lunedì dell'Angelo"),
               ("2027-05-01", "International Workers Day", "Festa del Lavoro"),
               ("2027-06-02", "Republic Day", "Festa della Repubblica"),
               ("2027-08-15", "Assumption Day", "Ferragosto o Assunzione"),
               ("2027-12-25", "Christmas Day", "Natale"),
               ("2027-12-26", "St. Stephen's Day", "Santo Stefano")]

    def closed(self, exchange, year, **feeds):
        """The days the exchange is closed in that year, when the feeds of these countries say this."""
        self.app.NAGER = {ex: cc for ex, cc in self.app.NAGER.items() if cc[0] in feeds}
        self.app.fetch = lambda url, ttl=300: [{"date": d, "name": n, "localName": l, "counties": None}
                                               for d, n, l in feeds[url.rsplit("/", 1)[1]]]
        self.app.refresh_holidays(year)
        c = self.app.db()
        got = c.execute("SELECT date FROM holidays WHERE exchange=? ORDER BY date", (exchange,)).fetchall()
        c.close()
        return [d for d, in got if not d.startswith("2026")]

    def test_nyse_has_the_ten_days_of_its_own_calendar(self):
        self.assertEqual(self.closed("NYSE", 2027, US=self.US_2027, GB=self.GB_2027),
                         ["2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31", "2027-06-18",
                          "2027-07-05", "2027-09-06", "2027-11-25", "2027-12-24"])

    def test_nyse_trades_on_31_december_when_new_year_is_a_saturday(self):
        feed = [("2027-12-31", "New Year's Day", "New Year's Day")] + [   # how the feed gives 2028's
            (d.replace("2027", "2028"), n, l) for d, n, l in self.US_2027[1:]]
        self.assertNotIn("2027-12-31", self.closed("NYSE", 2028, US=feed))

    def test_xetra_trades_on_whit_monday_and_not_at_christmas(self):
        self.assertEqual(self.closed("XETRA", 2027, DE=self.DE_2027, GB=self.GB_2027),
                         ["2027-01-01", "2027-03-26", "2027-03-29", "2027-05-01", "2027-12-24", "2027-12-25",
                          "2027-12-26", "2027-12-31"])

    def test_borsa_rests_on_1_may_and_trades_on_24_and_31_december(self):
        self.assertEqual(self.closed("BORSA ITALIANA", 2027, IT=self.IT_2027, GB=self.GB_2027),
                         ["2027-01-01", "2027-03-26", "2027-03-29", "2027-05-01", "2027-08-15", "2027-12-25",
                          "2027-12-26"])

    def test_tokyo_gets_the_days_off_that_follow_by_law(self):
        for year, listed, also in ((2027, ["03-21"], "03-22"),                    # a Sunday: the Monday is off
                                   (2032, ["09-20", "09-22"], "09-21"),           # the day between two holidays
                                   (2037, ["05-03", "05-04", "05-05"], "05-06")):  # a Sunday, then two more holidays
            got = self.closed("TOKYO", year, JP=[(f"{year}-{d}", "Holiday", "祝日") for d in listed])
            self.assertEqual([d for d in got if d.startswith(str(year))],
                             [f"{year}-{d}" for d in sorted(listed + [also, "01-02", "01-03", "12-31"])])

    def test_a_holiday_the_feed_renamed_is_reported(self):
        renamed = [(d, n, "Day of Labor" if l == "Labor Day" else l) for d, n, l in self.US_2027]
        with self.assertLogs("uvicorn.error", "WARNING") as logs:
            self.closed("NYSE", 2027, US=renamed, GB=self.GB_2027, DE=self.DE_2027, IT=self.IT_2027)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("Labor Day", logs.output[0])

    def test_a_good_friday_missing_from_the_feed_is_reported(self):
        with self.assertLogs("uvicorn.error", "WARNING") as logs:
            self.closed("NYSE", 2027, US=self.US_2027, GB=[("2027-12-27", "Christmas Day", "Christmas Day")])
        self.assertIn("Good Friday", logs.output[0])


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
