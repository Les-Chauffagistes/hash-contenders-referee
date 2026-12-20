import random
from unittest.mock import AsyncMock

import pytest

from tests.factories import make_share

CONTENDERS = {"bc1": "rigA", "bc2": "rigB"}


class CountingPrisma:
    """Délègue à la transaction de test en comptant les requêtes SQL brutes."""

    def __init__(self, inner):
        self._inner, self.raw_queries = inner, 0

    def __getattr__(self, name):
        return getattr(self._inner, name)

    async def execute_raw(self, *args, **kwargs):
        self.raw_queries += 1
        return await self._inner.execute_raw(*args, **kwargs)

    async def query_raw(self, *args, **kwargs):
        self.raw_queries += 1
        return await self._inner.query_raw(*args, **kwargs)


async def make_battle(prisma, battle_id):
    return await prisma.battles.create(data={
        "id": battle_id, "rounds": 50, "owner_user_id": 1,
        "contender_1_address": "bc1", "contender_1_name": "One",
        "contender_2_address": "bc2", "contender_2_name": "Two",
        "contenders_pv": 1000, "start_height": 400,
    })


def random_shares(n: int, seed: int):
    """Suite de shares avec blocs qui avancent, entrelacements aux frontières et diffs variés."""
    rng = random.Random(seed)
    block, shares = 400, []
    for i in range(n):
        if rng.random() < 0.15:
            block += 1
        b = block - 1 if rng.random() < 0.1 and block > 400 else block  # share en retard d'un bloc
        address = rng.choice(list(CONTENDERS))
        shares.append(make_share(address, b, worker=CONTENDERS[address], diff=rng.randint(1, 5000), result=rng.random() > 0.05))
    return shares


async def rounds_state(prisma, battle_id):
    rows = await prisma.rounds.find_many(where={"battle_id": battle_id}, order={"block_height": "asc"})
    return [(r.block_height, r.contender_1_best_diff, r.contender_2_best_diff, r.winner, r.finalized_at is not None) for r in rows]


@pytest.mark.asyncio
async def test_cached_processing_gives_the_same_rounds_as_processing_without_cache(prisma_tx, referee):
    referee.event_dispatcher = AsyncMock()
    with_cache = await make_battle(prisma_tx, 1)
    without_cache = await make_battle(prisma_tx, 2)

    for share in random_shares(60, seed=7):
        await referee.on_share(with_cache, share)
        referee._caches.clear()  # équivaut au comportement d'avant: aucune connaissance préalable
        await referee.on_share(without_cache, share)

    assert await rounds_state(prisma_tx, 1) == await rounds_state(prisma_tx, 2)
    assert len(await rounds_state(prisma_tx, 1)) > 5  # le scénario traverse bien plusieurs blocs


@pytest.mark.asyncio
async def test_hit_results_and_best_shares_are_the_same_with_and_without_cache(prisma_tx, referee):
    def calls(mock):
        return [(c.kwargs.get("block_height"), c.kwargs.get("winner")) for c in mock.hit_result.await_args_list]

    shares = random_shares(60, seed=11)

    referee.event_dispatcher = AsyncMock()
    battle = await make_battle(prisma_tx, 1)
    for share in shares:
        await referee.on_share(battle, share)
    cached = calls(referee.event_dispatcher), referee.event_dispatcher.new_best_share.await_count

    referee.event_dispatcher = AsyncMock()
    battle = await make_battle(prisma_tx, 2)
    for share in shares:
        referee._caches.clear()
        await referee.on_share(battle, share)
    plain = calls(referee.event_dispatcher), referee.event_dispatcher.new_best_share.await_count

    assert cached == plain


@pytest.mark.asyncio
async def test_steady_shares_cost_almost_no_queries(prisma_tx, referee):
    referee.event_dispatcher = AsyncMock()
    counting = CountingPrisma(prisma_tx)
    referee.prisma = counting
    battle = await make_battle(prisma_tx, 1)

    await referee.on_share(battle, make_share("bc1", 400, worker="rigA", diff=1000))
    await referee.on_share(battle, make_share("bc2", 400, worker="rigB", diff=1000))
    before = counting.raw_queries
    for _ in range(200):  # shares de même bloc qui n'améliorent aucun record
        await referee.on_share(battle, make_share("bc1", 400, worker="rigA", diff=10))
        await referee.on_share(battle, make_share("bc2", 400, worker="rigB", diff=10))

    assert counting.raw_queries - before <= 1  # au plus un `finalize` de rattrapage au tout début
    assert referee.event_dispatcher.new_share.await_count == 402  # chaque share valide reste diffusé


@pytest.mark.asyncio
async def test_finalization_is_still_picked_up_when_the_next_block_arrives(prisma_tx, referee):
    referee.event_dispatcher = AsyncMock()
    battle = await make_battle(prisma_tx, 1)
    await referee.on_share(battle, make_share("bc1", 400, worker="rigA", diff=900))
    await referee.on_share(battle, make_share("bc2", 400, worker="rigB", diff=800))
    await referee.on_share(battle, make_share("bc1", 400, worker="rigA", diff=5))  # sans effet, mis en cache
    await referee.on_share(battle, make_share("bc1", 401, worker="rigA", diff=700))
    await referee.on_share(battle, make_share("bc2", 401, worker="rigB", diff=600))
    await referee.on_share(battle, make_share("bc1", 402, worker="rigA", diff=100))

    # 400 est finalisé dès que 401 a des shares des deux côtés; 401 attend encore un 402 des deux côtés.
    rows = {r[0]: r for r in await rounds_state(prisma_tx, 1)}
    assert rows[400][3:] == (1, True)
    assert rows[401][3:] == (None, False)
    assert referee.event_dispatcher.hit_result.await_count == 1
