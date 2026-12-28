# North Pole Post 🎄

A personal agent that lives on a Fly.io Sprite, built during Fly.io
Hack-mas 2026 (Dec 26, 2026 – Jan 1, 2027).

Drop it a thought — a task, a reminder, an idea, a question. It files it,
remembers it on its Sprite disk, answers from your notes, and gives you a
daily brief. Gloriously tacky sweater UI included.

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
- `GET /health`

## Verified vs connector-dependent (honest status, Dec 28, 2026)

Verified locally end to end (no connectors): health, UI, task/reminder/
idea filing with due dates and tags, question answered from notes, daily
brief, notes list, mark-done, connectors endpoint (empty off-Sprite),
Box search returning null without a connector, and a slow-connector
simulation proving posting caps at ~6s and the note still saves.

Connector-dependent, not yet proven on a live Sprite: OpenRouter brain +
embeddings, Pinecone semantic recall, Box search. These need a Sprite
with the connector granted (deny-by-default policy) and will be verified
at deploy time via `/api/connectors` and a live question.
