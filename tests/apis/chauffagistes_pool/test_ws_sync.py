"""WebsocketWrapper + synchronisation des flux: contre-pression, signal « à jour », déconnexion."""
import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
import websockets

from src.apis.chauffagistes_pool.ws import WebsocketWrapper
from src.rules.stream_sync import BattleStreamSync
from tests.factories import make_share

T0 = datetime(2026, 12, 20, 11, 0, tzinfo=timezone.utc)


def share_msg(seq: int, seconds: float) -> dict:
    share = make_share("bc1", 800000, worker="rig")
    share.epoch, share.seq, share.share_id = 1, seq, f"test:0/0.sharelog:{seq}"
    share.created_at = T0 + timedelta(seconds=seconds)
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


class Script:
    """Serveur WS scripté: hello, puis des messages (ou un Event à attendre), puis reste ouvert."""

    def __init__(self, items, head="1:0", close_after=False):
        self.items, self.head, self.close_after = items, head, close_after

    async def handler(self, ws):
        await ws.send(json.dumps({"type": "hello", "cursor": "1:0", "head": self.head}))
        for item in self.items:
            if isinstance(item, asyncio.Event):
                await item.wait()
            else:
                await ws.send(json.dumps(item))
        if self.close_after:
            await ws.close(1011)
        else:
            await ws.wait_closed()


@pytest_asyncio.fixture
async def serve():
    servers = []

    async def start(script: Script) -> str:
        server = await websockets.serve(script.handler, "127.0.0.1", 0)
        servers.append(server)
        return f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1/shares/stream?address=bc1"

    yield start
    for server in servers:
        server.close()
        await server.wait_closed()


class Rec:
    def __init__(self, always_fail=False):
        self.seqs, self.always_fail = [], always_fail

    async def __call__(self, share):
        if self.always_fail:
            raise RuntimeError("boom")
        self.seqs.append(share.seq)


def sync_with_peer(stall_s=30.0):
    sync = BattleStreamSync(tolerance_s=60, stall_s=stall_s, poll_s=0.02)
    peer = sync.register("peer")
    return sync, peer


async def until(predicate, timeout=5.0):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


async def listening(uri, on_message, cursor, sync_handle, **kwargs):
    kwargs = {"retry_delay": 0.01, "reconnect_delay": 0.05, **kwargs}
    wrapper = WebsocketWrapper(uri, on_message, cursor, sync=sync_handle, **kwargs)
    return wrapper, asyncio.create_task(wrapper.continuous_listener())


async def shutdown(wrapper, task):
    await wrapper.stop()
    await asyncio.wait_for(task, 5)


@pytest.mark.asyncio
async def test_a_share_ahead_of_the_peer_waits_and_the_cursor_does_not_move_past_it(serve):
    sync, peer = sync_with_peer()
    peer.processed(T0)
    uri = await serve(Script([share_msg(1, 10), share_msg(2, 900), share_msg(3, 910)]))
    cursor, rec = FakeCursor(), Rec()
    wrapper, task = await listening(uri, rec, cursor, sync.register("me"))
    try:
        await until(lambda: rec.seqs == [1])
        await asyncio.sleep(0.3)
        assert rec.seqs == [1], "la share 2 (15 min d'avance) ne doit pas être traitée"
        assert cursor.stored == (1, 1), "le curseur ne doit jamais dépasser une share non traitée"
        peer.processed(T0 + timedelta(seconds=880))
        await until(lambda: rec.seqs == [1, 2, 3])
        await until(lambda: cursor.stored == (1, 3))
    finally:
        await shutdown(wrapper, task)


@pytest.mark.asyncio
async def test_a_heartbeat_with_nothing_queued_marks_the_stream_up_to_date(serve):
    sync, _ = sync_with_peer()
    me_lead = sync.register("lead")
    me_lead.processed(T0 + timedelta(seconds=900))
    assert sync.lagging(T0 + timedelta(seconds=900)), "le pair n'a encore rien dit"
    uri = await serve(Script([{"type": "heartbeat", "time": "2026-12-20T11:15:00+00:00"}]))
    wrapper, task = await listening(uri, Rec(), FakeCursor(), sync.handles["peer"])
    try:
        await until(lambda: not sync.lagging(T0 + timedelta(seconds=900)))
    finally:
        await shutdown(wrapper, task)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["heartbeat", "watermark"])
