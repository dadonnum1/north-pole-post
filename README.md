# North Pole Post 🎄

A personal agent that lives on a Fly.io Sprite, built during Fly.io
Hack-mas 2026 (Dec 26, 2026 – Jan 1, 2027).

Drop it a thought — a task, a reminder, an idea, a question. It files it,
remembers it on its Sprite disk, answers from your notes, gives you a
daily brief, shows GitHub connector proof (agent repo only), knits your notes into
a gloriously ugly procedural sweater, publishes that sweater + brief
to a GitHub issue cardwall, and does real work: your tasks become
tracked GitHub issues and close when you mark them done. Voice in/out
in the browser. All through Sprites connectors.

Live: https://north-pole-post-cajy7.sprites.app

Ask the elf is the first card on the home page (autofocused): ask about
open tasks, the next stitch, or a place/topic and it pulls that news
specifically. The home page server-renders your next stitch + latest
filed notes before any JavaScript runs.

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

## Game theory decision elf (Dec 28, 2026)

Book learning applied to the agent: *Theory of Games and Economic
Behavior* (von Neumann & Morgenstern) as a working decision tool.

- `GET /api/game` — worked example (domain sale) with full checks
- `POST /api/game` — `{"situation", "players", "your_moves",
  "their_moves", "payoffs": "90,20; 50,40", "outside_option",
  "unique_asset", "conceal"}` — payoffs are your payoff per cell,
  rows = your moves, columns = their moves
- Returns: guaranteed floor (maximin) + floor move, opponent cap
  (minimax), saddle point, exact 2×2 mixed-strategy dosage when no
  saddle exists, and formatted checks — name the game, third-player /
  coalition, dummy check, bluff quota (concealment, never false
  facts), outside option — plus a plain verdict
- UI panel on the home page is a plain server-side form
  (`GET /game`, no JavaScript in the path): submit renders a result
  page with plain verdict, 3 next moves, payoff matrix, and checks.
  Optional real `ask` / `floor_price` inputs price the hold/discount
  rule; blank payoffs are labeled EXAMPLE numbers. Stdlib only,
  fail-soft on bad payoff grids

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
- Every headline gets a game-theory read: who the players are and
  what game they're in (deterrence, coalition, bargaining between
  floors, hide-and-seek, information game) — von Neumann &
  Morgenstern applied to the news, plus an elf brief of top items
