#!/usr/bin/env python3
"""North Pole Post — upgraded for Fly.io Hack-mas 2026.

Personal agent that lives on a Sprite. Uses Sprites connectors
(OpenRouter / Pinecone / Box / Deepgram when connected) via the gateway.
No provider keys ever enter this process.

Stdlib only.
"""
import hashlib, json, os, random, re, sqlite3, sys, time, urllib.request, urllib.error
from xml.sax.saxutils import escape as xml_escape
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
STARTED = time.time()
PUBLIC_URL = os.environ.get("PUBLIC_URL", "https://north-pole-post-cajy7.sprites.app").rstrip("/")
CARDWALL_REPO = os.environ.get("CARDWALL_REPO", "dadonnum1/north-pole-post")

def log(*a):
    print("[north-pole-post]", *a, file=sys.stderr, flush=True)

# Visible loading state for navigation/form buttons on server-rendered
# pages: label flips to Working the instant tapped, so no button ever
# looks dead while the next page loads. Never disables the submitter
# (that can cancel the form submit) — pointer-events off instead.
BUSY_JS = """<script>
document.addEventListener('click',function(e){
  var b=e.target.closest('button'); if(!b) return;
  if(b.closest('a')||(b.type==='submit'&&b.form)){
    b.innerHTML='\u23f3 Working\u2026'; b.setAttribute('aria-busy','true');
    b.style.opacity='.65'; b.style.pointerEvents='none';
  }
},true);
</script>"""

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
    if "gh_issue" not in cols:
        c.execute("ALTER TABLE notes ADD COLUMN gh_issue INTEGER")
    c.execute("""CREATE TABLE IF NOT EXISTS watches(
        id INTEGER PRIMARY KEY, topic TEXT UNIQUE COLLATE NOCASE,
        created_ts REAL, last_checked_ts REAL,
        seen TEXT DEFAULT '[]', last_items TEXT DEFAULT '[]',
        last_new TEXT DEFAULT '[]')""")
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
    sql, args = "SELECT id,ts,kind,text,due,done,tags,gh_issue FROM notes WHERE 1=1", []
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
    # Any model connector granted later lights this up: OpenAI-compatible
    # providers first, then Anthropic-style. Managed OpenRouter needs
    # prepaid credits (verified Dec 28), so rules mode is the free floor.
    conn = None; provider = None
    for name in ("openrouter", "openai", "gemini", "ollama", "meta", "mistral", "groq", "together_ai", "fireworks", "cerebras", "deepinfra", "perplexity", "claude", "anthropic"):
        conn = find_connector(name)
        if conn:
            provider = name; break
    if not conn:
        return None, "rules"
    system = system or (
        "You are North Pole Post, a terse, slightly mischievous personal agent "
        "living on a Fly.io Sprite. Answer from the user's notes when given. "
        "Be concrete, useful, and a little festive. No fluff."
    )
    try:
        if provider in ("claude", "anthropic"):
            out = gateway_call(conn, "v1/messages", "POST", {
                "model": os.environ.get("AGENT_CLAUDE_MODEL", "claude-sonnet-4-5"),
                "max_tokens": 700, "system": system,
                "messages": [{"role": "user", "content": prompt}]}, timeout=30)
            return out["content"][0]["text"], provider
        out = gateway_call(conn, "chat/completions", "POST", {
            "model": MODEL,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": prompt}
            ]
        }, timeout=30)
        return out["choices"][0]["message"]["content"], provider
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

# ---------- GitHub connector (the live one) ----------
# Authorized Dec 28 2026: Sprites GitHub OAuth, scopes
# repo + read:org. Calls go through the gateway with NO Authorization
# header from this process; Fly attaches the credential host-side.
_gh_cache = {"at": 0, "data": None}
def github_conn():
    return find_connector("github")

def github_profile(force=False):
    """Public-safe: connector proof + north-pole-post repo only.
    No username, no personal repo list (privacy fix Dec 29 2026)."""
    if not force and _gh_cache["data"] and time.time() - _gh_cache["at"] < 60:
        return _gh_cache["data"]
    conn = github_conn()
    if not conn:
        data = {"connected": False, "error": "GitHub connector not granted to this Sprite"}
        _gh_cache.update(at=time.time(), data=data)
        return data
    try:
        repo = gateway_call(conn, f"repos/{CARDWALL_REPO}", timeout=15)
        if not isinstance(repo, dict) or not repo.get("name"):
            raise RuntimeError("repo check failed")
        data = {"connected": True,
                "repo": {"name": repo.get("name"),
                         "stars": repo.get("stargazers_count", 0),
                         "language": repo.get("language"),
                         "updated_at": repo.get("updated_at"),
                         "description": repo.get("description"),
                         "open_issues": repo.get("open_issues_count")},
                "via": "sprites-github-connector",
                "proof": "live repo read through Sprites GitHub connector; no key on this Sprite"}
    except Exception as e:
        log("github profile failed (fail-soft):", e)
        data = {"connected": False, "error": str(e)}
    _gh_cache.update(at=time.time(), data=data)
    return data

def cardwall_issues():
    conn = github_conn()
    if not conn:
        return {"connected": False, "error": "GitHub connector not granted", "issues": []}
    try:
        out = gateway_call(conn, f"repos/{CARDWALL_REPO}/issues?state=all&per_page=12", timeout=15)
        if not isinstance(out, list):
            return {"connected": True, "error": str(out)[:300], "issues": []}
        issues = [{"number": i.get("number"), "title": i.get("title"),
                   "html_url": i.get("html_url"), "state": i.get("state"),
                   "created_at": i.get("created_at")}
                  for i in out if not i.get("pull_request")]
        return {"connected": True, "repo": CARDWALL_REPO, "issues": issues}
    except Exception as e:
        log("cardwall list failed (fail-soft):", e)
        return {"connected": False, "error": str(e), "issues": []}

def publish_cardwall(text=None):
    """Post sweater + brief as a GitHub issue through the connector."""
    conn = github_conn()
    if not conn:
        return {"ok": False, "error": "GitHub connector not granted to this Sprite"}
    msg = (text or "").strip() or sweater_seed_text()
    brief, _via = daily_brief()
    svg_url = PUBLIC_URL + "/sweater.svg?msg=" + quote(msg[:120])
    title = "🧶 North Pole Post sweater: " + (msg[:60] or "daily brief")
    body = ("![ugly sweater](" + svg_url + ")\n\n"
            "Knitted by **North Pole Post**, a personal agent on a Fly.io Sprite, "
            "from its owner's notes. Published through the Sprites GitHub "
            "connector — the credential never entered the Sprite.\n\n"
            "## The brief it was knitted from\n\n```\n" + brief + "\n```\n\n"
            "Live agent: " + PUBLIC_URL + " · @flydotio Hack-mas 2026")
    try:
        out = gateway_call(conn, f"repos/{CARDWALL_REPO}/issues", "POST",
                           {"title": title, "body": body}, timeout=20)
        if isinstance(out, dict) and out.get("html_url"):
            return {"ok": True, "issue": {"number": out.get("number"),
                    "title": out.get("title"), "html_url": out.get("html_url")},
                    "sweater_url": svg_url}
        return {"ok": False, "error": "GitHub said: " + json.dumps(out)[:400]}
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:400]
        log("cardwall publish HTTP", e.code, detail)
        return {"ok": False, "error": f"GitHub HTTP {e.code}: {detail}"}
    except Exception as e:
        log("cardwall publish failed (fail-soft):", e)
        return {"ok": False, "error": str(e)}

# ---------- ugly sweater knitter ----------
def sweater_seed_text():
    notes = [n for n in list_notes(limit=8) if not n["done"]]
    if notes:
        return " · ".join(n["text"] for n in notes[:4])[:160]
    return "North Pole Post wishes you a gloriously tacky Hack-mas"

SWEATER_PALETTES = [
    ["#c1121f", "#fdf0d5", "#003049", "#fcbf49", "#06d6a0"],
    ["#7b2cbf", "#ffea00", "#ff5400", "#00f5d4", "#f15bb5"],
    ["#0b3d2e", "#e63946", "#ffd166", "#fff8e7", "#118ab2"],
    ["#ff006e", "#8338ec", "#3a86ff", "#ffbe0b", "#fb5607"],
    ["#590d22", "#ff8fa3", "#ffb3c1", "#fff0f3", "#800f2f"],
]
SWEATER_GLYPHS = ["★", "❄", "♥", "●", "▲", "✿", "♦", "☃"]

