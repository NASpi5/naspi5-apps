#!/usr/bin/env python3
"""friendnudge: weekend 'text two friends' ntfy nudge + tiny web UI.
UI and edits are loopback-only (reached via Tailscale Serve); /api/summary is readable from the LAN for Homepage."""
import json, os, random, sys, datetime, urllib.request, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DATA = Path(os.environ.get("FN_DIR", str(Path(__file__).resolve().parent / "data")))
FRIENDS, STATE, QUOTES = DATA / "friends.json", DATA / "state.json", DATA / "quotes.txt"

envf = DATA / ".env"
if envf.exists():
    for line in envf.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())
NTFY_URL = os.environ.get("NTFY_URL", "http://127.0.0.1:8092").rstrip("/")
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "friends")
NTFY_TOKEN = os.environ.get("NTFY_TOKEN", "")
HOST = os.environ.get("FN_HOST", "0.0.0.0")
PORT = int(os.environ.get("FN_PORT", "8310"))
DAY = datetime.timedelta(days=1)

def rj(p, default):
    try: return json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError: return default

def wj(p, obj):
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)

def ntfy(title, body):
    req = urllib.request.Request(f"{NTFY_URL}/{NTFY_TOPIC}", data=body.encode("utf-8"), method="POST")
    req.add_header("Title", title)
    req.add_header("Tags", "speech_balloon")
    if NTFY_TOKEN: req.add_header("Authorization", f"Bearer {NTFY_TOKEN}")
    urllib.request.urlopen(req, timeout=15).read()

