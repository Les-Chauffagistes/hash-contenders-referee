import asyncio
import time
from dataclasses import dataclass, field

from prisma import Prisma
from prisma.models import battles
from src.event_dispatcher.WebsocketBroadcaster import WebsocketBroadcaster
from chauff_cmn.models import PoolWebsocketShareElement
from chauff_cmn.logging import logger as log
from src.utils.shares import get_worker_name
from src.rules.stream_sync import BattleStreamSync
from src.apis.contenders import send_termination_event_to_frontend


# Un `finalize_rounds` sans changement d'état connu est quand même rejoué au plus tard après ce délai
# (filet de sécurité si la base est modifiée hors de ce process).
FINALIZE_REFRESH_S = 5.0


@dataclass
class _BattleCache:
    """Ce que ce process sait déjà de l'état d'une bataille en base, pour éviter des requêtes sans effet.

    Tout ce qui est mémorisé ici ne fait que croître en base (rounds créés, best diffs), donc une valeur
    périmée ne peut qu'être trop basse: au pire on refait une requête, jamais on n'en saute une utile.
    """

    known_rounds: set[int] = field(default_factory=set)  # block_height dont le round existe
    best_diff: dict[tuple[int, str], int] = field(default_factory=dict)  # (block, contender) -> borne basse
    version: int = 0  # incrémentée à chaque changement d'état (round créé, best diff, round finalisé)
    last_finalize: tuple[int, int, float] | None = None  # (version, block_height, monotonic) du dernier appel


