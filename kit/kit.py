#!/usr/bin/env python3
"""Kit: what's in the gym bag and the two work lockers, plus a 20:00 ntfy
reminder when anything with the bell on runs low, and locker PINs. Stdlib only.

  kit.py serve                web page + JSON API (kit.service)
  kit.py remind               send the low-stock reminder now
  kit.py remind --scheduled   same, but only between 19:00 and 23:00 (kit-remind.timer)
  kit.py check                confirm ntfy answers and accepts the token
  kit.py low                  print what is low, send nothing

Config comes from .env in KIT_DIR (the folder kit.py is in, unless set): systemd passes it as
EnvironmentFile, and kit.py reads it itself when a command is run by hand. Data lives in
data/kit.json (under KIT_DIR), written atomically, so a nightly backup can pick it up.
"""
import datetime
import http.server
import ipaddress
import json
import os
import re
import secrets
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo

KIT_DIR = os.environ.get("KIT_DIR", os.path.dirname(os.path.abspath(__file__)))
ENV_FILE = os.path.join(KIT_DIR, ".env")
try:
    with open(ENV_FILE, encoding="utf-8") as _f:
        for _line in _f:
            _k, _eq, _v = _line.partition("=")
            if _eq and not _k.lstrip().startswith(("#", ";")):
                os.environ.setdefault(_k.strip(), _v.strip())  # what systemd already set stays
except OSError:  # none, or not readable by this user: the unit's EnvironmentFile is then the only source
    pass
DATA_DIR = os.path.join(KIT_DIR, "data")
DATA = os.path.join(DATA_DIR, "kit.json")
REMIND_LOG = os.path.join(DATA_DIR, "remind.json")
WWW = os.path.join(KIT_DIR, "www")
HOST = os.environ.get("KIT_HOST", "127.0.0.1")
PORT = int(os.environ.get("KIT_PORT", "8330"))
NTFY_URL = os.environ.get("NTFY_URL", "http://127.0.0.1:8092").rstrip("/")
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "kit")
NTFY_TOKEN = os.environ.get("NTFY_TOKEN", "").strip()
PUBLIC_URL = os.environ.get("KIT_PUBLIC_URL", "").rstrip("/")
REMIND_AT = os.environ.get("KIT_REMIND_AT", "20:00")
try:
    TZ = ZoneInfo(os.environ.get("KIT_TZ", "Europe/London"))
except Exception:  # no tz database: fall back to the Pi's local time
    TZ = None
EVENING = (19, 23)  # scheduled runs only send inside this window (late boot catch-up)

LEVEL_MAX = 4  # level items: 0 empty, 1 quarter, 2 half, 3 three quarters, 4 full
LEVEL_WORDS = ["empty", "¼ left", "½ left", "¾ left", "full"]
DEFAULT_LOCATIONS = [
    {"id": "bag", "name": "Gym bag", "short": "Gym bag", "icon": "bag", "tone": 5},
    {"id": "f4", "name": "Work locker 1", "short": "Locker 1", "icon": "locker", "tone": 0},
    {"id": "fm1", "name": "Work locker 2", "short": "Locker 2", "icon": "locker", "tone": 3},
]
FIXED_PLACES = {loc["id"] for loc in DEFAULT_LOCATIONS}  # these can be renamed, never deleted
LUGGAGE = [  # what he travels with, added once; rename or delete them freely
    {"id": "backpack", "name": "Backpack", "short": "Backpack", "icon": "backpack", "tone": 2, "group": "luggage"},
    {"id": "carryon", "name": "Carry-on", "short": "Carry-on", "icon": "carry-on", "tone": 4, "group": "luggage"},
    {"id": "case1", "name": "Suitcase 1", "short": "Suitcase 1", "icon": "suitcase", "tone": 1, "group": "luggage"},
    {"id": "case2", "name": "Suitcase 2", "short": "Suitcase 2", "icon": "suitcase", "tone": 6, "group": "luggage"},
]
PLACE_GROUPS = ("main", "luggage")  # luggage is a packing list: nothing in it is ever "running low"
PLACES_MAX = 24
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8", "no-cache"),
    "/index.html": ("index.html", "text/html; charset=utf-8", "no-cache"),
    "/icon.svg": ("icon.svg", "image/svg+xml", "public, max-age=86400"),
    "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png", "public, max-age=86400"),
    "/icon-192.png": ("icon-192.png", "image/png", "public, max-age=86400"),
    "/icon-512.png": ("icon-512.png", "image/png", "public, max-age=86400"),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json", "no-cache"),
    "/roboto-flex.woff2": ("roboto-flex.woff2", "font/woff2", "public, max-age=2592000"),
    "/sw.js": ("sw.js", "text/javascript; charset=utf-8", "no-cache"),
}
CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
       "img-src 'self' data:; font-src 'self'; connect-src 'self'; manifest-src 'self'; "
       "frame-ancestors 'self'; base-uri 'none'; form-action 'none'")
