from typing import Callable
from functools import partial

from src.apis.chauffagistes_pool.ws import WebsocketWrapper
from src.database.share_cursors import StreamCursor
from src.utils.shares import ShareStream, contender_streams, stream_key


def build_battle_streams(
    battle,
    referee,
    *,
    make_url: Callable[[ShareStream], str],
    make_cursor: Callable[[str], StreamCursor],
    **ws_kwargs,
) -> list[WebsocketWrapper]:
    """Un `WebsocketWrapper` par flux distinct de la bataille, tous branchés sur `referee.on_share`."""
    sync = referee.open_sync(battle.id)
    wrappers = []
    for stream in contender_streams(battle):
        key = stream_key(stream.address, stream.worker)
        wrappers.append(
            WebsocketWrapper(
                make_url(stream),
                partial(referee.on_share, battle),
                make_cursor(key),
                sync=sync.register(key),
                **ws_kwargs,
            )
        )
    return wrappers