def knit_sweater(message):
    """Deterministic procedural ugly sweater SVG from a message.
    Same message -> same sweater. Seeded hash, clashing palette,
    stitch grid, glyph rows, blinking lights, message across chest."""
    msg = (message or "").strip() or sweater_seed_text()
    seed = int(hashlib.sha256(msg.encode()).hexdigest()[:12], 16)
    rng = random.Random(seed)
    pal = rng.choice(SWEATER_PALETTES)
    base, cream, dark, accent, pop = pal
    glyph = rng.choice(SWEATER_GLYPHS)
    glyph2 = rng.choice(SWEATER_GLYPHS)
    tilt = rng.choice([-3, -2, 2, 3])
    # wrap message to chest lines
    words, lines, cur = msg.split(), [], ""
    for w in words:
        if len(cur) + len(w) + 1 > 22 and cur:
            lines.append(cur); cur = w
        else:
            cur = (cur + " " + w).strip()
        if len(lines) >= 3:
            break
    if cur and len(lines) < 4:
        lines.append(cur)
    lines = lines[:4]
    # stitch grid: little V stitches clipped to sweater silhouette
    stitches = []
    for row, y in enumerate(range(70, 330, 14)):
        for x in range(35, 370, 14):
            c = pal[(row + (x // 14)) % len(pal)] if rng.random() < 0.16 else None
            if c:
                stitches.append(
                    f'<path d="M{x} {y} l5 7 l5 -7" fill="none" stroke="{c}" '
                    f'stroke-width="2.4" opacity="0.85"/>')
    # horizontal pattern bands
    bands = []
    band_ys = [92, 128, 238, 274, 306]
    for i, y in enumerate(band_ys):
        c = pal[(i + 1) % len(pal)]
        if i % 2 == 0:
            pts = " ".join(f"{x},{y + (8 if (x // 16) % 2 else -8)}"
                           for x in range(100, 305, 16))
            bands.append(f'<polyline points="{pts}" fill="none" stroke="{c}" stroke-width="5"/>')
        else:
            row_glyphs = "".join(
                f'<text x="{x}" y="{y + 6}" font-size="17" fill="{c}" '
                f'text-anchor="middle">{glyph if (x // 26) % 2 else glyph2}</text>'
                for x in range(112, 300, 26))
            bands.append(row_glyphs)
    # blinking lights garland across shoulders + cuffs
    lights = []
    for i, x in enumerate(range(70, 340, 24)):
        y = 66 + int(10 * abs((x - 200) / 140))
        lights.append(f'<circle class="bulb" cx="{x}" cy="{y}" r="6" '
                      f'fill="{pal[i % len(pal)]}" style="animation-delay:{i / 5:.1f}s"/>')
    chest = "".join(
        f'<text x="200" y="{168 + i * 24}" font-family="Courier New,monospace" '
        f'font-size="16" font-weight="bold" fill="{cream}" text-anchor="middle" '
        f'transform="rotate({tilt} 200 {168 + i * 24})">{xml_escape(line)}</text>'
        for i, line in enumerate(lines))
    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 400 360" role="img" aria-label="Ugly sweater knitted from notes">
<style>.bulb{{animation:blink 1s infinite alternate}}@keyframes blink{{from{{opacity:.25}}to{{opacity:1}}}}</style>
<rect width="400" height="360" fill="{dark}"/>
<defs><clipPath id="sw"><path d="M150 45 L95 60 L35 150 L80 175 L105 140 L105 320 L295 320 L295 140 L320 175 L365 150 L305 60 L250 45 Q200 78 150 45 Z"/></clipPath></defs>
<path d="M150 45 L95 60 L35 150 L80 175 L105 140 L105 320 L295 320 L295 140 L320 175 L365 150 L305 60 L250 45 Q200 78 150 45 Z" fill="{base}"/>
<g clip-path="url(#sw)">{''.join(stitches)}{''.join(bands)}
<rect x="105" y="300" width="190" height="20" fill="{accent}"/>
<rect x="38" y="138" width="48" height="18" fill="{accent}" transform="rotate(38 62 147)"/>
<rect x="314" y="138" width="48" height="18" fill="{accent}" transform="rotate(-38 338 147)"/>
</g>
<path d="M150 45 Q200 78 250 45 L242 34 Q200 60 158 34 Z" fill="{pop}"/>
{''.join(lights)}
<rect x="112" y="146" width="176" height="{26 + len(lines) * 24}" rx="10" fill="{dark}" opacity="0.72"/>
{chest}
<text x="200" y="346" font-family="Georgia,serif" font-size="13" fill="{cream}" text-anchor="middle">🧶 knitted by North Pole Post on a Fly Sprite · seed {seed % 100000}</text>
</svg>"""
    return svg, msg


# ---------- elf duty: notes do real work on GitHub ----------
# The differentiator: a note is not just filed, it becomes a tracked
# GitHub issue through the connector; marking it done closes the issue.
# The brief also cross-reads live repo state and picks ONE next stitch.
def sync_tasks():
    conn = github_conn()
    if not conn:
        return {"ok": False, "error": "GitHub connector not granted"}
    created, skipped, errors = [], [], []
    for n in list_notes(limit=40):
        if n["done"] or n["kind"] not in ("task", "reminder"):
            continue
        if n.get("gh_issue"):
            skipped.append(n["id"]); continue
        title = f"🎄 [{n['kind']}] {n['text'][:80]}"
        body = (f"Filed by **North Pole Post** (personal agent on a Fly.io Sprite) "
                f"from its owner's notes, via the Sprites GitHub connector.\n\n"
                f"- Note #{n['id']} · {n['kind']}" + (f" · due {n['due']}" if n["due"] else "") +
                f"\n- Marking it done in the agent closes this issue.\n- Live agent: {PUBLIC_URL}")
        try:
            out = gateway_call(conn, f"repos/{CARDWALL_REPO}/issues", "POST",
                               {"title": title, "body": body}, timeout=20)
            if isinstance(out, dict) and out.get("number"):
                with db() as c:
                    c.execute("UPDATE notes SET gh_issue=? WHERE id=?", (out["number"], n["id"]))
                    c.commit()
                created.append({"note": n["id"], "issue": out["number"], "url": out.get("html_url")})
            else:
                errors.append({"note": n["id"], "error": json.dumps(out)[:200]})
        except Exception as e:
            errors.append({"note": n["id"], "error": str(e)[:200]})
    return {"ok": not errors, "created": created, "already_synced": skipped, "errors": errors}

def close_task_issue(note_id):
    conn = github_conn()
    if not conn:
        return None
    with db() as c:
        row = c.execute("SELECT gh_issue FROM notes WHERE id=?", (note_id,)).fetchone()
    if not row or not row[0]:
        return None
    try:
        out = gateway_call(conn, f"repos/{CARDWALL_REPO}/issues/{row[0]}", "PATCH",
                           {"state": "closed", "state_reason": "completed"}, timeout=15)
        return {"issue": row[0], "state": out.get("state") if isinstance(out, dict) else None}
    except Exception as e:
        log("close issue failed (fail-soft):", e)
        return {"issue": row[0], "error": str(e)[:200]}

def next_stitch():
    """Cross-read notes + live repos, pick the one next action."""
    gh = github_profile()
    notes = [n for n in list_notes(limit=40) if not n["done"]]
    tasks = [n for n in notes if n["kind"] in ("task", "reminder")]
    if tasks:
        t = tasks[0]
        return {"action": t["text"], "why": f"oldest open {t['kind']}" + (f", due {t['due']}" if t["due"] else ""),
                "repo": None}
    return {"action": "Drop me a thought and I'll file it", "why": "workshop is quiet", "repo": None}

def evidence():
    """Checkable live claims, competitor-style: hit it and verify."""
    conn = github_conn()
    checks = {}
    if conn:
        for name, path in (("GET repo", f"repos/{CARDWALL_REPO}"),):
            t0 = time.time()
            try:
                gateway_call(conn, path, timeout=10)
                checks[name] = {"status": 200, "ms": int((time.time() - t0) * 1000)}
            except Exception as e:
                checks[name] = {"status": "error", "error": str(e)[:120]}
    gh = github_profile()
    wall = cardwall_issues()
    notes = list_notes(limit=100)
    return {"agent": "north-pole-post", "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "live": True, "connector": "github" if conn else None,
            "connector_checks": checks,
            "github_repo": (gh.get("repo") or {}).get("name"),
            "notes_filed": len(notes),
            "open_tasks": len([n for n in notes if not n["done"] and n["kind"] in ("task", "reminder")]),
            "cardwall_issues": len(wall.get("issues", [])),
            "next_stitch": next_stitch(),
            "no_auth_header": "app sends no Authorization header; Fly gateway attaches credential host-side"}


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
    try:
        lines.append("\n" + watch_changes_text())
    except Exception as e:
        log("brief watch skipped:", e)
    try:
        ns = next_stitch()
        lines.append(f"\nNEXT STITCH: {ns['action']} ({ns['why']})")
    except Exception as e:
        log("next stitch skipped:", e)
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
            for m in matches if m.get("metadata") and m["metadata"].get("kind") != "question"
        )
    # Fallback keyword
    words = [w.strip("?.!,") for w in question.split()
             if len(w.strip("?.!,")) > 2 and w.lower().strip("?.!,") not in
             ("what", "did", "say", "about", "the", "and", "for", "with", "have", "that", "my", "notes")]
    hits = []
    for w in words[:4]:
        hits = [n for n in list_notes(q=w, limit=20) if n["kind"] != "question"][:10]
        if hits:
            break
    keyword_ctx = "\n".join(f"- [{n['kind']}] {n['text']}" for n in
                             (hits or [n for n in list_notes(limit=30) if n["kind"] != "question"][:15]))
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



# ---------- world events agent ----------
# Public feeds, no keys, fail-soft, own-branded. Sources cited as text
# links only — no third-party embeds/branding. Cached 5 min.
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from html import escape as html_escape
_WORLD_CACHE = {"ts": 0, "data": None}

def _fetch(url, timeout=8, cap=2_000_000):
    req = urllib.request.Request(url, headers={"User-Agent": "NorthPolePost-WorldElf/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(cap)

def _rss(url, source, limit=8):
    try:
        root = ET.fromstring(_fetch(url))
        items = []
        for it in root.iter("item"):
            t = (it.findtext("title") or "").strip()
            if not t: continue
            items.append({"title": t, "link": (it.findtext("link") or "").strip(),
                          "published": (it.findtext("pubDate") or "").strip(),
                          "source": source})
            if len(items) >= limit: break
        return items
    except Exception as e:
        log("world rss", source, "failed:", e); return []

def _quakes():
    try:
        d = json.loads(_fetch("https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/4.5_day.geojson"))
        out = []
        for f in d.get("features", [])[:8]:
            p = f.get("properties", {})
            out.append({"title": f"M{p.get('mag')} — {p.get('place')}",
                        "link": p.get("url", ""), "source": "USGS",
                        "published": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime((p.get("time") or 0)/1000))})
        return out
    except Exception as e:
        log("world quakes failed:", e); return []

def _cyber():
    try:
        d = json.loads(_fetch("https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json", 15, cap=8_000_000))
        vulns = sorted(d.get("vulnerabilities", []), key=lambda v: v.get("dateAdded", ""), reverse=True)[:8]
        return [{"title": f"{v.get('cveID')} — {v.get('vendorProject')} {v.get('product')}: {v.get('vulnerabilityName')}",
                 "link": "https://www.cisa.gov/known-exploited-vulnerabilities-catalog",
                 "source": "CISA KEV", "published": v.get("dateAdded", "")} for v in vulns]
    except Exception as e:
        log("world cyber failed:", e); return []

def _markets():
    try:
        d = json.loads(_fetch("https://api.coingecko.com/api/v3/simple/price?ids=bitcoin,ethereum,solana&vs_currencies=usd&include_24hr_change=true"))
        names = {"bitcoin": "BTC", "ethereum": "ETH", "solana": "SOL"}
        return [{"title": f"{names[k]} ${v['usd']:,.2f} ({v.get('usd_24h_change',0):+.2f}% 24h)",
                 "link": "", "source": "CoinGecko", "published": ""} for k, v in d.items() if k in names]
    except Exception as e:
        log("world markets failed:", e); return []

def world_events(force=False):
    now = time.time()
    if not force and _WORLD_CACHE["data"] and now - _WORLD_CACHE["ts"] < 300:
        return _WORLD_CACHE["data"]
    jobs = {
        "world_news": lambda: _rss("https://feeds.bbci.co.uk/news/world/rss.xml", "BBC World"),
        "tech": lambda: _rss("https://feeds.bbci.co.uk/news/technology/rss.xml", "BBC Tech", 6),
        "earthquakes": _quakes,
        "cyber_threats": _cyber,
        "markets": _markets,
    }
    sections = {}
    with ThreadPoolExecutor(max_workers=5) as ex:
        futs = {k: ex.submit(fn) for k, fn in jobs.items()}
        for k, f in futs.items():
            try: sections[k] = f.result(timeout=20)
            except Exception as e:
                log("world section", k, "failed:", e); sections[k] = []
    top = (sections["world_news"][:3] + sections["cyber_threats"][:2] +
           sections["earthquakes"][:2] + sections["markets"][:1])
    brief = "🌍 World elf brief " + time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(now)) + "\n" + \
        "\n".join(f"• [{i['source']}] {i['title']}" for i in top)
    data = {"ok": True, "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
            "sections": sections, "brief": brief,
            "sources": ["BBC RSS", "USGS GeoJSON", "CISA KEV", "CoinGecko"],
            "note": "Public feeds, no keys, fail-soft per section; headlines link to source."}
    if any(sections.values()):
        _WORLD_CACHE.update(ts=now, data=data)
    return data

# ---------- Santa mood globe ----------
# Mood is counted, not claimed: good-news words minus bad-news words in
# live headlines, minus actively-exploited cyber items and M4.5+ quakes,
# plus market direction. The counts are shown next to Santa so anyone
# can check the math. Simple keyword sentiment — labeled as such.
_GOOD_WORDS = ("win", "wins", "peace", "deal", "growth", "record", "breakthrough",
               "rescue", "saved", "celebrat", "surge", "rally", "recover", "hope",
               "agreement", "launch", "success", "award", "champion", "relief")
_BAD_WORDS = ("war", "kill", "dead", "death", "attack", "strike", "crisis",
              "crash", "fire", "flood", "explosion", "bomb", "shoot", "terror",
              "collapse", "warning", "threat", "purge", "investigation", "slow",
              "fall", "drop", "ban", "sanction", "conflict", "drill")

def santa_mood(d=None):
    d = d or world_events()
    titles = []
    for key in ("world_news", "tech"):
        titles += [i["title"].lower() for i in d["sections"].get(key, [])]
    good = sum(t.count(w) for t in titles for w in _GOOD_WORDS)
    bad = sum(t.count(w) for t in titles for w in _BAD_WORDS)
    # Count only fresh/severe signals, not feed size: CVEs added in the
    # last 2 days, quakes M6+. (Feeds always return 8 items; counting
    # list length would pin Santa at angry forever.)
    cutoff = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 2 * 86400))
    cyber = sum(1 for i in d["sections"].get("cyber_threats", [])
                if (i.get("published") or "") >= cutoff)
    quakes = 0
    for i in d["sections"].get("earthquakes", []):
        m = re.match(r"M([\d.]+)", i["title"])
        if m and float(m.group(1)) >= 6.0:
            quakes += 1
    mkt = 0.0
    for i in d["sections"].get("markets", []):
        m = re.search(r"\(([+-][\d.]+)%", i["title"])
        if m: mkt += float(m.group(1))
    score = good - bad - cyber - quakes + (1 if mkt > 0 else -1 if mkt < 0 else 0)
    if score >= 3: mood, label = "happy", "😊 Santa is smiling"
    elif score >= -2: mood, label = "okay", "😐 Santa is watchful"
    elif score >= -8: mood, label = "worried", "😟 Santa is worried"
    else: mood, label = "angry", "😠 Santa is angry"
    why = (f"signals counted from live headlines: {good} good-news word(s), "
           f"{bad} bad-news word(s), {cyber} newly exploited CVE(s) added in 2 days, "
           f"{quakes} M6+ quake(s) in 24h, markets {mkt:+.1f}% combined. "
           f"Score {score:+d} = good − bad − cyber − quakes ± market direction. "
           "Simple keyword count, not a model — check the headlines below.")
    return {"mood": mood, "label": label, "score": score, "good": good,
            "bad": bad, "cyber": cyber, "quakes": quakes,
            "markets_pct": round(mkt, 2), "why": why, "fetched_at": d["fetched_at"]}

def santa_globe_svg(mood):
    """Server-rendered Santa holding a globe; face follows the mood."""
    mouth = {"happy": "M85 118 Q100 134 115 118", "okay": "M86 124 L114 124",
             "worried": "M86 130 Q100 118 114 130",
             "angry": "M86 132 Q100 118 114 132"}[mood]
    brows = {"happy": ("M72 82 Q82 76 92 82", "M108 82 Q118 76 128 82"),
             "okay": ("M72 80 L92 80", "M108 80 L128 80"),
             "worried": ("M72 84 L92 76", "M108 76 L128 84"),
             "angry": ("M72 74 L92 84", "M108 84 L128 74")}[mood]
    cheek = "#f4a6a6" if mood == "happy" else "#e8b4a0"
    return (
        '<svg viewBox="0 0 200 200" width="180" height="180" role="img" '
        f'aria-label="Santa mood: {mood}" xmlns="http://www.w3.org/2000/svg">'
        # globe Santa is holding/checking
        '<circle cx="152" cy="150" r="38" fill="#2a7fbf" stroke="#ffd166" stroke-width="3"/>'
        '<path d="M128 132 q14-12 26-4 q-4 12-16 12 q-12 0-10-8Z" fill="#3fae6a"/>'
        '<path d="M146 158 q16-6 24 6 q-8 12-22 8 q-8-6-2-14Z" fill="#3fae6a"/>'
        '<path d="M124 156 q8-2 10 8 q-8 6-12-2Z" fill="#3fae6a"/>'
        '<ellipse cx="152" cy="150" rx="38" ry="13" fill="none" stroke="#ffffff" stroke-opacity=".35"/>'
        # beard + face
        '<ellipse cx="100" cy="122" rx="46" ry="48" fill="#ffffff"/>'
        '<circle cx="100" cy="96" r="36" fill="#f2c49b"/>'
        f'<circle cx="76" cy="108" r="8" fill="{cheek}"/><circle cx="124" cy="108" r="8" fill="{cheek}"/>'
        # hat
        '<path d="M62 78 Q100 18 150 44 Q116 52 138 78 Q100 62 62 78Z" fill="#d90429"/>'
        '<rect x="58" y="72" width="84" height="14" rx="7" fill="#ffffff"/>'
        '<circle cx="150" cy="46" r="10" fill="#ffffff"/>'
        # eyes, brows, nose, mouth
        '<circle cx="84" cy="94" r="4" fill="#222"/><circle cx="116" cy="94" r="4" fill="#222"/>'
        f'<path d="{brows[0]}" stroke="#ffffff" stroke-width="5" fill="none" stroke-linecap="round"/>'
        f'<path d="{brows[1]}" stroke="#ffffff" stroke-width="5" fill="none" stroke-linecap="round"/>'
        '<circle cx="100" cy="106" r="6" fill="#e58e7a"/>'
        f'<path d="{mouth}" stroke="#8a4b2a" stroke-width="4" fill="none" stroke-linecap="round"/>'
        # arm to globe
        '<path d="M132 140 Q146 138 150 128" stroke="#d90429" stroke-width="14" fill="none" stroke-linecap="round"/>'
        '<circle cx="150" cy="126" r="8" fill="#f2c49b"/>'
        '</svg>')

def santa_block(d=None):
    try:
        m = santa_mood(d)
        e = html_escape
        return (f"<div class=card style='display:flex;gap:16px;align-items:center;flex-wrap:wrap'>"
                f"<div>{santa_globe_svg(m['mood'])}</div>"
                f"<div style='flex:1;min-width:220px'><h2 style='margin:4px 0'>{e(m['label'])}</h2>"
                f"<div>Santa checks the globe so you don't have to read every feed.</div>"
                f"<div class=meta style='margin-top:8px'>Why: {e(m['why'])}<br>"
                f"Fetched {e(m['fetched_at'])} · <a href='/world'>see the headlines</a> · "
                f"<a href='/watch'>watch a topic</a></div></div></div>")
    except Exception as ex:
        log("santa block skipped:", ex)
        return ""

def world_page():
    d = world_events()
    e = html_escape
    labels = {"world_news": "🌍 World news", "tech": "🤖 Tech & AI", "earthquakes": "🌋 Earthquakes M4.5+ (24h)",
              "cyber_threats": "🛡️ Cyber threats — actively exploited", "markets": "📈 Markets"}
    cards = []
    for key, label in labels.items():
        items = d["sections"].get(key, [])
        rows = "".join(
            f"<li>{('<a href='+chr(34)+e(i['link'])+chr(34)+'>'+e(i['title'])+'</a>') if i.get('link') else e(i['title'])}"
            f"<div class=meta>{e(i['source'])} {e(i.get('published',''))}</div>"
            "</li>"
            for i in items) or "<li>Feed unavailable right now (fail-soft).</li>"
        cards.append(f"<div class=card><h2>{label}</h2><ul>{rows}</ul></div>")
    return ("<!doctype html><meta charset=utf-8><title>World elf — North Pole Post</title>"
            "<meta name=viewport content='width=device-width,initial-scale=1'>"
            "<style>body{font-family:Georgia,serif;background:#0b3d2e;color:#fff8e7;margin:0;padding:16px 20px 40px}"
            ".card{background:#fff8e7;color:#17301f;border-radius:14px;padding:14px 16px;margin:12px 0}"
            "a{color:#b3122e}.meta{font-size:13px;opacity:.75}"
            "li{margin:10px 0}pre{white-space:pre-wrap}</style>"
            "<h1>🌍 World elf — crazy stuff happening now</h1>"
            f"<p>Live public feeds fetched {e(d['fetched_at'])} · sources: {e(', '.join(d['sources']))} · "
            "<a style='color:#ffd166' href='/'>← North Pole Post</a> · <a style='color:#ffd166' href='/api/world'>raw JSON</a></p>"
            + santa_block(d) + continent_buttons()
            + f"<div class=card><h2>🧝 Elf brief</h2><pre>{e(d['brief'])}</pre></div>"
            + "".join(cards) +
            "<p>Headlines link to their source. Public feeds only, nothing embedded.</p>" + BUSY_JS)


def topic_news(topic, limit=8):
    """Specific news per question: Google News RSS search (keyless),
    Bing News RSS fallback, plus matching items from world feeds."""
    items = _rss("https://news.google.com/rss/search?q=" + quote(topic) +
                 "&hl=en-US&gl=US&ceid=US:en", "Google News", limit)
    if not items:
        items = _rss("https://www.bing.com/news/search?q=" + quote(topic) +
                     "&format=rss", "Bing News", limit)
    seen = {i["title"].lower() for i in items}
    try:
        d = world_events()
        words = [w for w in re.findall(r"[a-z0-9]+", topic.lower()) if len(w) > 2]
        for sec in d["sections"].values():
            for it in sec:
                if it["title"].lower() not in seen and any(w in it["title"].lower() for w in words):
                    items.append(it); seen.add(it["title"].lower())
    except Exception as e:
        log("topic world filter skipped:", e)
    return items[:limit]

# ---------- watch elf: tell me what changed ----------
# The real-need feature: you name a topic once (China, Bitcoin, a CVE,
# a company), the elf stores it on the Sprite disk, and every check
# answers one question — what is NEW since last time? Headline diff
# against everything seen before, no fluff, no re-reading the same feed.
WATCH_CAP = 12
# Preset-only by design (Mike, Dec 29): no open box anywhere. If the
# elf is not ready for anything a person can type, it does not offer
# a place to type it. Buttons only — every button is a known path.
WATCH_PRESETS = ["China", "Bitcoin", "Cyber threats", "Earthquakes", "AI"]

def watch_preset_buttons():
    return ("<form method=POST action=/watch/add>"
            + "".join(f"<button type=submit name=topic value='{t}'>👁️ Watch {t}</button>"
                      for t in WATCH_PRESETS)
            + "</form>")

def _norm_title(t):
    return re.sub(r"[^a-z0-9]+", " ", (t or "").lower()).strip()

def list_watches():
    with db() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT id,topic,created_ts,last_checked_ts,last_items,last_new "
            "FROM watches ORDER BY created_ts ASC")]
    for r in rows:
        r["last_items"] = json.loads(r["last_items"] or "[]")
        r["last_new"] = json.loads(r["last_new"] or "[]")
    return rows

def add_watch(topic):
    topic = re.sub(r"\s+", " ", (topic or "").strip())[:80]
    match = [t for t in WATCH_PRESETS if t.lower() == topic.lower()]
    if not match:
        return None, ("Pick a watch button: " + ", ".join(WATCH_PRESETS) + ".")
    topic = match[0]
    with db() as c:
        existing = c.execute("SELECT id FROM watches WHERE topic=? COLLATE NOCASE",
                             (topic,)).fetchone()
        if existing:
            return existing[0], f"Already watching {topic}."
        count = c.execute("SELECT COUNT(*) FROM watches").fetchone()[0]
        if count >= WATCH_CAP:
            return None, f"Watch list full ({WATCH_CAP}). Remove one first."
        cur = c.execute("INSERT INTO watches(topic,created_ts) VALUES(?,?)",
                        (topic, time.time()))
        c.commit()
        return cur.lastrowid, f"Watching {topic}. First check sets the baseline."

def remove_watch(watch_id):
    with db() as c:
        cur = c.execute("DELETE FROM watches WHERE id=?", (watch_id,))
        c.commit()
        return cur.rowcount > 0

def check_watch(row, items=None):
    """Fetch latest for one watch, diff vs seen titles, persist.
    items injectable for tests. Returns dict with new/baseline."""
    if items is None:
        items = topic_news(row["topic"], limit=8)
    with db() as c:
        cur = c.execute("SELECT seen,last_checked_ts FROM watches WHERE id=?",
                        (row["id"],)).fetchone()
        seen = set(json.loads(cur[0] or "[]")) if cur else set()
        prev_checked = cur[1] if cur else None
    baseline = not seen
    new_items = [i for i in items if _norm_title(i["title"]) not in seen]
    seen |= {_norm_title(i["title"]) for i in items}
    now = time.time()
    with db() as c:
        c.execute("UPDATE watches SET last_checked_ts=?,seen=?,last_items=?,last_new=? WHERE id=?",
                  (now, json.dumps(sorted(seen)[-300:]), json.dumps(items),
                   json.dumps([] if baseline else new_items), row["id"]))
        c.commit()
    return {"id": row["id"], "topic": row["topic"], "items": items,
            "new": [] if baseline else new_items, "baseline": baseline,
            "prev_checked_ts": prev_checked, "checked_ts": now}

def check_all_watches(stale_after=None):
    """Check every watch (parallel fetch). stale_after seconds: skip
    watches checked more recently than that (brief/check-in path)."""
    rows = list_watches()
    now = time.time()
    results = []
    todo = []
    for r in rows:
        if stale_after and r["last_checked_ts"] and now - r["last_checked_ts"] < stale_after:
            results.append({"id": r["id"], "topic": r["topic"], "items": r["last_items"],
                            "new": r["last_new"], "baseline": False,
                            "prev_checked_ts": r["last_checked_ts"],
                            "checked_ts": r["last_checked_ts"], "cached": True})
        else:
            todo.append(r)
    if todo:
        with ThreadPoolExecutor(max_workers=min(6, len(todo))) as ex:
            futs = {ex.submit(check_watch, r): r for r in todo}
            for f, r in futs.items():
                try:
                    results.append(f.result(timeout=30))
                except Exception as e:
                    log("watch check", r["topic"], "failed:", e)
                    results.append({"id": r["id"], "topic": r["topic"],
                                    "items": r["last_items"], "new": [],
                                    "baseline": False, "error": str(e)[:200],
                                    "prev_checked_ts": r["last_checked_ts"],
                                    "checked_ts": r["last_checked_ts"]})
    order = {r["id"]: n for n, r in enumerate(rows)}
    results.sort(key=lambda r: order.get(r["id"], 99))
    return results

def watch_changes_text(results=None, stale_after=1800):
    """Plain-English what-changed block for brief / check-in / ask."""
    if results is None:
        results = check_all_watches(stale_after=stale_after)
    if not results:
        return "👁️ Watch elf: nothing on the watch list yet. Tap a watch button at /watch and I'll tell you what changes."
    lines = ["👁️ WATCH ELF — what changed"]
    for r in results:
        when = (time.strftime("%b %d %H:%M UTC", time.gmtime(r["prev_checked_ts"]))
                if r.get("prev_checked_ts") else None)
        if r.get("baseline"):
            lines.append(f"• {r['topic']}: baseline set, {len(r['items'])} headline(s) on file. Next check shows only what's new.")
        elif r["new"]:
            lines.append(f"• {r['topic']}: {len(r['new'])} NEW since {when or 'last check'}:")
            for i in r["new"][:5]:
                lines.append(f"  - {i['title']} ({i['source']})")
        else:
            lines.append(f"• {r['topic']}: nothing new since {when or 'last check'}.")
    return "\n".join(lines)

def watch_page(msg=""):
    e = html_escape
    rows = list_watches()
    cards = []
    for r in rows:
        checked = (time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(r["last_checked_ts"]))
                   if r["last_checked_ts"] else "never")
        new_titles = {_norm_title(i["title"]) for i in r["last_new"]}
        if r["last_new"]:
            change = f"<b>🆕 {len(r['last_new'])} new at last check</b>"
        elif r["last_checked_ts"]:
            change = "Nothing new at last check."
        else:
            change = "Not checked yet — hit Check now."
        items = "".join(
            f"<li>{'🆕 ' if _norm_title(i['title']) in new_titles else ''}"
            f"{('<a href='+chr(34)+e(i['link'])+chr(34)+'>'+e(i['title'])+'</a>') if i.get('link') else e(i['title'])}"
            f"<div class=meta>{e(i['source'])} {e(i.get('published',''))}</div></li>"
            for i in r["last_items"]) or "<li>No headlines yet.</li>"
        cards.append(
            f"<div class=card><h2>👁️ {e(r['topic'])}</h2>"
            f"<div class=meta>last checked {checked} · {change}</div>"
            f"<ul>{items}</ul>"
            f"<form method=POST action=/watch/remove>"
            f"<button type=submit name=id value={r['id']}>Stop watching</button></form></div>")
    if not cards:
        cards.append("<div class=card>No watches yet. Tap a watch "
                     "button above and the elf tells you what changed, "
                     "so you never re-read the same feed twice.</div>")
    return ("<!doctype html><meta charset=utf-8><title>Watch elf — North Pole Post</title>"
            "<meta name=viewport content='width=device-width,initial-scale=1'>"
            "<style>body{font-family:Georgia,serif;background:#0b3d2e;color:#fff8e7;margin:0;padding:16px 20px 40px}"
            ".card{background:#fff8e7;color:#17301f;border-radius:14px;padding:14px 16px;margin:12px 0}"
            "button{background:#e63946;color:#fff;border:0;padding:10px 18px;font-size:16px;border-radius:999px;cursor:pointer;margin:8px 0}"
            "a{color:#b3122e}.meta{font-size:13px;opacity:.75}li{margin:10px 0}</style>"
            "<h1>👁️ Watch elf — what changed?</h1>"
            "<p>Tap a topic once. The elf remembers every headline it has "
            "seen and only surfaces what's new. The 9 AM check-in includes "
            "watch changes. <a style='color:#ffd166' href='/'>← North Pole Post</a> · "
            "<a style='color:#ffd166' href='/world'>🌍 World elf</a></p>"
            + (f"<div class=card><b>{e(msg)}</b></div>" if msg else "")
            + "<div class=card><b>Watch a topic</b>"
            + watch_preset_buttons()
            + "<form method=POST action=/watch/check>"
              "<button type=submit>🔄 What changed?</button></form></div>"
            + "".join(cards) + BUSY_JS)

# ---------- ask intents: time / price (real answers, no note dumps) ----------
_PLACE_TZ = {
    "china": ("Beijing, China", "Asia/Shanghai"), "beijing": ("Beijing, China", "Asia/Shanghai"),
    "shanghai": ("Shanghai, China", "Asia/Shanghai"), "hong kong": ("Hong Kong", "Asia/Hong_Kong"),
    "taiwan": ("Taipei, Taiwan", "Asia/Taipei"), "japan": ("Tokyo, Japan", "Asia/Tokyo"),
    "tokyo": ("Tokyo, Japan", "Asia/Tokyo"), "korea": ("Seoul, South Korea", "Asia/Seoul"),
    "south korea": ("Seoul, South Korea", "Asia/Seoul"), "seoul": ("Seoul, South Korea", "Asia/Seoul"),
    "india": ("New Delhi, India", "Asia/Kolkata"), "delhi": ("New Delhi, India", "Asia/Kolkata"),
    "mumbai": ("Mumbai, India", "Asia/Kolkata"), "pakistan": ("Karachi, Pakistan", "Asia/Karachi"),
    "bangladesh": ("Dhaka, Bangladesh", "Asia/Dhaka"), "singapore": ("Singapore", "Asia/Singapore"),
    "thailand": ("Bangkok, Thailand", "Asia/Bangkok"), "bangkok": ("Bangkok, Thailand", "Asia/Bangkok"),
    "vietnam": ("Ho Chi Minh City, Vietnam", "Asia/Ho_Chi_Minh"),
    "indonesia": ("Jakarta, Indonesia", "Asia/Jakarta"), "jakarta": ("Jakarta, Indonesia", "Asia/Jakarta"),
    "malaysia": ("Kuala Lumpur, Malaysia", "Asia/Kuala_Lumpur"),
    "philippines": ("Manila, Philippines", "Asia/Manila"), "manila": ("Manila, Philippines", "Asia/Manila"),
    "dubai": ("Dubai, UAE", "Asia/Dubai"), "uae": ("Dubai, UAE", "Asia/Dubai"),
    "saudi arabia": ("Riyadh, Saudi Arabia", "Asia/Riyadh"), "israel": ("Jerusalem, Israel", "Asia/Jerusalem"),
    "turkey": ("Istanbul, Turkey", "Europe/Istanbul"), "istanbul": ("Istanbul, Turkey", "Europe/Istanbul"),
    "russia": ("Moscow, Russia", "Europe/Moscow"), "moscow": ("Moscow, Russia", "Europe/Moscow"),
    "uk": ("London, UK", "Europe/London"), "united kingdom": ("London, UK", "Europe/London"),
    "england": ("London, UK", "Europe/London"), "london": ("London, UK", "Europe/London"),
    "ireland": ("Dublin, Ireland", "Europe/Dublin"), "france": ("Paris, France", "Europe/Paris"),
    "paris": ("Paris, France", "Europe/Paris"), "germany": ("Berlin, Germany", "Europe/Berlin"),
    "berlin": ("Berlin, Germany", "Europe/Berlin"), "spain": ("Madrid, Spain", "Europe/Madrid"),
    "italy": ("Rome, Italy", "Europe/Rome"), "rome": ("Rome, Italy", "Europe/Rome"),
    "netherlands": ("Amsterdam, Netherlands", "Europe/Amsterdam"),
    "switzerland": ("Zurich, Switzerland", "Europe/Zurich"),
    "ukraine": ("Kyiv, Ukraine", "Europe/Kyiv"), "poland": ("Warsaw, Poland", "Europe/Warsaw"),
    "egypt": ("Cairo, Egypt", "Africa/Cairo"), "cairo": ("Cairo, Egypt", "Africa/Cairo"),
    "nigeria": ("Lagos, Nigeria", "Africa/Lagos"), "lagos": ("Lagos, Nigeria", "Africa/Lagos"),
    "south africa": ("Johannesburg, South Africa", "Africa/Johannesburg"),
    "kenya": ("Nairobi, Kenya", "Africa/Nairobi"),
    "australia": ("Sydney, Australia", "Australia/Sydney"), "sydney": ("Sydney, Australia", "Australia/Sydney"),
    "new zealand": ("Auckland, New Zealand", "Pacific/Auckland"),
    "brazil": ("Sao Paulo, Brazil", "America/Sao_Paulo"), "sao paulo": ("Sao Paulo, Brazil", "America/Sao_Paulo"),
    "argentina": ("Buenos Aires, Argentina", "America/Argentina/Buenos_Aires"),
    "chile": ("Santiago, Chile", "America/Santiago"), "colombia": ("Bogota, Colombia", "America/Bogota"),
    "peru": ("Lima, Peru", "America/Lima"), "mexico": ("Mexico City, Mexico", "America/Mexico_City"),
    "mexico city": ("Mexico City, Mexico", "America/Mexico_City"),
    "canada": ("Toronto, Canada", "America/Toronto"), "toronto": ("Toronto, Canada", "America/Toronto"),
    "vancouver": ("Vancouver, Canada", "America/Vancouver"),
    "new york": ("New York, USA", "America/New_York"), "miami": ("Miami, USA", "America/New_York"),
    "florida": ("Florida, USA", "America/New_York"), "atlanta": ("Atlanta, USA", "America/New_York"),
    "chicago": ("Chicago, USA", "America/Chicago"), "texas": ("Texas, USA", "America/Chicago"),
    "houston": ("Houston, USA", "America/Chicago"), "dallas": ("Dallas, USA", "America/Chicago"),
    "denver": ("Denver, USA", "America/Denver"), "phoenix": ("Phoenix, USA", "America/Phoenix"),
    "los angeles": ("Los Angeles, USA", "America/Los_Angeles"),
    "california": ("California, USA", "America/Los_Angeles"),
    "san francisco": ("San Francisco, USA", "America/Los_Angeles"),
    "seattle": ("Seattle, USA", "America/Los_Angeles"),
    "hawaii": ("Honolulu, Hawaii", "Pacific/Honolulu"), "alaska": ("Anchorage, Alaska", "America/Anchorage"),
    "usa": ("New York, USA (Eastern)", "America/New_York"),
    "united states": ("New York, USA (Eastern)", "America/New_York"),
    "america": ("New York, USA (Eastern)", "America/New_York"),
}

def time_in_place(question_low):
    """'What time is it in China?' -> real local time. None if no match."""
    m = re.search(r"\b(?:time|date|day|clock)\b.*?\bin\s+([a-z][a-z .'-]{1,40}?)[?.!]*$", question_low)
    if not m:
        m = re.search(r"^([a-z][a-z .'-]{1,40}?)\s+(?:time|date)\b", question_low)
    if not m:
        return None
    place = m.group(1).strip().strip(".")
    hit = _PLACE_TZ.get(place)
    if not hit:  # longest known place contained in the phrase
        for name in sorted(_PLACE_TZ, key=len, reverse=True):
            if re.search(r"\b" + re.escape(name) + r"\b", place):
                hit = _PLACE_TZ[name]; break
    if not hit:
        return ("unknown", place)
    label, tz = hit
    try:
        from zoneinfo import ZoneInfo
        from datetime import datetime
        now = datetime.now(ZoneInfo(tz))
        et = datetime.now(ZoneInfo("America/New_York"))
        return ("ok", f"🕐 {label}: {now.strftime('%A, %B %d, %Y — %I:%M %p')} {now.tzname()} "
                      f"(UTC{now.strftime('%z')[:3]}:{now.strftime('%z')[3:]}). "
                      f"For comparison, New York is {et.strftime('%I:%M %p')} {et.tzname()}.")
    except Exception as e:
        log("time_in_place failed:", e)
        return ("unknown", place)

_CRYPTO = {"bitcoin": "BTC", "btc": "BTC", "ethereum": "ETH", "eth": "ETH",
           "solana": "SOL", "sol": "SOL"}

def crypto_price(question_low):
    if not re.search(r"\b(price|worth|cost|trading|how much)\b", question_low):
        return None
    wanted = [sym for name, sym in _CRYPTO.items()
              if re.search(r"\b" + name + r"\b", question_low)]
    if not wanted:
        return None
    rows = [i for i in _markets() if i["title"].split(" ")[0] in set(wanted)]
    if not rows:
        return "Price feed unavailable right now (CoinGecko, fail-soft). Try again in a minute."
    return "💰 " + "\n💰 ".join(i["title"] + " (CoinGecko, live)" for i in rows)

CONTINENTS = ["Asia", "North America", "Europe", "Africa",
              "South America", "Oceania", "Middle East"]

def continent_buttons():
    return ("<div class=card><b>🧝 News elf</b><div>Before I get on Santa's sleigh "
            "I check what's coming my way. Pick a part of the world:</div><div>"
            + "".join(f"<a href='/ask?q={quote(c + ' news')}'><button type=button>{c}</button></a>"
                      for c in CONTINENTS)
            + "</div><div class=meta>Tap one for that region's latest headlines.</div></div>")

# ---------- ask the elf ----------
def ask_elf(question):
    """Answer with live context: notes/tasks, world feed, GitHub — routed
    by what the question is about. Source labeled rules vs model.
    Q&A saved as a note so the elf remembers being asked."""
    q = (question or "").strip()[:500]
    if not q:
        return {"ok": False, "error": "Ask me something — e.g. What are my open tasks?"}
    low = q.lower()
    sources, parts = [], []
    # Time/date in a place, crypto price: direct real answers first.
    t = time_in_place(low)
    if t and t[0] == "ok":
        parts.append(t[1]); sources.append("timezone database (zoneinfo)")
    elif t and t[0] == "unknown":
        parts.append(f"I don't have a timezone for '{t[1]}' yet. Try a major city or country — "
                     "China, London, Tokyo, Dubai, Sydney — or tap a continent below for news.")
        sources.append("timezone database (zoneinfo)")
    if not parts:
        cp = crypto_price(low)
        if cp:
            parts.append(cp); sources.append("CoinGecko live price")
    # Watch elf commands through Ask: "watch China", "what changed?",
    # "my watches", "stop watching Bitcoin".
    m_add = re.match(r"(?:please\s+)?(?:start\s+)?watch(?:ing)?\s+(.+?)[?.!]*$", low)
    m_stop = re.match(r"(?:stop\s+watching|unwatch|remove\s+watch)\s+(.+?)[?.!]*$", low)
    if m_stop:
        topic = m_stop.group(1).strip()
        hit = [r for r in list_watches() if r["topic"].lower() == topic]
        if hit and remove_watch(hit[0]["id"]):
            parts.append(f"Stopped watching {hit[0]['topic']}.")
        else:
            parts.append(f"Not watching '{topic}'. Current watches: "
                         + (", ".join(r["topic"] for r in list_watches()) or "none"))
        sources.append("watch elf (/watch)")
    elif m_add and not re.search(r"\b(list|changed|new)\b", low):
        topic = q[m_add.start(1):m_add.end(1)].strip()
        wid, msg = add_watch(topic)
        if wid:
            row = [r for r in list_watches() if r["id"] == wid][0]
            res = check_watch(row)
            top = "\n".join(f"• {i['title']} ({i['source']})" for i in res["items"][:5])
            parts.append(msg + ("\nLatest:\n" + top if top else "\nNo headlines found yet.")
                         + "\nAsk 'what changed?' anytime, or see /watch.")
        else:
            parts.append(msg)
        sources.append("watch elf (/watch) + topic news search")
    elif re.search(r"\b(what changed|what'?s new|my watches|watch list|watching)\b", low):
        parts.append(watch_changes_text(check_all_watches()))
        sources.append("watch elf (/watch) — headline diff vs last check")
    wants_tasks = bool(re.search(r"\b(task|todo|to-do|open|next stitch|brief|remind|due|today)\b", low))
    wants_world = bool(re.search(r"\b(world|news|happening|market|bitcoin|btc|eth|crypto|quake|earthquake|cyber|threat|headline)\b", low))
    wants_github = bool(re.search(r"\b(github|repo|repos|stars|profile)\b", low))
    if not parts and wants_tasks:
        notes = [n for n in list_notes(limit=40) if not n["done"]]
        tasks = [n for n in notes if n["kind"] in ("task", "reminder")]
        lines = [f"- #{n['id']} [{n['kind']}] {n['text']}" + (f" (due {n['due']})" if n["due"] else "")
                 for n in tasks[:12]]
        parts.append("Open tasks/reminders:\n" + ("\n".join(lines) if lines else "None open. Workshop is quiet."))
        try:
            ns = next_stitch()
            parts.append(f"NEXT STITCH: {ns['action']} ({ns['why']})")
        except Exception as e:
            log("ask next_stitch skipped:", e)
        sources.append("your notes/tasks")
    if not parts and wants_world:
        try:
            stop = {"what","whats","is","are","the","news","happening","focus","on","about",
                    "latest","tell","me","in","world","today","show","give","any","update","updates"}
            topic_words = [w for w in re.findall(r"[A-Za-z0-9]+", q) if w.lower() not in stop]
            topic = " ".join(topic_words).strip()
            if topic:
                items = topic_news(topic)
                if items:
                    lines = [f"📰 {topic} — latest matching headlines:"]
                    for i in items:
                        lines.append(f"• {i['title']}\n  {i['source']} {i.get('published','')}"
                                     + (f"\n  {i['link']}" if i.get("link") else "")
)
                    parts.append("\n".join(lines))
                    sources.append(f"topic news search: {topic} (Google/Bing News RSS + world feeds)")
                else:
                    d = world_events()
                    parts.append(f"No matching headlines for '{topic}' right now. General brief:\n" + d["brief"])
                    sources.append("live world feed (BBC/USGS/CISA/CoinGecko)")
            else:
                d = world_events()
                parts.append(d["brief"] + f"\n(fetched {d['fetched_at']}, full feed at /world)")
                sources.append("live world feed (BBC/USGS/CISA/CoinGecko)")
        except Exception as e:
            log("ask world skipped:", e)
    if not parts and wants_github:
        try:
            gh = github_profile()
            if gh.get("connected"):
                r = gh.get("repo") or {}
                parts.append(f"GitHub connector connected. Agent repo {r.get('name')}: "
                             f"{r.get('stars')} stars, {r.get('language')}, "
                             f"updated {(r.get('updated_at') or '')[:10]}.")
                sources.append("live GitHub via Sprites connector")
        except Exception as e:
            log("ask github skipped:", e)
    if not parts:
        ans, via = ask(q if q.endswith("?") else q + "?")
        if ans.startswith("Nothing matching"):
            ans = ("I can't answer that yet — plainly, I don't have it. "
                   "What I can do right now: your open tasks, news on any "
                   "topic or continent (buttons below), time in a place "
                   "('What time is it in China?'), Bitcoin/ETH/SOL price, "
                   "and watching a topic for changes ('watch China').")
            via = "rules"
        parts.append(ans)
        sources.append("your notes")
        via_label = via
    else:
        ctx = "\n\n".join(parts)
        ans, via = brain(f"Answer the user's question using only this live context. Be tight and useful.\n\n{ctx}\n\nQuestion: {q}")
        if ans and via != "error":
            parts = [ans]
            via_label = via
        else:
            via_label = "rules"
    answer = "\n\n".join(parts)
    saved_id = None
    try:
        saved_id, _k, _d = add_note(f"Q: {q} — A: {answer[:300]}", kind="question")
    except Exception as e:
        log("ask save skipped:", e)
    return {"ok": True, "question": q, "answer": answer, "via": via_label,
            "sources": sources, "saved_note_id": saved_id}

def ask_page(question):
    e = html_escape
    r = ask_elf(question)
    if not r.get("ok"):
        body = f"<div class=card><h2>🧝 News elf</h2><p>{e(r['error'])}</p></div>"
    else:
        src = ", ".join(r["sources"]) or "your notes"
        via = "model connector" if r["via"] != "rules" else "local rules (no model connector granted)"
        body = (f"<div class=card><h2>🧝 {e(r['question'])}</h2>"
                f"<pre>{e(r['answer'])}</pre>"
                f"<div class=meta>Answered from: {e(src)} · via {e(via)}"
                + (f" · saved as note #{r['saved_note_id']}" if r.get("saved_note_id") else "")
                + "</div></div>")
    return ("<!doctype html><meta charset=utf-8><title>News elf — North Pole Post</title>"
            "<meta name=viewport content='width=device-width,initial-scale=1'>"
            "<style>body{font-family:Georgia,serif;background:#0b3d2e;color:#fff8e7;margin:0;padding:16px 20px 40px}"
            ".card{background:#fff8e7;color:#17301f;border-radius:14px;padding:14px 16px;margin:12px 0}"
            "button{background:#e63946;color:#fff;border:0;padding:10px 18px;font-size:16px;border-radius:999px;cursor:pointer;margin:8px 8px 8px 0}"
            "a{color:#ffd166}.meta{font-size:13px;opacity:.75}pre{white-space:pre-wrap;font-family:Georgia,serif}</style>"
            "<h1>🧝 News elf</h1>"
            + continent_buttons() + body +
            "<p><a href='/'>← North Pole Post</a> · <a href='/world'>🌍 World elf</a></p>" + BUSY_JS)


# ---------- pass 3 extras ----------
def status():
    ev = evidence()
    return {"agent": "north-pole-post", "live": True,
            "uptime_s": int(time.time() - STARTED),
            "features": ["notes/tasks/reminders/tags", "daily brief + NEXT STITCH",
                         "GitHub issue sync (done closes issue)", "ugly sweater knitter",
                         "cardwall publish/read-back", "voice in/out (browser)",
                         "scheduled elf check-in (Sprites automation)",
                         "multi-connector brain (lights up if a model connector is granted)", "picture card /card.svg", "little video /video + /demo.mp4", "browser voice call to the elf (real phone call needs Twilio account+number, not faked)",
                         "/api/evidence checkable claims", "world elf /world + /api/world (live BBC/USGS/CISA/CoinGecko public feeds)", "news elf continent buttons (Asia/North America/Europe/Africa/South America/Oceania/Middle East headlines)", "watch elf /watch + /api/watch (preset topic buttons only, no free-text boxes anywhere, watches stored on disk, headline diff = what changed since last check, in 9am check-in)", "Santa mood globe (server-rendered SVG, mood from counted headline signals, counts shown)"],
            "evidence": ev}

def elf_checkin():
    """Scheduled daily check-in: sync tasks, post brief as GitHub issue.
    Run by a Sprites automation (cron, wakes the Sprite) — the agent
    works while its owner sleeps. Deduped per day via issue title search."""
    conn = github_conn()
    brief, via = daily_brief()
    sync = sync_tasks()
    if not conn:
        return {"ok": False, "error": "GitHub connector not granted", "brief": brief, "sync": sync}
    today = time.strftime("%Y-%m-%d")
    title = f"🎄 Elf check-in {today}"
    try:
        existing = gateway_call(conn, f"repos/{CARDWALL_REPO}/issues?state=all&per_page=30", timeout=15)
        for i in existing if isinstance(existing, list) else []:
            if i.get("title") == title:
                return {"ok": True, "deduped": True, "issue": i.get("html_url"), "sync": sync}
        svg_url = PUBLIC_URL + "/sweater.svg?msg=" + quote("Elf check-in " + today)
        body = ("![sweater](" + svg_url + ")\n\nPosted by North Pole Post on a "
                "Sprites automation schedule — no human awake, credential never "
                "on the Sprite.\n\n```\n" + brief + "\n```\n\nLive: " + PUBLIC_URL)
        out = gateway_call(conn, f"repos/{CARDWALL_REPO}/issues", "POST",
                           {"title": title, "body": body}, timeout=20)
        return {"ok": bool(out.get("html_url")), "issue": out.get("html_url"),
                "number": out.get("number"), "sync": sync, "via": via}
    except Exception as e:
        log("elf checkin failed (fail-soft):", e)
        return {"ok": False, "error": str(e)[:300], "sync": sync}

def github_sweater():
    gh = github_profile()
    if not gh.get("connected"):
        return knit_sweater("GitHub not connected yet")
    r = gh.get("repo") or {}
    msg = f"{r.get('name')} · {r.get('stars')} stars · {r.get('language')} · live via GitHub connector"
    return knit_sweater(msg)


def brief_card_svg():
    """1200x630 share picture card: brief + next stitch + sweater palette."""
    brief, _ = daily_brief()
    ns = next_stitch()
    gh = github_profile()
    lines = [l for l in brief.split("\n") if l.strip()][:7]
    body = "".join(f'<text x="70" y="{250+i*42}" font-family="Georgia,serif" font-size="30" fill="#fff8e7">{xml_escape(l[:58])}</text>' for i,l in enumerate(lines))
    lights = "".join(f'<circle cx="{60+i*52}" cy="52" r="13" fill="{c}"><animate attributeName="opacity" values="0.25;1;0.25" dur="1.2s" begin="{i/6:.1f}s" repeatCount="indefinite"/></circle>' for i,c in enumerate(["#e63946","#ffd166","#06d6a0","#118ab2","#f72585"]*5))
    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1200 630">
<rect width="1200" height="630" fill="#0b3d2e"/>{lights}
<text x="70" y="140" font-family="Georgia,serif" font-size="64" font-weight="bold" fill="#fff8e7">🎄 North Pole Post</text>
<text x="70" y="195" font-family="Georgia,serif" font-size="30" fill="#ffd166">personal agent on a Fly Sprite · GitHub connector live</text>
{body}
<rect x="60" y="520" width="1080" height="70" rx="16" fill="#e63946"/>
<text x="85" y="565" font-family="Georgia,serif" font-size="30" fill="#fff">NEXT STITCH: {xml_escape(ns["action"][:62])}</text>
</svg>"""

VIDEO_PAGE = """<!doctype html><meta charset=utf-8><title>North Pole Post video</title>
<meta name=viewport content="width=device-width,initial-scale=1">
<style>body{font-family:Georgia,serif;background:#0b3d2e;color:#fff8e7;margin:0;padding:20px;text-align:center}
video,img{max-width:min(960px,96vw);border-radius:16px}a{color:#ffd166}</style>
<h1>🎄 North Pole Post — little video</h1>
<video controls autoplay muted loop playsinline src="/demo.mp4"></video>
<p>Animated brief card, generated by the elf. <a href="/card.svg">Share picture card</a> · <a href="/">Open agent</a></p>
<img src="/card.svg" alt="brief card">"""

STATUS_PAGE = """<!doctype html><meta charset=utf-8><title>North Pole Post status</title>
<meta name=viewport content="width=device-width,initial-scale=1">
<style>body{font-family:Georgia,serif;background:#0b3d2e;color:#fff8e7;margin:0;padding:20px}
.card{background:#fff8e7;color:#17301f;border-radius:14px;padding:14px 16px;margin:12px 0;white-space:pre-wrap;word-break:break-word}
a{color:#ffd166}</style>
<h1>🎄 North Pole Post — live status</h1>
<p>Every claim below is fetched live from the agent. <a href="/">Open the agent</a> · <a href="/api/evidence">raw evidence JSON</a></p>
<div id=s class=card>Checking…</div>
<script>fetch('/api/status').then(r=>r.json()).then(d=>{
s.textContent=JSON.stringify(d,null,2)}).catch(e=>s.textContent='Error '+e)</script>"""

# ---------- HTTP + better UI ----------
PAGE = """<!doctype html>
<meta charset=utf-8>
<title>North Pole Post</title><!-- v2026-12-29-jsfix -->
<meta name=viewport content="width=device-width,initial-scale=1">
<style>
body{font-family:Georgia,serif;background:#0b3d2e;color:#fff8e7;margin:0;padding:16px 20px 40px}
h1{font-size:clamp(32px,6vw,48px);margin:8px 0}
.lights span{display:inline-block;width:12px;height:12px;border-radius:50%;margin:1px;animation:b 1.1s infinite alternate}
@keyframes b{from{opacity:.2}to{opacity:1}}
button{background:#e63946;color:#fff;border:0;padding:10px 18px;font-size:16px;border-radius:999px;cursor:pointer;margin:4px 6px 4px 0}
.card{background:#fff8e7;color:#17301f;border-radius:14px;padding:14px 16px;margin:12px 0;white-space:pre-wrap}
.note{background:#fff;color:#17301f;border-left:6px solid #e63946;padding:10px 12px;margin:8px 0;border-radius:8px}
.note.done{opacity:.55;text-decoration:line-through}
.meta{font-size:13px;opacity:.8}
small{opacity:.8}
label{display:block;font-weight:bold;margin:10px 0 4px}
button:disabled{opacity:.6}
.result{scroll-margin-top:14px}
#toast{position:fixed;left:50%;bottom:18px;transform:translateX(-50%);background:#ffd166;color:#17301f;font-weight:bold;padding:12px 20px;border-radius:999px;box-shadow:0 6px 24px rgba(0,0,0,.45);z-index:99;display:none;max-width:92vw;text-align:center}
</style>
<div class=lights id=l></div>
<h1>🎄 North Pole Post</h1>
<p>Your personal filing elf on a Fly.io Sprite. Tap a button — I file it, remind you, brief you, show your live GitHub through the Sprites connector, and knit your notes into a gloriously ugly sweater. Keys never touch the Sprite.</p>
<p><b>Try:</b> News by continent · <a href="/watch" style="color:#ffd166">Watch elf — what changed?</a> · <a href="/world" style="color:#ffd166">World elf</a> · Knit a sweater · Live evidence</p>
__SANTA__
<div class=card><b>👁️ Watch elf</b> — tap a topic once. The elf remembers every headline it has seen and only tells you what's NEW since last check. Included in the 9 AM check-in.
<form method=POST action=/watch/add>
<button type=submit name=topic value="China">👁️ Watch China</button><button type=submit name=topic value="Bitcoin">👁️ Watch Bitcoin</button><button type=submit name=topic value="Cyber threats">👁️ Watch Cyber threats</button><button type=submit name=topic value="Earthquakes">👁️ Watch Earthquakes</button><button type=submit name=topic value="AI">👁️ Watch AI</button>
</form>
<a href="/watch"><button type=button>What changed?</button></a>
</div>
<div class=card><b>🧝 News elf</b><br>Before I get on Santa's sleigh I check what's coming my way. Pick a part of the world:
<p><a href="/ask?q=Asia+news"><button type=button>Asia</button></a><a href="/ask?q=North+America+news"><button type=button>North America</button></a><a href="/ask?q=Europe+news"><button type=button>Europe</button></a><a href="/ask?q=Africa+news"><button type=button>Africa</button></a><a href="/ask?q=South+America+news"><button type=button>South America</button></a><a href="/ask?q=Oceania+news"><button type=button>Oceania</button></a><a href="/ask?q=Middle+East+news"><button type=button>Middle East</button></a></p></div>
__HOME_SUMMARY__
<div id=gh></div>
<div class=card><b>📬 File a note</b> — tap one, the elf files it:<br>
<button onclick="presetNote('Remind me to call Sam tomorrow #family',this)">⏰ Remind me tomorrow</button>
<button onclick="presetNote('Idea: hot chocolate machine for the workshop',this)">💡 File an idea</button>
<button onclick="presetNote('Gift list: check who is left to buy for',this)">🎁 Gift-list note</button>
</div>
<p>
  <button onclick=brief(this)>Daily brief</button>
  <button onclick=loadNotes(this)>Show notes</button>
  <button onclick=conns(this)>Connectors</button>
  <button onclick=knit(this)>🧶 Knit my notes into a sweater</button>
  <button onclick=publish(this)>📌 Publish sweater to GitHub cardwall</button>
  <button onclick=syncTasks(this)>✅ Sync tasks to GitHub issues</button>
  <button onclick=voiceBrief(this)>🔊 Hear the brief</button>
  <a href="/video"><button type=button>🎬 Little video</button></a>
  <a href="/card.svg"><button type=button>🖼️ Picture card</button></a>
  <button onclick=evidence(this)>🔎 Live evidence</button>
  <button onclick=ghSweater(this)>🧶 Sweater from my GitHub</button>
  <button onclick=checkin(this)>🎄 Elf check-in now</button>
  <a href="/status"><button type=button>📟 Status page</button></a>
  <a href="/world"><button type=button>🌍 World elf — live crazy stuff</button></a>
</p>
<div id=stitch class=result></div>
<div id=sweater class=result></div>
<div id=cardwall class=result></div>
<div id=out class=result aria-live=polite></div>
<div id=notes class=result></div>
<div id=toast role=status aria-live=polite></div>
<script>
const cols=['#e63946','#ffd166','#06d6a0','#118ab2','#f72585'];
l.innerHTML=Array.from({length:36},(_,i)=>`<span style="background:${cols[i%5]};animation-delay:${i/8}s"></span>`).join('');
async function j(u,o){const r=await fetch(u,o);return r.json()}
function esc(x){return String(x).replace(/&/g,'&amp;').replace(/</g,'&lt;')}
let toastTimer=null;
function toast(msg,hold){
  const t=document.getElementById('toast'); t.textContent=msg; t.style.display='block';
  clearTimeout(toastTimer);
  if(!hold) toastTimer=setTimeout(()=>{t.style.display='none'},2600);
}
function reveal(el){
  if(!el) return;
  el.scrollIntoView({behavior:'smooth',block:'start'});
  setTimeout(()=>el.scrollIntoView({behavior:'smooth',block:'start'}),120);
}
function busy(btn){
  if(!btn) return function(){};
  const orig=btn.innerHTML;
  btn.disabled=true; btn.setAttribute('aria-busy','true'); btn.innerHTML='⏳ Working…';
  toast('⏳ Working…',true);
  return function(){btn.disabled=false;btn.removeAttribute('aria-busy');btn.innerHTML=orig};
}
function show(x,scroll){
  out.innerHTML='<div class=card>'+esc(x)+'</div>';
  if(scroll){reveal(out);toast('✅ Done — result here');}
}
function loading(msg){out.innerHTML='<div class=card>⏳ '+esc(msg)+'</div>';reveal(out);}
async function presetNote(v,btn){
  const done=busy(btn); loading('Posting…');
  try{
    const r=await j('/api/note',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text:v})});
    await loadNotes(); show(r.reply||JSON.stringify(r),true);
  }catch(e){show('Error: '+e,true)}finally{done()}
}
async function brief(btn){
  const done=busy(btn); if(btn)loading('Getting your brief…');
  try{const r=await j('/api/brief'); show(r.brief+'\\n\\n(via '+r.via+')',!!btn)}
  catch(e){show('Error: '+e,true)}finally{done()}
}
async function loadNotes(btn){
  const done=busy(btn);
  if(btn){notes.innerHTML='<div class=card>⏳ Loading notes…</div>';reveal(notes);}
  try{
    const [r,wall]=await Promise.all([j('/api/notes'),j('/api/cardwall').catch(()=>({}))]);
    const repo=wall.repo||'';
    notes.innerHTML=(r.notes||[]).map(n=>
      '<div class="note'+(n.done?' done':'')+'"><b>#'+n.id+'</b> '+esc(n.text)+
      '<div class=meta>'+esc(n.kind)+(n.due?' · due '+esc(n.due):'')+
      (n.tags?' · #'+esc(n.tags.replace(/,/g,' #')):'')+
      ((n.gh_issue&&repo)?' · <a href="https://github.com/'+repo+'/issues/'+n.gh_issue+'">issue #'+n.gh_issue+'</a>':'')+
      (n.done?'':' · <a href="#" onclick="doneNote('+n.id+',this);return false">done</a>')+
      '</div></div>').join('')||'<div class=card>No notes yet.</div>';
    if(btn){reveal(notes);toast('✅ Done — notes here');}
  }catch(e){show('Error: '+e,true)}finally{done()}
}
async function doneNote(id,el){
  toast('⏳ Working…',true); if(el)el.textContent='working…';
  try{
    await j('/api/done',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:id})});
    await loadNotes(); reveal(notes); toast('✅ Done');
  }catch(e){show('Error: '+e,true)}
}
async function conns(btn){
  const done=busy(btn); if(btn)loading('Checking connectors…');
  try{const r=await j('/api/connectors'); show(JSON.stringify(r,null,2),!!btn)}
  catch(e){show('Error: '+e,true)}finally{done()}
}
async function loadGithub(){
  try{
    const r=await j('/api/github');
    if(!r.connected){gh.innerHTML='<div class=card>GitHub connector: not connected ('+esc(r.error||'')+')</div>';return}
    const repo=r.repo||{};
    gh.innerHTML='<div class=card><b>GitHub connector connected</b> · agent repo <b>'+esc(repo.name||'north-pole-post')+'</b> · ★ '+(repo.stars||0)+' · '+esc(repo.language||'')+
      '<div class=meta>live via Sprites GitHub connector — no key on this Sprite</div></div>';
  }catch(e){gh.innerHTML='<div class=card>GitHub: '+esc(e)+'</div>'}
}
async function knit(btn){
  const done=busy(btn);
  sweater.innerHTML='<div class=card>⏳ Knitting…</div>'; reveal(sweater);
  try{
    const v='';
    const r=await j('/api/sweater',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text:v})});
    sweater.innerHTML='<div class=card>'+r.svg+'<div class=meta>seeded from: '+esc(r.seed_text)+'</div></div>';
    reveal(sweater); toast('✅ Done — sweater here');
  }catch(e){sweater.innerHTML='<div class=card>Error: '+esc(e)+'</div>';reveal(sweater);}
  finally{done()}
}
async function publish(btn){
  const done=busy(btn); loading('Publishing to the cardwall…');
  try{
    const v='';
    const r=await j('/api/publish',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text:v})});
    await loadCardwall();
    if(r.ok){show('📌 On the cardwall: '+r.issue.html_url,true)}else{show('Publish failed: '+r.error,true)}
  }catch(e){show('Error: '+e,true)}finally{done()}
}
async function loadCardwall(){
  try{
    const r=await j('/api/cardwall');
    if(r.issues&&r.issues.length){
      cardwall.innerHTML='<div class=card><b>🧶 Sweater cardwall</b> ('+esc(r.repo)+')'+
        r.issues.slice(0,6).map(i=>'<div>#'+i.number+' <a href="'+esc(i.html_url)+'">'+esc(i.title)+'</a></div>').join('')+'</div>';
    }
  }catch(e){}
}
async function syncTasks(btn){
  const done=busy(btn); loading('Syncing tasks to GitHub issues…');
  try{const r=await j('/api/sync-tasks',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
    await loadNotes(); await loadCardwall();
    show(r.ok?('✅ Synced. Created '+r.created.length+' issue(s)'+(r.created.length?': '+r.created.map(c=>c.url).join(' '):'')+', already synced '+r.already_synced.length):('Sync errors: '+JSON.stringify(r.errors)),true);
  }catch(e){show('Error: '+e,true)}finally{done()}
}
async function evidence(btn){
  const done=busy(btn); if(btn)loading('Fetching live evidence…');
  try{const r=await j('/api/evidence'); show(JSON.stringify(r,null,2),!!btn);
    if(r.next_stitch) stitch.innerHTML='<div class=card>🧵 <b>Next stitch:</b> '+esc(r.next_stitch.action)+' <span class=meta>('+esc(r.next_stitch.why)+')</span></div>';
  }catch(e){show('Error: '+e,true)}finally{done()}
}
async function voiceBrief(btn){
  const done=busy(btn); if(btn)loading('Getting your brief…');
  try{const r=await j('/api/brief'); show(r.brief,!!btn);
    const u=new SpeechSynthesisUtterance(r.brief.replace(/[#*]/g,'')); u.rate=1.02; speechSynthesis.speak(u);
  }catch(e){show('Error: '+e,true)}finally{done()}
}
async function ghSweater(btn){
  const done=busy(btn);
  sweater.innerHTML='<div class=card>⏳ Knitting from GitHub…</div>'; reveal(sweater);
  try{const r=await j('/api/sweater-github');
    sweater.innerHTML='<div class=card>'+r.svg+'<div class=meta>'+esc(r.seed_text)+'</div></div>';
    reveal(sweater); toast('✅ Done — sweater here');}
  catch(e){show('Error: '+e,true)}finally{done()}
}
async function checkin(btn){
  const done=busy(btn); loading('Elf checking in…');
  try{const r=await j('/api/checkin',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
  await loadCardwall();
  show(r.ok?('🎄 Check-in posted: '+r.issue+(r.deduped?' (already posted today)':'')):('Check-in failed: '+r.error),true)}
  catch(e){show('Error: '+e,true)}finally{done()}
}
document.addEventListener('click',function(e){
  var b=e.target.closest('button'); if(!b||b.disabled) return;
  if(b.closest('a')||(b.type==='submit'&&b.form)){
    b.innerHTML='⏳ Working…'; b.setAttribute('aria-busy','true');
    b.style.opacity='.65'; b.style.pointerEvents='none'; toast('⏳ Working…',true);
  }
},true);
[loadNotes,loadGithub,loadCardwall,evidence].forEach(f=>{try{f()}catch(e){console.error(e)}});
</script>
"""

def home_summary():
    """Server-rendered first paint: useful before any JS runs."""
    try:
        notes=[n for n in list_notes(limit=40) if not n["done"]]
        tasks=[n for n in notes if n["kind"] in ("task","reminder")]
        e=html_escape
        if tasks:
            t=tasks[0]
            stitch=f"🧵 <b>Next stitch:</b> {e(t['text'])}" + (f" <span class=meta>(due {e(str(t['due']))})</span>" if t.get("due") else "")
        else:
            stitch="🧵 <b>Next stitch:</b> tap a continent or a watch button — workshop is quiet."
        recent="".join(f"<div>#{n['id']} {e(n['text'][:120])} <span class=meta>({e(n['kind'])})</span></div>" for n in notes[:3])
        return (f"<div class=card>{stitch}<div class=meta>{len(tasks)} open task(s)/reminder(s) · {len(notes)} open note(s)</div>"
                + (f"<div style='margin-top:8px'><b>Latest filed:</b>{recent}</div>" if recent else "")
                + "</div>")
    except Exception as ex:
        log("home_summary skipped:", ex)
        return "<div class=card>🧵 <b>Next stitch:</b> pick a continent above for news — notes load below.</div>"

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
            body = PAGE.replace("__HOME_SUMMARY__", home_summary()).replace("__SANTA__", santa_block()).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Pragma", "no-cache")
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
        elif u.path == "/api/github":
            self.send_json(github_profile())
        elif u.path == "/api/evidence":
            self.send_json(evidence())
        elif u.path == "/api/cardwall":
            self.send_json(cardwall_issues())
        elif u.path == "/sweater.svg":
            svg, _msg = knit_sweater(q.get("msg", [""])[0])
            body = svg.encode()
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif u.path == "/status":
            body = STATUS_PAGE.encode()
            self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
        elif u.path == "/api/status":
            self.send_json(status())
        elif u.path == "/api/sweater-github":
            svg, msg = github_sweater(); self.send_json({"svg": svg, "seed_text": msg})
        elif u.path == "/card.svg":
            body = brief_card_svg().encode()
            self.send_response(200); self.send_header("Content-Type", "image/svg+xml")
            self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
        elif u.path == "/video":
            body = VIDEO_PAGE.encode()
            self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
        elif u.path == "/demo.mp4":
            path = os.path.join(os.path.dirname(__file__), "demo.mp4")
            if os.path.exists(path):
                body = open(path, "rb").read()
                self.send_response(200); self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
            else:
                self.send_json({"error": "demo.mp4 not generated yet"}, 404)
        elif u.path == "/world":
            body = world_page().encode()
            self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
        elif u.path == "/api/world":
            d = world_events(force=q.get("force",[""])[0]=="1")
            d = dict(d); d["santa"] = santa_mood(d)
            self.send_json(d)
        elif u.path == "/watch":
            body = watch_page(q.get("msg", [""])[0][:200]).encode()
            self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
        elif u.path == "/api/watch":
            if q.get("check", [""])[0] == "1":
                res = check_all_watches()
                self.send_json({"ok": True, "watches": res,
                                "changes": watch_changes_text(res)})
            else:
                self.send_json({"ok": True, "watches": list_watches()})
        elif u.path == "/ask":
            body = ask_page(q.get("q", [""])[0]).encode()
            self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
        elif u.path == "/api/ask":
            self.send_json(ask_elf(q.get("q", [""])[0]))
        elif u.path == "/api/box/search":
            self.send_json({"box": box_search(q.get("q", [""])[0])})
        else:
            self.send_json({"error": "not found"}, 404)
    def redirect(self, path):
        self.send_response(303)
        self.send_header("Location", path)
        self.send_header("Content-Length", "0")
        self.end_headers()
    def do_POST(self):
        u = urlparse(self.path)
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if "application/x-www-form-urlencoded" in (self.headers.get("Content-Type") or ""):
            payload = {k: v[0] for k, v in parse_qs(raw.decode("utf-8", "replace")).items()}
        else:
            try:
                payload = json.loads(raw or b"{}")
            except Exception:
                payload = {}
        if u.path == "/watch/add":
            wid, msg = add_watch(payload.get("topic") or "")
            if wid:
                row = [r for r in list_watches() if r["id"] == wid][0]
                try:
                    res = check_watch(row)
                    msg += f" Baseline: {len(res['items'])} headline(s) on file."
                except Exception as e:
                    log("watch first check failed:", e)
            return self.redirect("/watch?msg=" + quote(msg))
        elif u.path == "/watch/check":
            res = check_all_watches()
            total_new = sum(len(r["new"]) for r in res)
            return self.redirect("/watch?msg=" + quote(
                f"Checked {len(res)} watch(es): {total_new} new headline(s) since last check."))
        elif u.path == "/watch/remove":
            try:
                remove_watch(int(payload.get("id") or 0))
            except Exception:
                pass
            return self.redirect("/watch?msg=" + quote("Watch removed."))
        elif u.path == "/api/watch":
            wid, msg = add_watch(payload.get("topic") or "")
            if not wid:
                return self.send_json({"ok": False, "error": msg}, 400)
            row = [r for r in list_watches() if r["id"] == wid][0]
            return self.send_json({"ok": True, "msg": msg, "watch": check_watch(row)})
        if u.path == "/api/note":
            text = (payload.get("text") or "").strip()[:500]
            if not text:
                return self.send_json({"error": "text required"}, 400)
            if text.endswith("?"):
                ans, via = ask(text)
                return self.send_json({"reply": ans, "via": via})
            nid, kind, due = add_note(text)
            reply = f"Filed as {kind} #{nid}" + (f", due {due}" if due else "") + ". 🎁"
            self.send_json({"id": nid, "kind": kind, "due": due, "reply": reply})
        elif u.path == "/api/sweater":
            svg, msg = knit_sweater(payload.get("text") or "")
            self.send_json({"svg": svg, "seed_text": msg})
        elif u.path == "/api/sync-tasks":
            self.send_json(sync_tasks())
        elif u.path == "/api/checkin":
            self.send_json(elf_checkin())
        elif u.path == "/api/publish":
            self.send_json(publish_cardwall(payload.get("text") or ""))
        elif u.path == "/api/done":
            with db() as c:
                c.execute("UPDATE notes SET done=1 WHERE id=?", (payload.get("id"),))
                c.commit()
            closed = close_task_issue(payload.get("id"))
            self.send_json({"ok": True, "github": closed})
        else:
            self.send_json({"error": "not found"}, 404)

if __name__ == "__main__":
    db().close()
    print(f"North Pole Post on :{PORT}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