class Referee:

    prisma: Prisma
    event_dispatcher: WebsocketBroadcaster

    def __init__(self) -> None:
        self._caches: dict[int, _BattleCache] = {}
        self._end_locks: dict[int, asyncio.Lock] = {}
        self.syncs: dict[int, BattleStreamSync] = {}  # un par bataille dont les flux tournent

    def open_sync(self, battle_id: int) -> BattleStreamSync:
        """Synchronisation des flux d'une bataille (créée au démarrage de ses flux)."""
        if battle_id not in self.syncs:
            from src.settings import settings  # import tardif: Settings exige l'environnement complet

            self.syncs[battle_id] = BattleStreamSync(
                settings.stream_sync_tolerance_s, settings.stream_sync_stall_s
            )
        return self.syncs[battle_id]

    def _release_sync(self, battle_id: int) -> None:
        """Bataille terminée: plus aucun flux n'a de raison d'en attendre un autre."""
        sync = self.syncs.get(battle_id)
        if sync is not None:
            sync.close()

    def drop_sync(self, battle_id: int) -> None:
        self._end_locks.pop(battle_id, None)
        sync = self.syncs.pop(battle_id, None)
        if sync is not None:
            sync.close()

    def _cache(self, battle_id: int) -> _BattleCache:
        return self._caches.setdefault(battle_id, _BattleCache())

    def _forget(self, battle_id: int) -> None:
        self._caches.pop(battle_id, None)

    async def get_current_round(self, battle_id: int):
        """Renvoie la hauteur de block du round en cours"""
        result = await self.prisma.rounds.find_many(
            where={"battle_id": battle_id}, order={"block_height": "desc"}, take=1
        )
        if len(result) == 0:
            return None

        else:
            return result[0]
    
    async def get_current_round_number(self, battle_id: int) -> int:
        res = await self.prisma.query_raw(
            """
            SELECT COUNT(*) AS round_number
            FROM rounds
            WHERE battle_id = $1;
            """,
            battle_id,
        )
        return res[0]["round_number"]

    async def compute_pv(self, battle: battles) -> tuple[int, int]:
        """Calcule les PV réstants à partir de l'historique des hits. Renvoie 2 entiers (pv_joueur1, pv_joueur2)"""

        hits_by_contender1 = await self.prisma.query_raw(
            """
            SELECT *
            FROM "rounds"
            WHERE battle_id = $1
            AND contender_1_best_diff > contender_2_best_diff
            AND finalized_at IS NOT NULL
            AND winner IS NOT NULL

            """,
            battle.id,
        )

        hits_by_contenders2 = await self.prisma.query_raw(
            """
            SELECT *
            FROM "rounds"
            WHERE battle_id = $1
            AND contender_1_best_diff < contender_2_best_diff
            AND finalized_at IS NOT NULL
            AND winner IS NOT NULL
            """,
            battle.id,
        )

        return battle.contenders_pv - len(
            hits_by_contenders2
        ), battle.contenders_pv - len(hits_by_contender1)
    
    async def _try_create_round(self, battle_id: int, block_height: int) -> bool:
        """Essaie de créer un round à chaque share"""

        # Egal 1 si le round a bien été créé
        result = await self.prisma.execute_raw(
            """
            INSERT INTO rounds (battle_id, block_height)
            VALUES ($1, $2)
            ON CONFLICT DO NOTHING
            RETURNING battle_id
            """,
            battle_id,
            block_height,
        )
        log.info(f"Created round? {result}")
        return result == 1

    async def _get_rounds_to_close(self, battle: battles, block_height: int):
        return await self.prisma.query_raw(
            """
            WITH ordered AS (
                SELECT
                    battle_id,
                    block_height,
                    contender_1_best_diff,
                    contender_2_best_diff,
                    ROW_NUMBER() OVER (ORDER BY block_height) AS round_number
                FROM rounds
                WHERE battle_id = $1
            )
            SELECT
                o.round_number,
                r.block_height,
                CASE
                    WHEN r.contender_1_best_diff > r.contender_2_best_diff THEN 1
                    WHEN r.contender_2_best_diff > r.contender_1_best_diff THEN 2
                    ELSE NULL
                END AS winner
            FROM rounds r
            JOIN ordered o USING (battle_id, block_height)
            WHERE r.battle_id = $1
            AND r.block_height < $2
            AND r.finalized_at IS NULL
            ORDER BY r.block_height;
            """,
            battle.id,
            block_height,
        )
    
    async def finalize_rounds(self, battle_id: int, next_block_height: int):
        # Un round n est finalisé uniquement quand les deux contenders ont soumis
        # pour un block supérieur à n, évitant de clore un round avant que le pool
        # adverse ait eu le temps d'envoyer ses shares.
        # Si l'un des deux n'a aucun share sur le round lui-même, le block est
        # ignoré : le round est clos sans gagnant (winner NULL).
        rows = await self.prisma.query_raw(
            """
            UPDATE rounds
            SET
                finalized_at = NOW(),
                winner = CASE
                    WHEN contender_1_best_diff = 0 OR contender_2_best_diff = 0 THEN NULL
                    WHEN contender_1_best_diff > contender_2_best_diff THEN 1
                    WHEN contender_2_best_diff > contender_1_best_diff THEN 2
                    ELSE NULL
                END
            WHERE battle_id = $1
            AND block_height < $2
            AND finalized_at IS NULL
            AND EXISTS (
                SELECT 1 FROM rounds r1
                WHERE r1.battle_id = rounds.battle_id
                AND r1.block_height > rounds.block_height
                AND r1.contender_1_best_diff > 0
            )
            AND EXISTS (
                SELECT 1 FROM rounds r2
                WHERE r2.battle_id = rounds.battle_id
                AND r2.block_height > rounds.block_height
                AND r2.contender_2_best_diff > 0
            )
            RETURNING block_height, winner, contender_1_best_diff, contender_2_best_diff;
            """,
            battle_id,
            next_block_height,
        )
        return rows  # seulement les rounds fermés

    async def _force_finalize_last_round(self, battle_id: int, block_height: int) -> list:
        """Finalise le round `block_height` si les deux contenders ont soumis (diffs > 0).
        Utilisé quand le max de rounds est atteint et qu'aucun round supérieur ne sera créé."""
        return await self.prisma.query_raw(
            """
            UPDATE rounds
            SET
                finalized_at = NOW(),
                winner = CASE
                    WHEN contender_1_best_diff > contender_2_best_diff THEN 1
                    WHEN contender_2_best_diff > contender_1_best_diff THEN 2
                    ELSE NULL
                END
            WHERE battle_id = $1
            AND block_height = $2
            AND finalized_at IS NULL
            AND contender_1_best_diff > 0
            AND contender_2_best_diff > 0
            RETURNING block_height, winner, contender_1_best_diff, contender_2_best_diff;
            """,
            battle_id,
            block_height,
        )

    async def on_share(self, battle: battles, payload: PoolWebsocketShareElement):
        # log.debug(
        #     f"[BATTLE {battle.id}] Share reçu | worker={payload.worker} diff={payload.diff} "
        #     f"round={payload.round} replay={replay}"
        # )


        block_height = payload.block_height

        log.debug(
            f"[BATTLE {battle.id}] Block height décodé = {block_height}"
        )

        # Ignorer les shares si la bataille est terminée
        if battle.is_finished:
            log.debug(
                f"[BATTLE {battle.id}] Share ignoré : battle déjà terminée"
            )
            return

        # Ignorer les shares avant le début de la bataille
        if block_height < battle.start_height:
            log.debug(
                f"[BATTLE {battle.id}] Share ignoré : block {block_height} "
                f"< start_height {battle.start_height}"
            )
            return

        log.debug(
            f"[BATTLE {battle.id}] Traitement du share pour block {block_height}"
        )

        if await self._finalize_and_broadcast(battle, block_height):
            log.debug(
                f"[BATTLE {battle.id}] KO détecté après fermeture de round"
            )
            return

        # Re-vérifier après les awaits : l'autre task a pu clôturer la bataille
        if battle.is_finished:
            log.debug(
                f"[BATTLE {battle.id}] Battle terminée pendant le traitement"
            )
            return

        log.debug(
            f"[BATTLE {battle.id}] Vérification / création du round pour block {block_height}"
        )

        if not await self._ensure_round_exists(battle, block_height, payload):
            log.debug(
                f"[BATTLE {battle.id}] Share ignoré : round non créé (max rounds atteint)"
            )
            # Filet de sécurité: tant qu'un autre flux de la bataille est en retard, ses shares peuvent encore
            # finaliser ou jouer les rounds non finalisés. Ne rien supprimer ni clore: attendre, puis retraiter.
            sync = self.syncs.get(battle.id)
            if sync is not None and sync.lagging(payload.created_at):
                log.warning(
                    f"[BATTLE {battle.id}] Max rounds atteint au block {block_height} mais un autre flux est en "
                    f"retard: share mise en attente, aucun round supprimé"
                )
                await sync.wait_peers(payload.created_at)
                return await self.on_share(battle, payload)
            # Un seul traitement de fin de bataille à la fois: deux flux (synchronisés, donc simultanés) qui
            # franchissent ensemble le max de rounds ne doivent pas clore la bataille deux fois.
            async with self._end_locks.setdefault(battle.id, asyncio.Lock()):
                if battle.is_finished:
                    return
                last_round = await self.get_current_round(battle.id)
                if last_round:
                    closed = await self._force_finalize_last_round(battle.id, last_round.block_height)
                    for r in closed:
                        pv1, pv2 = await self.compute_pv(battle)
                        await self.event_dispatcher.hit_result(
                            battle=battle,
                            winner=r["winner"],
                            block_height=r["block_height"],
                            contender_1_best_diff=r["contender_1_best_diff"],
                            contender_2_best_diff=r["contender_2_best_diff"],
                            contender_1_pv=pv1,
                            contender_2_pv=pv2,
                        )
                    # Le dernier round peut rester sans décision (un contender n'a
                    # jamais soumis de share dessus) : il ne peut pas être tranché
                    # équitablement, donc il ne compte pas comme round joué. Sans
                    # ce nettoyage, la bataille resterait bloquée indéfiniment
                    # (max de rounds atteint, mais jamais close).
                    await self.prisma.execute_raw(
                        "DELETE FROM rounds WHERE battle_id = $1 AND finalized_at IS NULL",
                        battle.id,
                    )
                    self._forget(battle.id)  # des rounds viennent d'être supprimés: ne plus se fier au cache
                    # Un KO peut survenir sur ce dernier round. Sinon la bataille se
                    # termine quand même : le max de rounds est atteint et aucun round
                    # supérieur ne sera créé, donc le vainqueur est décidé aux PV.
                    if not await self._check_ko(battle):
                        await self._finish_by_max_rounds(battle)
                    await self.event_dispatcher.client_websockets.close(battle.id)
            return

        log.debug(
            f"[BATTLE {battle.id}] Round OK, tentative mise à jour best share"
        )

        await self._update_best_share(battle, block_height, payload)

        log.debug(
            f"[BATTLE {battle.id}] Fin traitement share diff={payload.sdiff}"
        )

    async def _finalize_and_broadcast(self, battle: battles, block_height: int) -> bool:
        """Finalise les rounds précédents, broadcast hit_result, vérifie le KO. Renvoie True si KO."""
        cache = self._cache(battle.id)
        last = cache.last_finalize
        if (
            last is not None
            and last[0] == cache.version  # rien n'a changé depuis le dernier appel
            and block_height <= last[1]  # et aucun round supplémentaire n'est candidat
            and time.monotonic() - last[2] < FINALIZE_REFRESH_S
        ):
            return False
        version = cache.version
        closed_rounds = await self.finalize_rounds(battle.id, block_height)
        cache.last_finalize = (version, block_height, time.monotonic())
        if closed_rounds:
            cache.version += 1
        for r in closed_rounds:
            pv1, pv2 = await self.compute_pv(battle)
            await self.event_dispatcher.hit_result(
                battle=battle,
                winner=r["winner"],
                block_height=r["block_height"],
                contender_1_best_diff=r["contender_1_best_diff"],
                contender_2_best_diff=r["contender_2_best_diff"],
                contender_1_pv=pv1,
                contender_2_pv=pv2,
            )
        if closed_rounds:
            return await self._check_ko(battle)
        return False

    async def _check_ko(self, battle: battles) -> bool:
        """Vérifie si un contender est KO (PV ≤ 0). Renvoie True si la bataille est terminée."""
        pv1, pv2 = await self.compute_pv(battle)
        if pv1 <= 0 or pv2 <= 0:
            winner = 1 if pv2 <= 0 else 2
            await self.prisma.battles.update(
                where={"id": battle.id},
                data={"is_finished": True},
            )
            battle.is_finished = True
            self._forget(battle.id)
            self._release_sync(battle.id)
            # Nettoyer les rounds créés par une race condition entre les 2 tasks WS
            await self.prisma.execute_raw(
                "DELETE FROM rounds WHERE battle_id = $1 AND finalized_at IS NULL",
                battle.id,
            )
            await self.event_dispatcher.battle_end(
                battle=battle,
                winner=winner,
                contender_1_pv=pv1,
                contender_2_pv=pv2,
            )
            # Fire-and-forget : envoyé seulement une fois is_finished committé en base.
            send_termination_event_to_frontend(battle.id)
            return True
        return False

    async def _finish_by_max_rounds(self, battle: battles) -> None:
        """Termine la bataille quand le max de rounds est atteint sans KO.
        Le vainqueur est celui qui a le plus de PV restants (égalité => None)."""
        pv1, pv2 = await self.compute_pv(battle)
        winner = 1 if pv1 > pv2 else 2 if pv2 > pv1 else None
        await self.prisma.battles.update(
            where={"id": battle.id},
            data={"is_finished": True},
        )
        battle.is_finished = True
        self._forget(battle.id)
        self._release_sync(battle.id)
        await self.event_dispatcher.battle_end(
            battle=battle,
            winner=winner,
            contender_1_pv=pv1,
            contender_2_pv=pv2,
        )
        # Fire-and-forget : envoyé même en cas d'égalité (winner=None), Next doit
        # aussi régler/rembourser les paris sur un match nul. Seulement une fois
        # is_finished committé en base.
        send_termination_event_to_frontend(battle.id)


    async def _ensure_round_exists(self, battle: battles, block_height: int, payload: PoolWebsocketShareElement) -> bool:
        """Vérifie si le round existe, sinon le crée si le max n'est pas atteint.
        Renvoie False si le max rounds est dépassé (le share doit être ignoré)."""
        cache = self._cache(battle.id)
        if block_height in cache.known_rounds:
            return True

        existing_round = await self.prisma.rounds.find_unique(
            where={
                "battle_id_block_height": {
                    "battle_id": battle.id,
                    "block_height": block_height,
                }
            }
        )

        if existing_round is None:
            current_round_count = await self.get_current_round_number(battle.id)
            if current_round_count >= battle.rounds:
                log.debug(
                    f"Ignoring share for battle {battle.id} at block {block_height}, "
                    f"battle has reached max rounds ({battle.rounds})"
                )
                return False

            created = await self._try_create_round(battle.id, block_height)
            if created:
                cache.version += 1
                round_number = await self.get_current_round_number(battle.id)
                await self.event_dispatcher.new_round(battle, round_number, payload)

        cache.known_rounds.add(block_height)
        return True

    def _identify_contender(self, battle: battles, payload: PoolWebsocketShareElement) -> str | None:
        """Identifie à quel contender appartient un share. L'adresse seule ne suffit
        pas : deux contenders "Mineur vs Mineur" ciblant le même compte pool (cas
        réel le plus courant) partagent la même adresse, distingués uniquement par
        `worker`. Un contender sans worker ciblé (mode Pool vs Pool) accepte
        n'importe quel worker de son adresse."""
        def worker_matches(configured: str | None) -> bool:
            # Les workers ASIC/pool sont couramment re-normalisés en casse par le
            # firmware ou le pool (ex: "Fulcran" saisi côté UI vs "fulcran" renvoyé
            # dans le share) : comparaison insensible à la casse pour ne pas dépendre
            # de cette normalisation.
            return not configured or get_worker_name(payload).casefold() == configured.casefold()

        matches_1 = payload.username == battle.contender_1_address and worker_matches(
            battle.contender_1_worker
        )
        matches_2 = payload.username == battle.contender_2_address and worker_matches(
            battle.contender_2_worker
        )
        if matches_1 and matches_2:
            log.warning(
                f"[BATTLE {battle.id}] Share ambigu (adresse+worker matchent les deux "
                f"contenders) : workername={payload.workername!r}"
            )
            return None
        if matches_1:
            return "contender_1"
        if matches_2:
            return "contender_2"
        return None

    async def _update_best_share(self, battle: battles, block_height: int, payload: PoolWebsocketShareElement):
        """Identifie le contender et met à jour le best diff si supérieur."""
        if not payload.result or payload.parse_error:
            # Share rejetée côté pool : ne doit jamais pouvoir décider de l'arbitrage.
            log.debug(
                f"Ignoring invalid share (result={payload.result}, parse_error={payload.parse_error}) "
                f"from {payload.username} at block {block_height}"
            )
            return

        contender = self._identify_contender(battle, payload)
        log.debug(
            f"[BATTLE {battle.id}] Share workername={payload.workername!r} "
            f"identifié comme {contender!r}"
        )
        if contender == "contender_1":
            query = """
                UPDATE rounds
                SET contender_1_best_diff = $2
                WHERE battle_id = $1
                AND block_height = $3
                AND contender_1_best_diff < $2
                RETURNING contender_1_best_diff;
            """
        elif contender == "contender_2":
            query = """
                UPDATE rounds
                SET contender_2_best_diff = $2
                WHERE battle_id = $1
                AND block_height = $3
                AND contender_2_best_diff < $2
                RETURNING contender_2_best_diff;
            """
        else:
            log.warning(
                f"[BATTLE {battle.id}] Share ignoré, ne correspond à aucun contender : "
                f"reçu workername={payload.workername!r} | "
                f"attendu contender_1 address={battle.contender_1_address!r} worker={battle.contender_1_worker!r}, "
                f"contender_2 address={battle.contender_2_address!r} worker={battle.contender_2_worker!r}"
            )
            return

        await self.event_dispatcher.new_share(battle, contender, payload)

        cache = self._cache(battle.id)
        key = (block_height, contender)
        sdiff = int(payload.sdiff)
        if sdiff <= cache.best_diff.get(key, 0):
            return  # la base a déjà au moins cette valeur: l'UPDATE ne changerait rien
        rows = await self.prisma.execute_raw(query, battle.id, sdiff, block_height)
        # Mis à jour ou non, la base contient maintenant au moins `sdiff`.
        cache.best_diff[key] = max(sdiff, cache.best_diff.get(key, 0))
        if rows:
            cache.version += 1
            await self.event_dispatcher.new_best_share(battle, contender, payload)
