#!/usr/bin/env python3
"""Kit: what's in the gym bag and the two work lockers, plus a 20:00 ntfy
reminder when anything with the bell on runs low, and locker PINs. Stdlib only.

  kit.py serve                web page + JSON API (kit.service)
  kit.py remind               send the low-stock reminder now
  kit.py remind --scheduled   same, but only between 19:00 and 23:00 (kit-remind.timer)
  kit.py check                confirm ntfy answers and accepts the token
  kit.py low                  print what is low, send nothing
  kit.py homepage             (sudo) add or update the Kit tile on Homepage: a box per place, across the
                              whole row, last in its group (a marked block in custom.css and custom.js
                              does the row, the icons and the per-place links)
         [--group NAME | --after SERVICE]   choose where it goes
         --remove                           take the tile and those blocks off again

Config comes from the .env next to kit.py (systemd EnvironmentFile). Data lives in
data/kit.json (under KIT_DIR), written atomically, so a nightly backup can pick it up.
"""
import datetime
import http.server
import ipaddress
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import quote
from zoneinfo import ZoneInfo

KIT_DIR = os.environ.get("KIT_DIR", os.path.dirname(os.path.abspath(__file__)))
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
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != int(v):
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
        if src["loc"] not in loc_ids:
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
        raise RuntimeError("NTFY_TOKEN is empty in the .env next to kit.py")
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

    def log_message(self, fmt, *args):
        pass  # quiet; failures are printed where they happen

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
        if n > 16384:
            raise ValueError("too big")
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


# ---------- Homepage tile: sudo kit.py homepage ----------

HP_NAME = os.environ.get("KIT_HOMEPAGE_CONTAINER", "homepage")
HP_TILE = "Kit"
HP_ANCHORS = ("friend", "nudge", "dinner", "foodys", "mealie", "footprint")  # tiles Kit sits next to
HP_GROUPS = ("personal", "life", "daily", "home", "utilities", "productivity")
UFW_NOTE = "Homepage reads Kit summary"
ENTRY_RE = re.compile(r"""^( *)- +(?:"([^"]+)"|'([^']+)'|([^#'"\s][^#]*?)) *: *(?:#.*)?$""")


class Abort(Exception):
    pass


def _run(cmd, timeout=30):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout, r.stderr
    except FileNotFoundError:
        return 127, "", f"{cmd[0]}: not found"
    except subprocess.TimeoutExpired:
        return 124, "", "timed out"


def _last(text, default="no answer"):
    lines = [l.strip() for l in (text or "").strip().splitlines() if l.strip()]
    return lines[-1] if lines else default


