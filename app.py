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
# Authorized Dec 28 2026: Sprites GitHub OAuth for dadonnum1, scopes
# repo + read:org. Calls go through the gateway with NO Authorization
# header from this process; Fly attaches the credential host-side.
_gh_cache = {"at": 0, "data": None}
def github_conn():
    return find_connector("github")

def github_profile(force=False):
    if not force and _gh_cache["data"] and time.time() - _gh_cache["at"] < 60:
        return _gh_cache["data"]
    conn = github_conn()
    if not conn:
        data = {"connected": False, "error": "GitHub connector not granted to this Sprite"}
        _gh_cache.update(at=time.time(), data=data)
        return data
    try:
        user = gateway_call(conn, "user", timeout=15)
        repos = gateway_call(conn, "user/repos?sort=updated&per_page=30", timeout=15)
        if not isinstance(repos, list):
            repos = []
        repos = [r for r in repos if not re.search(r"butt|mia", r.get("name") or "", re.I)]
        slim = [{"name": r.get("name"), "full_name": r.get("full_name"),
                 "stars": r.get("stargazers_count", 0), "language": r.get("language"),
                 "html_url": r.get("html_url"), "updated_at": r.get("updated_at"),
                 "description": r.get("description")} for r in repos]
        data = {"connected": True,
                "user": {"login": user.get("login"), "name": user.get("name"),
                         "avatar_url": user.get("avatar_url"),
                         "html_url": user.get("html_url"),
                         "public_repos": user.get("public_repos"),
                         "followers": user.get("followers"),
                         "created_at": user.get("created_at")},
                "repos": slim[:12],
                "total_stars": sum(r["stars"] or 0 for r in slim),
                "via": "sprites-github-connector"}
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
    repos = gh.get("repos", []) if gh.get("connected") else []
    # note keyword -> repo match wins: your own words point at the work
    for n in tasks:
        low = n["text"].lower()
        for r in repos:
            if r["name"] and r["name"].lower() in low:
                return {"action": f"Work on {r['full_name']}: {n['text']}",
                        "why": "your note names this repo", "repo": r["html_url"]}
    if tasks:
        t = tasks[0]
        return {"action": t["text"], "why": f"oldest open {t['kind']}" + (f", due {t['due']}" if t["due"] else ""),
                "repo": None}
    if repos:
        stale = min(repos, key=lambda r: r.get("updated_at") or "")
        return {"action": f"Revive {stale['full_name']} — untouched since {(stale.get('updated_at') or '')[:10]}",
                "why": "stalest repo, no open tasks", "repo": stale["html_url"]}
    return {"action": "Drop me a thought and I'll file it", "why": "workshop is quiet", "repo": None}

def evidence():
    """Checkable live claims, competitor-style: hit it and verify."""
    conn = github_conn()
    checks = {}
    if conn:
        for name, path in (("GET /user", "user"), ("GET /user/repos", "user/repos?per_page=1")):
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
            "github_login": (gh.get("user") or {}).get("login"),
            "repos_read": len(gh.get("repos", [])),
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



# ---------- game theory decision elf ----------
# From Theory of Games and Economic Behavior (von Neumann & Morgenstern):
# name the game, guarantee the value, recruit the third player, never be
# the dummy, bluff at quota (concealment, never false facts), and keep a
# live outside option. Pure stdlib, fail-soft, no connector needed.
def _split_list(v, default):
    if isinstance(v, list):
        out=[str(x).strip()[:60] for x in v if str(x).strip()]
    else:
        out=[x.strip()[:60] for x in re.split(r"[,;\n]", str(v or "")) if x.strip()]
    return out or list(default)

def _parse_matrix(v, rows, cols):
    """Accept [[90,20],[50,40]] or '90,20; 50,40'. Returns (matrix, error)."""
    try:
        if isinstance(v, str):
            raw=[[float(x) for x in re.split(r"[,\s]+", r.strip()) if x]
                 for r in re.split(r"[;\n]", v) if r.strip()]
        elif isinstance(v, list):
            raw=[[float(x) for x in r] for r in v]
        else:
            raw=[]
    except Exception:
        return None, "payoffs must be numbers, e.g. 90,20; 50,40"
    if not raw:
        return None, "payoffs required, e.g. 90,20; 50,40 (your payoff per cell)"
    if len(raw)!=rows or any(len(r)!=cols for r in raw):
        return None, f"payoff grid must be {rows} rows x {cols} columns to match the moves"
    return raw, None

