"""Trade history queries, structured activity feeds, and durable event emitters."""

from __future__ import annotations

import secrets
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from copytradeaster.application import audit as a
from copytradeaster.application import models as m
from copytradeaster.application import trade_views as tv
from copytradeaster.history.accounting import EpisodeMoney, EpisodeMoneyStale, load_episode_money
from copytradeaster.history.models import TradeResolutionDTO
from copytradeaster.storage.episodes import EpisodeRepository, EpisodeRevisionConflict
from copytradeaster.storage.events import EventRepository, StoredEvent
from copytradeaster.storage.history import HistoryRepository, HistoryScope

_rv = a._row_value
_TRADE_PERIODS = {"7d": 7, "30d": 30, "all": None}
_PENDING_OPS = {
    "MARKET_OPEN": "entry",
    "MARKET_CLOSE": "exit",
    "PLACE_STOP": "protection",
    "PLACE_TP": "protection",
    "CANCEL_ORDER": "cancel",
    "SET_LEVERAGE": "leverage",
}


class HistoryViewsMixin:
    async def activity(
        self, user_id: int, page: int = 0, filter: m.ActivityFilter | str = m.ActivityFilter.ALL
    ) -> m.ActivityPage:
        if isinstance(page, bool) or not isinstance(page, int) or not 0 <= page <= 50:
            raise m.ValidationError("activity page is invalid")
        flt = tv.coerce_filter(filter)
        feed = await self.activity_feed(user_id, filter=flt, limit=10)
        for _ in range(page):
            if feed.next_cursor is None:
                return m.ActivityPage(page=page, has_previous=page > 0, filter=flt)
            feed = await self.activity_feed(user_id, filter=flt, cursor=feed.next_cursor, limit=10)
        tk = set(tv.feed_kinds(m.ActivityFilter.TRADE) or ())
        cat_t, cat_s, done = (
            m.ActivityCategory.TRADE,
            m.ActivityCategory.SYSTEM,
            m.ActivityStatus.COMPLETED,
        )
        items = tuple(
            m.ActivityItem(
                cat_t if i.kind in tk else cat_s,
                i.text,
                done,
                tv.safe_symbol(i.facts),
                i.occurred_at,
            )
            for i in feed.items
        )
        return m.ActivityPage(items, page, page > 0, feed.next_cursor is not None, flt)

    def _require_history(self) -> tuple[EpisodeRepository, EventRepository, HistoryRepository]:
        if self._episodes is None or self._user_events is None or self._history is None:
            raise m.ServiceUnavailableError("trade history is unavailable")
        return self._episodes, self._user_events, self._history

    async def _owned_scope(
        self, user_id: int
    ) -> tuple[str, HistoryScope, EpisodeRepository, EventRepository, HistoryRepository]:
        ctx, _, _ = await self._owned_account(user_id, allow_disabled=True)
        aid = str(ctx.account_id)
        eps, evs, hist = self._require_history()
        return aid, HistoryScope(aid, await self._environment_name()), eps, evs, hist

    async def _resolve_trade(
        self, eps: EpisodeRepository, scope: HistoryScope, trade_ref: str
    ) -> tv.OwnedTradeRef | TradeResolutionDTO:
        if not isinstance(trade_ref, str) or not trade_ref:
            raise m.ValidationError("trade reference is invalid")
        try:
            owned = await tv.resolve_owned_ref(eps, scope, trade_ref)
        except ValueError as exc:
            raise m.ValidationError("trade reference is invalid") from exc
        if owned is None:
            raise m.TradeUnavailableError("trade is unavailable")
        return owned

    async def _quantity_assets(self, aid: str, symbols: Sequence[str]) -> dict[str, str | None]:
        if not (uniq := list(dict.fromkeys(symbols))):
            return {}
        res = await self._call_optional(self._runtime, "symbol_assets", aid, uniq)
        if res is a._MISSING or not isinstance(res, Mapping):
            return dict.fromkeys(uniq)
        return {
            s: v if isinstance(v, str) and v else None
            for s, v in tv.quantity_assets(uniq, res).items()
        }

    async def _trade_money(
        self, scope: HistoryScope, refs: Sequence[str]
    ) -> dict[str, EpisodeMoney]:
        if not refs:
            return {}
        eps, _, hist = self._require_history()
        batch = await load_episode_money(scope, tuple(refs), history_repo=hist, episodes_repo=eps)
        return dict(batch.money)

    async def _event_money(
        self, scope: HistoryScope, rows: Sequence[StoredEvent]
    ) -> dict[str, EpisodeMoney]:
        refs = list(
            dict.fromkeys(
                r.event.trade_ref
                for r in rows
                if r.event.kind == "POSITION_CLOSED" and r.event.trade_ref
            )
        )
        if not refs:
            return {}
        try:
            return await self._trade_money(scope, refs)
        except (EpisodeMoneyStale, m.ServiceUnavailableError):
            return {}
        except Exception:
            a.log.warning(
                "event money enrichment failed account_id=%s refs=%d", scope.account_id, len(refs)
            )
            return {}

    @a.safe_boundary("trades are unavailable")
    async def trades(
        self,
        user_id: int,
        *,
        period: str = "7d",
        cursor: str | None = None,
        limit: int | None = None,
        symbol: str | None = None,
    ) -> m.TradeListPage:
        aid, scope, eps, _, hist = await self._owned_scope(user_id)
        lim = tv.valid_limit(limit, self._trade_page_size, "trade")
        if not isinstance(period, str) or period not in _TRADE_PERIODS:
            raise m.ValidationError("trade period is invalid")
        if cursor is not None and not isinstance(cursor, str):
            raise m.ValidationError("trade cursor is invalid")
        if symbol is not None and (not isinstance(symbol, str) or not symbol):
            raise m.ValidationError("trade symbol filter is invalid")
        days = _TRADE_PERIODS[period]
        since_ms = (
            int(self._now().timestamp() * 1000) - days * 86_400_000 if days is not None else None
        )
        try:
            stored, next_cur = await eps.list_closed(
                scope, symbol=symbol, since_ms=since_ms, cursor=cursor, limit=lim
            )
        except ValueError as exc:
            raise m.ValidationError("trade cursor is invalid") from exc
        syms = [i.episode.symbol for i in stored]
        assets, cov = await self._quantity_assets(aid, syms), await hist.coverage_from(scope)
        cov_ok = await hist.coverage_complete(scope, symbol=symbol, required_symbols=syms)
        now = self._now()
        money = await self._trade_money(scope, [i.episode.public_ref for i in stored])
        items = tuple(
            tv.present_trade(
                i.episode,
                quantity_asset=assets.get(i.episode.symbol),
                money=money.get(i.episode.public_ref),
                revision=i.revision,
                as_of=now,
            )
            for i in stored
        )
        cov_dt = datetime.fromtimestamp(cov / 1000, tz=UTC) if cov is not None else None
        return m.TradeListPage(items, next_cur, now, cov_dt, cov_ok)

    @a.safe_boundary("trade is unavailable")
    async def trade(self, user_id: int, trade_ref: str) -> m.TradeDetailDTO | TradeResolutionDTO:
        aid, scope, eps, _, _ = await self._owned_scope(user_id)
        owned = await self._resolve_trade(eps, scope, trade_ref)
        if isinstance(owned, TradeResolutionDTO):
            return owned
        sym = owned.stored.episode.symbol
        assets, now = await self._quantity_assets(aid, [sym]), self._now()
        money = await self._trade_money(scope, [owned.canonical_ref])
        return tv.present_trade_detail(
            owned.stored,
            quantity_asset=assets.get(sym),
            money=money.get(owned.canonical_ref),
            as_of=now,
        )

    @a.safe_boundary("trade events are unavailable")
    async def trade_events(
        self,
        user_id: int,
        trade_ref: str,
        *,
        cursor: int = 0,
        limit: int | None = None,
        fills_cursor: str | None = None,
        events_cursor: int | str | None = None,
        fills_limit: int | None = None,
        events_limit: int | None = None,
    ) -> m.TradeEventsPage:
        _, scope, eps, evs, _ = await self._owned_scope(user_id)
        if not isinstance(trade_ref, str) or not trade_ref:
            raise m.ValidationError("trade reference is invalid")
        if fills_cursor is not None and (not isinstance(fills_cursor, str) or not fills_cursor):
            raise m.ValidationError("trade events fills cursor is invalid")
        after_seq: Any = events_cursor if events_cursor is not None else cursor
        if isinstance(after_seq, str):
            if not (after_seq.isascii() and after_seq.isdigit()):
                raise m.ValidationError("trade events cursor is invalid")
            after_seq = int(after_seq)
        if isinstance(after_seq, bool) or not isinstance(after_seq, int) or after_seq < 0:
            raise m.ValidationError("trade events cursor is invalid")
        d = self._trade_page_size
        f_lim = tv.valid_limit(limit if fills_limit is None else fills_limit, d, "trade events")
        e_lim = tv.valid_limit(limit if events_limit is None else events_limit, d, "trade events")
        owned = await self._resolve_trade(eps, scope, trade_ref)
        if isinstance(owned, TradeResolutionDTO):
            raise m.TradeSplitError("trade split into several episodes")
        try:
            alloc, next_fills = await eps.list_allocated_fills(
                scope, owned.family_refs, fills_cursor, f_lim
            )
        except EpisodeRevisionConflict as exc:
            raise m.HistoryPageChangedError("trade history changed under this page") from exc
        except ValueError as exc:
            raise m.ValidationError("trade events fills cursor is invalid") from exc
        rows = await evs.list_by_family(
            scope, owned.family_refs, after_seq=after_seq, limit=e_lim + 1
        )
        shown = rows[:e_lim]
        next_seq = str(shown[-1].seq) if len(rows) > e_lim else None
        fills = tuple(tv.present_allocated_fill(r) for r in alloc)
        ev_items = tv.present_events(shown, await self._event_money(scope, shown))
        return m.TradeEventsPage(
            fills, ev_items, next_seq, next_fills, next_seq, next_fills, next_seq
        )

    @a.safe_boundary("activity feed is unavailable")
    async def activity_feed(
        self,
        user_id: int,
        *,
        filter: m.ActivityFilter | str = m.ActivityFilter.ALL,
        cursor: int | str | None = 0,
        limit: int | None = None,
    ) -> m.ActivityFeedPage:
        aid, scope, _, evs, _ = await self._owned_scope(user_id)
        flt, lim = tv.coerce_filter(filter), tv.valid_limit(limit, self._trade_page_size, "feed")
        hw, occ, seq = tv.parse_feed_cursor(cursor, scope, flt)
        try:
            rows, ret_w = await evs.list_feed_page(
                scope,
                kinds=tv.feed_kinds(flt),
                high_water=hw,
                last_occurred_at=occ,
                last_seq=seq,
                limit=lim + 1,
            )
        except ValueError as exc:
            raise m.ValidationError(str(exc)) from exc
        pinned, shown = (ret_w if hw is None else hw), rows[:lim]
        next_cur = (
            tv.encode_feed_cursor(
                scope, flt.value, pinned, shown[-1].event.occurred_at, shown[-1].seq
            )
            if len(rows) > lim
            else None
        )
        items = tv.present_events(shown, await self._event_money(scope, shown))
        return m.ActivityFeedPage(
            items, next_cur, pinned, await evs.max_seq(scope), await self._pending_ops(aid)
        )

    async def _pending_ops(self, aid: str) -> tuple[m.PendingOperation, ...]:
        if self._commands is None:
            return ()
        rows, now = await self._commands.in_flight_for(aid), self._now()
        out = []
        for r in rows:
            ts = a._as_datetime(_rv(r, "updated_at", _rv(r, "created_at")))
            age = max(int((now - ts).total_seconds()), 0) if ts else 0
            st = "unknown" if str(_rv(r, "status", "")) == "UNKNOWN" else "pending"
            op = _PENDING_OPS.get(str(_rv(r, "kind", "")), "operation")
            out.append(m.PendingOperation(tv.payload_symbol(_rv(r, "payload")), op, st, age))
        return tuple(out)

    async def _emit_event(
        self,
        aid: str,
        kind: str,
        facts: dict[str, Any],
        err: str,
        *,
        dedup_key: str | None = None,
        nonce: bool = False,
        occurred_at: int | None = None,
    ) -> bool:
        try:
            if (events := self._user_events) is None:
                return False
            scope = HistoryScope(aid, await self._environment_name())
            now_ms = int(self._now().timestamp() * 1000)
            suffix = f":{secrets.token_hex(4)}" if nonce else ""
            key = dedup_key or f"evt:sys:{kind}:{aid}:{now_ms}{suffix}"
            occ = now_ms if occurred_at is None else occurred_at
            await events.record(
                scope,
                kind=kind,
                occurred_at=occ,
                recorded_at=now_ms,
                facts=facts,
                dedup_key=key,
                trade_ref=None,
                notify_eligible=True,
            )
            return True
        except Exception:
            a.log.exception("%s", err)
            return False

    async def _record_system_event(
        self, account_id: str, *, kind: str, facts: dict[str, Any]
    ) -> None:
        await self._emit_event(
            account_id, kind, facts, f"system event record failed (kind={kind})", nonce=True
        )

    async def _record_entry_skipped(
        self,
        account_id: str,
        *,
        symbol: str,
        reason: str,
        attempt_id: str,
        pos_side: str | None = None,
        occurred_at_ms: int | None = None,
    ) -> None:
        for val, label in (
            (account_id, "account"),
            (symbol, "symbol"),
            (reason, "reason"),
            (attempt_id, "attempt identity"),
        ):
            if not val or not isinstance(val, str):
                raise ValueError(f"entry skip {label} required")
        if pos_side is not None and (not isinstance(pos_side, str) or not pos_side):
            raise ValueError("entry skip position side must be text or absent")
        if occurred_at_ms is not None and (type(occurred_at_ms) is not int or occurred_at_ms < 0):
            raise ValueError("entry skip time must be a nonnegative integer")
        facts = {"symbol": symbol, "reason": reason, "attempt_id": attempt_id}
        if pos_side is not None:
            facts["pos_side"] = pos_side
        leg = pos_side or "unknown"
        key = f"evt:sys:ENTRY_SKIPPED:{account_id}:{symbol}:{leg}:{reason}:{attempt_id}"
        err = f"entry skipped record failed (account_id={account_id})"
        await self._emit_event(
            account_id, "ENTRY_SKIPPED", facts, err, dedup_key=key, occurred_at=occurred_at_ms
        )

    async def _record_connectivity(self, account_id: str, *, reachable: bool) -> str | None:
        if not account_id or not isinstance(account_id, str):
            raise ValueError("connectivity account required")
        if not isinstance(reachable, bool):
            raise ValueError("connectivity reachability must be a boolean")
        last = self._connectivity.get(account_id)
        if reachable and last is False:
            kind = "CONNECTIVITY_RESTORED"
        elif not reachable and last is not False:
            kind = "CONNECTIVITY_LOST"
        else:
            self._connectivity.setdefault(account_id, reachable)
            return None
        err = f"connectivity record failed (account_id={account_id})"
        if not await self._emit_event(account_id, kind, {"reachable": reachable}, err):
            return None
        self._connectivity[account_id] = reachable
        return kind
