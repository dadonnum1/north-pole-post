# North Pole Post 🎄

A personal agent that lives on a Fly.io Sprite, built during Fly.io
Hack-mas 2026 (Dec 26, 2026 – Jan 1, 2027).

Tap a button — a preset note, a continent, a watch topic. It files it,
remembers it on its Sprite disk, gives you a
daily brief, shows GitHub connector proof (agent repo only), knits your notes into
a gloriously ugly procedural sweater, publishes that sweater + brief
to a GitHub issue cardwall, and does real work: your tasks become
tracked GitHub issues and close when you mark them done. All through
Sprites connectors. **No free-text boxes anywhere** — buttons only,
every button a known path the elf can actually handle. Every tap shows
a visible "⏳ Working…" state immediately, and the result scrolls
into view when it lands — no button ever looks dead.

Live: https://north-pole-post-cajy7.sprites.app

The News elf card says: "Before I get on Santa's sleigh I check what's
coming my way." Continent buttons (Asia / North America / Europe /
Africa / South America / Oceania / Middle East) pull that region's
latest headlines. No typing box. The home page server-renders your
next stitch + latest filed notes before any JavaScript runs.

## Why Sprites + connectors

The agent runs on a Sprite (hardware-isolated Linux, disk survives sleep).
It reaches outside services only through **Sprites connectors**: the
credential lives in the Fly organization and the gateway attaches it
host-side, so no provider key ever enters the Sprite or this code.

