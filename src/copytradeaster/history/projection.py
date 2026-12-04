"""Publish seeded, quantity-reconciled history projections from durable fills."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from decimal import Decimal

from copytradeaster.domain.models import PosSide
from copytradeaster.history import models as hm
from copytradeaster.history import reconcile
from copytradeaster.history.event_builder import episode_events
from copytradeaster.history.projector import project_with_transitions
from copytradeaster.history.protection import load_protection_facts, protection_events
from copytradeaster.history.reader import Span, Window
from copytradeaster.history.replay import choose_replay_range
from copytradeaster.history.snapshot import derive_starting_seeds
from copytradeaster.logging_utils import get_logger
from copytradeaster.storage.episodes import EpisodeRepository, StoredEpisode
from copytradeaster.storage.events import EventDraft, EventRepository, StoredEvent
from copytradeaster.storage.history import HistoryRepository, HistoryScope
from copytradeaster.storage.repositories import CommandRepo

log = get_logger(__name__)


class HistoryProjection:
    """Publish reconciled episodes, lineage resolutions, events, and boundaries atomically."""

    def __init__(
        self,
        history: HistoryRepository,
        episodes: EpisodeRepository,
        events: EventRepository | None = None,
        commands: CommandRepo | None = None,
    ) -> None:
        self._history, self._episodes = history, episodes
        self._events, self._commands = events, commands

    async def publish_window(
        self,
        scope: HistoryScope,
        symbol: str,
        window: Window | Span,
        *,
        seeds: Mapping[PosSide, hm.PositionSeed],
        ending: Mapping[PosSide, Decimal],
        order_sources: Mapping[int, hm.TradeSource] | None = None,
        recorded_at: int | None = None,
        notify_eligible: bool = False,
        delta: hm.ImportDelta | None = None,
    ) -> tuple[StoredEpisode, ...]:
        """Project one window, resuming from durable boundaries or rolling back to origin."""
        if not symbol:
            raise ValueError("projection symbol required")
        latest = await self._episodes.load_boundary(scope, symbol)
        if latest is None:
            rstart, rseeds = window.start, dict(seeds)
            rev = await self._history.facts_revision(scope, symbol)
            bver: int | None = None
            corr: tuple[int, dict[PosSide, hm.PositionSeed]] | None = (window.start, dict(seeds))
        else:
            origin = await self._episodes.load_boundary(scope, symbol, kind="origin")
            rev, dirty_from = await self._history.projection_state(scope, symbol)
            eff = (
                hm.ImportDelta(0, None, False, None, None, rev, dirty_from)
                if delta is None
                else replace(delta, facts_revision=rev, dirty_from_ms=dirty_from)
            )
            dec = choose_replay_range(
                latest=latest, origin=origin, delta=eff, fallback_start_ms=window.start
            )
            if dec.from_origin and origin is None:
                raise reconcile.HistoryReconciliationError(
                    "open/corrected replay requires an accepted origin"
                )
            rstart, bver, corr, lseeds = dec.start_ms, latest.version, None, latest.seed_map()
            refresh = dec.from_origin and dec.refresh_origin_seed and origin is not None
            if refresh or set(ending) != set(lseeds):
                rstart = origin.cutoff_ms if origin is not None else window.start
                anchors = origin.seed_map() if origin is not None else dict(seeds)
                refs = {k: s.public_ref for k, s in anchors.items() if s.public_ref is not None}
                r_fills = await self._history.fills(scope, symbol, Span(rstart, window.end))
                derived = derive_starting_seeds(
                    symbol,
                    ending,
                    r_fills,
                    placeholder_ref=lambda leg: refs.get(leg, f"seed:{rstart}:{leg.value}"),
                )
                corr = (rstart, derived)
            if rstart > window.end:
                if window.end == latest.cutoff_ms and (
                    set(ending) != set(lseeds)
                    or any(ending[leg] != s.quantity for leg, s in lseeds.items())
                ):
                    raise reconcile.HistoryReconciliationError(
                        "stored projection disagrees with ending snapshot"
                    )
                return tuple(
                    await self._episodes.list_range(scope, symbol, window.start, window.end)
                )
            base_seeds = origin.seed_map() if dec.from_origin and origin is not None else lseeds
            rseeds = dict(corr[1]) if corr is not None else base_seeds
        saved = await self.publish_projection(
            scope,
            symbol,
            replay_start_ms=rstart,
            cutoff_ms=window.end,
            seeds=rseeds,
            ending=ending,
            coverage_revision=rev,
            boundary_version=bver,
            origin=corr,
            order_sources=order_sources,
            recorded_at=recorded_at,
            notify_eligible=notify_eligible,
        )
        if saved or latest is None:
            return saved
        return tuple(await self._episodes.list_range(scope, symbol, window.start, window.end))

    async def publish_projection(
        self,
        scope: HistoryScope,
        symbol: str,
        *,
        replay_start_ms: int,
        cutoff_ms: int,
        seeds: Mapping[PosSide, hm.PositionSeed],
        ending: Mapping[PosSide, Decimal],
        coverage_revision: int,
        boundary_version: int | None,
        origin: tuple[int, dict[PosSide, hm.PositionSeed]] | None,
        order_sources: Mapping[int, hm.TradeSource] | None = None,
        recorded_at: int | None = None,
        notify_eligible: bool = False,
        silent_refs: frozenset[str] = frozenset(),
        now_ms: int | None = None,
    ) -> tuple[StoredEpisode, ...]:
        """Project [replay_start_ms, cutoff_ms] and commit one atomic publication."""
        if not symbol:
            raise ValueError("projection symbol required")
        if type(replay_start_ms) is not int or type(cutoff_ms) is not int:
            raise ValueError("projection range must be integer times")
        if replay_start_ms < 0 or cutoff_ms < replay_start_ms:
            raise ValueError("projection range must be ordered")
        replay, seeds_d = Span(replay_start_ms, cutoff_ms), dict(seeds)
        for leg, s in list(seeds_d.items()):
            if s.public_ref is not None:
                ref = await self._episodes.resolve_ref(scope, symbol, leg, s.public_ref)
                if ref != s.public_ref:
                    seeds_d[leg] = replace(s, public_ref=ref)
        wins = await self._history.windows(scope, "fills", symbol)
        rel = [r for r in wins if r["start_ms"] <= replay.end and r["end_ms"] >= replay.start]
        if any(r["state"] != "complete" for r in rel):
            raise reconcile.HistoryReconciliationError("import window is still incomplete")
        reconcile.require_coverage(replay, [(r["start_ms"], r["end_ms"]) for r in rel])
        fills = await self._history.fills(scope, symbol, replay)
        # Aster's fill stream interleaves position-mode eras; project only the active book.
        book = [f for f in fills if f.position_side in seeds_d]
        if len(book) != len(fills):
            log.info(
                "history projection skipped %d other-book fill(s) account_id=%s symbol=%s",
                len(fills) - len(book),
                scope.account_id,
                symbol,
            )
            fills = book
        if order_sources is None:
            order_sources = await self._history.proven_order_sources(scope, symbol)
        proj = project_with_transitions(
            fills,
            symbol=symbol,
            seeds=seeds_d,
            order_sources=order_sources,
            reference=lambda f, d: f"fill:{f.trade_id}:{d}",
        )
        reconcile.require_ending_quantities(proj.episodes, ending)
        seed_refs = {s.public_ref for s in seeds_d.values() if s.public_ref is not None}
        resolved: list[hm.Episode] = []
        revs: dict[str, int] = {}
        prev: dict[str, hm.Episode] = {}
        for ep in proj.episodes:
            ref = ep.public_ref
            if ref not in seed_refs:
                ref = await self._episodes.reserve_ref(scope, symbol, ep.position_side, ref)
            stored = await self._episodes.get(scope, ref)
            if stored is not None:
                ref = prev_ep = stored.episode.public_ref
                prev[prev_ep] = stored.episode
            revs[ref] = stored.revision if stored else 0
            resolved.append(replace(ep, public_ref=ref))
        anchors = {p.public_ref: r.public_ref for p, r in zip(proj.episodes, resolved, strict=True)}
        res_proj = hm.ProjectionResult(
            tuple(resolved), tuple(replace(t, ref=anchors[t.ref]) for t in proj.transitions)
        )
        listed = await self._episodes.list_range(scope, symbol, replay_start_ms, cutoff_ms)
        affected = {
            s.episode.public_ref: s.episode for s in listed if s.episode.position_side in seeds_d
        }
        resolutions = self._corrections(resolved, affected)
        quiet = set(silent_refs) | {
            t for r in resolutions if r.kind in ("alias", "merge") for t in r.targets
        }
        drafts: list[EventDraft] = []
        if self._events is not None:
            if recorded_at is None:
                raise ValueError("event emission requires recorded_at")
            existing: list[StoredEvent] = []
            for ref in dict.fromkeys(ep.public_ref for ep in resolved):
                after = 0
                while page := await self._events.list_by_trade(
                    scope, ref, after_seq=after, limit=200
                ):
                    existing.extend(page)
                    if len(page) < 200:
                        break
                    after = page[-1].seq
            raw = episode_events(
                prev,
                res_proj,
                {f.trade_id: f for f in fills},
                existing,
                account_id=scope.account_id,
                environment=scope.environment,
                notify_eligible=notify_eligible,
                recorded_at=recorded_at,
            )
            if self._commands is not None:
                base, facts = await load_protection_facts(
                    self._history, self._commands, scope, symbol, replay.start, replay.end
                )
                raw.extend(
                    protection_events(
                        symbol,
                        base,
                        facts,
                        recorded_at=recorded_at,
                        notify_eligible=notify_eligible,
                    )
                )
            drafts = [d for d in raw if d.trade_ref not in quiet]
        open_refs = {ep.position_side: ep.public_ref for ep in resolved if ep.closed_at is None}
        end_seeds = tuple(
            (leg, hm.PositionSeed(q, open_refs.get(leg) if q != 0 else None))
            for leg, q in ending.items()
        )
        mode = "partial" if any(q != 0 for q in ending.values()) else "settled"
        ver = 1 if boundary_version is None else boundary_version + 1
        aid, env = scope.account_id, scope.environment
        boundary = hm.ProjectionBoundary(
            aid, env, symbol, cutoff_ms, mode, end_seeds, coverage_revision, ver
        )
        stamp = recorded_at if recorded_at is not None else now_ms
        o_seeds, o_start = (
            (tuple(origin[1].items()), origin[0]) if origin is not None else (None, None)
        )
        saved = await self._episodes.publish(
            scope,
            symbol,
            resolved,
            revs,
            events=drafts,
            resolutions=resolutions,
            boundary=boundary,
            origin_seeds=o_seeds,
            origin_start_ms=o_start,
            now_ms=cutoff_ms if stamp is None else stamp,
            expected_facts_revision=coverage_revision,
            consume_dirty_through_ms=cutoff_ms,
        )
        if saved or boundary_version is None:
            return saved
        return tuple(await self._episodes.list_range(scope, symbol, replay_start_ms, cutoff_ms))

    def _corrections(
        self, resolved: Sequence[hm.Episode], previous: Mapping[str, hm.Episode]
    ) -> list[hm.TradeResolutionDTO]:
        fresh = {ep.public_ref for ep in resolved}
        entry_of: dict[str, set[int]] = {}
        for ep in resolved:
            entry_of.setdefault(ep.public_ref, set()).update(
                a.trade_id for a in ep.allocations if a.role == "entry"
            )
        out: list[hm.TradeResolutionDTO] = []
        for ref, old in previous.items():
            if ref in fresh:
                continue
            old_e = {a.trade_id for a in old.allocations if a.role == "entry"}
            match = next((f for f, es in entry_of.items() if old_e & es), None)
            res = (
                ("alias", (match,), "replay correction: entry fills continue under surviving ref")
                if match is not None
                else ("split", (), "replay correction: no surviving episode continues this ref")
            )
            out.append(hm.TradeResolutionDTO(ref, *res, 0))
        return out

    async def rebuild_scope(
        self,
        scope: HistoryScope,
        symbol: str,
        *,
        ending: Mapping[PosSide, Decimal],
        recorded_at: int,
        order_sources: Mapping[int, hm.TradeSource] | None = None,
    ) -> tuple[StoredEpisode, ...]:
        """Managed silent replay from accepted origin over retained fills."""
        origin = await self._episodes.load_boundary(scope, symbol, kind="origin")
        if origin is None:
            raise reconcile.HistoryReconciliationError("rebuild requires an accepted origin")
        latest = await self._episodes.load_boundary(scope, symbol)
        stored = await self._episodes.list_symbol(scope, symbol)
        return await self.publish_projection(
            scope,
            symbol,
            replay_start_ms=origin.cutoff_ms,
            cutoff_ms=latest.cutoff_ms if latest is not None else origin.cutoff_ms,
            seeds=origin.seed_map(),
            ending=ending,
            coverage_revision=await self._history.facts_revision(scope, symbol),
            boundary_version=latest.version if latest is not None else None,
            origin=None,
            order_sources=order_sources,
            recorded_at=recorded_at,
            notify_eligible=False,
            silent_refs=frozenset(ep.episode.public_ref for ep in stored),
            now_ms=recorded_at,
        )

    async def plan_replay(
        self, scope: HistoryScope, symbol: str, delta: hm.ImportDelta, fallback_start_ms: int
    ) -> hm.ReplayDecision:
        """Plan replay start from durable boundaries and one import delta."""
        load = self._episodes.load_boundary
        return choose_replay_range(
            latest=await load(scope, symbol),
            origin=await load(scope, symbol, kind="origin"),
            delta=delta,
            fallback_start_ms=fallback_start_ms,
        )