ID_RE = re.compile(r"^[a-f0-9]{8}$")
PIN_RE = re.compile(r"^[0-9]{1,16}$")
LOCKERS_MAX = 40  # code-only lockers (the gym ones you add and remove)
OP_RE = re.compile(r"^[a-f0-9]{8,32}$")
OPS_KEPT = 300  # change ids remembered, so a phone resending after a lost answer can't apply twice
ICON_RE = re.compile(r"^[a-z0-9-]{1,32}$")
LOCK = threading.Lock()
_last_manual = [0.0]


# ---------- store ----------

def load():
    try:
        with open(DATA, encoding="utf-8") as f:
            d = json.load(f)
    except FileNotFoundError:
        d = {}
    except ValueError as e:  # not the caller's bad input: keep it out of the 400 answers
        raise RuntimeError(f"{DATA} is damaged: {e}") from None
    d.setdefault("rev", 0)
    d.setdefault("locations", [dict(x) for x in DEFAULT_LOCATIONS])
    d.setdefault("items", [])
    d.setdefault("lockers", [])
    d.setdefault("ops", [])
    return d


def seed(d):
    """Add the luggage once. Returns True when it changed d. Deleted pieces don't come back."""
    if "luggage" in d.setdefault("seeded", []):
        return False
    have = {loc["id"] for loc in d["locations"]}
    d["locations"] += [dict(x) for x in LUGGAGE if x["id"] not in have]
    d["seeded"].append("luggage")
    return True


def packing(d):
    """Ids of the luggage places: their items are packed or not, never low."""
    return {loc["id"] for loc in d["locations"] if loc.get("group") == "luggage"}


def remember(d, op):
    if op:
        d["ops"] = (d["ops"] + [op])[-OPS_KEPT:]


def save(d):
    d["rev"] = int(d.get("rev", 0)) + 1
    os.makedirs(DATA_DIR, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".kit-", suffix=".json", dir=DATA_DIR)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, DATA)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def as_int(v, what):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or (isinstance(v, float) and not v.is_integer()):
        raise ValueError(f"{what} must be a whole number")
    return int(v)


def clean(src, base, loc_ids):
    """Merge the allowed fields of src into a copy of base, validate, clamp."""
    it = dict(base)
    if "name" in src:
        name = " ".join(str(src["name"]).split())[:48]
        if not name:
            raise ValueError("name is empty")
        it["name"] = name
    if "icon" in src:
        if not isinstance(src["icon"], str) or not ICON_RE.match(src["icon"]):
            raise ValueError("bad icon")
        it["icon"] = src["icon"]
    if "kind" in src:
        if src["kind"] not in ("count", "level"):
            raise ValueError("kind must be count or level")
        it["kind"] = src["kind"]
    if "loc" in src:
        if not isinstance(src["loc"], str) or src["loc"] not in loc_ids:
            raise ValueError("unknown place")
        it["loc"] = src["loc"]
    if "remind" in src:
        it["remind"] = bool(src["remind"])
    if "note" in src:
        note = "" if src["note"] is None else src["note"]
        if not isinstance(note, str):
            raise ValueError("note must be text")
        note = " ".join(note.split())[:80]
        if note:
            it["note"] = note
        else:
            it.pop("note", None)
    for k in ("qty", "min"):
        if k in src:
            it[k] = as_int(src[k], k)
    if "delta" in src:
        it["qty"] = it.get("qty", 0) + as_int(src["delta"], "delta")
    top = LEVEL_MAX if it.get("kind") == "level" else 999
    it["qty"] = max(0, min(top, int(it.get("qty", 0))))
    it["min"] = max(0, min(top - 1, int(it.get("min", 0))))
    return it


