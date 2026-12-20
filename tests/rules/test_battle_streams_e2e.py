"""Bout en bout: les vrais WebsocketWrapper d'une bataille (câblés par build_battle_streams), un faux pool
par flux, le vrai Referee sur la base de test. Reproduit l'incident de la bataille 35 (2026-12-20)."""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
import websockets
from prisma import Prisma

from src.rules.Referee import Referee
from src.rules.battle_streams import build_battle_streams
from src.settings import settings
from tests.factories import make_share

T0 = datetime(2026, 12, 20, 11, 0, tzinfo=timezone.utc)
BLOCK_S = 600  # un block toutes les 10 minutes


def share_msg(address: str, block: int, offset: int, diff: float, seq: int, worker: str = "") -> dict:
    """Share de `address` au block `block` (400 = début), `offset` secondes après le début du block."""
    share = make_share(address, block, worker=worker, diff=diff)
    share.created_at = T0 + timedelta(seconds=(block - 400) * BLOCK_S + offset)
    share.epoch, share.seq, share.share_id = 1, seq, f"test:0/0.sharelog:{seq}"
    return {"type": "share", **share.model_dump(mode="json")}


class FakeCursor:
    def __init__(self):
        self.stored = None

    async def load(self):
        return self.stored

    async def init(self, cursor):
        self.stored = self.stored or cursor

    async def advance(self, cursor, gap=False):
        if self.stored is None or cursor > self.stored:
            self.stored = cursor

    async def mark_gap(self): ...

    async def reset(self, cursor):
        self.stored = cursor


class Pool:
    """Faux pool d'un flux: hello, les messages dans l'ordre (un Event bloque l'envoi jusqu'à `set()`),
    un heartbeat final (à jour, rien à livrer), puis la connexion reste ouverte."""

    def __init__(self, items, heartbeat=True):
        self.items, self.heartbeat = items, heartbeat
        self.last_seq = max((i["seq"] for i in items if isinstance(i, dict) and i.get("type") == "share"), default=0)

    async def handler(self, ws):
        try:
            await ws.send(json.dumps({"type": "hello", "cursor": "1:0", "head": "1:0"}))
            for item in self.items:
                if isinstance(item, asyncio.Event):
                    waits = {asyncio.create_task(item.wait()), asyncio.create_task(ws.wait_closed())}
                    await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
                    for w in waits:
                        w.cancel()
                else:
                    await ws.send(json.dumps(item))
            if self.heartbeat:
                await ws.send(json.dumps({"type": "heartbeat", "time": "2026-12-20T12:00:00+00:00"}))
            await ws.wait_closed()
        except websockets.ConnectionClosed:
            pass  # le test arrête les flux


@pytest_asyncio.fixture
async def pools():
    servers, uris = [], {}

    async def serve(address: str, pool: Pool):
        server = await websockets.serve(pool.handler, "127.0.0.1", 0)
        servers.append(server)
        uris[address] = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/shares"

    yield serve, uris
    for server in servers:
        server.close()
        await server.wait_closed()


async def create_battle(prisma_tx: Prisma, rounds=3, pv=3, address_2="bc2_address", worker_1=None, worker_2=None):
    return await prisma_tx.battles.create(
        data={
            "id": 35, "rounds": rounds, "owner_user_id": 1,
            "contender_1_address": "bc1_address", "contender_1_name": "Odile", "contender_1_worker": worker_1,
            "contender_2_address": address_2, "contender_2_name": "Julien", "contender_2_worker": worker_2,
            "contenders_pv": pv, "start_height": 400,
        }
    )


async def play(battle, referee, uris, stop_when, timeout=4.0):
    """Lance les flux de la bataille jusqu'à `stop_when()` (ou `timeout`), puis les arrête. Renvoie les curseurs."""
    cursors: dict[str, FakeCursor] = {}

    def make_cursor(key):
        cursors[key] = FakeCursor()
        return cursors[key]

    wrappers = build_battle_streams(
        battle, referee,
        make_url=lambda stream: uris[stream.address],
        make_cursor=make_cursor,
        retry_delay=0.01, reconnect_delay=0.05,
    )
    tasks = [asyncio.create_task(w.continuous_listener()) for w in wrappers]
    try:
        async with asyncio.timeout(timeout):
            while not stop_when():
                await asyncio.sleep(0.02)
    except TimeoutError:
        pass
    finally:
        for w in wrappers:
            await w.stop()
        await asyncio.gather(*tasks, return_exceptions=True)
    return cursors


def finished(battle) -> bool:
    return battle.is_finished


async def rounds_of(prisma_tx, battle):
    rows = await prisma_tx.rounds.find_many(where={"battle_id": battle.id}, order={"block_height": "asc"})
    return [(r.block_height, r.winner, r.finalized_at is not None) for r in rows]


# Odile (contender 1, bc1) gagne les blocks 400 et 402, Julien (contender 2, bc2) le block 401.
ODILE = [share_msg("bc1_address", b, 10, d, seq=i + 1) for i, (b, d) in enumerate([(400, 100), (401, 10), (402, 100), (403, 10)])]
JULIEN = [share_msg("bc2_address", b, 0, d, seq=i + 1) for i, (b, d) in enumerate([(400, 50), (401, 50), (402, 50), (403, 10)])]


