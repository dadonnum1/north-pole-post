#!/usr/bin/env python3
"""North Pole Post — upgraded for Fly.io Hack-mas 2026.

Personal agent that lives on a Sprite. Uses Sprites connectors
(OpenRouter / Pinecone / Box / Deepgram when connected) via the gateway.
No provider keys ever enter this process.

Stdlib only.
"""
import json, os, re, sqlite3, sys, time, urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, quote

PORT = int(os.environ.get("PORT", "8080"))
DB = os.environ.get("AGENT_DB", os.path.join(os.path.dirname(__file__), "agent.db"))
# Verified Dec 28 2026 against docs.fly.io/sprites/concepts/connectors:
# Sprites 2 gateway http://sprite.internal/v1/gateway, Sprites 1
# https://api.sprites.dev/v1/gateway; discovery GET <gateway>/list returns
# connections[] with gateway_base_url + usage_snippet. Env override kept.
GATEWAYS = [os.environ["SPRITES_GATEWAY"]] if os.environ.get("SPRITES_GATEWAY") else [
    "http://sprite.internal/v1/gateway",
    "https://api.sprites.dev/v1/gateway",
]
MODEL = os.environ.get("AGENT_MODEL", "openai/gpt-4o-mini")
EMBED_MODEL = os.environ.get("AGENT_EMBED_MODEL", "openai/text-embedding-3-small")

def log(*a):
    print("[north-pole-post]", *a, file=sys.stderr, flush=True)

# ---------- storage ----------
def db():
    c = sqlite3.connect(DB, timeout=10)
    c.row_factory = sqlite3.Row
    c.execute("""CREATE TABLE IF NOT EXISTS notes(
        id INTEGER PRIMARY KEY, ts REAL, kind TEXT, text TEXT,
        due TEXT, done INTEGER DEFAULT 0, tags TEXT, embedding TEXT)""")
    # migrate v1 DBs that lack the embedding column
    cols = [r[1] for r in c.execute("PRAGMA table_info(notes)")]
    if "embedding" not in cols:
        c.execute("ALTER TABLE notes ADD COLUMN embedding TEXT")
    c.commit()
    return c

def add_note(text, kind=None, due=None):
    kind = kind or classify(text)
    due = due or extract_due(text)
    tags = ",".join(sorted(set(re.findall(r"#(\w+)", text))))
    # Save FIRST. Embedding/Pinecone are best-effort after the note is
    # durable, with short timeouts, so posting never hangs on a connector.
    with db() as c:
        cur = c.execute(
            "INSERT INTO notes(ts,kind,text,due,tags) VALUES(?,?,?,?,?)",
            (time.time(), kind, text, due, tags)
        )
        nid = cur.lastrowid
        c.commit()
    try:
        emb = get_embedding(text)
        if emb:
            with db() as c:
                c.execute("UPDATE notes SET embedding=? WHERE id=?",
                          (json.dumps(emb), nid))
                c.commit()
            pinecone_upsert(nid, text, kind, emb)
    except Exception as e:
        log("embedding/pinecone skipped for note", nid, ":", e)
    return nid, kind, due

def classify(text):
    t = text.lower()
    if re.search(r"\b(remind|remember to|don'?t forget|by (mon|tue|wed|thu|fri|sat|sun|tomorrow|tonight))\b", t):
        return "reminder"
    if re.search(r"\b(todo|to-do|task|buy|call|email|send|pay|book|fix|finish)\b", t):
        return "task"
    if "?" in text:
        return "question"
    return "idea"

def extract_due(text):
    m = re.search(r"\b(today|tonight|tomorrow|monday|tuesday|wednesday|thursday|friday|saturday|sunday|jan \d+|dec \d+)\b", text, re.I)
    return m.group(1).title() if m else None

def list_notes(kind=None, q=None, limit=50):
    sql, args = "SELECT id,ts,kind,text,due,done,tags FROM notes WHERE 1=1", []
    if kind: sql += " AND kind=?"; args.append(kind)
    if q:    sql += " AND text LIKE ?"; args.append(f"%{q}%")
    sql += " ORDER BY done ASC, ts DESC LIMIT ?"; args.append(limit)
    with db() as c:
        return [dict(r) for r in c.execute(sql, args)]