async def test_a_heartbeat_during_a_replay_does_not_count_as_up_to_date(serve, kind):
    sync, peer = sync_with_peer()
    sync.register("lead").processed(T0 + timedelta(seconds=900))
    # `hello` annonce une tête à 1:100; le heartbeat n'est qu'à 1:50: le replay n'est pas fini.
    uri = await serve(Script([{"type": kind, "cursor": "1:50", "time": "2026-12-20T11:15:00+00:00",
                               "watermark": "2026-12-20T11:15:00+00:00"}], head="1:100"))
    wrapper, task = await listening(uri, Rec(), FakeCursor(), peer)
    try:
        await asyncio.sleep(0.3)
        assert sync.lagging(T0 + timedelta(seconds=900))
    finally:
        await shutdown(wrapper, task)


@pytest.mark.asyncio
async def test_a_heartbeat_reaching_the_head_counts_as_up_to_date(serve):
    sync, peer = sync_with_peer()
    sync.register("lead").processed(T0 + timedelta(seconds=900))
    assert sync.lagging(T0 + timedelta(seconds=900)), "avant toute nouvelle du flux, il est attendu"
    uri = await serve(Script([{"type": "heartbeat", "cursor": "1:100", "time": "2026-12-20T11:15:00+00:00"}], head="1:100"))
    wrapper, task = await listening(uri, Rec(), FakeCursor(), peer)
    try:
        await until(lambda: not sync.lagging(T0 + timedelta(seconds=900)))
    finally:
        await shutdown(wrapper, task)


@pytest.mark.asyncio
async def test_a_dropped_connection_clears_the_up_to_date_signal(serve):
    sync, peer = sync_with_peer()
    sync.register("lead").processed(T0 + timedelta(seconds=900))
    drop = asyncio.Event()
    uri = await serve(Script([{"type": "heartbeat"}, drop], close_after=True))
    wrapper, task = await listening(uri, Rec(), FakeCursor(), peer, reconnect_delay=30.0)
    try:
        await until(lambda: not sync.lagging(T0 + timedelta(seconds=900)))
        drop.set()  # le serveur coupe la connexion
        await until(lambda: sync.lagging(T0 + timedelta(seconds=900)))
    finally:
        await shutdown(wrapper, task)


@pytest.mark.asyncio
async def test_a_dead_stream_stops_holding_the_peer_after_the_stall_delay():
    sync, _peer = sync_with_peer(stall_s=0.3)
    handle = sync.register("me")
    wrapper, task = await listening("ws://127.0.0.1:1/unreachable", Rec(), FakeCursor(), handle, reconnect_delay=0.05)
    try:
        admitted = asyncio.create_task(sync.handles["peer"].admit(T0 + timedelta(seconds=900)))
        await asyncio.wait({admitted}, timeout=0.1)
        assert not admitted.done()
        await asyncio.wait_for(admitted, 3)
    finally:
        await shutdown(wrapper, task)


@pytest.mark.asyncio
async def test_a_share_abandoned_after_retries_still_advances_the_stream_position(serve):
    sync, peer = sync_with_peer()
    sync.register("lead").processed(T0 + timedelta(seconds=900))
    assert sync.lagging(T0 + timedelta(seconds=900))
    uri = await serve(Script([share_msg(1, 900)]))
    wrapper, task = await listening(uri, Rec(always_fail=True), FakeCursor(), peer, process_attempts=2)
    try:
        await until(lambda: not sync.lagging(T0 + timedelta(seconds=900)))
    finally:
        await shutdown(wrapper, task)


@pytest.mark.asyncio
async def test_stopping_a_stream_releases_the_peer_and_leaves_the_share_unprocessed(serve):
    sync, peer = sync_with_peer()
    peer.processed(T0)
    uri = await serve(Script([share_msg(1, 900)]))
    cursor, rec = FakeCursor(), Rec()
    wrapper, task = await listening(uri, rec, cursor, sync.register("me"))
    await asyncio.sleep(0.3)
    assert rec.seqs == []
    await shutdown(wrapper, task)
    assert rec.seqs == [] and cursor.stored == (1, 0), "arrêt en attente: la share reste à rejouer"
    assert await asyncio.wait_for(peer.admit(T0 + timedelta(seconds=5000)), 1) is True
