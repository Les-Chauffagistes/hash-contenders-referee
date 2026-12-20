"""Synchronisation des flux d'une bataille: logique pure, sans réseau ni base."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from src.rules.stream_sync import BattleStreamSync

T0 = datetime(2026, 12, 20, 11, 0, tzinfo=timezone.utc)


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def make_sync(stall_s: float = 30.0, tolerance_s: float = 60.0) -> BattleStreamSync:
    return BattleStreamSync(tolerance_s=tolerance_s, stall_s=stall_s, poll_s=0.01)


async def settles(task: asyncio.Task, wait: float = 0.1) -> bool:
    """True si la tâche a fini dans le délai (False: elle est restée bloquée)."""
    await asyncio.wait({task}, timeout=wait)
    return task.done()


@pytest.mark.asyncio
async def test_a_single_stream_is_never_blocked():
    handle = make_sync().register("only")
    assert await asyncio.wait_for(handle.admit(at(0)), 1) is True
    assert await asyncio.wait_for(handle.admit(at(100000)), 1) is True


@pytest.mark.asyncio
async def test_leader_waits_until_the_laggard_reaches_its_share_time():
    sync = make_sync()
    lead, lag = sync.register("lead"), sync.register("lag")
    lag.processed(at(0))
    waiting = asyncio.create_task(lead.admit(at(900)))
    assert not await settles(waiting), "le flux en avance doit attendre"
    lag.processed(at(300))
    assert not await settles(waiting), "encore 600 s de retard"
    lag.processed(at(850))  # 50 s de retard <= tolérance (60 s)
    assert await settles(waiting)
    assert waiting.result() is True


@pytest.mark.asyncio
async def test_streams_within_the_tolerance_never_wait():
    sync = make_sync(tolerance_s=60)
    a, b = sync.register("a"), sync.register("b")
    b.processed(at(100))
    assert await asyncio.wait_for(a.admit(at(160)), 1)  # exactement la tolérance
    waiting = asyncio.create_task(a.admit(at(161)))
    assert not await settles(waiting)
    waiting.cancel()


@pytest.mark.asyncio
async def test_the_most_behind_stream_is_never_blocked_by_the_leader():
    sync = make_sync()
    lead, lag = sync.register("lead"), sync.register("lag")
    waiting = asyncio.create_task(lead.admit(at(3600)))  # le meneur est arrêté à la porte
    await asyncio.sleep(0.02)
    assert await asyncio.wait_for(lag.admit(at(10)), 1) is True  # pas d'interblocage
    waiting.cancel()


@pytest.mark.asyncio
async def test_an_up_to_date_idle_stream_does_not_hold_the_other_back():
    sync = make_sync()
    lead, silent = sync.register("lead"), sync.register("silent")
    silent.mark_idle()  # à jour, rien à livrer (mineur arrêté)
    assert await asyncio.wait_for(lead.admit(at(100000)), 1) is True


@pytest.mark.asyncio
async def test_a_share_on_an_idle_stream_makes_it_active_again():
    sync = make_sync()
    lead, other = sync.register("lead"), sync.register("other")
    other.mark_idle()
    other.processed(at(0))  # il a de nouveau une position, qui compte
    waiting = asyncio.create_task(lead.admit(at(900)))
    assert not await settles(waiting)
    waiting.cancel()


@pytest.mark.asyncio
async def test_a_stream_that_never_reported_blocks_until_it_stalls():
    sync = make_sync(stall_s=0.15)
    lead, _unknown = sync.register("lead"), sync.register("unknown")
    waiting = asyncio.create_task(lead.admit(at(0)))
    assert not await settles(waiting, 0.05)
    assert await settles(waiting, 1.0), "un flux muet trop longtemps n'est plus attendu"
    assert waiting.result() is True


@pytest.mark.asyncio
async def test_a_disconnected_stream_blocks_only_for_the_stall_delay():
    sync = make_sync(stall_s=0.2)
    lead, lag = sync.register("lead"), sync.register("lag")
    lag.set_connected(True)
    lag.processed(at(0))
    lag.mark_idle()
    lag.set_connected(False)  # un flux déconnecté n'est plus « à jour »
    waiting = asyncio.create_task(lead.admit(at(900)))
    assert not await settles(waiting, 0.05)
    assert await settles(waiting, 1.0)


@pytest.mark.asyncio
async def test_activity_of_the_laggard_postpones_the_stall():
    sync = make_sync(stall_s=0.2)
    lead, lag = sync.register("lead"), sync.register("lag")
    lag.processed(at(0))
    waiting = asyncio.create_task(lead.admit(at(900)))
    for _ in range(8):  # le retardataire rattrape son backlog: activité continue
        await asyncio.sleep(0.05)
        lag.touch()
    assert not waiting.done()
    waiting.cancel()


@pytest.mark.asyncio
async def test_a_stopped_stream_no_longer_holds_the_other_back():
    sync = make_sync()
    lead, lag = sync.register("lead"), sync.register("lag")
    lag.processed(at(0))
    waiting = asyncio.create_task(lead.admit(at(900)))
    assert not await settles(waiting)
    lag.stop()
    assert await settles(waiting)
    assert waiting.result() is True


@pytest.mark.asyncio
async def test_a_stopped_stream_is_not_admitted():
    sync = make_sync()
    lead, _ = sync.register("lead"), sync.register("lag")
    waiting = asyncio.create_task(lead.admit(at(900)))
    assert not await settles(waiting)
    lead.stop()
    assert await settles(waiting)
    assert waiting.result() is False, "le share ne doit pas être traité: le curseur ne bouge pas"


@pytest.mark.asyncio
async def test_closing_the_battle_releases_every_waiter():
    sync = make_sync()
    lead, _ = sync.register("lead"), sync.register("lag")
    waiting = asyncio.create_task(lead.admit(at(900)))
    assert not await settles(waiting)
    sync.close()
    assert await settles(waiting)
    assert waiting.result() is True
    assert await asyncio.wait_for(lead.admit(at(99999)), 1) is True  # et plus rien n'attend après


@pytest.mark.asyncio
async def test_lagging_and_wait_peers_tell_whether_a_peer_is_behind():
    sync = make_sync()
    lead, lag = sync.register("lead"), sync.register("lag")
    lag.processed(at(0))
    lead.processed(at(900))
    assert sync.lagging(at(900)) is True
    assert sync.lagging(at(50)) is False
    waiting = asyncio.create_task(sync.wait_peers(at(900)))
    assert not await settles(waiting)
    lag.mark_idle()
    assert await settles(waiting)
    assert sync.lagging(at(900)) is False


@pytest.mark.asyncio
async def test_naive_datetimes_are_read_as_utc():
    sync = make_sync()
    a, b = sync.register("a"), sync.register("b")
    b.processed(datetime(2026, 12, 20, 11, 0))
    assert await asyncio.wait_for(a.admit(at(30)), 1)
