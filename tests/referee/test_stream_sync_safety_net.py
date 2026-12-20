"""Filet de sécurité de la branche « max rounds » quand un autre flux de la bataille est en retard."""
import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from prisma import Prisma

from src.rules.Referee import Referee
from tests.factories import make_share

T0 = datetime(2026, 12, 20, 11, 0, tzinfo=timezone.utc)


def share_at(address: str, block: int, seconds: float, diff: float = 100.0):
    share = make_share(address, block, diff=diff)
    share.created_at = T0 + timedelta(seconds=seconds)
    return share


async def create_battle(prisma_tx: Prisma, rounds: int = 2, pv: int = 3):
    return await prisma_tx.battles.create(
        data={
            "id": 1, "rounds": rounds, "owner_user_id": 1,
            "contender_1_address": "bc1_address", "contender_1_name": "C1",
            "contender_2_address": "bc2_address", "contender_2_name": "C2",
            "contenders_pv": pv, "start_height": 400,
        }
    )


async def settles(task: asyncio.Task, wait: float = 0.3) -> bool:
    await asyncio.wait({task}, timeout=wait)
    return task.done()


@pytest.mark.asyncio
async def test_max_rounds_branch_never_deletes_unfinalized_rounds_while_a_peer_lags(prisma_tx: Prisma, referee: Referee):
    battle = await create_battle(prisma_tx)
    referee.event_dispatcher = AsyncMock()
    sync = referee.open_sync(battle.id)
    sync.poll_s = 0.02
    leader, laggard = sync.register("address=bc1_address"), sync.register("address=bc2_address")

    # Le flux du contender 1 a avancé jusqu'au block 401; celui du contender 2 est resté au block 400.
    await referee.on_share(battle, share_at("bc1_address", 400, 0, 100))
    await referee.on_share(battle, share_at("bc2_address", 400, 5, 50))
    await referee.on_share(battle, share_at("bc1_address", 401, 600, 100))
    laggard.processed(T0 + timedelta(seconds=5))
    leader.processed(T0 + timedelta(seconds=1200))

    # Première share du block 402 (max atteint: 2 rounds) alors que le flux 2 n'a pas livré le block 401.
    late = asyncio.create_task(referee.on_share(battle, share_at("bc1_address", 402, 1200, 100)))
    assert not await settles(late), "la share doit attendre le flux en retard, pas déclencher la fin de bataille"
    assert await prisma_tx.rounds.count(where={"battle_id": battle.id}) == 2, "aucun round supprimé"
    assert (await prisma_tx.battles.find_unique(where={"id": battle.id})).is_finished is False
    referee.event_dispatcher.battle_end.assert_not_called()

    # Le flux en retard livre enfin le block 401, puis rattrape le temps de la share en attente.
    await referee.on_share(battle, share_at("bc2_address", 401, 610, 10))
    laggard.processed(T0 + timedelta(seconds=1200))
    assert await settles(late, 2.0), "la share en attente est retraitée une fois le flux rattrapé"
    await late

    rounds = await prisma_tx.rounds.find_many(where={"battle_id": battle.id}, order={"block_height": "asc"})
    assert [(r.block_height, r.winner, r.finalized_at is not None) for r in rounds] == [(400, 1, True), (401, 1, True)]
    assert (await prisma_tx.battles.find_unique(where={"id": battle.id})).is_finished is True
    referee.event_dispatcher.battle_end.assert_called_once()


@pytest.mark.asyncio
async def test_max_rounds_branch_is_unchanged_when_no_peer_lags(prisma_tx: Prisma, referee: Referee):
    """Historique: un seul contender joue, les autres flux sont à jour -> nettoyage et fin aux PV."""
    battle = await create_battle(prisma_tx)
    referee.event_dispatcher = AsyncMock()
    sync = referee.open_sync(battle.id)
    sync.poll_s = 0.02
    mine, silent = sync.register("address=bc1_address"), sync.register("address=bc2_address")
    silent.mark_idle()
    for block, seconds in ((400, 0), (401, 600), (402, 1200)):
        mine.processed(T0 + timedelta(seconds=seconds))
        await asyncio.wait_for(referee.on_share(battle, share_at("bc1_address", block, seconds)), 2)
    assert (await prisma_tx.battles.find_unique(where={"id": battle.id})).is_finished is True
    assert await prisma_tx.rounds.count(where={"battle_id": battle.id}) == 0


@pytest.mark.asyncio
async def test_ending_the_battle_releases_the_streams_waiting_at_the_gate(prisma_tx: Prisma, referee: Referee):
    battle = await create_battle(prisma_tx)
    referee.event_dispatcher = AsyncMock()
    sync = referee.open_sync(battle.id)
    sync.poll_s = 0.02
    leader, laggard = sync.register("a"), sync.register("b")
    laggard.processed(T0)
    waiting = asyncio.create_task(leader.admit(T0 + timedelta(seconds=3000)))
    assert not await settles(waiting, 0.1)
    await referee._finish_by_max_rounds(battle)
    assert await settles(waiting, 1.0), "la fin de bataille doit libérer les flux en attente"
