"""Run from kit/:  python3 -m unittest discover tests

Every test works on an empty temporary KIT_DIR with no ntfy token, so nothing can be sent."""
import contextlib
import hashlib
import http.client
import importlib.util
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
SETTINGS = ("KIT_HOST", "KIT_PORT", "KIT_TZ", "KIT_REMIND_AT", "KIT_PUBLIC_URL", "NTFY_URL", "NTFY_TOPIC", "NTFY_TOKEN")


class Case(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="kit-test-"))
        self.addCleanup(shutil.rmtree, self.dir)
        for k in SETTINGS:
            os.environ.pop(k, None)
        os.environ["KIT_DIR"] = str(self.dir)
        spec = importlib.util.spec_from_file_location("kit", APP / "kit.py")
        self.kit = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.kit)

    def serve(self):
        srv = self.kit.Server(("127.0.0.1", 0), self.kit.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.port = srv.server_address[1]

    def post(self, path, obj):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(c.close)
        c.request("POST", path, json.dumps(obj), {"Content-Type": "application/json"})
        r = c.getresponse()
        return r.status, json.loads(r.read())


class Validation(Case):
    def test_a_negative_length_is_refused_without_waiting_for_a_body(self):
        self.serve()
        s = socket.create_connection(("127.0.0.1", self.port), timeout=3)
        self.addCleanup(s.close)
        s.sendall(b"POST /api/items HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nContent-Length: -1\r\n\r\n")
        self.assertIn(b" 400 ", s.recv(200).split(b"\r\n")[0])

    def test_a_place_that_is_not_text_is_a_bad_request(self):
        self.serve()
        self.assertEqual(self.post("/api/items", {"name": "Towel", "loc": []})[0], 400)

    def test_an_infinite_count_is_a_bad_request(self):
        self.serve()
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(c.close)
        c.request("POST", "/api/items", '{"name": "Towel", "qty": 1e999}', {"Content-Type": "application/json"})
        self.assertEqual(c.getresponse().status, 400)

    def test_a_name_that_is_not_text_is_a_bad_request(self):
        self.serve()
        self.assertEqual(self.post("/api/items", {"name": 12})[0], 400)
        self.assertEqual(self.post("/api/items", {"name": None})[0], 400)

    def test_a_plain_item_is_added(self):
        self.serve()
        code, out = self.post("/api/items", {"name": "  Towel ", "qty": 2.0})
        self.assertEqual((code, out["item"]["name"], out["item"]["qty"]), (201, "Towel", 2))


class DamagedData(Case):
    def test_a_damaged_data_file_is_a_server_error_with_a_log_line(self):
        os.makedirs(self.kit.DATA_DIR)
        Path(self.kit.DATA).write_text('{"items": [', encoding="utf-8")
        self.serve()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code, out = self.post("/api/items", {"name": "Towel"})
        self.assertEqual(code, 500)
        self.assertIn("kit.json", err.getvalue())
        self.assertEqual(Path(self.kit.DATA).read_text(encoding="utf-8"), '{"items": [')


class RemindLog(Case):
    def test_a_failed_write_leaves_no_temporary_file(self):
        os.makedirs(self.kit.DATA_DIR)
        os.mkdir(self.kit.REMIND_LOG)  # a folder in its place: the final rename cannot succeed
        with contextlib.redirect_stderr(io.StringIO()):
            self.kit.log_remind({"ok": True})
        self.assertEqual(os.listdir(self.kit.DATA_DIR), ["remind.json"])


class EnvFile(Case):
    def run_kit(self, *args):
        env = {k: v for k, v in os.environ.items() if k not in SETTINGS}
        return subprocess.run([sys.executable, str(APP / "kit.py"), *args], env=env, capture_output=True, text=True, timeout=20)

    def test_check_run_by_hand_reads_the_env_file(self):
        (self.dir / ".env").write_text("# a comment\nNTFY_URL=http://127.0.0.1:9\nNTFY_TOKEN=tk_test\n", encoding="utf-8")
        r = self.run_kit("check")
        self.assertEqual(r.returncode, 1)
        self.assertIn("can't reach ntfy at http://127.0.0.1:9", r.stdout)

    def test_check_names_the_file_when_the_token_is_missing(self):
        r = self.run_kit("check")
        self.assertEqual(r.returncode, 1)
        self.assertIn(str(self.dir / ".env"), r.stdout)

    def test_what_systemd_set_wins_over_the_file(self):
        (self.dir / ".env").write_text("NTFY_TOPIC=from-file\n", encoding="utf-8")
        os.environ["NTFY_TOPIC"] = "from-unit"
        spec = importlib.util.spec_from_file_location("kit", APP / "kit.py")
        k = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(k)
        self.assertEqual(k.NTFY_TOPIC, "from-unit")


class ServiceWorker(unittest.TestCase):
    def test_version_is_the_hash_of_the_page(self):
        """Phones keep the page until sw.js changes, so a page edit without a new VERSION never reaches them."""
        page = (APP / "www" / "index.html").read_bytes()
        self.assertIn('const VERSION = "kit-%s";' % hashlib.sha256(page).hexdigest()[:12], (APP / "www" / "sw.js").read_text())


if __name__ == "__main__":
    unittest.main()
