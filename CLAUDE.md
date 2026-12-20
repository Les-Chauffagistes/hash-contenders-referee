# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Hash Contenders Referee is a real-time battle referee service for cryptocurrency mining pool competitions. It listens to mining shares from the Chauffagistes pool, tracks battles between two contenders, computes round winners based on best difficulty shares, and broadcasts results via WebSocket.

## Commands

### Setup
```bash
python -m venv venv
source venv/bin/activate
pip install -r requirements.txt
prisma generate
```

### Run the Server
```bash
python main.py
```
Requires `server_port`, `DATABASE_URL`, and `API_URL` environment variables (use `.env` file).

### Run Tests
```bash
pytest                           # all tests
pytest tests/referee/            # referee tests only
pytest tests/referee/test_compute_pv.py  # single test file
pytest -k test_hits_diff         # single test by name
```

### Database
```bash
prisma generate   # regenerate client after schema changes
prisma db push    # apply schema to database
```

## Architecture

### Core Flow
1. `main.py` starts an aiohttp server and the shares listener
2. `shares_listener` (`src/rules/shares_listener.py`) polls for active battles and opens WebSocket connections to the pool API for each distinct stream of the battle (`build_battle_streams` in `src/rules/battle_streams.py`: one `WebsocketWrapper` per filter, see `contender_streams`)
3. When shares arrive, `Referee.on_share()` processes them:
   - Finalizes past rounds (determines winner by comparing best difficulties)
   - Creates new rounds when block height changes
   - Updates best share for the current round
4. `WebsocketBroadcaster` pushes events (`BEST_SHARE_UPDATE`, `ROUND_UPDATE`, `HIT_RESULT`) to connected clients

### Key Components
- **Referee** (`src/rules/Referee.py`): Core game logic - manages rounds, computes PV (health points), determines winners
- **WebsocketWrapper** (`src/apis/chauffagistes_pool/ws.py`): Maintains persistent WebSocket connections to the pool API with auto-reconnect
- **WebsocketBroadcaster** (`src/event_dispatcher/WebsocketBroadcaster.py`): Broadcasts battle events to frontend clients
- **ClientWebsockets** (`state.py`): Manages connected client WebSockets per battle

### Database (Prisma + PostgreSQL)
- `battles`: Active/finished battles with contender info and PV settings
- `rounds`: Per-block-height round data with best difficulties and winner
- `share_cursors`: Resume cursor `(epoch, seq)` of each pool WebSocket stream. The database is the only source of truth: it is read on every (re)connection and no resume state survives locally across connections. It is written right after each processed share while the stream is live (empty queue). While catching up a backlog, writes are grouped (every 100 shares or 1 s, `WebsocketWrapper._should_flush`) and the pending cursor is always flushed before the connection closes or reconnects. A crash therefore replays at most one group of shares, which is safe because processing is idempotent (rounds, best diffs); only the live `SHARE` event may be sent twice

### In-memory caches and scaling

`Referee` keeps a per-battle cache (`_BattleCache`: known rounds, lower bounds of best diffs, a state version) to skip SQL queries that cannot change anything. The service runs as **a single replica**: each process opens the streams of every unfinished battle, so a second replica would process every share twice, with or without this cache. If the base is nevertheless modified by another process, the cache stays correct because everything it remembers only grows in the database; at worst `finalize_rounds` is delayed by `FINALIZE_REFRESH_S` (5 s). The cache of a battle is dropped when the battle ends or when its unfinished rounds are deleted.

`WebsocketWrapper` logs `stream_lag battle=<id> stream=<stream_key> age_s=<n>` every 30 s per stream: the age of the share just processed, whatever the processing mode. The Loki alert `RefereeStreamLagging` (deploy repo, `stacks/core/loki.rules.yaml`) reads this exact format, so keep it stable.

### Synchronisation des flux d'une bataille

Chaque flux WS (un par filtre adresse/worker) avance indépendamment, et les règles (création d'un round par block, finalisation, fin au max de rounds) supposent que les deux contenders ont livré à peu près la même période. En rattrapage de backlog un flux peut avoir plusieurs blocks d'avance: sans précaution, la branche « max rounds » de `Referee.on_share` supprime alors les rounds non finalisés (le flux en retard n'a pas encore livré ses shares) et clôt la bataille trop tôt (bataille 35, 2026-12-20). `src/rules/stream_sync.py` y répond par de la **contre-pression**:

- `BattleStreamSync` (un par bataille, `Referee.open_sync`, créé par `build_battle_streams`, libéré par `Referee.drop_sync` quand `shares_listener` arrête la bataille) donne un `StreamHandle` à chaque `WebsocketWrapper`. Avant de traiter une share, le wrapper appelle `handle.admit(share.created_at)`: il attend que chaque autre flux ait atteint cet instant à `STREAM_SYNC_TOLERANCE_S` près (60 s par défaut). La share n'est jamais jetée: le curseur en base n'avance qu'après traitement, et le curseur déjà acquis est écrit avant d'attendre.
- Un autre flux n'est **plus attendu** s'il est *à jour* (`idle`: `heartbeat`/`watermark` reçu, file vide, `cursor` du heartbeat au moins égal à la tête annoncée par `hello`; effacé par une déconnexion ou une nouvelle share), arrêté (`WebsocketWrapper.stop`), ou sans activité depuis `STREAM_SYNC_STALL_S` (30 s: déconnecté, mort ou muet). Un contender silencieux ou un flux mort ne bloque donc l'autre qu'un temps borné.
- Une bataille à un seul flux (mêmes adresse et worker) n'a aucun pair: rien n'attend.
- Filet de sécurité: avant de supprimer des rounds ou de clore sur « max rounds », `Referee.on_share` vérifie `sync.lagging(...)`; si un flux est encore en retard il attend (`wait_peers`) puis retraite la share. La fin de bataille est sérialisée par un verrou par bataille (deux flux synchronisés franchissent ensemble le max), et libère les flux en attente (`sync.close()`).
- Même hypothèse que le reste: un seul réplica. Le débit de rattrapage d'un flux est borné par celui de l'autre (les deux avancent de concert à la tolérance près).

### Dependency Injection Pattern
Dependencies (`prisma`, `log`, `event_dispatcher`) are injected into `Referee` class attributes at startup in `main.py` rather than passed via constructor.

## Testing

Tests use `prisma_tx` fixture which wraps each test in a transaction that rolls back, keeping the database clean. See `tests/conftest.py` for fixtures.
