# North Pole Post 🎄

A personal agent that lives on a Fly.io Sprite, built during Fly.io
Hack-mas 2026 (Dec 26, 2026 – Jan 1, 2027).

Drop it a thought — a task, a reminder, an idea, a question. It files it,
remembers it on its Sprite disk, answers from your notes, gives you a
daily brief, shows your live GitHub profile/repos, knits your notes into
a gloriously ugly procedural sweater, publishes that sweater + brief
to a GitHub issue cardwall, and does real work: your tasks become
tracked GitHub issues and close when you mark them done. Voice in/out
in the browser. All through Sprites connectors.

Live: https://north-pole-post-cajy7.sprites.app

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
  repos and stars on the home page (`/api/github`), sweater cardwall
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
- `GET /api/github` — live GitHub profile + repos via connector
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

Verified on the live Sprite Dec 28, 2026: GitHub connector profile/repos,
sweater generation, cardwall publish + read-back (see repo issues).
Mock-gateway tests also cover every GitHub path locally, including the
no-Authorization-header property.

Still connector-dependent / not connected: OpenRouter brain + embeddings,
Pinecone semantic recall, Box search. Code is fail-soft for all three;
briefs and answers run on local rules until one is granted.