def clean_pin(v):
    """Digits only; spaces, dots and dashes are dropped, empty or None means no PIN.
    Errors never repeat the value, it's a secret."""
    if v is None:
        return ""
    if not isinstance(v, str):
        raise ValueError("PIN must be text")
    v = re.sub(r"[\s.\-]", "", v)
    if v and not PIN_RE.match(v):
        raise ValueError("PIN must be 1 to 16 digits")
    return v


def set_pin(obj, src):
    if "pin" in src:
        pin = clean_pin(src["pin"])
        if pin:
            obj["pin"] = pin
        else:
            obj.pop("pin", None)


def text(v, limit, what):
    if not isinstance(v, str):
        raise ValueError(f"{what} must be text")
    v = " ".join(v.split())[:limit]
    if not v:
        raise ValueError(f"{what} is empty")
    return v


def short_of(name):
    """The card name: 'Work locker 1' shows as 'Locker 1', anything else as it is."""
    return (re.sub(r"\s+locker$", "", name, flags=re.I).strip() or name)[:24]


def clean_locker(src, base):
    k = dict(base)
    if "name" in src:
        k["name"] = text(src["name"], 32, "name")
    set_pin(k, src)
    return k


def clean_place(src, base):
    """A place keeps its id; its name (moved lockers), PIN, icon, colour and section can change.
    The gym bag and the two work lockers always stay in Places."""
    if set(src) - {"name", "short", "pin", "icon", "tone", "group"}:
        raise ValueError("a place only has a name, PIN, icon, colour and section")
    if base.get("id") in FIXED_PLACES and {"icon", "tone"} & set(src):
        raise ValueError("the gym bag and the work lockers keep their look")  # a locker's icon is what gives it a PIN
    pl = dict(base)
    if "name" in src:
        pl["name"] = text(src["name"], 40, "name")
        pl["short"] = short_of(pl["name"])
    if "short" in src:
        pl["short"] = text(src["short"], 24, "short name")
    if "icon" in src:
        if not isinstance(src["icon"], str) or not ICON_RE.match(src["icon"]):
            raise ValueError("bad icon")
        pl["icon"] = src["icon"]
    if "tone" in src:
        pl["tone"] = as_int(src["tone"], "tone")
        if not 0 <= pl["tone"] <= 7:
            raise ValueError("tone is 0 to 7")
    if "group" in src:
        if src["group"] not in PLACE_GROUPS:
            raise ValueError("section is main or luggage")
        if base.get("id") in FIXED_PLACES and src["group"] != "main":
            raise ValueError("the gym bag and the work lockers stay in Places")
        if src["group"] == "main":
            pl.pop("group", None)
        else:
            pl["group"] = src["group"]
    set_pin(pl, src)
    return pl


def is_low(it):
    return it.get("qty", 0) <= it.get("min", 0)


def status(it):
    q = it.get("qty", 0)
    if it.get("kind") == "level":
        return LEVEL_WORDS[max(0, min(LEVEL_MAX, q))]
    return "none left" if q <= 0 else f"{q} left"