def write_keep(path, text, st):
    """Atomic write that keeps the original owner and mode."""
    fd, tmp = tempfile.mkstemp(prefix=".kit-", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        os.chmod(tmp, st.st_mode & 0o7777)
        os.chown(tmp, st.st_uid, st.st_gid)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_env(path):
    vals = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                vals[k.strip()] = v.strip()
    return vals


def set_env(path, key, value):
    """Set KEY (or remove it when value is None) in a KEY=value file. Returns the old value or None."""
    st = os.stat(path)
    with open(path, encoding="utf-8") as f:
        lines = f.read().splitlines()
    old, out, done = None, [], False
    for line in lines:
        k = line.split("=", 1)[0].strip() if "=" in line and not line.lstrip().startswith("#") else None
        if k == key:
            old = line.split("=", 1)[1].strip()
            if value is not None and not done:
                out.append(f"{key}={value}")
                done = True
            continue
        out.append(line)
    if value is not None and not done:
        out.append(f"{key}={value}")
    write_keep(path, "\n".join(out) + "\n", st)
    return old


def restart_kit(port):
    rc, _, err = _run(["systemctl", "restart", "kit.service"], timeout=60)
    if rc:
        raise Abort(f"couldn't restart kit.service: {_last(err)}")
    for _ in range(40):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/summary", timeout=2) as r:
                if r.status == 200:
                    return
        except Exception:
            pass
        time.sleep(0.5)
    raise Abort("kit.service didn't come back after the restart (journalctl -u kit)")


def hp_get(hp_port, path):
    rc, out, err = _run(["docker", "exec", HP_NAME, "wget", "-qO-", "-T", "15", "-Y", "off",
                         f"http://127.0.0.1:{hp_port}{path}"], timeout=40)
    if rc:
        raise Abort(f"Homepage didn't answer {path.split('?')[0]}: {_last(err).replace('wget: ', '')}")
    return out


def hp_api(hp_port, path):
    out = hp_get(hp_port, path)
    try:
        return json.loads(out)
    except ValueError:
        raise Abort(f"Homepage's {path.split('?')[0]} didn't return JSON (is its login switched on?)") from None


def hp_probe(url):
    """Fetch url from inside the Homepage container, the way its widget will."""
    rc, out, err = _run(["docker", "exec", HP_NAME, "timeout", "8", "wget", "-qO-", "-T", "6", "-Y", "off", url],
                        timeout=25)
    if rc == 0:
        try:
            return ("tile" in json.loads(out)), "answered, but not with Kit's summary"
        except (ValueError, TypeError):
            return False, "answered, but not with JSON"
    msg = _last(err).replace("wget: ", "")
    if rc in (124, 143) or "timed out" in msg:
        msg = "no answer, timed out (firewall?)"
    return False, msg


def hp_version(info):
    rc, out, _ = _run(["docker", "exec", HP_NAME, "cat", "/app/package.json"])
    raw = ""
    if rc == 0:
        try:
            raw = str(json.loads(out).get("version", ""))
        except ValueError:
            pass
    if not raw:
        raw = ((info.get("Config") or {}).get("Labels") or {}).get("org.opencontainers.image.version", "")
    nums = re.findall(r"\d+", raw)
    return tuple(int(x) for x in nums[:3]) if len(nums) >= 2 else None


def ufw_active():
    rc, out, _ = _run(["ufw", "status"])
    return rc == 0 and "Status: active" in out


def ufw_ours(port):
    rc, out, _ = _run(["ufw", "status"])
    found = []
    for line in out.splitlines() if rc == 0 else []:
        if UFW_NOTE in line and line.split() and line.split()[0] == f"{port}/tcp":
            found.append(line.split("#", 1)[0].split()[-1])
    return found


def yaml_lines(text):
    lines = text.replace("\r\n", "\n").splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    return lines


def _content(line):
    s = line.strip()
    return bool(s) and not s.startswith("#")


def _ind(line):
    return len(line) - len(line.lstrip(" "))


def yaml_entries(lines):
    """Groups and tiles as (index, indent, name, 'group' or 'service'). A '- Name:' line only counts
    when it sits at the top level or directly under a group, so list items inside widgets are skipped."""
    out, groups = [], set()
    for i, line in enumerate(lines):
        m = ENTRY_RE.match(line.rstrip("\n"))
        if not m:
            continue
        ind = len(m.group(1))
        parent = next((j for j in range(i - 1, -1, -1) if _content(lines[j]) and _ind(lines[j]) < ind), None)
        if parent is not None and parent not in groups:
            continue
        name = next(g for g in m.group(2, 3, 4) if g is not None).strip()
        kind = "service"
        for nxt in lines[i + 1:]:
            if _content(nxt):
                if _ind(nxt) > ind and nxt.lstrip().startswith("- "):
                    kind = "group"
                    groups.add(i)
                break
        out.append((i, ind, name, kind))
    return out


def block_end(lines, i, ind):
    last = i
    for j in range(i + 1, len(lines)):
        if _content(lines[j]):
            if _ind(lines[j]) <= ind:
                break
            last = j
    return last


def prop_indent(lines, i, ind):
    for j in range(i + 1, len(lines)):
        if _content(lines[j]):
            return _ind(lines[j]) if _ind(lines[j]) > ind else ind + 4
    return ind + 4


def group_of(entries, entry):
    g = group_entry(entries, entry)
    return g[2] if g else None


def group_entry(entries, entry):
    """The group a tile (or group) sits in directly."""
    found = None
    for e in entries:
        if e[0] >= entry[0]:
            break
        if e[3] == "group" and e[1] < entry[1]:
            found = e
    return found


def tile_lines(s_ind, p_ind, host, port, public, places):
    """Boxes like the tiles next to it: one per place, what's low there (or All good) over the place name.
    id: kit lets custom.css give it the whole row and an icon per place, and custom.js the per-place links."""
    s, p, w, m = " " * s_ind, " " * p_ind, " " * (p_ind + 2), " " * (p_ind + 4)
    url = f"http://{host}:{port}/api/summary"
    out = [f"{s}- {HP_TILE}:", f"{p}id: kit", f"{p}icon: mdi-bag-personal", f"{p}href: {public}",
           f"{p}description: Running low, by place", f"{p}siteMonitor: {url}", f"{p}widget:",
           f"{w}type: customapi", f"{w}url: {url}", f"{w}refreshInterval: 60000", f"{w}mappings:"]
    for pid, name, _ in places:
        out += [f"{m}- field: boxes.{pid}", f"{m}  label: {json.dumps(name, ensure_ascii=False)}"]
    return [line + "\n" for line in out]


def kit_places(port):
    """(id, name, icon) for the places as Kit has them now. Labels and icons are fixed text in Homepage's
    files, so a rename in Kit shows on Homepage the next time this command runs."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/summary", timeout=5) as r:
            got = [(row["id"], row["name"], row.get("icon") or "locker") for row in json.load(r).get("tile") or []
                   if re.fullmatch(r"[a-z0-9]{1,16}", str(row.get("id", ""))) and str(row.get("name", "")).strip()]
        if got:
            return got[:TILE_ROWS]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return [(loc["id"], loc["short"], loc["icon"]) for loc in DEFAULT_LOCATIONS][:TILE_ROWS]


# Homepage can't make one tile span a row, style its boxes by their content or link a box, so these two
# blocks do: custom.css turns the Kit tile into a row of place cards (status colour, big faint icon),
# custom.js tags each card by its text and opens Kit on the place you click. Homepage reads both files
# on every page load; nothing restarts.
MARK = ("/* >>> Kit tile, written by sudo kit.py homepage. Edits in here get replaced; --remove takes it out. */",
        "/* <<< Kit tile */")
PLACE_ICONS = {  # Material Design Icons, as on Kit's own cards
    "bag": "M16,5V4A2,2 0 0,0 14,2H10A2,2 0 0,0 8,4V5A4,4 0 0,0 4,9V20A2,2 0 0,0 6,22H18A2,2 0 0,0 20,20V9A4,4 0 0,0 "
           "16,5M10,4H14V5H10V4M12,9L14,11L12,13L10,11L12,9M18,16H9V18H8V16H6V15H18V16Z",
    "locker": "M8,2H16A2,2 0 0,1 18,4V20A2,2 0 0,1 16,22H8A2,2 0 0,1 6,20V4A2,2 0 0,1 8,2M8,4V20H16V4H8M10,13H12V17H10V13"
              "M10,6H14V7.5H10V6M10,9H14V10.5H10V9Z",
}


def css_block(places):
    """A card per place across the Kit tile: the place name over what's low, tinted green when all good and
    amber when something's low (custom.js tags them), with the place's icon big and faint on the right."""
    def icon(name):
        svg = f"<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24'><path d='{PLACE_ICONS.get(name, PLACE_ICONS['locker'])}'/></svg>"
        return 'url("data:image/svg+xml,' + svg.replace("<", "%3C").replace(">", "%3E") + '")'
    k = "li#kit .service-block"
    rules = [
        MARK[0],
        "/* Kit gets the whole row: a card per place, tinted by how it's doing, with its icon; a click opens Kit there */",
        "li#kit{grid-column:1/-1;container:kit/inline-size}",
        f"{k}{{position:relative;isolation:isolate;overflow:hidden;display:grid;grid-template-columns:minmax(0,1fr);"
        "grid-template-rows:auto auto;align-content:center;justify-content:stretch;justify-items:start;row-gap:8px;"
        "padding:18px 110px 18px 26px;text-align:left;cursor:pointer;transition:transform .2s ease,box-shadow .2s ease}",
        # the shade gets its own layer: a theme that sets the boxes' background (even !important) can't hide it
        f"{k}::before{{content:\"\";position:absolute;inset:0;z-index:-1;border-radius:inherit;pointer-events:none;"
        "background:radial-gradient(130% 160% at 0% 0%,var(--kit-glow,transparent) 0%,transparent 55%),"
        "linear-gradient(100deg,var(--kit-shade,transparent) 0%,transparent 75%)}",
        f"{k}:hover{{transform:translateY(-2px);box-shadow:0 10px 24px rgba(0,0,0,.3)}}",
        f"html:not(.dark) {k}:hover{{box-shadow:0 10px 24px rgba(27,27,33,.12)}}",
        f"{k} .service-block-label{{grid-row:1;display:flex;align-items:center;gap:9px;margin:0;font-size:15px;text-transform:none}}",
        f"{k} .service-block-label::before{{content:\"\";flex:none;width:9px;height:9px;border-radius:50%;"
        "background:var(--kit-dot,#9aa0a6);box-shadow:0 0 0 4px var(--kit-halo,transparent)}",
        f"{k} .service-block-value{{grid-row:2;max-width:100%;margin:0;font-size:24px;line-height:1.2;overflow-wrap:anywhere}}",
        f"{k}::after{{content:\"\";position:absolute;z-index:-1;right:26px;top:50%;width:76px;height:76px;pointer-events:none;"
        "transform:translateY(-50%) rotate(-8deg);background:var(--kit-mark,currentColor);opacity:.1;"
        "-webkit-mask:var(--kit-icon) center/contain no-repeat;mask:var(--kit-icon) center/contain no-repeat;"
        "transition:opacity .2s,transform .2s}",
        f"{k}:hover::after{{opacity:.18;transform:translateY(-50%) rotate(-4deg) scale(1.04)}}",
        "/* night */",
        f"{k}[data-kit=good]{{--kit-dot:#81c995;--kit-halo:rgba(129,201,149,.2);--kit-glow:rgba(129,201,149,.22);"
        "--kit-shade:rgba(129,201,149,.1);--kit-mark:#81c995}",
        f"{k}[data-kit=low]{{--kit-dot:#f0b45a;--kit-halo:rgba(240,180,90,.22);--kit-glow:rgba(240,180,90,.21);"
        "--kit-shade:rgba(240,180,90,.1);--kit-mark:#f0b45a}",
        "/* day */",
        f"html:not(.dark) {k}[data-kit=good]{{--kit-dot:#1e8e3e;--kit-halo:rgba(30,142,62,.16);--kit-glow:rgba(52,168,83,.2);"
        "--kit-shade:rgba(52,168,83,.08);--kit-mark:#1e8e3e}",
        f"html:not(.dark) {k}[data-kit=low]{{--kit-dot:#b26b00;--kit-halo:rgba(178,107,0,.16);--kit-glow:rgba(242,153,0,.24);"
        "--kit-shade:rgba(242,153,0,.1);--kit-mark:#b26b00}",
    ]
    rules += [f"{k}:nth-child({n}){{--kit-icon:{icon(ic)}}}" for n, (_, _, ic) in enumerate(places, 1)]
    rules += [
        "/* narrower Kit tile: smaller icon; narrower still (a phone): the cards stack */",
        f"@container kit (max-width:900px){{{k}{{padding-right:84px}}{k}::after{{right:18px;width:56px;height:56px}}"
        f"{k} .service-block-value{{font-size:20px}}}}",
        f"@container kit (max-width:600px){{li#kit .service-container{{flex-direction:column}}{k}{{min-height:88px}}}}",
        f"@media (prefers-reduced-motion:reduce){{{k},{k}::after{{transition:none}}{k}:hover{{transform:none}}"
        f"{k}:hover::after{{transform:translateY(-50%) rotate(-8deg)}}}}",
        MARK[1],
    ]
    return "\n".join(rules) + "\n"


def js_block(public, places):
    """Tags each place card good / low / empty from the text Kit sent (kept up as Homepage refreshes it),
    and opens Kit on the place you click."""
    return "\n".join([
        MARK[0],
        "/* Kit tile: colour each place card by its text, and a click opens Kit on that place */",
        "(() => {",
        f"  const places = {json.dumps([pid for pid, _, _ in places])}, kit = {json.dumps(public + '/#')};",
        f"  const good = {json.dumps(FINE_TEXT)}, empty = [{json.dumps(EMPTY_TEXT)}, \"-\", \"\"];",
        '  const boxes = () => [...document.querySelectorAll("li#kit .service-block")];',
        "  const tag = () => boxes().forEach((b) => {",
        '    const v = ((b.querySelector(".service-block-value") || {}).textContent || "").trim();',
        '    const s = v === good ? "good" : empty.includes(v) ? "empty" : "low";',
        "    if (b.dataset.kit !== s) b.dataset.kit = s;",
        "  });",
        "  let queued = false;",
        "  new MutationObserver(() => {",
        "    if (queued) return;",
        "    queued = true;",
        "    requestAnimationFrame(() => { queued = false; tag(); });",
        "  }).observe(document.documentElement, { subtree: true, childList: true, characterData: true });",
        "  tag();",
        '  document.addEventListener("click", (e) => {',
        '    const box = e.target instanceof Element ? e.target.closest("li#kit .service-block") : null;',
        "    const place = box && places[boxes().indexOf(box)];",
        "    if (!place) return;",
        "    e.preventDefault();",
        '    window.open(kit + place, "_blank", "noopener");',
        "  });",
        "})();",
        MARK[1],
    ]) + "\n"


def with_block(text, block):
    """text with our marked block put in (replacing an older one) or, with block None, taken out again."""
    crlf = "\r\n" in text
    text = text.replace("\r\n", "\n")
    start, end = MARK
    i = text.find(start)
    j = text.find(end, i) if i >= 0 else -1
    if i >= 0 and j >= 0:
        k = j + len(end) + (1 if text[j + len(end):j + len(end) + 1] == "\n" else 0)
        head, tail = text[:i], text[k:]
        if block is None and head.endswith("\n\n"):
            head = head[:-1]  # the blank line put before it
        out = head + (block or "") + tail
    elif block is None:
        out = text
    elif not text.strip():
        out = block
    else:
        out = text + ("" if text.endswith("\n") else "\n") + "\n" + block
    return out.replace("\n", "\r\n") if crlf else out


def put_custom(ch, path, block, like):
    """Put our block in custom.css or custom.js (made if missing, owner and mode copied from services.yaml),
    or take it out, removing a file that's left empty. Remembers the original for the rollback."""
    try:
        with open(path, encoding="utf-8", newline="") as f:
            old = f.read()
    except FileNotFoundError:
        old = None
    new = with_block(old or "", block)
    if new == (old or ""):
        return False
    st = os.stat(path) if old is not None else like
    if old is not None and not os.path.exists(path + ".before-kit"):
        write_keep(path + ".before-kit", old, st)
    if not any(f[0] == path for f in ch["files"]):
        ch["files"].append((path, old, st))
    if new.strip():
        write_keep(path, new, st)
    elif old is not None:
        os.unlink(path)
    return True


def find_group(groups, service):
    for g in groups or []:
        if any(s.get("name") == service for s in g.get("services") or []):
            return g.get("name")
        inner = find_group(g.get("groups"), service)
        if inner:
            return inner
    return None


def homepage(argv):
    opts, args = {"group": None, "after": None, "remove": False}, list(argv[2:])
    while args:
        a = args.pop(0)
        if a in ("--group", "--after") and args:
            opts[a[2:]] = args.pop(0)
        elif a == "--remove":
            opts["remove"] = True
        else:
            print(f"unknown option {a!r}\n" + __doc__)
            return 2
    if os.geteuid() != 0:
        print("run it with sudo:  sudo kit.py homepage")
        return 1
    ch = {"env": None, "env_touched": False, "ufw": [], "files": [], "port": PORT,
          "env_path": os.path.join(KIT_DIR, ".env")}
    try:
        return _homepage(opts, ch)
    except Exception as e:  # Abort carries a plain message; anything else is a bug, say so
        undone = _rollback(ch)
        print(f"\nSTOPPED: {e}" if isinstance(e, Abort) else f"\nSTOPPED on an unexpected error: {e!r}")
        print("Put back as it was: " + ", ".join(undone) if undone else "Nothing was changed.")
        return 1


def _rollback(ch):
    done = []
    for path, text, st in reversed(ch["files"]):
        try:
            if text is None:
                if os.path.exists(path):
                    os.unlink(path)
            else:
                write_keep(path, text, st)
            done.append(os.path.basename(path))
        except OSError as e:
            print(f"!! couldn't restore {path}: {e}; the copy is {path}.before-kit")
    for cidr in ch["ufw"]:
        _run(["ufw", "delete", "allow", "from", cidr, "to", "any", "port", str(ch["port"]), "proto", "tcp"])
        done.append(f"firewall rule for {cidr}")
    if ch["env_touched"]:
        try:
            set_env(ch["env_path"], "KIT_HOST", ch["env"])
            restart_kit(ch["port"])
            done.append("KIT_HOST")
        except (OSError, Abort) as e:
            print(f"!! couldn't put KIT_HOST back: {e}")
    return done


def _homepage(opts, ch):
    say = lambda s: print(s, flush=True)
    if not os.path.isfile(ch["env_path"]):
        raise Abort(f"{ch['env_path']} is missing: run kit/install.sh first")
    env = read_env(ch["env_path"])
    port = ch["port"] = int(env.get("KIT_PORT", PORT))
    public = env.get("KIT_PUBLIC_URL", "").rstrip("/")
    if not public:
        raise Abort("KIT_PUBLIC_URL is empty in the .env next to kit.py, so the tile wouldn't know where Kit lives")

    say("== 1/5 Homepage")
    rc, out, err = _run(["docker", "inspect", HP_NAME])
    if rc:
        raise Abort(f"no container called {HP_NAME!r}: {_last(err)}")
    info = json.loads(out)[0]
    if not (info.get("State") or {}).get("Running"):
        raise Abort("the homepage container isn't running")
    cenv = dict(e.split("=", 1) for e in (info.get("Config") or {}).get("Env") or [] if "=" in e)
    hp_port = cenv.get("PORT", "3000")
    cfg = next((m.get("Source") for m in info.get("Mounts") or [] if m.get("Destination") == "/app/config"), None)
    if not cfg or not os.path.isfile(os.path.join(cfg, "services.yaml")):
        raise Abort("can't find Homepage's services.yaml (no /app/config mount with one in it)")
    path = os.path.join(cfg, "services.yaml")
    css, js = os.path.join(cfg, "custom.css"), os.path.join(cfg, "custom.js")
    version = hp_version(info)
    errs = hp_api(hp_port, "/api/validate")
    if errs:
        raise Abort("Homepage already reports config errors, fix those first: "
                    + "; ".join(f"{e.get('config')}: {e.get('reason')}" for e in errs))
    vtxt = ".".join(map(str, version)) if version else "unknown"
    say(f"   running, config valid, version {vtxt}, services.yaml at {path}")

    st = os.stat(path)
    with open(path, encoding="utf-8", newline="") as f:
        text = f.read()
    crlf = "\r\n" in text
    lines = yaml_lines(text)
    entries = yaml_entries(lines)
    mine = next((e for e in entries if e[3] == "service" and e[2] == HP_TILE), None)

    def commit(new_lines, what):
        new = "".join(new_lines)
        if crlf:
            new = new.replace("\n", "\r\n")
        if new == text:
            say(f"   {what}: already up to date")
            return False
        if not os.path.exists(path + ".before-kit"):
            write_keep(path + ".before-kit", text, st)
        ch["files"].append((path, text, st))
        write_keep(path, new, st)
        bad = hp_api(hp_port, "/api/validate")
        if bad:
            raise Abort("Homepage rejected the edit: "
                        + "; ".join(f"{e.get('reason')} (line {(e.get('mark') or {}).get('line')})" for e in bad))
        say(f"   {what}: done, Homepage accepts the file")
        return True

    if opts["remove"]:
        say("== 2/2 remove")
        if mine:
            del lines[mine[0]:block_end(lines, mine[0], mine[1]) + 1]
            commit(lines, "tile removed")
            try:
                hp_api(hp_port, "/api/revalidate")
            except Abort:
                pass
        else:
            say("   there's no Kit tile on Homepage")
        for p in (css, js):
            say(f"   {os.path.basename(p)}: " + ("Kit's part taken out" if put_custom(ch, p, None, st) else "nothing of Kit's in it"))
        if read_env(ch["env_path"]).get("KIT_HOST") in ("0.0.0.0", "::"):
            set_env(ch["env_path"], "KIT_HOST", None)
            restart_kit(port)
            say("   Kit is back to answering on 127.0.0.1 only")
        for cidr in ufw_ours(port):
            _run(["ufw", "delete", "allow", "from", cidr, "to", "any", "port", str(port), "proto", "tcp"])
            say(f"   removed the firewall rule for {cidr}")
        ch["files"] = []
        say("\n== done, the Kit tile is gone")
        return 0

    # Kit takes a whole row, so it goes last in its group: anywhere else it would leave a gap.
    say("== 2/5 where it goes")
    services = [e for e in entries if e[3] == "service" and e[2] != HP_TILE]
    groups = [e for e in entries if e[3] == "group"]
    names = lambda es: ", ".join(e[2] for e in es) or "none"
    anchor = grp = None
    if opts["after"]:
        anchor = next((e for e in services if e[2].lower() == opts["after"].lower()), None)
        if not anchor:
            raise Abort(f"no tile called {opts['after']!r}. Tiles: {names(services)}")
    elif opts["group"]:
        grp = next((e for e in groups if e[2].lower() == opts["group"].lower()), None)
        if not grp:
            raise Abort(f"no group called {opts['group']!r}. Groups: {names(groups)}")
    elif mine:
        grp = group_entry(entries, mine)
    else:
        near = next((e for key in HP_ANCHORS for e in services if key in e[2].lower()), None)
        grp = group_entry(entries, near) if near else next((e for key in HP_GROUPS for e in groups if key in e[2].lower()), None)
        if not grp:
            raise Abort("couldn't pick a group by myself. Run it again with --group and one of: " + names(groups))
    if anchor:
        at = block_end(lines, anchor[0], anchor[1]) + 1
        s_ind, p_ind = anchor[1], prop_indent(lines, anchor[0], anchor[1])
        where = f"after {anchor[2]!r} in {group_of(entries, anchor)!r}"
    else:
        at = block_end(lines, grp[0], grp[1]) + 1
        kids = [e for e in entries if grp[0] < e[0] < at and group_entry(entries, e) == grp and e[2] != HP_TILE]
        first = next((e for e in kids if e[3] == "service"), None) or (mine if mine and group_entry(entries, mine) == grp else None)
        s_ind = first[1] if first else kids[0][1] if kids else grp[1] + 4
        p_ind = prop_indent(lines, first[0], first[1]) if first else s_ind + 4
        where = f"last in {grp[2]!r}, so it gets the whole row"
    if mine:
        k_end = block_end(lines, mine[0], mine[1])
        if not anchor and at == k_end + 1:
            where = f"already last in {grp[2]!r}, updating it in place"
        else:
            where = ("moving it " + where.replace("last in", "to the end of") if not anchor else "moving it " + where)
    say(f"   {where}")

    say(f"== 3/5 can Homepage reach Kit on port {port}?")
    mode = (info.get("HostConfig") or {}).get("NetworkMode", "")
    nets = (info.get("NetworkSettings") or {}).get("Networks") or {}
    if mode == "host":
        cands = ["127.0.0.1"]
        say("   Homepage shares the Pi's network, so 127.0.0.1 works")
    else:
        if env.get("KIT_HOST", "127.0.0.1") not in ("0.0.0.0", "::"):
            ch["env"], ch["env_touched"] = set_env(ch["env_path"], "KIT_HOST", "0.0.0.0"), True
            restart_kit(port)
            say("   Kit now also listens off-loopback, where it only answers the read-only summary")
        cands = []
        rc, out, _ = _run(["tailscale", "ip", "-4"])
        if rc == 0 and out.split():
            cands.append(out.split()[0])
        cands += [n["Gateway"] for n in nets.values() if n.get("Gateway")]
        cands.append("host.docker.internal")
        cands = list(dict.fromkeys(cands))

    def first_ok():
        for h in cands:
            ok, why = hp_probe(f"http://{h}:{port}/api/summary")
            say(f"   {h}: {'OK' if ok else why}")
            if ok:
                return h
        return None

    host = first_ok()
    if not host and mode != "host" and ufw_active():
        for n in nets.values():
            if n.get("IPAddress") and n.get("IPPrefixLen"):
                cidr = str(ipaddress.ip_interface(f"{n['IPAddress']}/{n['IPPrefixLen']}").network)
                rc, out, err = _run(["ufw", "allow", "from", cidr, "to", "any", "port", str(port),
                                     "proto", "tcp", "comment", UFW_NOTE])
                if rc:
                    raise Abort(f"ufw refused the rule for {cidr}: {_last(err or out)}")
                if "existing" not in out.lower():
                    ch["ufw"].append(cidr)
                    say(f"   firewall: allowed Homepage's network {cidr} to port {port}, trying again")
        host = first_ok()
    if not host:
        raise Abort("Homepage can't reach Kit from inside its container (results above)")

    say("== 4/5 services.yaml, custom.css, custom.js")
    places = kit_places(port)
    block = tile_lines(s_ind, p_ind, host, port, public, places)
    if mine:
        k0, k1 = mine[0], block_end(lines, mine[0], mine[1])
    if mine and not anchor and at == k1 + 1:
        lines[k0:at] = block  # already last in its group: replace in place
    else:
        if mine and k0 >= at:  # the old one sits after the new spot: it moves down by the new block
            k0, k1 = k0 + len(block), k1 + len(block)
        lines[at:at] = block
        if mine:
            del lines[k0:k1 + 1]
    commit(lines, "Kit tile")
    for p, b, name, what in ((css, css_block(places), "custom.css", "a card per place across the row, with icon and status colour"),
                             (js, js_block(public, places), "custom.js", "colours each card, a click opens Kit on that place")):
        say(f"   {name}: {what}" + ("" if put_custom(ch, p, b, st) else ", already up to date"))

    say("== 5/5 check")
    group = find_group(hp_api(hp_port, "/api/services"), HP_TILE)
    if not group:
        raise Abort("Homepage doesn't list the Kit tile after the edit")
    for name in ("custom.css", "custom.js"):
        if MARK[0] not in hp_get(hp_port, f"/api/config/{name}"):
            raise Abort(f"Homepage doesn't serve the new {name}")
    data, last = None, None
    for _ in range(3):
        try:
            data = hp_api(hp_port, f"/api/services/proxy?group={quote(group)}&service={quote(HP_TILE)}&index=0")
            break
        except Abort as e:
            last = e
            time.sleep(2)
    if not isinstance(data, dict) or ("tile" not in data and "low" not in data):
        raise Abort(f"the tile can't load Kit's data through Homepage: {last or data}")
    try:
        hp_api(hp_port, "/api/revalidate")
    except Abort:
        pass
    ch.update(files=[], ufw=[], env_touched=False)  # keep everything
    say(f"   Homepage loads it: {data.get('low', 0)} low, {data.get('items', 0)} items")
    boxes = data.get("boxes") or {}
    for pid, name, _ in places:
        say(f"     {name}: {boxes.get(pid, '?')}")
    say(f"\n== done\nKit tile last in {group!r}, across the whole row, reading http://{host}:{port}/api/summary."
        f"\nRefresh Homepage. Undo any time: sudo kit.py homepage --remove")
    return 0


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "serve"
    if cmd == "homepage":
        return homepage(argv)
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
