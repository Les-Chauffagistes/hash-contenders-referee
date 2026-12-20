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
    return [
        WebsocketWrapper(
            make_url(stream),
            partial(referee.on_share, battle),
            make_cursor(stream_key(stream.address, stream.worker)),
            **ws_kwargs,
        )
        for stream in contender_streams(battle)
    ]