def game_elf(payload=None):
    payload = payload or {}
    situation = str(payload.get("situation") or "Your situation").strip()[:240]
    players = _split_list(payload.get("players"), ["You", "Other side"])
    your_moves = _split_list(payload.get("your_moves"), ["Act now (EXAMPLE)", "Wait (EXAMPLE)"])
    their_moves = _split_list(payload.get("their_moves"), ["Engage (EXAMPLE)", "Ignore (EXAMPLE)"])
    example_numbers = not str(payload.get("payoffs") or "").strip()
    def _money(v):
        try: return float(str(v).replace("$","").replace(",","")) if str(v or "").strip() else None
        except Exception: return None
    ask = _money(payload.get("ask")); floor_price = _money(payload.get("floor_price"))
    matrix, err = _parse_matrix(payload.get("payoffs") or "90,20; 50,40",
                                len(your_moves), len(their_moves))
    outside = str(payload.get("outside_option") or "your best alternative if this falls through").strip()[:240]
    unique = str(payload.get("unique_asset") or "whatever only you bring — name it above").strip()[:240]
    conceal = str(payload.get("conceal") or "your floor, deadline, and alternatives").strip()[:240]
    if err:
        return {"ok": False, "error": err,
                "example": {"situation": situation, "players": players,
                            "your_moves": your_moves, "their_moves": their_moves,
                            "payoffs": "90,20; 50,40",
                            "outside_option": "your best alternative",
                            "unique_asset": "whatever only you bring",
                            "conceal": "your floor and deadline"}}
    # Guaranteed floor (maximin): best worst-case over your pure moves.
    row_floors = [min(r) for r in matrix]
    best_row = max(range(len(matrix)), key=lambda i: row_floors[i])
    floor = row_floors[best_row]
    # Opponent ceiling (minimax): they cap you at the lowest column maximum.
    col_caps = [max(matrix[i][j] for i in range(len(matrix)))
                for j in range(len(their_moves))]
    best_col = min(range(len(col_caps)), key=lambda j: col_caps[j])
    ceiling = col_caps[best_col]
    saddle = abs(floor - ceiling) < 1e-9
    # 2x2 mixed strategy (exact dosage) when no saddle point.
    mixed = None
    if not saddle and len(matrix) == 2 and len(their_moves) == 2:
        (a, b), (c, d) = matrix
        denom = (a - b - c + d)
        if abs(denom) > 1e-9:
            p_first = (d - c) / denom          # your mix on move 1
            q_first = (d - b) / denom          # their mix on move 1
            value = (a * d - b * c) / denom
            if 0 <= p_first <= 1 and 0 <= q_first <= 1:
                mixed = {"your_mix": {your_moves[0]: round(p_first, 3),
                                      your_moves[1]: round(1 - p_first, 3)},
                         "their_mix": {their_moves[0]: round(q_first, 3),
                                       their_moves[1]: round(1 - q_first, 3)},
                         "value": round(value, 3),
                         "note": "randomize at this dosage; predictable loses"}
    value = mixed["value"] if mixed else floor
    # Third player / coalition check.
    if len(players) >= 3:
        coalition = ("3+ players: coalitions are the unit of power. Map what "
                     "each pair can guarantee, what compensation holds it, and "
                     "watch the branch where the other two ally against you.")
    else:
        coalition = ("Only 2 players named: outcome is indeterminate "
                     "between floors. Recruit a third player (another "
                     "counterparty, partner, or a real deadline) — "
                     "competition or coalition sets the point, unless the "
                     "other two ally, so engage in parallel.")
    dummy = (f"Non-dummy: {unique}. That unique asset/information/speed is "
             "what a coalition pays for." if unique else
             "DUMMY RISK: no unique asset named. If you add nothing to any "
             "coalition you get standalone value only — name the unique "
             "asset, information, speed, or access before playing.")
    bluff = (f"Bluff quota: conceal {conceal}. Concealment and mixing are "
             "required at a quota — never zero, never always, never false facts."
             if conceal else
             "Bluff quota: name what you conceal (floor, deadline, "
             "alternatives). Never bluffing is exploitable; lying is banned.")
    outside_note = (f"Outside option: {outside}. It prices everything inside "
                    "the deal — improve it before negotiating."
                    if outside else
                    "NO OUTSIDE OPTION named: your floor is weak. Build a live "
                    "alternative first; it sets the terms inside this game.")
    verdict = (f"Play {your_moves[best_row]}: guarantees {floor:g} against any "
               f"reply" + (f"; saddle point at ({your_moves[best_row]}, "
                           f"{their_moves[best_col]}), value {floor:g}." if saddle
                           else f"; opponent caps you at {ceiling:g} with "
                                f"{their_moves[best_col]}."
                                + (f" Mixed value {value:g} at the dosage below."
                                   if mixed else " No pure saddle — mix/probe."))
               + " Above the floor comes only from their mistakes: be "
                 "unexploitable and positioned to collect.")
    checks = [
        {"check": "Name the game", "result": f"{len(players)} players: " + ", ".join(players)},
        {"check": "Guaranteed floor (maximin)", "result": f"{your_moves[best_row]} -> {floor:g}"},
        {"check": "Opponent cap (minimax)", "result": f"{their_moves[best_col]} -> {ceiling:g}"},
        {"check": "Third player / coalition", "result": coalition},
        {"check": "Dummy check", "result": dummy},
        {"check": "Bluff quota", "result": bluff},
        {"check": "Outside option", "result": outside_note},
    ]
    is_domain = bool(re.search(r"\b[a-z0-9-]+\.(com|net|org|ai|si|io|co)\b", situation, re.I)) or "domain" in situation.lower()
    price_line = ""
    if ask and floor_price:
        price_line = f"Ask ${ask:,.0f}, walk-away ${floor_price:,.0f}. Any offer at/above ${floor_price:,.0f} beats holding; below it, walk. Never reveal the floor."
    elif ask:
        price_line = f"Ask ${ask:,.0f}. Set a private walk-away floor before negotiating — without one, every discount is improvised."
    elif floor_price:
        price_line = f"Walk-away ${floor_price:,.0f} (private). Price the ask above it; never reveal the floor."
    else:
        price_line = "No real ask/floor entered — add them above for a priced rule. Numbers below are EXAMPLE only."
    if is_domain:
        plain = (f"VERDICT: Don't negotiate with one buyer alone. {price_line} "
                 "One buyer = price lands wherever they push it. A second real buyer this week is what moves the price toward your ask.")
        moves = [
            "RECRUIT A SECOND BUYER THIS WEEK: pitch 3-5 proven buyers in parallel (funded companies on worse name variants first), same week, benefit-first, bare domain name as the link. Tell each only that the name is available — never invent another offer.",
            f"HOLD/DISCOUNT RULE: hold at ask on first touch; discount only against a real counter with a deadline, in shrinking steps, never below your floor. {price_line}",
            f"CONCEAL: {conceal}. Reveal: {unique}. Scarcity only if real (a true deadline or a true second buyer).",
        ]
    else:
        plain = f"VERDICT on \"{situation}\": {verdict} {price_line}"
        moves = [
            "RECRUIT THE THIRD PLAYER: add a second counterparty/partner/deadline this week — competition or coalition sets the point, one-on-one bargaining doesn't.",
            f"ACT/WAIT RULE: play {your_moves[best_row]} (guarantees the floor); concede only against a real counter-move, in shrinking steps. {price_line}",
            f"CONCEAL: {conceal}. Lead with your unique asset: {unique}. Concealment at quota, never false facts.",
        ]
    text = ("♟️ " + situation + "\n\n" + plain + "\n\nDO THIS NEXT:\n"
            + "\n".join(moves)
            + "\n\n— Math proof below ("
            + ("EXAMPLE numbers, not your real payoffs" if example_numbers else "your numbers")
            + ") —\n"
            "Players: " + ", ".join(players) + "\n"
            "Your moves: " + ", ".join(your_moves) + "\n"
            "Their moves: " + ", ".join(their_moves) + "\n"
            "Payoffs (yours): " + "; ".join(
                your_moves[i] + " [" + ", ".join(f"{x:g}" for x in matrix[i]) + "]"
                for i in range(len(matrix))) + "\n"
            + "\n".join(f"• {c['check']}: {c['result']}" for c in checks)
            + ("\n• Mixed dosage: " + json.dumps(mixed["your_mix"]) if mixed else ""))
    return {"ok": True, "situation": situation, "players": players,
            "your_moves": your_moves, "their_moves": their_moves,
            "payoffs": matrix, "guaranteed_floor": floor,
            "floor_move": your_moves[best_row], "opponent_cap": ceiling,
            "cap_move": their_moves[best_col], "saddle_point": saddle,
            "value": value, "mixed_strategy": mixed, "checks": checks,
            "verdict": plain, "next_moves": moves, "example_numbers": example_numbers, "ask": ask, "floor_price": floor_price, "text": text,
            "source": "Theory of Games and Economic Behavior (von Neumann & Morgenstern)"}