# ---------- connectors ----------
_cache = {"at": 0, "data": None}
def connectors(force=False):
    if not force and _cache["data"] and time.time() - _cache["at"] < 45:
        return _cache["data"]
    last = "no gateway"
    for base in GATEWAYS:
        try:
            with urllib.request.urlopen(base + "/list", timeout=4) as r:
                data = json.load(r)
            data["_gateway"] = base
            _cache.update(at=time.time(), data=data)
            return data
        except Exception as e:
            last = f"{base}: {e}"
    data = {"connections": [], "available": [], "_gateway": None, "_error": last}
    _cache.update(at=time.time(), data=data)
    return data

def find_connector(*names):
    data = connectors()
    for conn in data.get("connections", []):
        blob = json.dumps(conn).lower()
        if any(n.lower() in blob for n in names) and conn.get("gateway_base_url"):
            return conn
    return None

def gateway_call(conn, path, method="GET", payload=None, timeout=45):
    url = conn["gateway_base_url"].rstrip("/") + "/" + path.lstrip("/")
    body = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=body, method=method,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        try:
            return json.loads(raw)
        except Exception:
            return {"raw": raw[:2000].decode("utf-8", "replace")}

def get_embedding(text):
    conn = find_connector("openrouter")
    if not conn:
        return None
    try:
        out = gateway_call(conn, "embeddings", "POST", {
            "model": EMBED_MODEL,
            "input": text[:8000]
        }, timeout=6)
        return out["data"][0]["embedding"]
    except Exception as e:
        log("embedding failed (fail-soft):", e)
        return None

def pinecone_upsert(nid, text, kind, embedding):
    # Pinecone data-plane paths are /vectors/upsert and /query on the index
    # host; the connector's gateway_base_url must point at that index host.
    # Fail-soft with logging: never breaks note saving.
    conn = find_connector("pinecone")
    if not conn or not embedding:
        return
    try:
        gateway_call(conn, "vectors/upsert", "POST", {
            "vectors": [{
                "id": f"note-{nid}",
                "values": embedding,
                "metadata": {"text": text[:1000], "kind": kind, "nid": nid}
            }]
        }, timeout=6)
    except Exception as e:
        log("pinecone upsert failed (fail-soft):", e)

def pinecone_query(q, top_k=8):
    emb = get_embedding(q)
    if not emb:
        return []
    conn = find_connector("pinecone")
    if not conn:
        return []
    try:
        out = gateway_call(conn, "query", "POST", {
            "vector": emb,
            "topK": top_k,
            "includeMetadata": True
        }, timeout=6)
        return out.get("matches") or out.get("results") or []
    except Exception as e:
        log("pinecone query failed (fail-soft):", e)
        return []

def brain(prompt, system=None):
    conn = find_connector("openrouter")
    if not conn:
        return None, "rules"
    system = system or (
        "You are North Pole Post, a terse, slightly mischievous personal agent "
        "living on a Fly.io Sprite. Answer from the user's notes when given. "
        "Be concrete, useful, and a little festive. No fluff."
    )
    try:
        out = gateway_call(conn, "chat/completions", "POST", {
            "model": MODEL,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": prompt}
            ]
        }, timeout=30)
        return out["choices"][0]["message"]["content"], "openrouter"
    except Exception as e:
        log("brain failed (fail-soft to rules):", e)
        return None, "error"

def box_search(q):
    conn = find_connector("box")
    if not conn:
        return None
    try:
        return gateway_call(conn, f"2.0/search?query={quote(q)}&limit=8", timeout=15)
    except Exception as e:
        return {"error": str(e)}

