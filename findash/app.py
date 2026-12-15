import os, json, sqlite3, time, io, csv, logging, urllib.request, urllib.parse, datetime as dt
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse, JSONResponse, FileResponse
from pydantic import BaseModel

app = FastAPI()
DB = os.environ.get("DB_PATH", "/data/findash.db")
FRED_KEY = os.environ.get("FRED_API_KEY", "")
UA = {"User-Agent": "Mozilla/5.0"}
_cache = {}
log = logging.getLogger("uvicorn.error")
_warned = {}

def warn(where, e):
    """A log line when a source starts failing or fails differently, not one per poll."""
    if _warned.get(where) != repr(e):
        _warned[where] = repr(e); log.warning("%s: %r", where, e)

def db():
    return sqlite3.connect(DB)

with db() as _c:
    _c.execute("CREATE TABLE IF NOT EXISTS watchlist (symbol TEXT PRIMARY KEY, label TEXT)")
    _c.execute("CREATE TABLE IF NOT EXISTS prefs (key TEXT PRIMARY KEY, value TEXT)")
    _c.execute("CREATE TABLE IF NOT EXISTS holidays (exchange TEXT, date TEXT, name TEXT, source TEXT, PRIMARY KEY(exchange,date))")
_c.close()

def get_order(kind, default):
    c = db(); r = c.execute("SELECT value FROM prefs WHERE key=?", (kind,)).fetchone(); c.close()
    if not r: return default
    saved = json.loads(r[0])
    return [s for s in saved if s in default] + [s for s in default if s not in saved]

def fetch_raw(url, ttl=300):
    now = time.time()
    k = "raw:" + url
    if k in _cache and now - _cache[k][0] < ttl: return _cache[k][1]
    req = urllib.request.Request(url, headers=UA)
    data = urllib.request.urlopen(req, timeout=12).read()
    _cache[k] = (now, data); return data

def fetch(url, ttl=300):
    return json.loads(fetch_raw(url, ttl))

RANGES = {"1d":("1d","5m"),"1w":("5d","30m"),"1m":("1mo","1d"),"1y":("1y","1d"),"5y":("5y","1wk"),"max":("max","1mo")}

def chart_url(sym, rng, f=None, t=None):
    q = urllib.parse.quote(sym)
    if rng not in RANGES and not (rng == "custom" and f and t):
        raise HTTPException(400, "unknown range, or custom without both dates")
    if rng == "custom":
        p1 = int(dt.datetime.fromisoformat(f).timestamp()); p2 = int(dt.datetime.fromisoformat(t).timestamp()) + 86400
        return f"https://query1.finance.yahoo.com/v8/finance/chart/{q}?period1={p1}&period2={p2}&interval=1d"
    r, i = RANGES[rng]
    return f"https://query1.finance.yahoo.com/v8/finance/chart/{q}?range={r}&interval={i}"

def series(sym, rng, f=None, t=None):
    d = fetch(chart_url(sym, rng, f, t))["chart"]["result"][0]
    ts = d.get("timestamp", []); cl = d["indicators"]["quote"][0].get("close", [])
    pts = [(a, b) for a, b in zip(ts, cl) if b is not None]
    return d.get("meta", {}), pts

