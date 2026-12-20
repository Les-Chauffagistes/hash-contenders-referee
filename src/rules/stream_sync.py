"""Synchronisation des flux WS d'une même bataille (contre-pression).

Chaque contender est lu par son propre flux, et les flux avancent indépendamment. En rattrapage de backlog ils
peuvent être séparés de plusieurs blocks. Or les règles du jeu (création de round, finalisation, fin au max de
rounds) supposent que les deux flux ont livré à peu près la même période: un flux en avance ne doit donc pas
traiter une share tant que les autres n'ont pas atteint (à une tolérance près) son instant. Il attend, il ne
jette rien: le curseur du flux ne passe jamais une share non traitée.

Un autre flux ne retient pas indéfiniment: il n'est plus attendu s'il est à jour et n'a rien à livrer (`idle`),
arrêté, ou sans activité depuis `stall_s` (mort, déconnecté, muet).
"""
import asyncio
import time
from datetime import datetime, timezone
from typing import Callable


def _utc(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


class StreamHandle:
    """Ce qu'un `WebsocketWrapper` sait de son flux et dit à la synchronisation de sa bataille."""

    def __init__(self, sync: "BattleStreamSync", key: str):
        self.sync, self.key = sync, key
        self.frontier: datetime | None = None  # temps de share le plus avancé que ce flux a atteint
        self.idle = False  # à jour et rien à livrer: n'est plus attendu, quel que soit son `frontier`
        self.connected = False
        self.stopped = False
        self.last_activity = sync.clock()

    async def admit(self, share_time: datetime) -> bool:
        """Attend que les autres flux aient rattrapé `share_time` (à la tolérance près). True: la share peut être
        traitée. False: ce flux est arrêté, la share ne doit pas être traitée (elle sera rejouée)."""
        share_time = _utc(share_time)
        if self.frontier is None or share_time > self.frontier:
            self.frontier = share_time  # ce flux est au moins là: les autres n'ont pas à l'attendre
            self.sync._notify()
        return await self.sync._wait(share_time, self)

    def would_block(self, share_time: datetime) -> bool:
        return bool(self.sync._blockers(_utc(share_time), exclude=self))

    def processed(self, share_time: datetime) -> None:
        """Une share de ce flux est traitée (ou abandonnée après retries): le flux est actif et à cet instant."""
        share_time = _utc(share_time)
        if self.frontier is None or share_time > self.frontier:
            self.frontier = share_time
        self.idle = False
        self._active()

    def mark_idle(self, at: datetime | None = None) -> None:
        """Ce flux est à jour et n'a rien à livrer (rejeu terminé, file vide)."""
        self.idle = True
        if at is not None and (self.frontier is None or _utc(at) > self.frontier):
            self.frontier = _utc(at)
        self._active()

    def touch(self) -> None:
        self._active()

    def set_connected(self, connected: bool) -> None:
        self.connected = connected
        if not connected:
            self.idle = False  # des shares peuvent arriver pendant la coupure: plus « à jour »
        self._active()

    def stop(self) -> None:
        self.stopped = True
        self.sync._notify()

    def _active(self) -> None:
        self.last_activity = self.sync.clock()
        self.sync._notify()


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
        self.closed = False
        self._changed = asyncio.Event()

    def register(self, key: str) -> StreamHandle:
        if key not in self.handles:
            self.handles[key] = StreamHandle(self, key)
        return self.handles[key]

    def _notify(self) -> None:
        event, self._changed = self._changed, asyncio.Event()
        event.set()

    def _blockers(self, share_time: datetime, exclude: StreamHandle | None = None) -> list[StreamHandle]:
        """Les flux qui n'ont pas encore atteint `share_time` (à la tolérance près) et qu'il faut attendre."""
        if self.closed:
            return []
        now = self.clock()
        blockers = []
        for handle in self.handles.values():
            if handle is exclude or handle.stopped or handle.idle:
                continue
            if handle.frontier is not None and (share_time - handle.frontier).total_seconds() <= self.tolerance_s:
                continue
            if now - handle.last_activity > self.stall_s:
                continue  # mort, déconnecté ou muet depuis trop longtemps: on ne l'attend plus
            blockers.append(handle)
        return blockers

    async def _wait(self, share_time: datetime, me: StreamHandle | None) -> bool:
        while True:
            if me is not None and me.stopped:
                return False
            if not self._blockers(share_time, exclude=me):
                return True
            changed = self._changed
            try:
                await asyncio.wait_for(changed.wait(), self.poll_s)  # le sondage couvre l'expiration de `stall_s`
            except asyncio.TimeoutError:
                pass

    def lagging(self, share_time: datetime) -> bool:
        """Un flux au moins n'a pas atteint `share_time` (hors tolérance) et est encore attendu."""
        return bool(self._blockers(_utc(share_time)))

    async def wait_peers(self, share_time: datetime) -> None:
        await self._wait(_utc(share_time), None)

    def close(self) -> None:
        """La bataille est terminée: plus rien n'attend."""
        self.closed = True
        self._notify()