def daily_brief():
    notes = list_notes(limit=40)
    open_items = [n for n in notes if not n["done"]]
    lines = [f"North Pole Post brief — {time.strftime('%A %b %d, %Y')}"]
    for kind in ("reminder", "task", "question", "idea"):
        items = [n for n in open_items if n["kind"] == kind]
        if items:
            lines.append(f"\n{kind.upper()}S ({len(items)})")
            for n in items[:10]:
                due = f"  [due: {n['due']}]" if n["due"] else ""
                lines.append(f"- #{n['id']} {n['text']}{due}")
    if not open_items:
        lines.append("Nothing open. The workshop is quiet.")
    text = "\n".join(lines)
    polished, via = brain(
        "Rewrite this daily brief so it is tight, useful, and slightly festive. "
        "Keep every item and its ID. Group by kind if helpful:\n\n" + text
    )
    return (polished or text), via

def ask(question):
    # Prefer semantic recall via Pinecone when available
    matches = pinecone_query(question, top_k=6)
    semantic_ctx = ""
    if matches:
        semantic_ctx = "Semantic matches from Pinecone:\n" + "\n".join(
            f"- [{m.get('metadata',{}).get('kind','?')}] {m.get('metadata',{}).get('text','')}"
            for m in matches if m.get("metadata")
        )
    # Fallback keyword
    words = [w.strip("?.!,") for w in question.split()
             if len(w.strip("?.!,")) > 2 and w.lower().strip("?.!,") not in
             ("what", "did", "say", "about", "the", "and", "for", "with", "have", "that", "my", "notes")]
    hits = []
    for w in words[:4]:
        hits = list_notes(q=w, limit=10)
        if hits:
            break
    keyword_ctx = "\n".join(f"- [{n['kind']}] {n['text']}" for n in (hits or list_notes(limit=15)))
    ctx = (semantic_ctx + "\n\n" if semantic_ctx else "") + "Keyword notes:\n" + keyword_ctx
    ans, via = brain(f"User's notes:\n{ctx}\n\nQuestion: {question}")
    if ans and via != "error":
        return ans, via
    if hits or matches:
        shown = hits[:6]
        if shown:
            return "From your notes:\n" + "\n".join(f"- {n['text']}" for n in shown), "rules"
        return "From your notes:\n" + "\n".join(
            f"- {m['metadata']['text']}" for m in matches[:6] if m.get("metadata")), "rules"
    return "Nothing matching in the notes yet. Tell me and I'll file it.", "rules"