def beta(sym):
    try:
        _, a = series(sym, "1y"); _, b = series("^GSPC", "1y")
        da = {p[0]//86400: p[1] for p in a}; dbm = {p[0]//86400: p[1] for p in b}
        ks = sorted(set(da) & set(dbm))
        ra = [(da[ks[i]]-da[ks[i-1]])/da[ks[i-1]] for i in range(1, len(ks))]
        rb = [(dbm[ks[i]]-dbm[ks[i-1]])/dbm[ks[i-1]] for i in range(1, len(ks))]
        n = len(ra); ma, mb = sum(ra)/n, sum(rb)/n
        cov = sum((ra[i]-ma)*(rb[i]-mb) for i in range(n))/n
        var = sum((x-mb)**2 for x in rb)/n
        return round(cov/var, 2) if var else None
    except Exception as e:
        warn("beta " + sym, e); return None

def quote(sym, spark=False):
    try:
        m, _ = series(sym, "1d")  # the day's move in both views: a longer chart's "previous close" is older
        px, prev = m.get("regularMarketPrice"), m.get("chartPreviousClose") or m.get("previousClose")
        chg = (px-prev)/prev*100 if px and prev else None
        q = {"symbol": sym, "name": m.get("shortName", sym), "price": px, "chg": round(chg,2) if chg is not None else None}
        if spark: q["spark"] = [p[1] for p in series(sym, "1w")[1]][-60:]
        return q
    except Exception as e:
        warn("quote " + sym, e)
        return {"symbol": sym, "name": sym, "price": None, "chg": None}

def _moves(obs):
    obs = sorted(obs, reverse=True)
    cur, asof = obs[0][1], obs[0][0]
    prev, changed = None, asof
    for d, v in obs[1:]:
        if abs(v - cur) > 1e-9:
            prev = v; break
        changed = d
    bp = round((cur - prev) * 100) if prev is not None else 0
    return {"rate": cur, "prev": prev, "changed": changed, "bp": bp, "asof": asof}

def boe_latest():
    try:
        raw = fetch_raw("https://www.bankofengland.co.uk/boeapps/iadb/fromshowcolumns.asp?csv.x=yes&Datefrom=01/Jan/2015&Dateto=now&SeriesCodes=IUDBEDR&CSVF=TN&UsingCodes=Y&VPD=Y&VFD=N", ttl=3600)
        rows = [r for r in csv.reader(io.StringIO(raw.decode("utf-8", "ignore"))) if len(r) >= 2]
        obs = []
        for r in rows[1:]:
            try: obs.append((dt.datetime.strptime(r[0].strip(), "%d %b %Y").date().isoformat(), float(r[1])))
            except Exception: continue
        return _moves(obs) if obs else None
    except Exception as e:
        warn("Bank of England", e); return None

def fred_latest(sid):
    if not FRED_KEY:
        warn("FRED", "FRED_API_KEY is not set"); return None
    try:
        d = fetch(f"https://api.stlouisfed.org/fred/series/observations?series_id={sid}&api_key={FRED_KEY}&file_type=json&sort_order=desc&limit=1000", ttl=3600)
        return _moves([(o["date"], float(o["value"])) for o in d["observations"] if o["value"] != "."])
    except Exception as e:
        warn("FRED " + sid, e); return None

# Bank of Japan policy rate from the BIS central bank policy rate dataset (WS_CBPOL, daily).
# FRED has no BoJ policy rate, only the monthly call rate, which is the fallback.
BIS_ERR = {}

def _bis_parse(raw):
    obs = []
    txt = raw.lstrip()
    if txt.startswith("<"):
        for el in ET.fromstring(txt).iter():
            a = el.attrib
            if "TIME_PERIOD" in a and "OBS_VALUE" in a:
                try: obs.append((a["TIME_PERIOD"][:10], float(a["OBS_VALUE"])))
                except ValueError: pass
        return obs
    for r in csv.DictReader(io.StringIO(txt)):
        r = {(k or "").strip().upper(): (v or "").strip() for k, v in r.items()}
        tp, v = r.get("TIME_PERIOD", ""), r.get("OBS_VALUE", "")
        if tp and v and v.lower() != "nan":
            try: obs.append((tp[:10], float(v)))
            except ValueError: pass
    return obs

def bis_latest(area):
    k = "bis:" + area; now = time.time()
    if k in _cache and now < _cache[k][0]: return _cache[k][1]
    res = None
    try:
        start = (dt.date.today() - dt.timedelta(days=1500)).isoformat()
        url = f"https://stats.bis.org/api/v1/data/WS_CBPOL/D.{area}/all?startPeriod={start}&detail=dataonly"
        req = urllib.request.Request(url, headers={**UA, "Accept": "application/vnd.sdmx.data+csv;version=1.0.0"})
        obs = _bis_parse(urllib.request.urlopen(req, timeout=15).read().decode("utf-8", "ignore"))
        if obs:
            res = _moves(obs); res["source"] = "BIS"; BIS_ERR.pop(area, None)
        else:
            BIS_ERR[area] = "no observations"
    except Exception as e:
        warn("BIS " + area, e); BIS_ERR[area] = str(e)[:120]
    _cache[k] = (now + (21600 if res else 900), res)
    return res

def _tag(d, **kw):
    if not d: return None
    d = dict(d); d.update(kw); return d

def bank_latest(k, v, today):
    """Latest rate for one bank, plus its announced decision while that is still pending."""
    if k == "BOE":
        latest = _tag(boe_latest(), source="Bank of England")
    elif k == "BOJ":
        latest = bis_latest("JP") or _tag(fred_latest(v["series"]), source="FRED", kind="market",
                                           note="BIS: " + BIS_ERR.get("JP", "unavailable"))
    else:
        latest = _tag(fred_latest(v["series"]), source="FRED")
    ann = ANNOUNCED.get(k)
    if ann:
        # Hide it once the feed shows the new rate, shows any change on or after the effective
        # date (a later move), or two weeks after the effective date whatever the feed says.
        eff = dt.date.fromisoformat(ann["effective"])
        caught_up = latest is not None and (abs(latest["rate"] - ann["to"]) < 1e-9
                                            or (latest.get("changed") or "") >= ann["effective"])
        if caught_up or today > eff + dt.timedelta(days=14):
            ann = None
    return latest, ann

# Announced decisions not yet in force / not yet in FRED — shown until the live feed matches, then auto-hidden.
ANNOUNCED = {
 "ECB": {"date": "2026-06-11", "to": 2.25, "bp": 25, "effective": "2026-06-17"},
}

MEETINGS = {
 "FED":{"series":"DFEDTARU","label":"Federal Reserve (FOMC)","dates":["2026-01-28","2026-03-18","2026-04-29","2026-06-17","2026-07-29","2026-09-16","2026-10-28","2026-12-09"]},
 "ECB":{"series":"ECBDFR","label":"European Central Bank","dates":["2026-02-05","2026-03-19","2026-04-30","2026-06-11","2026-07-23","2026-09-10","2026-10-29","2026-12-17"]},
 "BOE":{"label":"Bank of England (MPC)","dates":["2026-02-05","2026-03-19","2026-04-30","2026-06-18","2026-07-30","2026-09-17","2026-11-05","2026-12-17"]},
 "BOJ":{"series":"IRSTCI01JPM156N","label":"Bank of Japan (MPM)","dates":["2026-01-23","2026-03-19","2026-04-28","2026-06-16","2026-07-31","2026-09-18","2026-10-30","2026-12-18"]},
}

def meetings():
    """MEETINGS with the dates from cb-meetings.json beside the database, when that file is there:
    {"banks": {"FED": {"dates": [...]}}}. Read on every request, so a rewritten file shows without a restart."""
    out = {k: dict(v) for k, v in MEETINGS.items()}
    try:
        with open(os.path.join(os.path.dirname(DB), "cb-meetings.json")) as f:
            banks = json.load(f).get("banks") or {}
    except (OSError, ValueError):  # none, or caught halfway through being rewritten: the built-in dates
        return out
    for k, v in banks.items():
        if v.get("dates"):
            out[k] = {"series": v.get("series", ""), "label": v.get("label", k), **out.get(k, {}), "dates": v["dates"]}
    return out

REGIONS = {
 "US":       ["^GSPC","^DJI","^IXIC","^RUT","^VIX"],
 "Europe":   ["^STOXX50E","^FTSE","^GDAXI","^FCHI","FTSEMIB.MI","^IBEX"],
 "Asia":     ["^N225","^HSI","000001.SS","^KS11","^BSESN"],
 "FX":       ["EURUSD=X","GBPUSD=X","USDJPY=X","EURGBP=X","GBPEUR=X"],
 "Crypto":   ["BTC-USD","ETH-USD","SOL-USD"],
}
NEWS_ANCHORS = {"US":["^GSPC","^DJI","^IXIC","^VIX"],"Europe":["^STOXX50E","^FTSE","^GDAXI","FTSEMIB.MI"],"Asia":["^N225","^HSI","000001.SS"],"FX":["EURUSD=X","GBPUSD=X"],"Crypto":["BTC-USD","ETH-USD"]}

from zoneinfo import ZoneInfo

EXCHANGES = {
 "NYSE":  {"tz":"America/New_York","open":"09:30","close":"16:00","lunch":None},
 "LSE":   {"tz":"Europe/London","open":"08:00","close":"16:30","lunch":None},
 "XETRA": {"tz":"Europe/Berlin","open":"09:00","close":"17:30","lunch":None},
 "BORSA ITALIANA":{"tz":"Europe/Rome","open":"09:00","close":"17:30","lunch":None},
 "TOKYO": {"tz":"Asia/Tokyo","open":"09:00","close":"15:30","lunch":("11:30","12:30")},
 "HKEX":  {"tz":"Asia/Hong_Kong","open":"09:30","close":"16:00","lunch":("12:00","13:00")},
}
# Manual overrides/additions — always win over auto-fetched. A day listed here is closed all day.
HOLIDAYS_MANUAL = {
 "NYSE": {"2026-01-01":"New Year","2026-01-19":"MLK Day","2026-02-16":"Presidents Day","2026-04-03":"Good Friday","2026-05-25":"Memorial Day","2026-06-19":"Juneteenth","2026-07-03":"Independence Day (obs)","2026-09-07":"Labor Day","2026-11-26":"Thanksgiving","2026-12-25":"Christmas"},
 "LSE": {"2026-01-01":"New Year","2026-04-03":"Good Friday","2026-04-06":"Easter Monday","2026-05-04":"Early May Bank Holiday","2026-05-25":"Spring Bank Holiday","2026-08-31":"Summer Bank Holiday","2026-12-25":"Christmas","2026-12-28":"Boxing Day (obs)"},
 "XETRA": {"2026-01-01":"New Year","2026-04-03":"Good Friday","2026-04-06":"Easter Monday","2026-05-01":"Labour Day","2026-12-24":"Christmas Eve","2026-12-25":"Christmas","2026-12-31":"New Year's Eve"},
 "BORSA ITALIANA": {"2026-01-01":"Capodanno","2026-04-03":"Venerdì Santo","2026-04-06":"Lunedì dell'Angelo","2026-05-01":"Festa del Lavoro","2026-12-24":"Vigilia","2026-12-25":"Natale","2026-12-31":"San Silvestro"},
 "TOKYO": {"2026-01-01":"New Year","2026-01-02":"New Year","2026-01-12":"Coming of Age Day","2026-02-11":"Foundation Day","2026-02-23":"Emperor's Birthday","2026-03-20":"Vernal Equinox","2026-04-29":"Showa Day","2026-05-04":"Greenery Day","2026-05-05":"Children's Day","2026-05-06":"Holiday (obs)","2026-07-20":"Marine Day","2026-08-11":"Mountain Day","2026-09-21":"Respect for Aged","2026-09-22":"Holiday","2026-10-12":"Sports Day","2026-11-03":"Culture Day","2026-11-23":"Labour Thanksgiving","2026-12-31":"Year End"},
 "HKEX": {"2026-01-01":"New Year","2026-02-17":"Lunar New Year","2026-02-18":"Lunar New Year","2026-02-19":"Lunar New Year","2026-04-03":"Good Friday","2026-04-06":"Easter Monday","2026-04-07":"Ching Ming (obs)","2026-05-01":"Labour Day","2026-05-25":"Buddha's Birthday","2026-07-01":"HKSAR Day","2026-10-01":"National Day","2026-12-25":"Christmas"},
}

# auto-fetch: Nager.Date free public-holiday API, filtered per exchange by local name: the feed's English
# names change (the US "Labor Day" became "Labour Day", and the NYSE lost it)
NAGER = {
 "NYSE":  ("US", ["New Year's Day","Martin Luther King, Jr. Day","Washington's Birthday","Memorial Day","Juneteenth National Independence Day","Independence Day","Labor Day","Thanksgiving Day","Christmas Day"]),
 "LSE":   ("GB", None),
 "XETRA": ("DE", ["Neujahr","Karfreitag","Ostermontag","Tag der Arbeit","Erster Weihnachtstag","Zweiter Weihnachtstag"]),
 "BORSA ITALIANA": ("IT", ["Capodanno","Lunedì dell'Angelo","Festa del Lavoro","Ferragosto o Assunzione","Natale","Santo Stefano"]),
 "TOKYO": ("JP", None),
 "HKEX":  ("HK", None),
}

def japan_also_off(days):
    """Days off by law that the feed leaves out: the next free day after a holiday on a Sunday, and a day between two."""
    one = dt.timedelta(days=1)
    days = {dt.date.fromisoformat(d) for d in days}
    also = {d + one for d in days if d + 2 * one in days}
    for d in days:
        if d.weekday() == 6:
            d += one
            while d in days: d += one
            also.add(d)
    return sorted(d.isoformat() for d in also - days)

def refresh_holidays(year):
    feeds = {}
    now = time.time()
    for ex,(cc,_) in NAGER.items():
        if cc not in feeds:
            url = f"https://date.nager.at/api/v3/PublicHolidays/{year}/{cc}"
            if now - _cache.get("failed:" + url, 0) < 900: continue  # it failed a moment ago: not on every poll
            try: feeds[cc] = fetch(url, ttl=86400)
            except Exception as e:
                warn("holidays " + cc, e); _cache["failed:" + url] = now
    # New York and Milan close on Good Friday too, but it is no public holiday there: taken from the British feed
    gf = next((h["date"] for h in feeds.get("GB", []) if h.get("localName") == "Good Friday"), None)
    if "GB" in feeds and not gf: warn("holidays GB", "not in the feed: Good Friday")
    c = db()
    for ex,(cc,allow) in NAGER.items():
        if cc not in feeds: continue  # no rows at all for it, so holidays_for() asks again
        gone = set(allow or ()) - {h.get("localName") for h in feeds[cc]}
        if gone: warn("holidays " + ex, "not in the feed: " + ", ".join(sorted(gone)))
        for h in feeds[cc]:
            nm = h.get("name",""); d = h.get("date","")
            if not d.startswith(str(year)): continue  # a Saturday 1 January comes as 31 December; the NYSE trades then
            if cc == "GB":
                cs = h.get("counties")
                if cs and not any("ENG" in x for x in cs): continue
            if allow and h.get("localName") not in allow: continue
            c.execute("INSERT OR IGNORE INTO holidays VALUES (?,?,?,?)", (ex, d, nm, "nager"))
        if gf and ex in ("NYSE","BORSA ITALIANA","XETRA"):
            c.execute("INSERT OR IGNORE INTO holidays VALUES (?,?,?,?)", (ex, gf, "Good Friday", "nager"))
        if ex == "TOKYO":
            for d,n in [(f"{year}-12-31","Year End"),(f"{year}-01-02","New Year"),(f"{year}-01-03","New Year")] + [
                    (d, "Holiday (obs)") for d in japan_also_off(h["date"] for h in feeds[cc])]:
                c.execute("INSERT OR IGNORE INTO holidays VALUES (?,?,?,?)", (ex, d, n, "rule"))
        if ex == "XETRA":  # Borsa Italiana trades half a day on both from 2027
            for d,n in ((f"{year}-12-24","Christmas Eve"),(f"{year}-12-31","New Year's Eve")):
                c.execute("INSERT OR IGNORE INTO holidays VALUES (?,?,?,?)", (ex, d, n, "rule"))
    # manual overrides win
    for ex, mp in HOLIDAYS_MANUAL.items():
        for d,n in mp.items():
            if d.startswith(str(year)):
                c.execute("INSERT OR REPLACE INTO holidays VALUES (?,?,?,?)", (ex, d, n, "manual"))
    c.commit(); c.close()

def holidays_for(ex):
    y = dt.date.today().year
    count = "SELECT COUNT(*) FROM holidays WHERE exchange=? AND date LIKE ?"
    c = db()
    have = c.execute(count, (ex, f"{y}-%")).fetchone()[0]
    nxt = c.execute(count, (ex, f"{y+1}-%")).fetchone()[0]
    c.close()
    if have == 0: refresh_holidays(y)
    if nxt == 0 and dt.date.today().month >= 10:
        try: refresh_holidays(y+1)
        except Exception: pass
    c = db()
    rows = dict(c.execute("SELECT date,name FROM holidays WHERE exchange=?", (ex,)).fetchall())
    c.close(); return rows

@app.get("/api/markets")
def markets():
    out = []
    for name, ex in EXCHANGES.items():
        tz = ZoneInfo(ex["tz"]); now = dt.datetime.now(tz)
        today = now.date().isoformat()
        H = holidays_for(name)
        hol = H.get(today)
        weekend = now.weekday() >= 5
        o = dt.datetime.combine(now.date(), dt.time.fromisoformat(ex["open"]), tz)
        c = dt.datetime.combine(now.date(), dt.time.fromisoformat(ex["close"]), tz)
        is_open = (not weekend) and (not hol) and o <= now < c
        if is_open and ex["lunch"]:
            l1 = dt.datetime.combine(now.date(), dt.time.fromisoformat(ex["lunch"][0]), tz)
            l2 = dt.datetime.combine(now.date(), dt.time.fromisoformat(ex["lunch"][1]), tz)
            if l1 <= now < l2: is_open = False; hol = "Lunch break"
        out.append({"name":name,"open":is_open,"local":now.strftime("%H:%M"),
                    "hours":ex["open"]+"–"+ex["close"]+(f" (lunch {ex['lunch'][0]}–{ex['lunch'][1]})" if ex["lunch"] else ""),
                    "tz":ex["tz"],"reason":hol or ("Weekend" if weekend else None),
                    "holidays":[f"{d}: {n}" for d,n in sorted(H.items()) if d >= today][:6]})
    return {"markets": out}

@app.get("/api/summary")
def summary(region: str = "US", spark: int = 0):
    today = dt.date.today(); banks = []
    for k,v in meetings().items():
        nxt = next((d for d in v["dates"] if dt.date.fromisoformat(d) >= today), None)
        latest, ann = bank_latest(k, v, today)
        banks.append({"bank":k,"label":v["label"],"next":nxt,"days":(dt.date.fromisoformat(nxt)-today).days if nxt else None,"latest":latest,"announced":ann})
    c = db(); wl = [r[0] for r in c.execute("SELECT symbol FROM watchlist").fetchall()]; c.close()
    syms = REGIONS.get(region, REGIONS["US"])
    idx = get_order("indices:"+region, syms); wl = get_order("watchlist", wl)
    sp = bool(spark)
    return {"banks":banks,"regions":list(REGIONS.keys()),
            "indices":[quote(s, sp) for s in idx],"watchlist":[quote(s, sp) for s in wl]}

@app.get("/api/news")
def news(region: str = "US"):
    items = []
    for sym in NEWS_ANCHORS.get(region, ["^GSPC"]):
        try:
            xml = fetch_raw(f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={urllib.parse.quote(sym)}&region=US&lang=en-US", ttl=900)
            root = ET.fromstring(xml)
            for it in root.iter("item"):
                t = it.findtext("title"); l = it.findtext("link"); p = it.findtext("pubDate") or ""
                if t and l: items.append({"title": t, "link": l, "pub": p, "sym": sym})
        except Exception as e:
            warn("news " + sym, e)
    merged = {}
    for i in items:
        if i["title"] in merged: merged[i["title"]]["syms"].append(i["sym"])
        else: merged[i["title"]] = {"title": i["title"], "link": i["link"], "pub": i["pub"], "syms": [i["sym"]]}
    def when(i):
        try: return parsedate_to_datetime(i["pub"]).timestamp()
        except (TypeError, ValueError): return 0
    return {"items": sorted(merged.values(), key=when, reverse=True)[:10]}

@app.get("/api/chart/{sym}")
def chart(sym: str, range: str = "1y", date_from: str = None, date_to: str = None):
    m, pts = series(sym, range, date_from, date_to)
    return {"name": m.get("shortName", sym),
            "high52": m.get("fiftyTwoWeekHigh"), "low52": m.get("fiftyTwoWeekLow"),
            "beta": beta(sym) if sym != "^GSPC" else 1.0,
            "t": [p[0] for p in pts], "c": [p[1] for p in pts]}

@app.get("/api/export/{sym}")
def export(sym: str, range: str = "1y", date_from: str = None, date_to: str = None):
    from openpyxl import Workbook
    _, pts = series(sym, range, date_from, date_to)
    wb = Workbook(); ws = wb.active; ws.title = sym.replace("^","")[:30]
    ws.append(["Date","Close"])
    for ts, c in pts: ws.append([dt.datetime.utcfromtimestamp(ts).strftime("%Y-%m-%d %H:%M"), c])
    buf = io.BytesIO(); wb.save(buf); buf.seek(0)
    fn = f"{sym.replace('^','')}_{range}.xlsx"
    return StreamingResponse(buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             headers={"Content-Disposition": f'attachment; filename="{fn}"'})

class Order(BaseModel):
    items: list[str]

@app.post("/api/order/{kind}")
def set_order(kind: str, o: Order):
    c = db(); c.execute("INSERT OR REPLACE INTO prefs VALUES (?,?)", (kind, json.dumps(o.items))); c.commit(); c.close()
    return {"ok": True}

@app.post("/api/watchlist/{sym}")
def add(sym: str):
    sym = sym.upper().strip()
    try:
        m, pts = series(sym, "1d")
        if m.get("regularMarketPrice") is None and not pts: raise ValueError
    except Exception:
        return JSONResponse({"ok": False, "error": f"unknown ticker: {sym}"}, status_code=404)
    c = db(); c.execute("INSERT OR IGNORE INTO watchlist VALUES (?,?)",(sym,sym)); c.commit(); c.close(); return {"ok":True}

@app.delete("/api/watchlist/{sym}")
def rm(sym: str):
    c = db(); c.execute("DELETE FROM watchlist WHERE symbol=?",(sym.upper(),)); c.commit(); c.close(); return {"ok":True}

HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#edf1f9">
<title>FinDash</title>
<link rel="icon" href="data:image/svg+xml;base64,PHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHZpZXdCb3g9IjAgMCAyNCAyNCI+PHJlY3Qgd2lkdGg9IjI0IiBoZWlnaHQ9IjI0IiByeD0iNiIgZmlsbD0iI2M0ZWVkMCIvPjxwYXRoIHRyYW5zZm9ybT0idHJhbnNsYXRlKDQgNCkgc2NhbGUoLjY2NjcpIiBmaWxsPSIjMTQ2YzJlIiBkPSJNNiwxNi41TDMsMTkuNDRWMTFINk0xMSwxNC42Nkw5LjQzLDEzLjMyTDgsMTQuNjRWN0gxMU0xNiwxM0wxMywxNlYzSDE2TTE4LjgxLDEyLjgxTDE3LDExSDIyVjE2TDIwLjIxLDE0LjIxTDEzLDIxLjM2TDkuNTMsMTguMzRMNS43NSwyMkgzTDkuNDcsMTUuNjZMMTMsMTguNjQiLz48L3N2Zz4g">
<script>try{if(localStorage.getItem("naspi-theme")==="dark")document.documentElement.classList.add("dark")}catch(e){}</script>
<script defer src="https://cdn.jsdelivr.net/npm/chart.js@4"></script>
<script defer src="https://cdn.jsdelivr.net/npm/chartjs-plugin-zoom@2"></script>
<style>
/* Day is the default; Night is html.dark. Green and red are kept for price moves. */
@font-face{font-family:"Roboto Flex";src:url("/font/roboto-flex.woff2") format("woff2");font-weight:100 1000;font-display:swap}
:root{
  --bg:#edf1f9;--c:#fff;--c-high:#e9eef6;--c-highest:#dde3ee;
  --on:#1b1b21;--on-var:#464855;
  --primary:#4355b9;--on-primary:#fff;--primary-c:#dee0ff;--on-primary-c:#00105c;
  --err:#ba1a1a;--warn-c:#ffdea8;--on-warn-c:#271900;
  --up:#146c2e;--up-c:#c4eed0;--dn:#ba1a1a;--dn-c:#ffdad6;
  --tint-c:#c4eed0;--tint-on:#146c2e;
  --inv:#303036;--on-inv:#f2f0f4;--scrim:rgba(20,22,30,.38);
  --ease:cubic-bezier(.2,0,0,1);
  --font:"Roboto Flex",Roboto,"Segoe UI",system-ui,sans-serif;
  color-scheme:light;
}
html.dark{
  --bg:#121316;--c:#1c1d21;--c-high:#26282d;--c-highest:#313339;
  --on:#e3e3e6;--on-var:#b9bcc4;
  --primary:#c6ccd8;--on-primary:#1b1d22;--primary-c:#34373e;--on-primary-c:#eceef3;
  --err:#ffb4ab;--warn-c:#5c4300;--on-warn-c:#ffdea8;
  --up:#7fc99a;--up-c:#1f3527;--dn:#ffb4ab;--dn-c:#3f2120;
  --tint-c:#2a2c31;--tint-on:#c7c9cf;
  --inv:#e3e3e6;--on-inv:#1b1b21;--scrim:rgba(0,0,0,.55);
  color-scheme:dark;
}
*{box-sizing:border-box}
html{background:var(--bg);scrollbar-color:var(--c-highest) var(--bg)}
html,body{transition:background-color .3s var(--ease)}
body{margin:0;background:var(--bg);color:var(--on);font:400 15px/1.45 var(--font);-webkit-font-smoothing:antialiased}
body.modal{overflow:hidden}
::selection{background:var(--primary-c);color:var(--on-primary-c)}
svg{width:20px;height:20px;flex:none}
button,input{font:inherit;color:inherit}
:focus-visible{outline:2px solid var(--primary);outline-offset:2px}
.num{font-variant-numeric:tabular-nums}
main{max-width:1280px;margin:0 auto;padding:28px 24px 56px}

/* Header */
header.top{display:flex;align-items:center;gap:14px;margin-bottom:8px}
.app{flex:none;display:grid;place-items:center;width:48px;height:48px;border-radius:16px;background:var(--tint-c);color:var(--tint-on);transition:background-color .3s var(--ease)}
.app svg{width:28px;height:28px}
.hd{flex:1;min-width:0}
h1{margin:0;font-size:1.375rem;font-weight:500;line-height:1.25}
.sub{margin:2px 0 0;color:var(--on-var);font-size:.85rem}
#daynight{display:flex;flex:none;gap:2px;padding:4px;border-radius:999px;background:var(--c);transition:background-color .3s var(--ease)}
#daynight button{display:flex;align-items:center;gap:6px;height:36px;padding:0 14px 0 12px;border:0;border-radius:999px;background:transparent;color:var(--on-var);font-size:.85rem;font-weight:500;cursor:pointer;transition:background-color .2s var(--ease),color .2s var(--ease)}
#daynight button[aria-pressed="true"]{background:var(--primary-c);color:var(--on-primary-c)}
#daynight svg{width:18px;height:18px}

/* Sections */
.sec{margin-top:26px}
.sec>h2{margin:0 0 10px;font-size:inherit;font-weight:inherit}
.sec-h{display:inline-flex;align-items:center;gap:4px;height:36px;padding:0 8px 0 12px;margin-left:-12px;border:0;border-radius:999px;background:transparent;color:var(--primary);font-size:.95rem;font-weight:600;cursor:pointer}
.sec-h svg{transition:transform .2s var(--ease)}
.sec.closed .sec-h svg{transform:rotate(-90deg)}
.sec.closed .sec-body{display:none}
.empty{margin:0;padding:24px 20px;border-radius:24px;background:var(--c);color:var(--on-var);text-align:center;font-size:.9rem;list-style:none}

/* Central banks */
.banks{display:grid;grid-template-columns:repeat(auto-fit,minmax(172px,1fr));gap:12px}
.bank{display:flex;flex-direction:column;padding:18px 18px 16px;border-radius:24px;background:var(--c);transition:background-color .3s var(--ease)}
.bank-h{display:flex;align-items:baseline;flex-wrap:wrap;column-gap:8px}
.bank-n{font-size:.95rem;font-weight:500}
.bank-c{font-size:.75rem;color:var(--on-var)}
.rate{margin:10px 0 4px;font-size:2.25rem;line-height:1.1;font-weight:400;letter-spacing:-.01em}
.rate .pc{margin-left:2px;font-size:1.25rem;color:var(--on-var)}
.move{margin:0;font-size:.82rem;color:var(--on-var)}
.ann{margin:10px 0 0;padding:8px 12px;border-radius:12px;background:var(--primary-c);color:var(--on-primary-c);font-size:.8rem;font-weight:500}
.next{display:flex;align-items:center;flex-wrap:wrap;gap:6px 8px;margin-top:12px}
.chip{display:inline-flex;align-items:center;gap:6px;height:30px;padding:0 12px;border-radius:999px;font-size:.8rem;font-weight:500;white-space:nowrap}
.chip.wait{background:var(--c-high);color:var(--on-var)}
.chip.soon{background:var(--warn-c);color:var(--on-warn-c)}
.chip.now{background:var(--primary-c);color:var(--on-primary-c)}
.nd{font-size:.8rem;color:var(--on-var)}
.src{margin:auto 0 0;padding-top:12px;font-size:.72rem;color:var(--on-var)}

/* Exchanges */
.exch{display:flex;flex-wrap:wrap;gap:8px}
.ex{display:inline-flex;align-items:center;gap:8px;height:40px;padding:0 14px 0 12px;border:0;border-radius:999px;background:var(--c);color:var(--on);font-size:.85rem;font-weight:500;cursor:pointer;transition:background-color .2s var(--ease)}
.ex .dot{width:8px;height:8px;border-radius:50%;box-shadow:inset 0 0 0 1.5px var(--on-var)}
.ex .st{color:var(--on-var);font-weight:400}
.ex.open{background:var(--primary-c);color:var(--on-primary-c)}
.ex.open .dot{background:currentColor;box-shadow:none}
.ex.open .st{color:inherit}
.ex[aria-expanded="true"]{box-shadow:inset 0 0 0 2px var(--primary)}
.exinfo{margin-top:10px;padding:16px 18px;border-radius:24px;background:var(--c)}
.exinfo[hidden]{display:none}
.exi-h{display:flex;align-items:center;gap:8px}
.exi-h h3{flex:1;margin:0;font-size:1rem;font-weight:500}
.exinfo p{margin:6px 0 0;color:var(--on-var);font-size:.85rem}
.hol{display:grid;grid-template-columns:max-content 1fr;gap:4px 14px;margin:8px 0 0;padding:0;list-style:none;font-size:.85rem}
.hol li{display:contents}
.hol span{color:var(--on-var)}

/* Segmented controls */
.seg{display:inline-flex;gap:4px;padding:4px;border-radius:999px;background:var(--c);transition:background-color .3s var(--ease)}
.seg button{height:36px;padding:0 16px;border:0;border-radius:999px;background:transparent;color:var(--on-var);font-size:.85rem;font-weight:500;white-space:nowrap;cursor:pointer;transition:background-color .2s var(--ease),color .2s var(--ease)}
.seg button[aria-selected="true"]{background:var(--primary-c);color:var(--on-primary-c)}
.mk-bar{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px;margin-bottom:12px}

/* Market cards */
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px}
.q{position:relative;display:flex;flex-direction:column;padding:14px 16px 12px;border-radius:20px;background:var(--c);cursor:pointer;transition:background-color .2s var(--ease)}
.q-n{min-height:2.6em;font-size:.8rem;line-height:1.3;color:var(--on-var);display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;padding-right:16px}
.q-p{margin:4px 0 8px;font-size:1.35rem;font-weight:500}
.q .chg{align-self:flex-start}
.chg{display:inline-flex;align-items:center;height:24px;padding:0 9px;border-radius:999px;font-size:.78rem;font-weight:600;white-space:nowrap;font-variant-numeric:tabular-nums}
.chg.up{background:var(--up-c);color:var(--up)}
.chg.dn{background:var(--dn-c);color:var(--dn)}
.spark{display:block;width:100%;height:44px;margin-top:12px}
.spark.up{color:var(--up)}.spark.dn{color:var(--dn)}
.grip{position:absolute;top:12px;right:10px;color:var(--on-var);opacity:0;transition:opacity .15s var(--ease)}
.grip svg{width:18px;height:18px}
.dragging{opacity:.5}

/* Lists */
.list{display:flex;flex-direction:column;gap:3px;margin:0;padding:0;list-style:none}
.row{display:flex;align-items:center;gap:12px;min-height:60px;padding:10px 12px 10px 18px;border-radius:6px;background:var(--c);transition:background-color .2s var(--ease)}
.row:first-child{border-top-left-radius:24px;border-top-right-radius:24px}
.row:last-child{border-bottom-left-radius:24px;border-bottom-right-radius:24px}
.row.click{cursor:pointer}
.tx{flex:1;min-width:0;display:flex;flex-direction:column}
.t1{font-size:.95rem;font-weight:500;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.t2{margin-top:1px;font-size:.78rem;color:var(--on-var);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.row .q-p{margin:0;font-size:1rem}
.icon-btn{flex:none;display:grid;place-items:center;width:40px;height:40px;border:0;border-radius:999px;background:transparent;color:var(--on-var);cursor:pointer;transition:background-color .15s var(--ease),color .15s var(--ease)}

/* News */
.news .row{align-items:flex-start;padding:14px 16px 14px 18px}
.nt{color:var(--on);text-decoration:none;font-size:.95rem;font-weight:500;line-height:1.35}
.nmeta{display:flex;align-items:center;flex-wrap:wrap;gap:6px;margin-top:6px}
.when{margin-right:2px;font-size:.78rem;color:var(--on-var)}
.tick{height:26px;padding:0 10px;border:0;border-radius:8px;background:var(--c-high);color:var(--on-var);font-size:.75rem;font-weight:500;cursor:pointer}

/* Watchlist */
.bar{display:flex;align-items:center;gap:4px;max-width:520px;height:52px;padding:0 6px 0 16px;border-radius:999px;background:var(--c);transition:box-shadow .2s var(--ease),background-color .3s var(--ease)}
.bar:focus-within{box-shadow:inset 0 0 0 2px var(--primary)}
.bar>svg{color:var(--on-var)}
.bar input{flex:1;min-width:0;height:100%;padding:0 8px;border:0;outline:0;background:transparent;color:var(--on);font-size:.95rem}
.bar input::placeholder{color:var(--on-var);opacity:1}
.btn{display:inline-flex;align-items:center;gap:6px;height:40px;padding:0 18px 0 14px;border:0;border-radius:999px;background:var(--primary);color:var(--on-primary);font-size:.875rem;font-weight:500;cursor:pointer;transition:background-color .2s var(--ease)}
.btn:disabled{opacity:.6;cursor:default}
.btn svg{width:18px;height:18px}
.err{margin:8px 4px 0;color:var(--err);font-size:.85rem}
.err[hidden]{display:none}
#watch{margin-top:12px}

/* Chart dialog */
.scrim{position:fixed;inset:0;z-index:40;display:grid;place-items:center;padding:24px;background:var(--scrim)}
.scrim[hidden]{display:none}
.dialog{width:min(1100px,100%);max-height:100%;overflow:auto;padding:20px 24px 18px;border-radius:28px;background:var(--c)}
html.dark .dialog{background:var(--c-high)}
.dlg-h{display:flex;align-items:flex-start;gap:12px}
.dlg-h>div{flex:1;min-width:0}
.dlg-h h3{margin:0;font-size:1.375rem;font-weight:500}
.stats{display:flex;flex-wrap:wrap;gap:8px;margin:14px 0}
.stat{display:flex;flex-direction:column;padding:8px 14px;border-radius:16px;background:var(--c-high)}
html.dark .stat{background:var(--c-highest)}
.stat .k{font-size:.72rem;color:var(--on-var)}
.stat .v{font-size:1rem;font-weight:500}
.dlg-bar{display:flex;flex-wrap:wrap;align-items:center;gap:10px;margin-bottom:12px}
.dialog .seg{background:var(--c-high)}
html.dark .dialog .seg{background:var(--c-highest)}
.custom{display:flex;align-items:center;gap:6px}
.custom input{height:36px;padding:0 10px;border:0;border-radius:12px;background:var(--c-high);color:var(--on);font-size:.85rem}
html.dark .custom input{background:var(--c-highest)}
.acts{display:flex;gap:6px;margin-left:auto}
.tbtn{display:inline-flex;align-items:center;gap:6px;height:36px;padding:0 16px;border:0;border-radius:999px;background:var(--primary-c);color:var(--on-primary-c);font-size:.85rem;font-weight:500;cursor:pointer}
.tbtn.ghost{background:transparent;color:var(--primary)}
.cv-wrap{position:relative;height:min(56vh,520px)}
.cv-wrap.loading{opacity:.5}
.hint{margin:8px 0 0;font-size:.75rem;color:var(--on-var)}

/* Footer */
.foot{margin:36px 0 0;font-size:.75rem;line-height:1.55;color:var(--on-var)}
.foot.bad{color:var(--err)}

@media (hover:hover){
  #daynight button:hover,.seg button:hover,.tbtn.ghost:hover{background:var(--c-high)}
  html.dark .dialog .seg button:hover{background:var(--c-high)}
  .seg button[aria-selected="true"]:hover,#daynight button[aria-pressed="true"]:hover{background:var(--primary-c)}
  .sec-h:hover{background:var(--c)}
  .ex:hover{background:var(--c-high)}
  .ex.open:hover{background:color-mix(in srgb,var(--on-primary-c) 8%,var(--primary-c))}
  .q:hover,.row.click:hover{background:color-mix(in srgb,var(--primary) 6%,var(--c))}
  .q:hover .grip{opacity:.7}
  .nt:hover{text-decoration:underline}
  .tick:hover{background:var(--primary-c);color:var(--on-primary-c)}
  .icon-btn:hover{background:var(--c-high);color:var(--on)}
  .btn:hover{background:color-mix(in srgb,var(--on-primary) 10%,var(--primary))}
  .tbtn:hover{background:color-mix(in srgb,var(--on-primary-c) 8%,var(--primary-c))}
}
@media (max-width:640px){
  main{padding:20px 12px 40px}
  header.top{gap:12px}
  .lbl{display:none}
  #daynight button{padding:0 10px}
  .bank{padding:16px 14px 14px}
  .rate{font-size:1.85rem}
  .rate .pc{font-size:1.05rem}
  .q{padding:12px 14px 10px}
  .q-p{font-size:1.15rem}
  .row{padding:10px 10px 10px 16px}
  .scrim{padding:0;place-items:end stretch}
  .dialog{max-height:94vh;padding:18px 16px 16px;border-radius:28px 28px 0 0}
  .acts{margin-left:0}
  .cv-wrap{height:46vh}
}
@media (hover:none){.hint{display:none}}
@media (prefers-reduced-motion:reduce){*,*::before,*::after{transition:none!important}}
</style>
</head>
<body>
<main>
<header class="top">
  <span class="app" aria-hidden="true"><svg viewBox="0 0 24 24" fill="currentColor"><path d="M6,16.5L3,19.44V11H6M11,14.66L9.43,13.32L8,14.64V7H11M16,13L13,16V3H16M18.81,12.81L17,11H22V16L20.21,14.21L13,21.36L9.53,18.34L5.75,22H3L9.47,15.66L13,18.64"/></svg></span>
  <div class="hd">
    <h1>FinDash</h1>
    <p class="sub">Rates, markets and your watchlist</p>
  </div>
  <div id="daynight" role="group" aria-label="Day or night mode"><button type="button" aria-pressed="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M4.93 19.07l1.41-1.41M17.66 6.34l1.41-1.41"/></svg><span class="lbl">Day</span></button><button type="button" aria-pressed="false"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg><span class="lbl">Night</span></button></div>
</header>

<section class="sec" id="sec-banks">
  <h2><button type="button" class="sec-h" aria-controls="b-banks">Central banks<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M7.41,8.58L12,13.17L16.59,8.58L18,10L12,16L6,10L7.41,8.58Z"/></svg></button></h2>
  <div class="sec-body" id="b-banks"><div class="banks" id="banks"><p class="empty">Loading…</p></div></div>
</section>

<section class="sec" id="sec-mkts">
  <h2><button type="button" class="sec-h" aria-controls="b-mkts">Exchanges<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M7.41,8.58L12,13.17L16.59,8.58L18,10L12,16L6,10L7.41,8.58Z"/></svg></button></h2>
  <div class="sec-body" id="b-mkts"><div class="exch" id="mkts"></div><div class="exinfo" id="exinfo" hidden></div></div>
</section>

<section class="sec" id="sec-ind">
  <h2><button type="button" class="sec-h" aria-controls="b-ind">Markets<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M7.41,8.58L12,13.17L16.59,8.58L18,10L12,16L6,10L7.41,8.58Z"/></svg></button></h2>
  <div class="sec-body" id="b-ind">
    <div class="mk-bar">
      <div class="seg" id="regions" role="tablist" aria-label="Region"></div>
      <div class="seg" id="views" role="tablist" aria-label="Layout"><button type="button" role="tab" data-v="list">List</button><button type="button" role="tab" data-v="cards">Cards</button></div>
    </div>
    <div id="ind"></div>
  </div>
</section>

<section class="sec" id="sec-news">
  <h2><button type="button" class="sec-h" aria-controls="b-news">News<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M7.41,8.58L12,13.17L16.59,8.58L18,10L12,16L6,10L7.41,8.58Z"/></svg></button></h2>
  <div class="sec-body" id="b-news"><ul class="list news" id="news"></ul></div>
</section>

<section class="sec" id="sec-watch">
  <h2><button type="button" class="sec-h" aria-controls="b-watch">Watchlist<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M7.41,8.58L12,13.17L16.59,8.58L18,10L12,16L6,10L7.41,8.58Z"/></svg></button></h2>
  <div class="sec-body" id="b-watch">
    <form id="wl-add" class="bar" autocomplete="off">
      <svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M9.5,3A6.5,6.5 0 0,1 16,9.5C16,11.11 15.41,12.59 14.44,13.73L14.71,14H15.5L20.5,19L19,20.5L14,15.5V14.71L13.73,14.44C12.59,15.41 11.11,16 9.5,16A6.5,6.5 0 0,1 3,9.5A6.5,6.5 0 0,1 9.5,3M9.5,5C7,5 5,7 5,9.5C5,12 7,14 9.5,14C12,14 14,12 14,9.5C14,7 12,5 9.5,5Z"/></svg>
      <input id="sym" placeholder="Add a ticker, e.g. AAPL or ENI.MI" aria-label="Ticker to add" autocapitalize="characters" spellcheck="false" enterkeyhint="go" maxlength="20">
      <button class="btn" id="wl-go" type="submit"><svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M19,13H13V19H11V13H5V11H11V5H13V11H19V13Z"/></svg>Add</button>
    </form>
    <p class="err" id="err" role="alert" hidden></p>
    <ul class="list" id="watch"></ul>
  </div>
</section>

<p class="foot" id="foot"></p>
</main>

<div class="scrim" id="panel" hidden>
  <div class="dialog" role="dialog" aria-modal="true" aria-labelledby="ptitle">
    <div class="dlg-h">
      <div><h3 id="ptitle"></h3><p class="t2" id="psym"></p></div>
      <button type="button" class="icon-btn" id="pclose" aria-label="Close chart"><svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M19,6.41L17.59,5L12,10.59L6.41,5L5,6.41L10.59,12L5,17.59L6.41,19L12,13.41L17.59,19L19,17.59L13.41,12L19,6.41Z"/></svg></button>
    </div>
    <div class="stats" id="stats"></div>
    <div class="dlg-bar">
      <div class="seg" id="ranges" role="tablist" aria-label="Range"><button type="button" role="tab" data-r="max">Max</button><button type="button" role="tab" data-r="5y">5Y</button><button type="button" role="tab" data-r="1y">1Y</button><button type="button" role="tab" data-r="1m">1M</button><button type="button" role="tab" data-r="1w">1W</button><button type="button" role="tab" data-r="1d">1D</button></div>
      <div class="custom"><input type="date" id="df" aria-label="From"><input type="date" id="dt" aria-label="To"><button type="button" class="tbtn" id="go-custom">Show</button></div>
      <div class="acts"><button type="button" class="tbtn ghost" id="rz">Reset zoom</button><button type="button" class="tbtn" id="xp">Export to Excel</button></div>
    </div>
    <div class="cv-wrap" id="cv-wrap"><canvas id="cv"></canvas></div>
    <p class="hint">Drag across the chart or scroll to zoom. Shift and drag to pan.</p>
  </div>
</div>

<script>
(() => {
"use strict";
const root = document.documentElement;
const $ = (s) => document.querySelector(s);
const ENT = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ENT[c]);
const svg = (d) => '<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="' + d + '"/></svg>';
const I = {
  close: svg("M19,6.41L17.59,5L12,10.59L6.41,5L5,6.41L10.59,12L5,17.59L6.41,19L12,13.41L17.59,19L19,17.59L13.41,12L19,6.41Z"),
  grip: svg("M9,3H11V5H9V3M13,3H15V5H13V3M9,7H11V9H9V7M13,7H15V9H13V7M9,11H11V13H9V11M13,11H15V13H13V11M9,15H11V17H9V15M13,15H15V17H13V15M9,19H11V21H9V19M13,19H15V21H13V19Z")
};
const store = { get: (k, d) => { try { return localStorage.getItem(k) || d; } catch (e) { return d; } },
                set: (k, v) => { try { localStorage.setItem(k, v); } catch (e) {} } };
const cssv = (n) => getComputedStyle(root).getPropertyValue(n).trim();

/* Friendly names for the symbols the news feeds are keyed on */
const TICK = { "^GSPC": "S&P 500", "^DJI": "Dow", "^IXIC": "Nasdaq", "^VIX": "VIX", "^RUT": "Russell 2000",
  "^STOXX50E": "Euro Stoxx 50", "^FTSE": "FTSE 100", "^GDAXI": "DAX", "^FCHI": "CAC 40", "FTSEMIB.MI": "FTSE MIB", "^IBEX": "IBEX 35",
  "^N225": "Nikkei 225", "^HSI": "Hang Seng", "000001.SS": "Shanghai", "^KS11": "KOSPI", "^BSESN": "Sensex",
  "EURUSD=X": "EUR/USD", "GBPUSD=X": "GBP/USD", "USDJPY=X": "USD/JPY", "EURGBP=X": "EUR/GBP", "GBPEUR=X": "GBP/EUR",
  "BTC-USD": "Bitcoin", "ETH-USD": "Ether", "SOL-USD": "Solana" };
const EXN = { "BORSA ITALIANA": "Borsa Italiana", "TOKYO": "Tokyo", "XETRA": "Xetra" };

/* Dates and numbers */
const MON = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const MONTH = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"];
const WD = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
const pad = (n) => String(n).padStart(2, "0");
const iso = (s) => { const p = String(s).slice(0, 10).split("-").map(Number); return new Date(p[0], p[1] - 1, p[2]); };
const yr = (d) => (d.getFullYear() !== new Date().getFullYear() ? " " + d.getFullYear() : "");
const day = (s) => { if (!s) return ""; const d = iso(s); return d.getDate() + " " + MON[d.getMonth()] + yr(d); };
const wday = (s) => { const d = iso(s); return WD[d.getDay()] + " " + d.getDate() + " " + MON[d.getMonth()]; };
const month = (s) => { const d = iso(s); return MONTH[d.getMonth()] + yr(d); };
function when(d) {
  const now = new Date(), t = pad(d.getHours()) + ":" + pad(d.getMinutes());
  const n = Math.round((new Date(now.getFullYear(), now.getMonth(), now.getDate()) - new Date(d.getFullYear(), d.getMonth(), d.getDate())) / 864e5);
  if (n === 0) return t;
  if (n === 1) return "Yesterday " + t;
  return d.getDate() + " " + MON[d.getMonth()] + yr(d) + ", " + t;
}
const fmt = (p) => (p == null ? "–" : p.toLocaleString("en-GB", { minimumFractionDigits: 2, maximumFractionDigits: Math.abs(p) < 50 ? 4 : 2 }));
const chg = (c) => (c == null ? "" : '<span class="chg ' + (c >= 0 ? "up" : "dn") + '">' + (c >= 0 ? "+" : "−") + Math.abs(c).toFixed(2) + "%</span>");
function spark(a) {
  if (!a || a.length < 2) return "";
  const mn = Math.min(...a), mx = Math.max(...a), w = 160, h = 44, m = 3;
  const y = (v) => (mx === mn ? h / 2 : m + (1 - (v - mn) / (mx - mn)) * (h - 2 * m));
  const pts = a.map((v, i) => (i / (a.length - 1) * w).toFixed(1) + "," + y(v).toFixed(1));
  return '<svg class="spark ' + (a[a.length - 1] >= a[0] ? "up" : "dn") + '" viewBox="0 0 ' + w + " " + h + '" preserveAspectRatio="none" aria-hidden="true">' +
    '<path d="M0,' + h + " L" + pts.join(" L") + " L" + w + "," + h + ' Z" fill="currentColor" opacity=".12"/>' +
    '<polyline points="' + pts.join(" ") + '" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round" stroke-linecap="round" vector-effect="non-scaling-stroke"/></svg>';
}

/* Day / Night. Browsers keep settings per port, so this page has its own switch. */
const dn = document.querySelectorAll("#daynight button");
const night = () => root.classList.contains("dark");
function syncDN() {
  dn[0].setAttribute("aria-pressed", String(!night()));
  dn[1].setAttribute("aria-pressed", String(night()));
  $('meta[name="theme-color"]').setAttribute("content", cssv("--bg"));
}
function setNight(n) {
  root.classList.toggle("dark", n);
  store.set("naspi-theme", n ? "dark" : "light");
  syncDN();
  if (chartData) drawChart(chartData);
}
dn[0].onclick = () => setNight(false);
dn[1].onclick = () => setNight(true);
syncDN();

/* Collapsible sections; which ones are closed is kept in this browser */
let closed;
try { closed = new Set(JSON.parse(store.get("closedSecs", "[]"))); } catch (e) { closed = new Set(); }
document.querySelectorAll(".sec").forEach((s) => {
  const b = s.querySelector(".sec-h");
  const sync = () => b.setAttribute("aria-expanded", String(!s.classList.contains("closed")));
  if (closed.has(s.id)) s.classList.add("closed");
  sync();
  b.onclick = () => {
    s.classList.toggle("closed");
    if (s.classList.contains("closed")) closed.add(s.id); else closed.delete(s.id);
    store.set("closedSecs", JSON.stringify([...closed]));
    sync();
  };
});

/* Central banks */
function bankCard(b) {
  const r = b.latest, m = /^(.*?)\s*\(([^)]*)\)\s*$/.exec(b.label || "");
  const name = m ? m[1] : b.label, comm = m ? m[2] : "";
  let rate = '<div class="rate num">–</div>', move = "", src = '<p class="src">Rate unavailable right now</p>';
  if (r) {
    rate = '<div class="rate num">' + r.rate.toFixed(2) + '<span class="pc">%</span></div>';
    if (r.kind === "market") {
      move = '<p class="move">Overnight call rate, ' + esc(month(r.asof)) + " average</p>";
      src = '<p class="src" title="' + esc(r.note || "") + '">FRED, as the policy rate is unavailable</p>';
    } else {
      move = '<p class="move">' + (r.prev != null && r.bp ? (r.bp > 0 ? "Raised " : "Cut ") + Math.abs(r.bp) + "bp on " + esc(day(r.changed)) + ", from " + r.prev.toFixed(2) + "%" : "No change in the available history") + "</p>";
      src = '<p class="src">' + esc(r.source || "FRED") + ", as of " + esc(day(r.asof)) + "</p>";
    }
  }
  const a = b.announced;
  const ann = a ? '<p class="ann">Decided ' + (a.bp > 0 ? "+" : "−") + Math.abs(a.bp) + "bp to " + a.to.toFixed(2) + "%, takes effect " + esc(day(a.effective)) + "</p>" : "";
  let next = '<span class="chip wait">No date scheduled</span>';
  if (b.days != null) {
    const label = b.days === 0 ? "Decision today" : b.days === 1 ? "Decision tomorrow" : "Decision in " + b.days + " days";
    next = '<span class="chip ' + (b.days === 0 ? "now" : b.days <= 7 ? "soon" : "wait") + '">' + label + '</span><span class="nd">' + esc(wday(b.next)) + "</span>";
  }
  return '<article class="bank"><div class="bank-h"><span class="bank-n">' + esc(name) + "</span>" + (comm ? '<span class="bank-c">' + esc(comm) + "</span>" : "") + "</div>" +
    rate + move + ann + '<div class="next">' + next + "</div>" + src + "</article>";
}

/* Markets */
let region = store.get("region", "US"), view = store.get("view", "cards");
function renderRegions(list) {
  $("#regions").innerHTML = list.map((r) => '<button type="button" role="tab" data-r="' + esc(r) + '" aria-selected="' + (r === region) + '">' + esc(r) + "</button>").join("");
}
function renderViews() {
  document.querySelectorAll("#views button").forEach((b) => b.setAttribute("aria-selected", String(b.dataset.v === view)));
}
function renderIndices(qs) {
  const el = $("#ind");
  if (!qs.length) { el.innerHTML = '<p class="empty">No markets set up for this region.</p>'; return; }
  if (view === "cards") {
    el.innerHTML = '<div class="cards">' + qs.map((q) =>
      '<article class="q" draggable="true" tabindex="0" data-kind="indices" data-sym="' + esc(q.symbol) + '"><span class="grip" aria-hidden="true">' + I.grip + "</span>" +
      '<div class="q-n">' + esc(q.name) + '</div><div class="q-p num">' + fmt(q.price) + "</div>" + chg(q.chg) + spark(q.spark) + "</article>").join("") + "</div>";
  } else {
    el.innerHTML = '<ul class="list">' + qs.map((q) =>
      '<li class="row click" draggable="true" tabindex="0" data-kind="indices" data-sym="' + esc(q.symbol) + '"><span class="tx"><span class="t1">' + esc(q.name) + '</span><span class="t2">' + esc(q.symbol) + "</span></span>" +
      '<span class="q-p num">' + fmt(q.price) + "</span>" + chg(q.chg) + "</li>").join("") + "</ul>";
  }
}
function renderWatch(qs) {
  $("#watch").innerHTML = qs.length ? qs.map((q) => {
    const nm = String(q.name || q.symbol).split(" - ")[0];
    return '<li class="row click" draggable="true" tabindex="0" data-kind="watchlist" data-sym="' + esc(q.symbol) + '"><span class="tx"><span class="t1">' + esc(nm) + "</span>" + (nm !== q.symbol ? '<span class="t2">' + esc(q.symbol) + "</span>" : "") + "</span>" +
      '<span class="q-p num">' + fmt(q.price) + "</span>" + chg(q.chg) +
      '<button type="button" class="icon-btn" data-rm="' + esc(q.symbol) + '" aria-label="Remove ' + esc(q.symbol) + '" title="Remove">' + I.close + "</button></li>";
  }).join("") : '<li class="empty">Your watchlist is empty. Add a ticker above.</li>';
}

/* Drag to reorder (cards, market rows, watchlist rows); the order is saved on the server */
let dragEl = null;
function hookDnD() {
  document.querySelectorAll('[draggable="true"]').forEach((el) => {
    el.ondragstart = (e) => { dragEl = el; el.classList.add("dragging"); e.dataTransfer.effectAllowed = "move"; try { e.dataTransfer.setData("text/plain", el.dataset.sym); } catch (x) {} };
    el.ondragover = (e) => {
      e.preventDefault();
      if (!dragEl || dragEl === el || dragEl.dataset.kind !== el.dataset.kind) return;
      const r = el.getBoundingClientRect();
      const after = el.classList.contains("q") ? e.clientX - r.left > r.width / 2 : e.clientY - r.top > r.height / 2;
      el.parentNode.insertBefore(dragEl, after ? el.nextSibling : el);
    };
    el.ondragend = () => {
      if (!dragEl) return;
      dragEl.classList.remove("dragging");
      const kind = dragEl.dataset.kind;
      const items = [...document.querySelectorAll('[data-kind="' + kind + '"]')].map((x) => x.dataset.sym);
      dragEl = null;
      fetch("/api/order/" + encodeURIComponent(kind === "indices" ? "indices:" + region : kind),
        { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ items: items }) }).catch(() => {});
    };
  });
}

/* Footer: names the sources the cards are actually using */
let srcs = "", ok = true;
function setFoot() {
  const f = $("#foot");
  f.classList.toggle("bad", !ok);
  f.textContent = ok
    ? "Checked " + new Date().toLocaleTimeString("en-GB") + "; prices can be up to 5 minutes old. Sources: Yahoo Finance for quotes, charts and news; " + srcs + "; Nager.Date for exchange holidays. Refreshes every minute."
    : "Couldn't reach FinDash. It retries every minute.";
}
const SHORT = { FED: "the Fed", ECB: "the ECB", BOE: "Bank Rate", BOJ: "the BoJ" };
const SRCN = { "Bank of England": "the Bank of England", BIS: "the BIS" };
function sourceLine(banks) {
  const by = {};
  banks.forEach((b) => {
    if (!b.latest) return;
    const s = b.latest.kind === "market" ? "FRED's call rate" : SRCN[b.latest.source] || b.latest.source || "FRED";
    (by[s] = by[s] || []).push(SHORT[b.bank] || b.label.replace(/\s*\(.*\)$/, ""));
  });
  return Object.keys(by).map((s) => s + " for " + by[s].join(" and ")).join("; ") || "no rate source answered";
}

async function load() {
  let d;
  const asked = region;
  try { const r = await fetch("/api/summary?region=" + encodeURIComponent(region) + "&spark=" + (view === "cards" ? 1 : 0)); if (!r.ok) throw r.status; d = await r.json(); }
  catch (e) { ok = false; setFoot(); return; }
  if (asked !== region) return;
  ok = true;
  $("#banks").innerHTML = d.banks.length ? d.banks.map(bankCard).join("") : '<p class="empty">No central banks configured.</p>';
  srcs = sourceLine(d.banks);
  renderRegions(d.regions);
  if (!dragEl) { renderIndices(d.indices); renderWatch(d.watchlist); hookDnD(); }
  setFoot();
}

/* Exchanges */
let mkts = [], mktOpen = -1;
async function loadMkts() {
  try { mkts = (await (await fetch("/api/markets")).json()).markets || []; } catch (e) { return; }
  renderMkts();
}
function renderMkts() {
  $("#mkts").innerHTML = mkts.map((m, i) => '<button type="button" class="ex' + (m.open ? " open" : "") + '" data-ex="' + i + '" aria-expanded="' + (mktOpen === i) + '"><span class="dot"></span>' +
    esc(EXN[m.name] || m.name) + '<span class="st">' + esc(m.open ? "Open" : m.reason || "Closed") + "</span></button>").join("");
  const el = $("#exinfo"), m = mkts[mktOpen];
  if (!m) { el.hidden = true; return; }
  const city = String(m.tz || "").split("/").pop().replace(/_/g, " ");
  const hol = (m.holidays || []).map((h) => { const i = h.indexOf(": "); return "<li><span>" + esc(day(h.slice(0, i))) + "</span>" + esc(h.slice(i + 2)) + "</li>"; }).join("");
  el.innerHTML = '<div class="exi-h"><h3>' + esc(EXN[m.name] || m.name) + " is " + (m.open ? "open" : "closed") + (!m.open && m.reason ? " (" + esc(m.reason) + ")" : "") + "</h3>" +
    '<button type="button" class="icon-btn" id="exclose" aria-label="Close">' + I.close + "</button></div>" +
    "<p>Trading hours " + esc(m.hours) + ", " + esc(city) + " time. It's " + esc(m.local) + " there.</p>" +
    (hol ? '<p>Upcoming holidays</p><ul class="hol">' + hol + "</ul>" : "<p>No upcoming holidays listed.</p>");
  el.hidden = false;
}

/* News */
async function loadNews() {
  const el = $("#news");
  try {
    const d = await (await fetch("/api/news?region=" + encodeURIComponent(region))).json();
    const items = (d.items || []).map((i) => Object.assign({}, i, { t: Date.parse(i.pub) || 0 })).sort((a, b) => b.t - a.t);
    el.innerHTML = items.length ? items.map((i) => {
      const href = /^https?:\/\//i.test(i.link) ? i.link : "#";
      return '<li class="row"><div class="tx"><a class="nt" href="' + esc(href) + '" target="_blank" rel="noopener noreferrer">' + esc(i.title) + '</a><div class="nmeta">' +
        (i.t ? '<span class="when">' + esc(when(new Date(i.t))) + "</span>" : "") +
        i.syms.map((t) => '<button type="button" class="tick" data-tick="' + esc(t) + '" title="Open the ' + esc(TICK[t] || t) + ' chart">' + esc(TICK[t] || t) + "</button>").join("") + "</div></div></li>";
    }).join("") : '<li class="empty">No headlines for this region right now.</li>';
  } catch (e) { el.innerHTML = '<li class="empty">Headlines aren&#39;t loading. They retry every minute.</li>'; }
}

function setRegion(r) {
  region = r; store.set("region", r);
  document.querySelectorAll("#regions button").forEach((b) => b.setAttribute("aria-selected", String(b.dataset.r === r)));
  load(); loadNews();
}

/* Watchlist */
$("#wl-add").addEventListener("submit", async (e) => {
  e.preventDefault();
  const s = $("#sym").value.trim(), er = $("#err");
  er.hidden = true;
  if (!s) { $("#sym").focus(); return; }
  $("#wl-go").disabled = true;
  try {
    const r = await fetch("/api/watchlist/" + encodeURIComponent(s), { method: "POST" });
    if (!r.ok) {
      er.textContent = r.status === 404 ? "Yahoo Finance has no ticker called " + s.toUpperCase() + ". Milan listings end in .MI and London ones in .L." : "Couldn't add " + s.toUpperCase() + ". Try again.";
      er.hidden = false; return;
    }
    $("#sym").value = "";
    await load();
  } catch (x) { er.textContent = "Couldn't reach FinDash, so nothing was added."; er.hidden = false; }
  finally { $("#wl-go").disabled = false; }
});
async function removeSym(s) {
  try { await fetch("/api/watchlist/" + encodeURIComponent(s), { method: "DELETE" }); } catch (e) {}
  load();
}

/* Chart dialog */
let cur = { sym: null, range: "1y" }, ch = null, chartData = null, opener = null;
function setRanges() { document.querySelectorAll("#ranges button").forEach((b) => b.setAttribute("aria-selected", String(b.dataset.r === cur.range))); }
async function openChart(sym, range) {
  if (!sym) return;
  const rng = range || cur.range;
  if (rng === "custom" && (!$("#df").value || !$("#dt").value)) { $("#stats").innerHTML = '<p class="err">Pick a start and an end date first.</p>'; return; }
  if ($("#panel").hidden) opener = document.activeElement;
  cur.sym = sym; cur.range = rng;
  $("#panel").hidden = false; document.body.classList.add("modal");
  $("#ptitle").textContent = TICK[sym] || sym; $("#psym").textContent = sym;
  setRanges();
  let u = "/api/chart/" + encodeURIComponent(sym) + "?range=" + cur.range;
  if (rng === "custom") u += "&date_from=" + $("#df").value + "&date_to=" + $("#dt").value;
  $("#cv-wrap").classList.add("loading");
  $("#pclose").focus();
  try {
    const r = await fetch(u); if (!r.ok) throw r.status;
    const d = await r.json();
    if (sym !== cur.sym || rng !== cur.range) return;
    chartData = d;
    $("#ptitle").textContent = d.name || sym;
    const c = d.c || [], move = c.length > 1 ? (c[c.length - 1] / c[0] - 1) * 100 : null;
    const stat = (k, v) => '<span class="stat"><span class="k">' + k + '</span><span class="v num">' + v + "</span></span>";
    $("#stats").innerHTML = (move != null ? stat("Change over this range", chg(Math.round(move * 100) / 100)) : "") +
      stat("52-week high", fmt(d.high52)) + stat("52-week low", fmt(d.low52)) + stat("Beta vs S&amp;P 500", d.beta != null ? d.beta.toFixed(2) : "–");
    drawChart(d);
  } catch (e) {
    $("#stats").innerHTML = '<p class="err">This chart isn&#39;t loading. Try another range.</p>';
  } finally { $("#cv-wrap").classList.remove("loading"); }
}
function drawChart(d) {
  if (!window.Chart) { $("#stats").insertAdjacentHTML("beforeend", '<p class="err">The chart library didn&#39;t load from cdn.jsdelivr.net.</p>'); return; }
  const labels = (d.t || []).map((t) => {
    const x = new Date(t * 1000);
    if (cur.range === "1d") return x.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" });
    if (cur.range === "1w") return x.toLocaleString("en-GB", { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" });
    return x.toLocaleDateString("en-GB", { day: "2-digit", month: "short", year: "2-digit" });
  });
  const line = cssv("--primary"), tick = cssv("--on-var");
  Chart.defaults.font.family = cssv("--font");
  if (ch) ch.destroy();
  const cross = { id: "crosshair", afterDraw(c) {
    const a = c.tooltip && c.tooltip.getActiveElements ? c.tooltip.getActiveElements() : [];
    if (!a.length) return;
    const x = a[0].element.x, ar = c.chartArea, g = c.ctx;
    g.save(); g.beginPath(); g.moveTo(x, ar.top); g.lineTo(x, ar.bottom); g.lineWidth = 1; g.strokeStyle = tick + "66"; g.stroke(); g.restore();
  } };
  ch = new Chart($("#cv"), {
    type: "line",
    data: { labels: labels, datasets: [{ data: d.c, borderColor: line, borderWidth: 1.75, pointRadius: 0, pointHoverRadius: 4, pointHoverBackgroundColor: line, fill: { target: "origin", above: line + "1f" } }] },
    options: {
      maintainAspectRatio: false, animation: false, interaction: { mode: "index", intersect: false },
      scales: { x: { ticks: { color: tick, maxTicksLimit: innerWidth < 640 ? 4 : 8, maxRotation: 0 }, grid: { display: false }, border: { display: false } },
                y: { ticks: { color: tick }, grid: { color: cssv("--c-highest") }, border: { display: false } } },
      plugins: {
        legend: { display: false },
        tooltip: { backgroundColor: cssv("--inv"), titleColor: cssv("--on-inv"), bodyColor: cssv("--on-inv"), displayColors: false, padding: 10, cornerRadius: 12,
          callbacks: { title: (i) => i[0].label, label: (i) => " " + fmt(i.parsed.y) } },
        zoom: { zoom: { drag: { enabled: true, backgroundColor: line + "26" }, wheel: { enabled: true }, mode: "x" }, pan: { enabled: true, mode: "x", modifierKey: "shift" } }
      }
    },
    plugins: [cross]
  });
}
function closeChart() {
  $("#panel").hidden = true; document.body.classList.remove("modal");
  if (ch) { ch.destroy(); ch = null; }
  chartData = null; $("#stats").innerHTML = "";
  if (opener && opener.focus) opener.focus();
}
$("#pclose").onclick = closeChart;
$("#panel").addEventListener("click", (e) => { if (e.target === $("#panel")) closeChart(); });
$("#ranges").addEventListener("click", (e) => { const b = e.target.closest("[data-r]"); if (b) openChart(cur.sym, b.dataset.r); });
$("#go-custom").onclick = () => openChart(cur.sym, "custom");
$("#rz").onclick = () => { if (ch && ch.resetZoom) ch.resetZoom(); };
$("#xp").onclick = () => {
  let u = "/api/export/" + encodeURIComponent(cur.sym) + "?range=" + cur.range;
  if (cur.range === "custom") u += "&date_from=" + $("#df").value + "&date_to=" + $("#dt").value;
  location.href = u;
};

/* One click handler for the dynamic parts */
document.addEventListener("click", (e) => {
  const t = e.target;
  let el;
  if ((el = t.closest("[data-rm]"))) { removeSym(el.dataset.rm); return; }
  if ((el = t.closest("[data-tick]"))) { openChart(el.dataset.tick); return; }
  if ((el = t.closest("#regions [data-r]"))) { if (el.dataset.r !== region) setRegion(el.dataset.r); return; }
  if ((el = t.closest("#views [data-v]"))) { if (el.dataset.v !== view) { view = el.dataset.v; store.set("view", view); renderViews(); load(); } return; }
  if ((el = t.closest("[data-ex]"))) { const i = +el.dataset.ex; mktOpen = mktOpen === i ? -1 : i; renderMkts(); return; }
  if (t.closest("#exclose")) { mktOpen = -1; renderMkts(); return; }
  if ((el = t.closest("[data-kind][data-sym]"))) openChart(el.dataset.sym);
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && !$("#panel").hidden) { closeChart(); return; }
  if ((e.key === "Enter" || e.key === " ") && e.target.matches && e.target.matches("[data-kind][data-sym]")) { e.preventDefault(); openChart(e.target.dataset.sym); }
});

/* Refresh every minute while the page is visible */
let lastAll = 0;
function refreshAll() { lastAll = Date.now(); load(); loadNews(); loadMkts(); }
setInterval(() => { if (!document.hidden) refreshAll(); }, 60000);
document.addEventListener("visibilitychange", () => { if (!document.hidden && Date.now() - lastAll > 30000) refreshAll(); });
renderViews();
refreshAll();
})();
</script>
</body>
</html>"""

@app.get("/", response_class=HTMLResponse)
def home(): return HTML

@app.get("/font/roboto-flex.woff2")
def font():
    p = os.path.join(os.path.dirname(DB), "roboto-flex.woff2")
    if not os.path.exists(p):
        return JSONResponse({"error": "font not installed"}, status_code=404)
    return FileResponse(p, media_type="font/woff2", headers={"Cache-Control": "public, max-age=2592000"})