TILE_ROWS = 3  # places on the Homepage tile: the gym bag and the two lockers, a box each
TILE_CHARS = 32  # what fits on one row of a list
BOX_CHARS = 30  # what fits on one line of a place box when the Kit tile has the whole row
FINE_TEXT, EMPTY_TEXT = "All good", "Nothing tracked"  # custom.js colours the place cards by these


def low_text(low, limit=TILE_CHARS):
    """'Towel, Toothpaste +2': as many low items as fit in limit characters, out of stock first."""
    names = [it["name"] for it in low]
    more = lambda n: f" +{len(names) - n}" if n < len(names) else ""

    def cut(s, n):  # at a word break when there's one past halfway
        if len(s) <= n:
            return s
        head = s[:max(1, n - 1)]
        sp = head.rfind(" ")
        return (head[:sp] if sp >= n // 2 else head).rstrip(" ,") + "…"

    out, n = cut(names[0], limit - len(more(1))), 1
    whole = out == names[0]  # a cut first name takes no company
    while whole and n < len(names) and len(f"{out}, {names[n]}{more(n + 1)}") <= limit:
        out, n = f"{out}, {names[n]}", n + 1
    return out + more(n)


def summary(d):
    """Read-only view for Homepage: counts, the low list, and per place what's low there or that it's
    fine, as list rows (tile) and as short box texts (boxes, by place id). Anyone on the LAN can read
    this, so it's built from items and place names only: no lockers, no PINs."""
    places = {loc["id"]: (i, loc.get("short") or loc["name"]) for i, loc in enumerate(d["locations"])}
    order = lambda it: (it.get("qty", 0) > 0, places.get(it["loc"], (99, ""))[0], it["name"].lower())
    lug = packing(d)  # luggage is a packing list: not counted, never low
    stock = [it for it in d["items"] if it["loc"] not in lug]
    low = sorted((it for it in stock if is_low(it)), key=order)
    rows, boxes = [], {}
    for loc in [x for x in d["locations"] if x["id"] not in lug][:TILE_ROWS]:
        here = [it for it in stock if it["loc"] == loc["id"]]
        mine = [it for it in low if it["loc"] == loc["id"]]
        fine = FINE_TEXT if here else EMPTY_TEXT
        rows.append({"id": loc["id"], "name": loc.get("short") or loc["name"], "icon": loc.get("icon", "locker"),
                     "detail": low_text(mine) if mine else fine})
        boxes[loc["id"]] = low_text(mine, BOX_CHARS) if mine else fine
    where = lambda it: places.get(it["loc"], (99, "?"))[1]
    return {"low": len(low), "items": len(stock), "tile": rows, "boxes": boxes,
            "list": [{"name": it["name"], "place": where(it), "status": status(it)} for it in low]}


def low_rows(d, bell_only=True):
    rows, lug = [], packing(d)
    for loc in d["locations"]:
        if loc["id"] in lug:
            continue
        its = [it for it in d["items"] if it["loc"] == loc["id"] and is_low(it)
               and (it.get("remind") or not bell_only)]
        if its:
            rows.append((loc, sorted(its, key=lambda i: i["name"].lower())))
    return rows


# ---------- ntfy ----------

def ntfy_request(path, body=None):
    if not NTFY_TOKEN:
        raise RuntimeError(f"NTFY_TOKEN is empty (looked in {ENV_FILE})")
    req = urllib.request.Request(
        NTFY_URL + path, data=None if body is None else json.dumps(body).encode(),
        method="GET" if body is None else "POST",
        headers={"Authorization": "Bearer " + NTFY_TOKEN, "Content-Type": "application/json",
                 "User-Agent": "kit"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        detail = e.read()[:200].decode("utf-8", "replace")
        raise RuntimeError(f"ntfy said HTTP {e.code}: {detail}") from None
    except (urllib.error.URLError, OSError) as e:
        raise RuntimeError(f"can't reach ntfy at {NTFY_URL}: {getattr(e, 'reason', e)}") from None


def publish(title, message, tags):
    body = {"topic": NTFY_TOPIC, "title": title, "message": message, "tags": tags, "priority": 3}
    if PUBLIC_URL:
        body["click"] = PUBLIC_URL + "/#low"
    code, _ = ntfy_request("/", body)
    return code


def build_reminder(d):
    rows = low_rows(d)
    if not rows:
        return None
    n = sum(len(its) for _, its in rows)
    lines = [f"{loc['name']}: " + ", ".join(f"{it['name']} ({status(it)})" for it in its)
             for loc, its in rows]
    return n, f"Kit: {n} running low", "\n".join(lines)


def log_remind(entry):
    entry["at"] = datetime.datetime.now(TZ).isoformat(timespec="seconds")
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".remind-", dir=DATA_DIR)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(entry, f, ensure_ascii=False)
        os.replace(tmp, REMIND_LOG)
    except OSError as e:
        print(f"couldn't write {REMIND_LOG}: {e}", file=sys.stderr)


def read_remind_log():
    try:
        with open(REMIND_LOG, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def send_reminder(manual):
    """Returns (ok, count, text). Manual sends confirm delivery even when nothing is low."""
    with LOCK:
        d = load()
    built = build_reminder(d)
    if built is None and not manual:
        log_remind({"ok": True, "sent": 0, "how": "scheduled", "note": "nothing low"})
        return True, 0, "nothing low, nothing sent"
    if built is None:
        n, title, msg = 0, "Kit: all stocked", "Nothing with the bell on is running low. Reminders work."
    else:
        n, title, msg = built
    try:
        code = publish(title, msg, ["shopping_cart"] if n else ["white_check_mark"])
    except RuntimeError as e:
        log_remind({"ok": False, "sent": 0, "how": "manual" if manual else "scheduled", "error": str(e)})
        return False, 0, str(e)
    log_remind({"ok": True, "sent": n, "how": "manual" if manual else "scheduled", "status": code})
    return True, n, f"sent {n} item(s), HTTP {code}"


# ---------- web ----------

def state():
    d = load()
    return {"rev": d["rev"], "locations": d["locations"], "items": d["items"], "lockers": d["lockers"],
            "remind": {"at": REMIND_AT, "topic": NTFY_TOPIC, "ready": bool(NTFY_TOKEN),
                       "last": read_remind_log()}}


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "kit"
    sys_version = ""

    def log_request(self, code="-", size="-"):
        pass  # no access log; errors still reach the journal

    def local(self):
        try:
            return ipaddress.ip_address(self.client_address[0].split("%")[0]).is_loopback
        except ValueError:
            return False

    def send(self, code, body, ctype, cache="no-store"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if ctype.startswith("text/html"):
            self.send_header("Content-Security-Policy", CSP)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def json(self, code, obj):
        self.send(code, json.dumps(obj, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def path_only(self):
        return self.path.split("?", 1)[0].split("#", 1)[0]

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        p = self.path_only()
        if p == "/api/summary":  # read-only, the one thing allowed off-loopback (Homepage tile)
            with LOCK:
                d = load()
            return self.json(200, summary(d))
        if not self.local():
            return self.json(403, {"error": "loopback only"})
        if p == "/api/state":
            with LOCK:
                st = state()
            return self.json(200, st)
        if p in STATIC:
            name, ctype, cache = STATIC[p]
            try:
                with open(os.path.join(WWW, name), "rb") as f:
                    return self.send(200, f.read(), ctype, cache)
            except OSError:
                return self.json(404, {"error": "missing " + name})
        return self.json(404, {"error": "not found"})

    def body(self):
        if "application/json" not in (self.headers.get("Content-Type") or ""):
            raise PermissionError("JSON only")
        n = int(self.headers.get("Content-Length") or 0)
        if not 0 <= n <= 16384:
            raise ValueError("Content-Length must be 0 to 16384")
        raw = self.rfile.read(n) if n else b"{}"
        obj = json.loads(raw or b"{}")
        if not isinstance(obj, dict):
            raise ValueError("expected an object")
        return obj

    def mutate(self, method):
        if not self.local():
            return self.json(403, {"error": "loopback only"})
        site = self.headers.get("Sec-Fetch-Site")
        if site and site not in ("same-origin", "none"):  # stop other sites posting into it
            return self.json(403, {"error": "cross-site request refused"})
        p = self.path_only()
        op = self.headers.get("X-Kit-Op") or None
        if op is not None and not OP_RE.match(op):
            return self.json(400, {"error": "bad X-Kit-Op"})
        try:
            body = self.body() if method in ("POST", "PATCH") else {}
        except PermissionError as e:
            return self.json(415, {"error": str(e)})
        except ValueError as e:
            return self.json(400, {"error": str(e)})
        try:
            if method == "POST" and p == "/api/remind":
                if time.monotonic() - _last_manual[0] < 5:
                    return self.json(429, {"error": "just sent one, give it a few seconds"})
                _last_manual[0] = time.monotonic()
                ok, n, text = send_reminder(manual=True)
                with LOCK:
                    last = read_remind_log()
                return self.json(200 if ok else 502, {"ok": ok, "sent": n, "text": text, "last": last})
            with LOCK:
                code, out = self.apply(method, p, body, op)
            return self.json(code, out)
        except ValueError as e:
            return self.json(400, {"error": str(e)})
        except Exception as e:  # keep the server up, say what broke
            print(f"{method} {p} failed: {e!r}", file=sys.stderr, flush=True)
            return self.json(500, {"error": "server error, see journalctl -u kit"})

    @staticmethod
    def apply(method, p, body, op=None):
        """Runs under LOCK. Returns (status, json). op is the phone's id for this change: seen before
        means the first try did land and only the answer got lost, so answer again and change nothing."""
        d = load()
        loc_ids = {loc["id"] for loc in d["locations"]}
        now = int(time.time() * 1000)
        m = re.fullmatch(r"/api/(items|lockers|places)(?:/([a-z0-9]{1,16}))?", p)
        if not m:
            return 404, {"error": "not found"}
        coll, oid = m.groups()
        key = {"items": "item", "lockers": "locker", "places": "place"}[coll]  # what the answer calls it
        lst = d["locations"] if coll == "places" else d[coll]
        if op and op in d["ops"]:
            rid = oid or body.get("id")
            cur = next((x for x in lst if x["id"] == rid), None)
            return 200, {key: None if method == "DELETE" else cur, "rev": d["rev"], "replay": True}
        if method == "POST" and oid is None:
            rid, created = body.get("id"), body.get("created")  # the phone picks both, so a resend is recognisable
            same = next((x for x in lst if x["id"] == rid), None) if isinstance(rid, str) else None
            if same is not None and created is not None and same.get("created") == created:
                return 200, {key: same, "rev": d["rev"], "replay": True}
            if coll == "items":
                base = {"kind": "count", "qty": 1, "min": 0, "remind": False, "icon": "package",
                        "loc": d["locations"][0]["id"]}
                new = clean(body, base, loc_ids)
            elif coll == "lockers":
                if len(lst) >= LOCKERS_MAX:
                    raise ValueError(f"that's {LOCKERS_MAX} lockers already, delete some first")
                new = clean_locker(body, {})
            else:  # a bag of his own, in Places or Luggage
                if len(lst) >= PLACES_MAX:
                    raise ValueError(f"that's {PLACES_MAX} places already, delete some first")
                new = clean_place({k: v for k, v in body.items() if k in ("name", "icon", "tone", "group")},
                                  {"icon": "backpack", "tone": 7})
            if "name" not in new:
                raise ValueError("name is empty")
            used = {x["id"] for x in lst}
            fits = re.fullmatch(r"[a-z0-9]{1,16}", rid) if coll == "places" and isinstance(rid, str) else \
                isinstance(rid, str) and ID_RE.match(rid)
            new["id"] = rid if fits and rid not in used else secrets.token_hex(4)
            new["created"] = created if isinstance(created, int) and not isinstance(created, bool) else now
            new["updated"] = now
            at = body.get("at")
            if coll == "places" and isinstance(at, int) and not isinstance(at, bool):
                lst.insert(max(0, min(len(lst), at)), new)  # an undone delete goes back where it was
            else:
                lst.append(new)
            remember(d, op)
            save(d)
            return 201, {key: new, "rev": d["rev"]}
        if oid is None or method not in ("PATCH", "DELETE"):
            return 404, {"error": "not found"}
        if coll != "places" and not ID_RE.match(oid):
            return 404, {"error": "not found"}
        idx = next((i for i, x in enumerate(lst) if x["id"] == oid), None)
        if idx is None:
            return 404, {"error": f"that {key} is gone"}
        if method == "DELETE" and coll == "places":  # the place and everything in it; the phone keeps a copy for undo
            if oid in FIXED_PLACES:
                raise ValueError("the gym bag and the two work lockers stay, rename them instead")
            cur = lst.pop(idx)
            gone = [it for it in d["items"] if it["loc"] == oid]
            d["items"] = [it for it in d["items"] if it["loc"] != oid]
            remember(d, op)
            save(d)
            return 200, {key: cur, "items": gone, "rev": d["rev"]}
        if method == "DELETE":
            cur = lst.pop(idx)
        elif coll == "places":
            cur = clean_place(body, lst[idx])
            lst[idx] = cur
        else:
            cur = clean(body, lst[idx], loc_ids) if coll == "items" else clean_locker(body, lst[idx])
            cur["updated"] = now
            lst[idx] = cur
        remember(d, op)
        save(d)
        return 200, {key: cur, "rev": d["rev"]}

    def do_POST(self):
        self.mutate("POST")

    def do_PATCH(self):
        self.mutate("PATCH")

    def do_DELETE(self):
        self.mutate("DELETE")


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError)):
            return  # the phone went away mid-answer (offline, app closed): nothing went wrong here
        super().handle_error(request, client_address)


def serve():
    with LOCK:
        d = load()
        if seed(d) or not os.path.exists(DATA):
            save(d)  # first run writes the places; an upgrade adds the luggage once
    srv = Server((HOST, PORT), Handler)
    print(f"kit on http://{HOST}:{PORT}, data {DATA}, ntfy topic {NTFY_TOPIC!r}"
          f"{'' if NTFY_TOKEN else ' (NO TOKEN: reminders off)'}", flush=True)
    srv.serve_forever()


def check():
    try:
        code, raw = ntfy_request("/v1/account")
        acct = json.loads(raw or b"{}")
    except (RuntimeError, ValueError) as e:
        print(f"ntfy: FAIL, {e}")
        return 1
    user, role = acct.get("username", "?"), acct.get("role", "?")
    if user in ("", "*"):
        print("ntfy: FAIL, the token wasn't recognised (anonymous)")
        return 1
    note = "" if role == "admin" else f" (role {role}: make sure it can write to {NTFY_TOPIC!r})"
    print(f"ntfy: OK, {NTFY_URL} accepts the token for user {user}{note}, topic {NTFY_TOPIC!r}")
    return 0


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "serve"
    if cmd == "serve":
        serve()
        return 0
    if cmd == "check":
        return check()
    if cmd == "low":
        with LOCK:
            built = build_reminder(load())
        print("nothing with the bell on is low" if built is None else built[1] + "\n" + built[2])
        return 0
    if cmd == "remind":
        if "--scheduled" in argv:
            hour = datetime.datetime.now(TZ).hour
            if not EVENING[0] <= hour < EVENING[1]:
                print(f"skipped: {hour:02d}:xx is outside {EVENING[0]}:00 to {EVENING[1]}:00")
                return 0
        ok, n, text = send_reminder(manual="--scheduled" not in argv)
        print(text)
        return 0 if ok else 1
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