# ---------- HTTP + better UI ----------
PAGE = """<!doctype html>
<meta charset=utf-8>
<title>North Pole Post</title>
<meta name=viewport content="width=device-width,initial-scale=1">
<style>
body{font-family:Georgia,serif;background:#0b3d2e;color:#fff8e7;margin:0;padding:16px 20px 40px}
h1{font-size:clamp(32px,6vw,48px);margin:8px 0}
.lights span{display:inline-block;width:12px;height:12px;border-radius:50%;margin:1px;animation:b 1.1s infinite alternate}
@keyframes b{from{opacity:.2}to{opacity:1}}
textarea,input{width:100%;box-sizing:border-box;padding:12px;font-size:16px;border-radius:10px;border:3px dashed #e63946;background:#fff8e7;color:#17301f}
button{background:#e63946;color:#fff;border:0;padding:10px 18px;font-size:16px;border-radius:999px;cursor:pointer;margin:4px 6px 4px 0}
.card{background:#fff8e7;color:#17301f;border-radius:14px;padding:14px 16px;margin:12px 0;white-space:pre-wrap}
.note{background:#fff;color:#17301f;border-left:6px solid #e63946;padding:10px 12px;margin:8px 0;border-radius:8px}
.note.done{opacity:.55;text-decoration:line-through}
.meta{font-size:13px;opacity:.8}
small{opacity:.8}
</style>
<div class=lights id=l></div>
<h1>🎄 North Pole Post</h1>
<p>Your personal filing elf on a Fly.io Sprite. Drop a thought — I file it, remind you, search your notes (and Box), and brief you. Keys never touch the Sprite.</p>
<textarea id=t rows=3 placeholder="Remind me to call Sam tomorrow #family&#10;Idea: hot chocolate machine for the workshop&#10;What did I say about the gift list?"></textarea>
<p>
  <button onclick=send()>Post it 📬</button>
  <button onclick=brief()>Daily brief</button>
  <button onclick=loadNotes()>Show notes</button>
  <button onclick=conns()>Connectors</button>
</p>
<div id=out></div>
<div id=notes></div>
<script>
const cols=['#e63946','#ffd166','#06d6a0','#118ab2','#f72585'];
l.innerHTML=Array.from({length:36},(_,i)=>`<span style="background:${cols[i%5]};animation-delay:${i/8}s"></span>`).join('');
async function j(u,o){const r=await fetch(u,o);return r.json()}
function esc(x){return String(x).replace(/&/g,'&amp;').replace(/</g,'&lt;')}
function show(x){out.innerHTML='<div class=card>'+esc(x)+'</div>'}
async function send(){
  const v=t.value.trim(); if(!v) return;
  show('Posting…');
  try{
    const r=await j('/api/note',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text:v})});
    show(r.reply||JSON.stringify(r)); t.value=''; loadNotes();
  }catch(e){show('Error: '+e)}
}
async function brief(){
  try{const r=await j('/api/brief'); show(r.brief+'\\n\\n(via '+r.via+')')}
  catch(e){show('Error: '+e)}
}
async function loadNotes(){
  try{
    const r=await j('/api/notes');
    notes.innerHTML=(r.notes||[]).map(n=>
      '<div class="note'+(n.done?' done':'')+'"><b>#'+n.id+'</b> '+esc(n.text)+
      '<div class=meta>'+esc(n.kind)+(n.due?' · due '+esc(n.due):'')+
      (n.tags?' · #'+esc(n.tags.replace(/,/g,' #')):'')+
      (n.done?'':' · <a href="#" onclick="doneNote('+n.id+');return false">done</a>')+
      '</div></div>').join('')||'<div class=card>No notes yet.</div>';
  }catch(e){show('Error: '+e)}
}
async function doneNote(id){
  await j('/api/done',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:id})});
  loadNotes();
}
async function conns(){
  try{const r=await j('/api/connectors'); show(JSON.stringify(r,null,2))}
  catch(e){show('Error: '+e)}
}
loadNotes();
</script>
"""

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def send_json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def do_GET(self):
        u = urlparse(self.path); q = parse_qs(u.query)
        if u.path == "/":
            body = PAGE.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif u.path == "/health":
            self.send_json({"ok": True, "agent": "north-pole-post", "ts": time.time()})
        elif u.path == "/api/notes":
            self.send_json({"notes": list_notes(q.get("kind", [None])[0], q.get("q", [None])[0])})
        elif u.path == "/api/brief":
            text, via = daily_brief()
            self.send_json({"brief": text, "via": via})
        elif u.path == "/api/connectors":
            data = connectors(force=True)
            self.send_json({
                "gateway": data.get("_gateway"), "error": data.get("_error"),
                "connections": [{"provider": c.get("provider") or c.get("name"),
                                  "gateway_base_url": c.get("gateway_base_url"),
                                  "usage_snippet": c.get("usage_snippet")}
                                 for c in data.get("connections", [])],
                "available": [a.get("provider") or a.get("name")
                              for a in data.get("available", [])]})
        elif u.path == "/api/box/search":
            self.send_json({"box": box_search(q.get("q", [""])[0])})
        else:
            self.send_json({"error": "not found"}, 404)
    def do_POST(self):
        u = urlparse(self.path)
        try:
            payload = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        except Exception:
            payload = {}
        if u.path == "/api/note":
            text = (payload.get("text") or "").strip()
            if not text:
                return self.send_json({"error": "text required"}, 400)
            if text.endswith("?"):
                ans, via = ask(text)
                return self.send_json({"reply": ans, "via": via})
            nid, kind, due = add_note(text)
            reply = f"Filed as {kind} #{nid}" + (f", due {due}" if due else "") + ". 🎁"
            self.send_json({"id": nid, "kind": kind, "due": due, "reply": reply})
        elif u.path == "/api/done":
            with db() as c:
                c.execute("UPDATE notes SET done=1 WHERE id=?", (payload.get("id"),))
                c.commit()
            self.send_json({"ok": True})
        else:
            self.send_json({"error": "not found"}, 404)

if __name__ == "__main__":
    db().close()
    print(f"North Pole Post on :{PORT}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