def pick_friends(fr):
    fr = fr[:]; random.shuffle(fr)
    fr.sort(key=lambda f: f.get("last", ""))  # never-nudged first, then oldest
    return random.sample(fr[:max(2, len(fr) // 2)], 2)

def pick_quote(st):
    """(quote, author), or None when quotes.txt is missing or has no quote|author line."""
    try: lines = QUOTES.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError: return None
    qs = [l.split("|", 1) for l in lines if "|" in l and not l.startswith("#")]
    if not qs: return None
    bag = st.get("quote_bag") or []
    if st.get("quote_n") != len(qs) or not bag:
        bag = list(range(len(qs))); random.shuffle(bag); st["quote_n"] = len(qs)
    i = bag.pop(); st["quote_bag"] = bag
    return qs[i][0].strip(), qs[i][1].strip()

def label(f):
    return f"{f['name']} ({f['note']})" if f.get("note") else f["name"]

def week_key(d):
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"

def run_send(force=False):
    today = datetime.date.today()
    wd = today.isoweekday()
    wk = week_key(today - DAY if wd == 1 else today)  # Monday makes up for the weekend just gone
    st = rj(STATE, {})
    if not force:
        if wd not in (6, 7, 1): return "not weekend"
        if st.get("last_weekend") == wk: return "already sent this weekend"
        if wd == 6 and random.random() < 0.5:
            st["skipped"] = wk; wj(STATE, st)
            return "skipped Saturday, Sunday will send"
    fr = rj(FRIENDS, [])
    if len(fr) < 2: return "need at least 2 friends in the pool"
    a, b = pick_friends(fr)
    q = pick_quote(st)
    ntfy("Weekend check-in", f"Text {label(a)} and {label(b)} today."
         + (f"\n\n\u201c{q[0]}\u201d\n\u2014 {q[1]}" if q else ""))
    if not force:
        fr = rj(FRIENDS, [])  # again: the page may have changed the list while ntfy was answering
        for f in fr:
            if f["id"] in (a["id"], b["id"]): f["last"] = today.isoformat()
        wj(FRIENDS, fr)
        st.update(last_weekend=wk, last_pair=[a["name"], b["name"]])
    wj(STATE, st)
    return f"sent: {a['name']} & {b['name']}" + (" (test, not recorded)" if force else "")

def span(sat):
    sun = sat + DAY
    if sat.month == sun.month: return f"{sat.day}\u2013{sun.day} {sun:%b}"
    return f"{sat.day} {sat:%b} \u2013 {sun.day} {sun:%b}"

def summary():
    t = datetime.date.today()
    wd, wk = t.isoweekday(), week_key(t)
    st = rj(STATE, {})
    sat = t - (wd - 6) * DAY if wd >= 6 else t + (6 - wd) * DAY
    if wd >= 6 and st.get("last_weekend") == wk: nxt = span(sat + 7 * DAY)
    elif wd == 7 or (wd == 1 and st.get("last_weekend") != week_key(t - DAY)): nxt = "Today ~18:00"
    elif wd == 6: nxt = "Sun ~18:00" if st.get("skipped") == wk else "Today or Sun"
    else: nxt = span(sat)
    pair = st.get("last_pair")
    return {"next": nxt,
            "last": " & ".join(n.split()[0] for n in pair) if pair else "\u2014",
            "friends": len(rj(FRIENDS, []))}

PAGE = r"""<!doctype html><html><head><link rel=icon href=data:image/svg+xml;base64,PHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHZpZXdCb3g9IjAgMCAyNCAyNCI+PHJlY3Qgd2lkdGg9IjI0IiBoZWlnaHQ9IjI0IiByeD0iNiIgZmlsbD0iI2UyZTBmZiIvPjxwYXRoIHRyYW5zZm9ybT0idHJhbnNsYXRlKDQgNCkgc2NhbGUoLjY2NjcpIiBmaWxsPSIjNTM1MmEwIiBkPSJNNSwxNUw0LjQsMTQuNUMyLjQsMTIuNiAxLDExLjQgMSw5LjlDMSw4LjcgMiw3LjcgMy4yLDcuN0MzLjksNy43IDQuNiw4IDUsOC41QzUuNCw4IDYuMSw3LjcgNi44LDcuN0M4LDcuNyA5LDguNiA5LDkuOUM5LDExLjQgNy42LDEyLjYgNS42LDE0LjVMNSwxNU0xNSw0QTQsNCAwIDAsMCAxMSw4QTQsNCAwIDAsMCAxNSwxMkE0LDQgMCAwLDAgMTksOEE0LDQgMCAwLDAgMTUsNE0xNSwxMC4xQTIuMSwyLjEgMCAwLDEgMTIuOSw4QTIuMSwyLjEgMCAwLDEgMTUsNS45QzE2LjE2LDUuOSAxNy4xLDYuODQgMTcuMSw4QzE3LjEsOS4xNiAxNi4xNiwxMC4xIDE1LDEwLjFNMTUsMTNDMTIuMzMsMTMgNywxNC4zMyA3LDE3VjIwSDIzVjE3QzIzLDE0LjMzIDE3LjY3LDEzIDE1LDEzTTIxLjEsMTguMUg4LjlWMTdDOC45LDE2LjM2IDEyLDE0LjkgMTUsMTQuOUMxNy45NywxNC45IDIxLjEsMTYuMzYgMjEuMSwxN1YxOC4xWiIvPjwvc3ZnPiAg><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#111318"><title>Friend Nudge</title><style>
:root{--bg:#f9f9ff;--fg:#191c20;--card:#ededf4;--hi:#e2e2e9;--mut:#44474e;--acc:#415f91;--on:#fff}
@media (prefers-color-scheme:dark){:root{--bg:#111318;--fg:#e2e2e9;--card:#1d2024;--hi:#282a2f;--mut:#c4c6d0;--acc:#aac7ff;--on:#0a305f}}
body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.45 "Roboto Flex",Roboto,system-ui,sans-serif}
main{max-width:560px;margin:0 auto;padding:28px 16px}
h1{font-size:28px;font-weight:500;margin:0 0 4px}.s{color:var(--mut);margin:0 0 20px;font-size:14px}
form{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:16px}
input{flex:1 1 140px;padding:14px 16px;border:0;border-radius:16px;background:var(--hi);color:var(--fg);font:inherit;outline:none}
input:focus{box-shadow:inset 0 0 0 2px var(--acc)}
button{min-height:48px;padding:0 24px;border:0;border-radius:999px;background:var(--acc);color:var(--on);font:inherit;font-weight:500;cursor:pointer}
ul{list-style:none;padding:0;margin:0;display:flex;flex-direction:column;gap:3px}
li{display:flex;align-items:center;gap:12px;padding:14px 8px 14px 20px;background:var(--card);border-radius:6px}
li:first-child{border-top-left-radius:24px;border-top-right-radius:24px}
li:last-child{border-bottom-left-radius:24px;border-bottom-right-radius:24px}
.n{flex:1}.n small{display:block;color:var(--mut);font-size:13px}
.x{min-height:40px;padding:0 14px;background:none;color:var(--mut);font-size:20px}.x:hover{background:var(--hi)}
.foot{margin-top:16px;display:flex;justify-content:space-between;align-items:center;color:var(--mut);font-size:14px}
</style></head><body><main>
<h1>Friend Nudge</h1><p class="s">Two get picked each weekend, around 18:00.</p>
<form id="f"><input id="name" placeholder="Name" required maxlength="60"><input id="note" placeholder="City / note (optional)" maxlength="60"><button>Add</button></form>
<ul id="list"></ul>
<div class="foot"><span id="count"></span><button id="test" type="button">Send test nudge</button></div>
<p id="msg" class="s"></p>
</main><script>
const $=id=>document.getElementById(id);
async function api(m,u,b){const r=await fetch(u,{method:m,headers:{'Content-Type':'application/json'},body:b?JSON.stringify(b):undefined});const j=await r.json();if(!r.ok)throw new Error(j.error||r.status);return j}
function render(fr){const ul=$('list');ul.innerHTML='';
 fr.slice().sort((a,b)=>a.name.localeCompare(b.name)).forEach(f=>{const li=document.createElement('li');
  const d=document.createElement('div');d.className='n';d.textContent=f.name;
  const s=document.createElement('small');s.textContent=[f.note,f.last?'last nudge '+f.last:'never nudged'].filter(Boolean).join(' · ');d.append(s);
  const x=document.createElement('button');x.className='x';x.textContent='×';x.title='Remove';
  x.onclick=async()=>{if(confirm('Remove '+f.name+'?'))render(await api('DELETE','api/friends/'+f.id))};
  li.append(d,x);ul.append(li)});
 ul.style.display=fr.length?'':'none';
 $('count').textContent=fr.length+(fr.length===1?' friend':' friends')}
$('f').onsubmit=async e=>{e.preventDefault();try{render(await api('POST','api/friends',{name:$('name').value,note:$('note').value}));$('name').value='';$('note').value='';$('name').focus()}catch(err){$('msg').textContent=err.message}};
$('test').onclick=async()=>{$('msg').textContent='Sending…';try{$('msg').textContent=(await api('POST','api/test')).result}catch(err){$('msg').textContent='Error: '+err.message}};
api('GET','api/friends').then(render).catch(err=>{$('msg').textContent='Error: '+err.message});
</script></body></html>"""

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _local(self): return self.client_address[0] == "127.0.0.1"
    def _send(self, code, body, ctype="application/json"):
        b = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers(); self.wfile.write(b)
    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")
    def do_GET(self):
        p = self.path.split("?")[0]
        if p == "/api/summary": return self._send(200, json.dumps(summary(), ensure_ascii=False))
        if not self._local(): return self._send(403, '{"error":"forbidden"}')
        if p == "/": return self._send(200, PAGE, "text/html")
        if p == "/api/friends": return self._send(200, json.dumps(rj(FRIENDS, [])))
        self._send(404, '{"error":"not found"}')
    def do_POST(self):
        if not self._local(): return self._send(403, '{"error":"forbidden"}')
        p = self.path.split("?")[0]
        if p == "/api/friends":
            d = self._body()
            name = str(d.get("name", "")).strip()[:60]
            note = str(d.get("note", "")).strip()[:60]
            if not name: return self._send(400, '{"error":"name required"}')
            fr = rj(FRIENDS, [])
            fr.append({"id": uuid.uuid4().hex[:8], "name": name, "note": note, "last": ""})
            wj(FRIENDS, fr)
            return self._send(200, json.dumps(fr))
        if p == "/api/test":
            try: return self._send(200, json.dumps({"result": run_send(force=True)}))
            except Exception as e: return self._send(500, json.dumps({"error": str(e)}))
        self._send(404, '{"error":"not found"}')
    def do_DELETE(self):
        if not self._local(): return self._send(403, '{"error":"forbidden"}')
        p = self.path.split("?")[0]
        if p.startswith("/api/friends/"):
            fid = p.rsplit("/", 1)[1]
            fr = [f for f in rj(FRIENDS, []) if f["id"] != fid]
            wj(FRIENDS, fr)
            return self._send(200, json.dumps(fr))
        self._send(404, '{"error":"not found"}')

if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "serve": ThreadingHTTPServer((HOST, PORT), H).serve_forever()
    elif cmd == "send": print(run_send(force="--force" in sys.argv))
    else: sys.exit("usage: friendnudge.py serve | send [--force]")
