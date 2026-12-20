"""Synchronisation des flux WS d'une même bataille (squelette: sans effet pour l'instant)."""
import time
from datetime import datetime
from typing import Callable


class StreamHandle:
    """Ce qu'un `WebsocketWrapper` sait de son flux et dit à la synchronisation de sa bataille."""

    def __init__(self, sync: "BattleStreamSync", key: str):
        self.sync, self.key = sync, key

    async def admit(self, share_time: datetime) -> bool:
        return True

    def processed(self, share_time: datetime) -> None: ...

    def mark_idle(self, at: datetime | None = None) -> None: ...

    def touch(self) -> None: ...

    def set_connected(self, connected: bool) -> None: ...

    def stop(self) -> None: ...


class BattleStreamSync:
    def __init__(
        self,
        tolerance_s: float,
        stall_s: float,
        poll_s: float = 0.5,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.tolerance_s, self.stall_s, self.poll_s, self.clock = tolerance_s, stall_s, poll_s, clock
        self.handles: dict[str, StreamHandle] = {}

    def register(self, key: str) -> StreamHandle:
        return self.handles.setdefault(key, StreamHandle(self, key))

    def lagging(self, share_time: datetime) -> bool:
        return False

    async def wait_peers(self, share_time: datetime) -> None: ...

    def close(self) -> None: ...