def game_page(payload):
    """Server-rendered result page. No JS in the path — plain form GET."""
    r = game_elf(payload)
    e = lambda x: xml_escape(str(x), {'"': "&quot;"})
    if not r.get("ok"):
        body = (f"<div class=card><b>♟️ Game theory elf</b><p>{e(r.get('error','error'))}</p>"
                "<p>Try payoffs like 90,20; 50,40</p></div>")
    else:
        rows = "".join(
            "<tr><th>" + e(r["your_moves"][i]) + "</th>" +
            "".join(f"<td>{x:g}</td>" for x in row) + "</tr>"
            for i, row in enumerate(r["payoffs"]))
        head = "".join(f"<th>{e(m)}</th>" for m in r["their_moves"])
        moves = "".join(f"<li>{e(m)}</li>" for m in r["next_moves"])
        checks = "".join(f"<li><b>{e(c['check'])}:</b> {e(c['result'])}</li>" for c in r["checks"])
        body = (f"<div class=card><b>♟️ {e(r['situation'])}</b>"
                f"<p style='font-size:18px'>{e(r['verdict'])}</p>"
                f"<b>DO THIS NEXT:</b><ol>{moves}</ol>"
                f"<b>Payoff matrix (your payoff"
                + (", EXAMPLE numbers" if r.get("example_numbers") else "")
                + f"):</b><table border=1 cellpadding=8 cellspacing=0>"
                f"<tr><th></th>{head}</tr>{rows}</table>"
                f"<p>Guaranteed floor: <b>{r['guaranteed_floor']:g}</b> via {e(r['floor_move'])}"
                f" · Opponent cap: {r['opponent_cap']:g} via {e(r['cap_move'])}"
                + (" · Saddle point" if r["saddle_point"] else "") + "</p>"
                f"<b>Checks:</b><ul>{checks}</ul>"
                f"<p class=meta>{e(r['source'])}</p></div>")
    return ("<!doctype html><meta charset=utf-8><title>Game theory elf — North Pole Post</title>"
            "<meta name=viewport content='width=device-width,initial-scale=1'>"
            "<style>body{font-family:Georgia,serif;background:#0b3d2e;color:#fff8e7;margin:0;padding:16px 20px 40px}"
            ".card{background:#fff8e7;color:#17301f;border-radius:14px;padding:14px 16px;margin:12px 0}"
            "a{color:#ffd166;font-size:18px}.meta{font-size:13px;opacity:.8}li{margin:8px 0}</style>"
            "<h1>♟️ Game theory decision elf</h1>" + body +
            "<p><a href='/#game_card'>← Back to North Pole Post</a></p>")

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

