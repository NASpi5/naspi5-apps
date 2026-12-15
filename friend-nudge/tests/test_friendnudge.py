"""Run from friend-nudge/:  python3 -m unittest discover tests

Every test works in its own empty data folder and nothing is sent: ntfy() is replaced."""
import datetime
import http.client
import http.server
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
SETTINGS = ("NTFY_URL", "NTFY_TOPIC", "NTFY_TOKEN", "FN_HOST", "FN_PORT")
FRIENDS = [{"id": "a1", "name": "Alex Example", "note": "", "last": ""},
           {"id": "b2", "name": "Sam Placeholder", "note": "", "last": ""}]


def on(day):
    """The datetime module as the script sees it when today is this day of December 2026 (the 5th is a Saturday)."""
    class Date(datetime.date):
        @classmethod
        def today(cls):
            return cls(2026, 12, day)
    return types.SimpleNamespace(date=Date, timedelta=datetime.timedelta)


class Case(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="fn-test-"))
        self.addCleanup(shutil.rmtree, self.dir)
        self.sent = []

    def load(self):
        """The script as a module, reading its settings from self.dir only."""
        for k in SETTINGS:
            os.environ.pop(k, None)
        os.environ["FN_DIR"] = str(self.dir)
        spec = importlib.util.spec_from_file_location("friendnudge", APP / "friendnudge.py")
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        m.ntfy = lambda title, body: self.sent.append(body)
        return m

    def write(self, name, text):
        (self.dir / name).write_text(text, encoding="utf-8")

    def friends(self):
        return json.loads((self.dir / "friends.json").read_text(encoding="utf-8"))


class EnvExample(Case):
    def test_the_shipped_example_gives_clean_settings(self):
        shutil.copy(APP / ".env.example", self.dir / ".env")
        m = self.load()
        self.assertEqual(m.HOST, "0.0.0.0")
        self.assertEqual(m.PORT, 8310)
        self.assertEqual(m.NTFY_TOKEN, "")


class DamagedList(Case):
    DAMAGED = '[\n  {"id": "a1", "name": "Alex Example", "note": "", "last": ""},\n]\n'

    def test_a_nudge_fails_instead_of_seeing_no_friends(self):
        self.write("friends.json", self.DAMAGED)
        m = self.load()
        with self.assertRaises(json.JSONDecodeError):
            m.run_send(force=True)
        self.assertEqual(self.sent, [])

    def test_adding_a_friend_does_not_overwrite_it(self):
        self.write("friends.json", self.DAMAGED)
        m = self.load()
        srv = http.server.HTTPServer(("127.0.0.1", 0), m.H)
        srv.handle_error = lambda *a: None  # the traceback belongs in the journal, not in the test output
        self.addCleanup(srv.server_close)
        c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
        c.request("POST", "/api/friends", json.dumps({"name": "New"}), {"Content-Type": "application/json"})
        srv.handle_request()
        with self.assertRaises((http.client.HTTPException, OSError)):
            c.getresponse()
        self.assertEqual((self.dir / "friends.json").read_text(encoding="utf-8"), self.DAMAGED)


class Quotes(Case):
    def test_no_quotes_file_still_sends_the_nudge(self):
        self.write("friends.json", json.dumps(FRIENDS))
        m = self.load()
        self.assertTrue(m.run_send(force=True).startswith("sent: "))
        self.assertEqual(len(self.sent), 1)
        self.assertNotIn("“", self.sent[0])

    def test_a_quotes_file_without_quotes_still_sends_the_nudge(self):
        self.write("friends.json", json.dumps(FRIENDS))
        self.write("quotes.txt", "# quote|author\n\n")
        m = self.load()
        self.assertTrue(m.run_send(force=True).startswith("sent: "))

    def test_a_quote_goes_out_with_its_author(self):
        self.write("friends.json", json.dumps(FRIENDS))
        self.write("quotes.txt", "A short line.|An Author\n")
        m = self.load()
        m.run_send(force=True)
        self.assertIn("“A short line.”\n— An Author", self.sent[0])


class EditDuringSend(Case):
    def test_a_friend_added_while_ntfy_answers_is_kept(self):
        self.write("friends.json", json.dumps(FRIENDS))
        self.write("quotes.txt", "A short line.|An Author\n")
        m = self.load()
        m.datetime = on(6)
        late = {"id": "c3", "name": "Robin Sample", "note": "", "last": ""}

        def slow_ntfy(title, body):  # the page adds someone while the POST is on its way
            self.write("friends.json", json.dumps(FRIENDS + [late]))
        m.ntfy = slow_ntfy
        self.assertTrue(m.run_send().startswith("sent: "))
        got = self.friends()
        self.assertEqual([f["id"] for f in got], ["a1", "b2", "c3"])
        self.assertEqual([f["last"] for f in got], ["2026-12-06", "2026-12-06", ""])


class MissedWeekend(Case):
    """5 and 6 December went by without a nudge: the server was off, or ntfy was down."""

    def setUp(self):
        super().setUp()
        self.write("friends.json", json.dumps(FRIENDS))
        self.write("state.json", json.dumps({"last_weekend": "2026-W48"}))
        self.m = self.load()

    def test_monday_sends_it_once(self):
        self.m.datetime = on(7)
        self.assertEqual(self.m.summary()["next"], "Today ~18:00")
        self.assertTrue(self.m.run_send().startswith("sent: "))
        self.assertEqual(self.m.run_send(), "already sent this weekend")
        self.assertEqual(len(self.sent), 1)
        self.assertNotIn("Today", self.m.summary()["next"])

    def test_the_weekend_after_it_still_gets_its_own(self):
        self.m.datetime = on(7)
        self.m.run_send()
        self.m.datetime = on(13)
        self.assertTrue(self.m.run_send().startswith("sent: "))
        self.assertEqual(len(self.sent), 2)

    def test_monday_stays_quiet_when_the_weekend_had_one(self):
        self.m.datetime = on(6)
        self.m.run_send()
        self.m.datetime = on(7)
        self.assertEqual(self.m.run_send(), "already sent this weekend")
        self.assertEqual(len(self.sent), 1)

    def test_tuesday_is_too_late(self):
        self.m.datetime = on(8)
        self.assertEqual(self.m.run_send(), "not weekend")
        self.assertEqual(self.sent, [])


class IdleConnection(Case):
    def test_an_idle_connection_does_not_block_the_page(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        env = {k: v for k, v in os.environ.items() if k not in SETTINGS}
        env.update(FN_DIR=str(self.dir), FN_HOST="127.0.0.1", FN_PORT=str(port))
        p = subprocess.Popen([sys.executable, str(APP / "friendnudge.py"), "serve"], env=env)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        for _ in range(50):
            try:
                idle = socket.create_connection(("127.0.0.1", port), timeout=0.2)
                break
            except OSError:
                self.assertIsNone(p.poll(), "the server stopped")
                time.sleep(0.1)
        else:
            self.fail("the server did not start")
        self.addCleanup(idle.close)
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        c.request("GET", "/api/summary")
        self.assertEqual(c.getresponse().status, 200)


if __name__ == "__main__":
    unittest.main()