@pytest.mark.asyncio
async def test_battle_35_a_stream_far_ahead_does_not_wipe_the_rounds_of_the_lagging_one(prisma_tx: Prisma, referee: Referee, pools):
    """rounds=3. Le flux de Julien livre tout son backlog (4 blocks, ~30 min) avant que celui d'Odile ne livre
    quoi que ce soit au-delà du block 400. Sans synchronisation, la première share du block 403 voit 3 rounds,
    supprime les rounds 401 et 402 non encore finalisés et clôt la bataille avec un seul round joué."""
    serve, uris = pools
    battle = await create_battle(prisma_tx)
    referee.event_dispatcher = AsyncMock()
    odile_resumes = asyncio.Event()
    await serve("bc1_address", Pool([ODILE[0], odile_resumes, *ODILE[1:]]))
    await serve("bc2_address", Pool(JULIEN))

    async def release_odile_later():
        await asyncio.sleep(0.6)  # laisse largement le temps à Julien de tout traiter, si rien ne le retient
        odile_resumes.set()

    releaser = asyncio.create_task(release_odile_later())
    cursors = await play(battle, referee, uris, lambda: finished(battle))
    await releaser

    assert await rounds_of(prisma_tx, battle) == [(400, 1, True), (401, 2, True), (402, 1, True)]
    assert (await prisma_tx.battles.find_unique(where={"id": 35})).is_finished is True
    assert referee.event_dispatcher.hit_result.await_count == 3
    ends = referee.event_dispatcher.battle_end.await_args_list
    assert len(ends) == 1 and ends[0].kwargs["winner"] == 1  # Odile 2 PV, Julien 1 PV
    assert (ends[0].kwargs["contender_1_pv"], ends[0].kwargs["contender_2_pv"]) == (2, 1)
    # aucune share perdue: les deux curseurs sont allés au bout
    assert cursors["address=bc1_address"].stored == (1, 4) and cursors["address=bc2_address"].stored == (1, 4)


@pytest.mark.asyncio
async def test_never_deletes_unfinalized_rounds_even_if_the_ahead_stream_delivers_first(prisma_tx: Prisma, referee: Referee, pools):
    """Même scénario, observé de l'extérieur: aucun DELETE de rounds non finalisés tant qu'Odile n'a pas livré."""
    serve, uris = pools
    battle = await create_battle(prisma_tx)
    referee.event_dispatcher = AsyncMock()
    odile_resumes = asyncio.Event()
    await serve("bc1_address", Pool([ODILE[0], odile_resumes, *ODILE[1:]]))
    await serve("bc2_address", Pool(JULIEN))
    await play(battle, referee, uris, lambda: False, timeout=0.6)  # Odile reste bloquée sur son 2e message
    assert battle.is_finished is False
    assert await prisma_tx.rounds.count(where={"battle_id": 35}) >= 1
    assert (await prisma_tx.battles.find_unique(where={"id": 35})).is_finished is False
    referee.event_dispatcher.battle_end.assert_not_called()


@pytest.mark.asyncio
async def test_synchronized_streams_behave_as_before(prisma_tx: Prisma, referee: Referee, pools):
    serve, uris = pools
    battle = await create_battle(prisma_tx)
    referee.event_dispatcher = AsyncMock()
    await serve("bc1_address", Pool(ODILE))
    await serve("bc2_address", Pool(JULIEN))
    await play(battle, referee, uris, lambda: finished(battle))
    assert await rounds_of(prisma_tx, battle) == [(400, 1, True), (401, 2, True), (402, 1, True)]
    assert battle.is_finished is True


@pytest.mark.asyncio
async def test_a_silent_contender_does_not_block_the_other_stream(prisma_tx: Prisma, referee: Referee, pools):
    """Julien n'envoie rien (mineur arrêté) mais son flux est à jour (heartbeat): Odile joue seule jusqu'à la fin."""
    serve, uris = pools
    battle = await create_battle(prisma_tx, rounds=2)
    referee.event_dispatcher = AsyncMock()
    await serve("bc1_address", Pool(ODILE[:3]))
    await serve("bc2_address", Pool([]))
    await play(battle, referee, uris, lambda: finished(battle))
    assert battle.is_finished is True  # fin au max de rounds, comme avant la synchronisation
    assert await prisma_tx.rounds.count(where={"battle_id": 35}) == 0


@pytest.mark.asyncio
async def test_an_unreachable_stream_does_not_block_the_other_forever(prisma_tx: Prisma, referee: Referee, pools, monkeypatch):
    serve, uris = pools
    monkeypatch.setattr(settings, "stream_sync_stall_s", 0.3)
    battle = await create_battle(prisma_tx, rounds=2)
    referee.event_dispatcher = AsyncMock()
    await serve("bc1_address", Pool(ODILE[:3]))
    uris["bc2_address"] = "ws://127.0.0.1:1/unreachable"
    await play(battle, referee, uris, lambda: finished(battle), timeout=4.0)
    assert battle.is_finished is True


@pytest.mark.asyncio
async def test_single_stream_battle_never_waits(prisma_tx: Prisma, referee: Referee, pools):
    """Même adresse et même worker pour les deux contenders: un seul flux, donc personne à attendre."""
    serve, uris = pools
    battle = await create_battle(prisma_tx, rounds=2, address_2="bc1_address", worker_1="rig", worker_2="rig")
    referee.event_dispatcher = AsyncMock()
    shares = [share_msg("bc1_address", 400 + i, 0, 10, seq=i + 1, worker="rig") for i in range(6)]
    await serve("bc1_address", Pool(shares))
    cursors = await play(battle, referee, uris, lambda: False, timeout=1.0)
    assert list(cursors) == ["workername=bc1_address.rig"]
    assert cursors["workername=bc1_address.rig"].stored == (1, 6), "toutes les shares ont été traitées sans attente"