def game_read(title):
    t = title.lower()
    rules = [
        (r"war|strike|missile|troops|invasion|ceasefire|sanction", "States/armies", "Deterrence game: each side prices the other's next move; threats buy concessions, executed threats cost both."),
        (r"election|vote|president|minister|parliament|senate|congress", "Candidates + voters", "Coalition game: blocs, not individuals, set the outcome; watch who the third player joins."),
        (r"tariff|trade|export|import|oil|gas|energy", "Governments + markets", "Bargaining between floors: outside options (other suppliers/buyers) price every deal."),
        (r"cve|vulnerab|hack|breach|ransomware|exploit|cyber", "Attackers vs defenders", "Hide-and-seek with a bluff quota: patching speed vs exploit speed; concealment is defense."),
        (r"bitcoin|ethereum|solana|\bbtc\b|\beth\b|\bsol\b|crypto|stock|market|shares|inflation|rate", "Buyers vs sellers", "Information game: price is where floors meet; predictable flow gets exploited, size for survival."),
        (r"earthquake|quake|storm|flood|hurricane|wildfire|volcano", "Nature vs everyone", "Nature is not strategic — no bluffing it. Guaranteed floor = preparation; above it is luck."),
        (r"ai |artificial intelligence|model|chip|semiconductor", "Labs + regulators", "Race game: first-mover advantage vs coalition of followers; standards are the prize."),
    ]
    for pat, players, read in rules:
        if re.search(pat, t):
            return {"players": players, "read": read}
    return {"players": "Named actors + audience", "read": "Name the players and their outside options first; the headline is a move, not the game."}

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
    for items in sections.values():
        for it in items:
            it["game"] = game_read(it["title"])
    top = (sections["world_news"][:3] + sections["cyber_threats"][:2] +
           sections["earthquakes"][:2] + sections["markets"][:1])
    brief = "🌍 World elf brief " + time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(now)) + "\n" + \
        "\n".join(f"• [{i['source']}] {i['title']} — {i['game']['read']}" for i in top)
    data = {"ok": True, "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
            "sections": sections, "brief": brief,
            "sources": ["BBC RSS", "USGS GeoJSON", "CISA KEV", "CoinGecko"],
            "note": "Public feeds, no keys, fail-soft per section; headlines link to source."}
    if any(sections.values()):
        _WORLD_CACHE.update(ts=now, data=data)
    return data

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
            f"<div class=game>♟️ <b>{e(i['game']['players'])}</b> — {e(i['game']['read'])}</div></li>"
            for i in items) or "<li>Feed unavailable right now (fail-soft).</li>"
        cards.append(f"<div class=card><h2>{label}</h2><ul>{rows}</ul></div>")
    return ("<!doctype html><meta charset=utf-8><title>World elf — North Pole Post</title>"
            "<meta name=viewport content='width=device-width,initial-scale=1'>"
            "<style>body{font-family:Georgia,serif;background:#0b3d2e;color:#fff8e7;margin:0;padding:16px 20px 40px}"
            ".card{background:#fff8e7;color:#17301f;border-radius:14px;padding:14px 16px;margin:12px 0}"
            "a{color:#b3122e}.meta{font-size:13px;opacity:.75}.game{font-size:15px;margin:4px 0 10px}"
            "li{margin:10px 0}pre{white-space:pre-wrap}</style>"
            "<h1>🌍 World elf — crazy stuff happening now</h1>"
            f"<p>Live public feeds fetched {e(d['fetched_at'])} · sources: {e(', '.join(d['sources']))} · "
            "<a style='color:#ffd166' href='/'>← North Pole Post</a> · <a style='color:#ffd166' href='/api/world'>raw JSON</a></p>"
            f"<div class=card><h2>🧝 Elf brief</h2><pre>{e(d['brief'])}</pre></div>"
            + "".join(cards) +
            "<p>Every headline gets a game-theory read: who the players are, what game they're in. "
            "Theory of Games and Economic Behavior, applied to the news.</p>")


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
    for it in items:
        it.setdefault("game", game_read(it["title"]))
    return items[:limit]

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
    wants_tasks = bool(re.search(r"\b(task|todo|to-do|open|next stitch|brief|remind|due|today)\b", low))
    wants_world = bool(re.search(r"\b(world|news|happening|market|bitcoin|btc|eth|crypto|quake|earthquake|cyber|threat|headline)\b", low))
    wants_github = bool(re.search(r"\b(github|repo|repos|stars|profile)\b", low))
    if wants_tasks:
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
    if wants_world:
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
                                     + f"\n  ♟️ {i['game']['players']} — {i['game']['read']}")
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
    if wants_github:
        try:
            gh = github_profile()
            if gh.get("connected"):
                u = gh.get("user") or {}
                repos = ", ".join(r["full_name"] for r in gh.get("repos", [])[:6])
                parts.append(f"GitHub @{u.get('login')}: {u.get('public_repos')} public repos, "
                             f"{gh.get('total_stars')} stars. Recent: {repos}")
                sources.append("live GitHub via Sprites connector")
        except Exception as e:
            log("ask github skipped:", e)
    if not parts:
        ans, via = ask(q if q.endswith("?") else q + "?")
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
        body = f"<div class=card><h2>🧝 Ask the elf</h2><p>{e(r['error'])}</p></div>"
    else:
        src = ", ".join(r["sources"]) or "your notes"
        via = "model connector" if r["via"] != "rules" else "local rules (no model connector granted)"
        body = (f"<div class=card><h2>🧝 {e(r['question'])}</h2>"
                f"<pre>{e(r['answer'])}</pre>"
                f"<div class=meta>Answered from: {e(src)} · via {e(via)}"
                + (f" · saved as note #{r['saved_note_id']}" if r.get("saved_note_id") else "")
                + "</div></div>")
    return ("<!doctype html><meta charset=utf-8><title>Ask the elf — North Pole Post</title>"
            "<meta name=viewport content='width=device-width,initial-scale=1'>"
            "<style>body{font-family:Georgia,serif;background:#0b3d2e;color:#fff8e7;margin:0;padding:16px 20px 40px}"
            ".card{background:#fff8e7;color:#17301f;border-radius:14px;padding:14px 16px;margin:12px 0}"
            "input{width:100%;box-sizing:border-box;padding:12px;font-size:16px;border-radius:10px;border:3px dashed #e63946;background:#fff8e7;color:#17301f}"
            "button{background:#e63946;color:#fff;border:0;padding:10px 18px;font-size:16px;border-radius:999px;cursor:pointer;margin:8px 0}"
            "a{color:#ffd166}.meta{font-size:13px;opacity:.75}pre{white-space:pre-wrap;font-family:Georgia,serif}</style>"
            "<h1>🧝 Ask the elf</h1>"
            "<form method=GET action=/ask><input name=q placeholder=\"What are my open tasks? What's happening in the world?\">"
            "<button type=submit>Ask the elf</button></form>"
            + body +
            "<p><a href='/'>← North Pole Post</a> · <a href='/world'>🌍 World elf</a></p>")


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
                         "/api/evidence checkable claims", "game theory decision elf /api/game (maximin floor, coalition/dummy/bluff/outside-option checks)", "world elf /world + /api/world (live BBC/USGS/CISA/CoinGecko public feeds, game-theory read per headline)", "ask the elf /ask?q= (server-side, notes+world+GitHub, topic news search per question)"],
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
    u = gh["user"]; repos = gh.get("repos", [])
    msg = (f"@{u.get('login')} · {u.get('public_repos')} repos · "
           f"{gh.get('total_stars')} stars · " +
           " · ".join(r["name"] for r in repos[:4]))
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
<text x="70" y="195" font-family="Georgia,serif" font-size="30" fill="#ffd166">personal agent on a Fly Sprite · @{(gh.get("user") or {}).get("login") or "elf"} via Sprites connector</text>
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
textarea,input{width:100%;box-sizing:border-box;padding:12px;font-size:16px;border-radius:10px;border:3px dashed #e63946;background:#fff8e7;color:#17301f}
button{background:#e63946;color:#fff;border:0;padding:10px 18px;font-size:16px;border-radius:999px;cursor:pointer;margin:4px 6px 4px 0}
.card{background:#fff8e7;color:#17301f;border-radius:14px;padding:14px 16px;margin:12px 0;white-space:pre-wrap}
.note{background:#fff;color:#17301f;border-left:6px solid #e63946;padding:10px 12px;margin:8px 0;border-radius:8px}
.note.done{opacity:.55;text-decoration:line-through}
.meta{font-size:13px;opacity:.8}
small{opacity:.8}
label{display:block;font-weight:bold;margin:10px 0 4px}
button:disabled{opacity:.6}
</style>
<div class=lights id=l></div>
<h1>🎄 North Pole Post</h1>
<p>Your personal filing elf on a Fly.io Sprite. Drop a thought — I file it, remind you, answer from your notes, brief you, show your live GitHub through the Sprites connector, and knit your notes into a gloriously ugly sweater. Keys never touch the Sprite.</p>
<p><b>Try:</b> Ask the elf · <a href="/world" style="color:#ffd166">World elf</a> · Knit a sweater · Live evidence</p>
<div class=card><b>🧝 Ask the elf</b> — answers from your notes, open tasks, live world feed, and GitHub. Ask about a place or topic and it pulls that news specifically.
<form method=GET action=/ask>
<label for=ask_q>Your question</label><input id=ask_q name=q autofocus placeholder="What are my open tasks? What's happening in China? What's the next stitch?">
<button type=submit>🧝 Ask the elf</button>
</form></div>
__HOME_SUMMARY__
<div id=gh></div>
<textarea id=t rows=3 placeholder="Remind me to call Sam tomorrow #family&#10;Idea: hot chocolate machine for the workshop&#10;What did I say about the gift list?"></textarea>
<p>
  <button onclick=send()>Post it 📬</button>
  <button onclick=brief()>Daily brief</button>
  <button onclick=loadNotes()>Show notes</button>
  <button onclick=conns()>Connectors</button>
  <button onclick=knit()>🧶 Knit my notes into a sweater</button>
  <button onclick=publish()>📌 Publish sweater to GitHub cardwall</button>
  <button onclick=syncTasks()>✅ Sync tasks to GitHub issues</button>
  <button onclick=voiceIn()>🎤 Speak a note</button>
  <button onclick=voiceBrief()>🔊 Hear the brief</button>
  <button onclick=callElf()>📞 Call the elf</button>
  <a href="/video"><button type=button>🎬 Little video</button></a>
  <a href="/card.svg"><button type=button>🖼️ Picture card</button></a>
  <button onclick=evidence()>🔎 Live evidence</button>
  <button onclick=ghSweater()>🧶 Sweater from my GitHub</button>
  <button onclick=checkin()>🎄 Elf check-in now</button>
  <a href="/status"><button type=button>📟 Status page</button></a>
  <button onclick="document.getElementById('game_card').scrollIntoView({behavior:'smooth'})">♟️ Game theory elf</button>
  <a href="/world"><button type=button>🌍 World elf — live crazy stuff</button></a>
</p>
<div class=card id=game_card><b>♟️ Game theory decision elf</b> — name the game, guarantee the floor.
<form method=GET action=/game>
<label for=g_situation>Situation</label><input id=g_situation name=situation placeholder="Name your situation">
<label for=g_players>Players</label><input id=g_players name=players placeholder="You, Other side">
<label for=g_your>Your moves</label><input id=g_your name=your_moves placeholder="Act now, Wait (example)">
<label for=g_their>Their moves</label><input id=g_their name=their_moves placeholder="Engage, Ignore (example)">
<label for=g_ask>Your ask price $ (optional, real number)</label><input id=g_ask name=ask inputmode=decimal placeholder="e.g. 32999">
<label for=g_floorprice>Your walk-away floor $ (optional, never shown to the other side)</label><input id=g_floorprice name=floor_price inputmode=decimal placeholder="e.g. 10000">
<label for=g_pay>Payoffs (optional — blank uses EXAMPLE numbers)</label><input id=g_pay name=payoffs placeholder="90,20; 50,40">
<label for=g_out>Outside option / walk-away</label><input id=g_out name=outside_option placeholder="your best alternative">
<label for=g_unique>Your unique asset</label><input id=g_unique name=unique_asset placeholder="whatever only you bring">
<label for=g_conceal>Conceal (bluff quota)</label><input id=g_conceal name=conceal placeholder="your floor and deadline">
<button type=submit>♟️ Name the game + find my floor</button>
</form>
<div class=meta>Payoffs = your payoff per cell, rows = your moves, columns = their moves. Bluff = concealment at quota, never false facts.</div></div>
<div id=stitch></div>
<div id=sweater></div>
<div id=cardwall></div>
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
    const [r,wall]=await Promise.all([j('/api/notes'),j('/api/cardwall').catch(()=>({}))]);
    const repo=wall.repo||'dadonnum1/north-pole-post';
    notes.innerHTML=(r.notes||[]).map(n=>
      '<div class="note'+(n.done?' done':'')+'"><b>#'+n.id+'</b> '+esc(n.text)+
      '<div class=meta>'+esc(n.kind)+(n.due?' · due '+esc(n.due):'')+
      (n.tags?' · #'+esc(n.tags.replace(/,/g,' #')):'')+
      (n.gh_issue?' · <a href="https://github.com/'+repo+'/issues/'+n.gh_issue+'">issue #'+n.gh_issue+'</a>':'')+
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
async function loadGithub(){
  try{
    const r=await j('/api/github');
    if(!r.connected){gh.innerHTML='<div class=card>GitHub connector: not connected ('+esc(r.error||'')+')</div>';return}
    const u=r.user;
    gh.innerHTML='<div class=card><img src="'+esc(u.avatar_url)+'" width=44 height=44 style="border-radius:50%;vertical-align:middle"> '+
      '<b>@'+esc(u.login)+'</b> · '+u.public_repos+' public repos · '+u.followers+' followers · ★ '+r.total_stars+
      '<div class=meta>live via Sprites GitHub connector — no key on this Sprite</div>'+
      (r.repos||[]).slice(0,6).map(x=>'<div>★ '+x.stars+' <a href="'+esc(x.html_url)+'">'+esc(x.full_name)+'</a>'+(x.language?' · '+esc(x.language):'')+'</div>').join('')+'</div>';
  }catch(e){gh.innerHTML='<div class=card>GitHub: '+esc(e)+'</div>'}
}
async function knit(){
  sweater.innerHTML='<div class=card>Knitting…</div>';
  try{
    const v=t.value.trim();
    const r=await j('/api/sweater',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text:v})});
    sweater.innerHTML='<div class=card>'+r.svg+'<div class=meta>seeded from: '+esc(r.seed_text)+'</div></div>';
  }catch(e){sweater.innerHTML='<div class=card>Error: '+esc(e)+'</div>'}
}
async function publish(){
  show('Publishing to the cardwall…');
  try{
    const v=t.value.trim();
    const r=await j('/api/publish',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text:v})});
    if(r.ok){show('📌 On the cardwall: '+r.issue.html_url)}else{show('Publish failed: '+r.error)}
    loadCardwall();
  }catch(e){show('Error: '+e)}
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
async function syncTasks(){
  show('Syncing tasks to GitHub issues…');
  try{const r=await j('/api/sync-tasks',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
    show(r.ok?('✅ Synced. Created '+r.created.length+' issue(s)'+(r.created.length?': '+r.created.map(c=>c.url).join(' '):'')+', already synced '+r.already_synced.length):('Sync errors: '+JSON.stringify(r.errors)));
    loadNotes(); loadCardwall();
  }catch(e){show('Error: '+e)}
}
async function evidence(){
  try{const r=await j('/api/evidence'); show(JSON.stringify(r,null,2));
    if(r.next_stitch) stitch.innerHTML='<div class=card>🧵 <b>Next stitch:</b> '+esc(r.next_stitch.action)+' <span class=meta>('+esc(r.next_stitch.why)+')</span></div>';
  }catch(e){show('Error: '+e)}
}
function voiceIn(){
  const SR=window.SpeechRecognition||window.webkitSpeechRecognition;
  if(!SR){show('Voice input not supported in this browser — type it instead.');return}
  const rec=new SR(); rec.lang='en-US'; show('🎤 Listening…');
  rec.onresult=e=>{t.value=e.results[0][0].transcript; send()};
  rec.onerror=e=>show('Voice error: '+e.error); rec.start();
}
async function voiceBrief(){
  try{const r=await j('/api/brief'); show(r.brief);
    const u=new SpeechSynthesisUtterance(r.brief.replace(/[#*]/g,'')); u.rate=1.02; speechSynthesis.speak(u);
  }catch(e){show('Error: '+e)}
}
async function ghSweater(){sweater.innerHTML='<div class=card>Knitting from GitHub…</div>';
  try{const r=await j('/api/sweater-github');sweater.innerHTML='<div class=card>'+r.svg+'<div class=meta>'+esc(r.seed_text)+'</div></div>'}
  catch(e){show('Error: '+e)}}
async function checkin(){show('Elf checking in…');
  try{const r=await j('/api/checkin',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
  show(r.ok?('🎄 Check-in posted: '+r.issue+(r.deduped?' (already posted today)':'')):('Check-in failed: '+r.error));loadCardwall()}
  catch(e){show('Error: '+e)}}
let calling=false;
function callElf(){
  const SR=window.SpeechRecognition||window.webkitSpeechRecognition;
  if(calling){calling=false;speechSynthesis.cancel();show('📞 Call ended.');return}
  if(!SR){show('📞 Browser voice call needs Chrome/Edge speech recognition. Real outbound phone call needs a Twilio account + number — not connected, not faked.');return}
  calling=true; show('📞 Calling the elf… (browser voice call, tap Call again to hang up)');
  const greet=new SpeechSynthesisUtterance('North Pole Post, elf speaking. Ask me about your notes, or say brief.'); 
  greet.onend=()=>{if(calling)listen()}; speechSynthesis.speak(greet);
  function listen(){const rec=new SR();rec.lang='en-US';
    rec.onresult=async e=>{const q=e.results[0][0].transcript;show('📞 You: '+q);
      let ans; if(/brief/i.test(q)){const r=await j('/api/brief');ans=r.brief}
      else{const r=await j('/api/note',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text:q.endsWith('?')?q:q+'?'})});ans=r.reply||'Filed.'}
      show('📞 You: '+q+'\\n🧝 Elf: '+ans);
      const u=new SpeechSynthesisUtterance(ans.replace(/[#*]/g,''));u.onend=()=>{if(calling)listen()};speechSynthesis.speak(u)};
    rec.onerror=e=>{if(calling)show('📞 Call error: '+e.error)};rec.start()}
}
// game form posts to /game (server-rendered); no game JS needed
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
            stitch="🧵 <b>Next stitch:</b> drop me a thought and I'll file it — workshop is quiet."
        recent="".join(f"<div>#{n['id']} {e(n['text'][:120])} <span class=meta>({e(n['kind'])})</span></div>" for n in notes[:3])
        return (f"<div class=card>{stitch}<div class=meta>{len(tasks)} open task(s)/reminder(s) · {len(notes)} open note(s)</div>"
                + (f"<div style='margin-top:8px'><b>Latest filed:</b>{recent}</div>" if recent else "")
                + "</div>")
    except Exception as ex:
        log("home_summary skipped:", ex)
        return "<div class=card>🧵 <b>Next stitch:</b> ask the elf above — notes load below.</div>"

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
            body = PAGE.replace("__HOME_SUMMARY__", home_summary()).encode()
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
        elif u.path == "/game":
            body = game_page({k: q[k][0] for k in q}).encode()
            self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
        elif u.path == "/api/game":
            self.send_json(game_elf({k: q[k][0] for k in q}))
        elif u.path == "/world":
            body = world_page().encode()
            self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
        elif u.path == "/api/world":
            self.send_json(world_events(force=q.get("force",[""])[0]=="1"))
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
    def do_POST(self):
        u = urlparse(self.path)
        try:
            payload = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        except Exception:
            payload = {}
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
        elif u.path == "/api/game":
            self.send_json(game_elf(payload))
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