Connector discovery is automatic: `GET <gateway>/list`
(`http://sprite.internal/v1/gateway/list` on Sprites 2,
`https://api.sprites.dev/v1/gateway/list` on Sprites 1 — verified against
Fly's connector docs, Dec 28, 2026). Each connection returns a
`gateway_base_url`; calls go there with no `Authorization` header.

- **GitHub connector** (the live one, authorized Dec 28, 2026) — profile,
  agent repo + connector proof on the home page (`/api/github`, no personal repo list), sweater cardwall
  publish + read-back (`/api/publish`, `/api/cardwall`) as GitHub issues
  on this repo. No `Authorization` header ever leaves the Sprite.
- **OpenRouter connector** — the brain: polishes briefs, answers questions
  from your notes, and embeds notes for semantic recall. Managed connector
  (one click, no key) or bring your own key. Falls back to local rules if
  not connected.
- **Pinecone connector** — semantic memory: note embeddings upserted to
  `/vectors/upsert`, questions recall via `/query`. The connector's base
  URL must point at your Pinecone index host. Fail-soft: if Pinecone is
  absent or errors, notes still save and keyword recall still answers.
- **Box connector** — search your Box files from the agent
  (`/api/box/search?q=`).

Every connector path degrades cleanly: with no connectors at all, the
agent still files, recalls, and briefs from local rules. Notes are saved
to disk before any connector call, and embedding calls time out at 6s, so
posting never hangs on a slow connector.

## Run it on a Sprite

```bash
python3 app.py            # serves on :8080
# register as the Sprite's http service, e.g. on Sprites 2:
sprite-env service register http --port 8080   # (see Fly docs for your generation)
```

No dependencies: Python 3.10+ stdlib only. Notes persist in `agent.db`
next to `app.py` on the Sprite's disk.

## API

- `GET /` — sweater UI (post, brief, notes list with done buttons, connectors)
- `POST /api/note {"text": "..."}` — file a thought, or ask a question (ends with `?`)
- `GET /api/brief` — daily brief
- `GET /api/notes?kind=task&q=sam`
- `POST /api/done {"id": 1}`
- `GET /api/connectors` — connectors this Sprite can use
- `GET /api/box/search?q=invoice` — Box search through the connector
- `GET /api/github` — GitHub connector proof + agent repo only via connector
- `POST /api/sweater {"text": "..."}` — knit a deterministic ugly sweater SVG (empty text = knit latest notes)
- `GET /sweater.svg?msg=...` — the sweater as a standalone image
- `POST /api/publish {"text": "..."}` — publish sweater + brief as a GitHub issue via connector
- `GET /api/cardwall` — read the sweater cardwall issues back
- `POST /api/sync-tasks` — elf duty: open tasks/reminders become tracked GitHub issues via connector (deduped); marking a note done closes its issue
- `GET /api/evidence` — checkable live claims: connector endpoint checks with timings, counts, next stitch
- Voice in/out in the UI via browser Web Speech (no key, no connector needed)
- Daily brief ends with NEXT STITCH: one next action cross-read from your notes + live repo state
- `GET /health`

## Verified vs connector-dependent (honest status, Dec 28, 2026)

Verified locally end to end (no connectors): health, UI, task/reminder/
idea filing with due dates and tags, question answered from notes, daily
brief, notes list, mark-done, connectors endpoint (empty off-Sprite),
Box search returning null without a connector, and a slow-connector
simulation proving posting caps at ~6s and the note still saves.

Verified on the live Sprite Dec 28, 2026: GitHub connector proof/agent repo,
sweater generation, cardwall publish + read-back (see repo issues).
Mock-gateway tests also cover every GitHub path locally, including the
no-Authorization-header property.

Still connector-dependent / not connected: OpenRouter brain + embeddings,
Pinecone semantic recall, Box search. Code is fail-soft for all three;
briefs and answers run on local rules until one is granted.

## Pass 3 extras (Dec 28, 2026)

- **Scheduled elf check-in** — a Sprites automation (cron 9:00 AM
  America/New_York, wakes the Sprite) runs `POST /api/checkin`: syncs
  tasks to GitHub issues and posts the daily brief + sweater as a GitHub
  issue, deduped per day. The agent works while its owner sleeps.
- **Public status page** — `/status` + `/api/status`: uptime, feature
  list, live evidence. Every claim fetched live.
- **Sweater from your GitHub** — `GET /api/sweater-github` knits your
  live agent-repo proof into the sweater.
- **Multi-connector brain** — briefs/answers automatically use any
  granted model connector (OpenRouter/OpenAI/Gemini/Ollama/Meta/Mistral/
  Claude/Anthropic…), OpenAI-compatible or Anthropic Messages shape.
  Honest note: managed OpenRouter requires prepaid credits, so the free
  floor is local rules until a model connector is granted.
- Guest safety: note text capped at 500 chars.

```mermaid
flowchart LR
  U[You: note / voice] --> A[North Pole Post on Sprite]
  A --> DB[(SQLite on Sprite disk)]
  A -->|no Authorization header| G[Sprites connector gateway]
  G -->|credential attached host-side| GH[GitHub: issues, cardwall, profile]
  G -.->|if granted| M[Model connector brain]
  C[Sprites automation cron 9am ET] -->|wakes Sprite, POST /api/checkin| A
```
- **Pictures** — `/card.svg` 1200×630 animated brief share card;
  `/sweater.svg` and `/api/sweater-github` sweater pictures.
- **Little video** — `/video` page + `/demo.mp4` (18s, generated scenes;
  voiceover TTS was proxy-blocked, so soft bell tone + captions on screen).
- **Call the elf** — browser voice call in the UI (speech recognition +
  spoken answers, loop until hang up). Honest limit: a real outbound
  phone call needs a Twilio account + phone number (or Deepgram/
  ElevenLabs voice agent account) — not connected, not faked.

## World elf — live crazy stuff (Dec 29, 2026)

Not a niche tool: a live world-events agent for anyone.

- `/world` — server-rendered live feed (no JS dependency): world
  news, tech/AI, M4.5+ earthquakes (24h), actively-exploited cyber
  threats, crypto markets
- `/api/world` — same as JSON with fetch timestamp
- Sources: BBC RSS, USGS GeoJSON, CISA Known Exploited
  Vulnerabilities, CoinGecko — public feeds, no keys, fail-soft per
  section, 5-minute cache, own-branded (headlines link to source,
  no third-party embeds)
- Elf brief of top items across sections

## Watch elf + Santa mood + continent news (Dec 29, 2026)

Real need, no fluff: tell the elf what to watch, it tells you what
changed — you never re-read the same feed twice.

- **Watch elf** — `/watch` (server-side forms, no JS): tap a preset
  topic button (China / Bitcoin / Cyber threats / Earthquakes / AI —
  preset-only, enforced server-side, no typing box), stored in SQLite on the Sprite
  disk. First check sets a baseline of seen headlines; every later
  check diffs against everything seen and surfaces only NEW
  headlines, marked 🆕. `/api/watch`, `/api/watch?check=1`,
  `POST /api/watch {"topic": "..."}`. Cap 12 watches, deduped
  case-insensitive, remove button per watch.
- **9 AM check-in includes watch changes** — the daily brief (and
  therefore the scheduled check-in issue) carries a
  "👁️ WATCH ELF — what changed" section per watch.
- **No typing boxes at all** (Dec 29): ask box, watch box, and notes
  textarea all removed. Continent buttons are the news UI, preset
  buttons file notes, preset buttons start watches, "What changed?"
  checks them. The `/ask` backend remains unlinked for continent links.
- **Santa mood globe** — home + `/world`: server-rendered SVG Santa
  holding a globe, face follows live headline sentiment. Mood is
  counted, not claimed: good-news words − bad-news words in live
  headlines − newly exploited CVEs (2 days) − M6+ quakes (24h)
  ± market direction. Counts and formula shown next to Santa.
  Simple keyword count, labeled as such — check the headlines.
  `/api/world` includes the `santa` object with raw counts.
- **Continent news**: each button pulls that region's headlines
  specifically (Google News RSS search, Bing fallback).
- **Continent buttons** — Asia / North America / Europe / Africa /
  South America / Oceania / Middle East on home, continent, and World
  pages; each pulls that region's latest headlines specifically.
