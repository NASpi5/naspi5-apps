"""Run from friend-nudge/:  python3 -m unittest discover tests

Every test works in its own empty data folder and nothing is sent: ntfy() is replaced."""
import datetime
import http.client
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
SETTINGS = ("NTFY_URL", "NTFY_TOPIC", "NTFY_TOKEN", "FN_HOST", "FN_PORT")
FRIENDS = [{"id": "a1", "name": "Alex Example", "note": "", "last": ""},
           {"id": "b2", "name": "Sam Placeholder", "note": "", "last": ""}]


class Sunday(datetime.date):
    @classmethod
    def today(cls):
        return cls(2026, 12, 6)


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
        srv = m.HTTPServer(("127.0.0.1", 0), m.H)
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


if __name__ == "__main__":
    unittest.main()
