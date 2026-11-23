"""Trade history queries, structured activity feeds, and durable event emitters."""

from __future__ import annotations

import base64
import binascii
import json
import secrets
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from copytradeaster.application.audit import (
    _MISSING,
    _SAFE_ERRORS,
    _as_datetime,
    _row_value,
    log,
)
from copytradeaster.application.models import (
    ActivityCategory,
    ActivityFeedPage,
    ActivityFilter,
    ActivityItem,
    ActivityPage,
    ActivityStatus,
    HistoryPageChangedError,
    PendingOperation,
    ServiceUnavailableError,
    TradeDetailDTO,
    TradeEventsPage,
    TradeListPage,
    TradeSplitError,
    TradeUnavailableError,
    ValidationError,
)
from copytradeaster.application.trade_views import (
    feed_kinds,
    present_allocated_fill,
    present_event,
    present_trade,
    present_trade_detail,
    quantity_assets,
    resolve_owned_ref,
)
from copytradeaster.history.accounting import EpisodeMoney, EpisodeMoneyStale, load_episode_money
from copytradeaster.history.models import TradeResolutionDTO
from copytradeaster.storage.episodes import EpisodeRepository, EpisodeRevisionConflict
from copytradeaster.storage.events import EventRepository, StoredEvent
from copytradeaster.storage.history import HistoryRepository, HistoryScope

_TRADE_PERIODS = {"7d": 7, "30d": 30, "all": None}
_PENDING_OPERATIONS = {
    "MARKET_OPEN": "entry",
    "MARKET_CLOSE": "exit",
    "PLACE_STOP": "protection",
    "PLACE_TP": "protection",
    "CANCEL_ORDER": "cancel",
    "SET_LEVERAGE": "leverage",
}
_FEED_CURSOR_PREFIX = "v1:"
_FEED_CURSOR_FILTERS = ("all", "trade", "system")


def _parse_activity_payload(payload: Any) -> dict[str, Any]:
    if isinstance(payload, Mapping):
        return {str(key): value for key, value in payload.items()}
    if not isinstance(payload, str) or not payload:
        return {}
    try:
        parsed = json.loads(payload)
    except (TypeError, ValueError):
        return {}
    if isinstance(parsed, Mapping):
        return {str(key): value for key, value in parsed.items()}
    return {}


def _safe_activity_symbol(payload: Mapping[str, Any]) -> str | None:
    raw = payload.get("symbol")
    if not isinstance(raw, str):
        return None
    text = raw.strip().upper()
    if not text or len(text) > 24 or not all(ch.isalnum() or ch in "-_/" for ch in text):
        return None
    return text


def _payload_symbol(payload: Any) -> str | None:
    """Command symbol for the pending block; never the payload itself."""
    return _safe_activity_symbol(_parse_activity_payload(payload))


def _coerce_activity_filter(value: Any) -> ActivityFilter:
    if isinstance(value, ActivityFilter):
        return value
    if isinstance(value, str):
        try:
            return ActivityFilter(value.strip().lower())
        except ValueError:
            pass
    raise ValidationError("activity filter is invalid")


def _encode_feed_cursor(
    *,
    scope: HistoryScope,
    filter_value: str,
    high_water: int,
    last_occurred_at: int,
    last_seq: int,
) -> str:
    """Opaque v1 feed cursor: scope token, filter, high water, last tuple."""
    payload = {
        "filter": filter_value,
        "high_water": high_water,
        "last_occurred_at": last_occurred_at,
        "last_seq": last_seq,
        "scope": f"{scope.account_id}:{scope.environment}",
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return _FEED_CURSOR_PREFIX + base64.urlsafe_b64encode(raw).decode("ascii")


def _decode_feed_cursor(cursor: str) -> tuple[str, str, int, int, int]:
    """Split a v1 feed cursor; any malformed input is a plain ValueError."""
    if not isinstance(cursor, str) or not cursor.startswith(_FEED_CURSOR_PREFIX):
        raise ValueError("feed cursor version is invalid")
    encoded = cursor[len(_FEED_CURSOR_PREFIX) :]
    if not encoded:
        raise ValueError("feed cursor is invalid")
    try:
        payload = json.loads(base64.urlsafe_b64decode(encoded.encode("ascii")).decode("utf-8"))
    except (ValueError, TypeError, binascii.Error) as exc:
        raise ValueError("feed cursor is invalid") from exc
    if not isinstance(payload, dict):
        raise ValueError("feed cursor is invalid")
    scope_token = payload.get("scope")
    filter_value = payload.get("filter")
    high_water = payload.get("high_water")
    last_occurred_at = payload.get("last_occurred_at")
    last_seq = payload.get("last_seq")
    if not isinstance(scope_token, str) or not scope_token or ":" not in scope_token:
        raise ValueError("feed cursor scope is invalid")
    if not isinstance(filter_value, str) or filter_value not in _FEED_CURSOR_FILTERS:
        raise ValueError("feed cursor filter is invalid")
    if type(high_water) is not int or high_water < 0:
        raise ValueError("feed cursor high-water is invalid")
    if type(last_occurred_at) is not int or last_occurred_at < 0:
        raise ValueError("feed cursor position is invalid")
    if type(last_seq) is not int or last_seq < 1:
        raise ValueError("feed cursor position is invalid")
    if last_seq > high_water:
        raise ValueError("feed cursor position is beyond the pinned snapshot")
    return scope_token, filter_value, high_water, last_occurred_at, last_seq


class HistoryViewsMixin:
    """Trade list/detail/events, activity feeds, and best-effort event emitters."""

    async def activity(
        self,
        user_id: int,
        page: int = 0,
        filter: ActivityFilter | str = ActivityFilter.ALL,
    ) -> ActivityPage:
        """Temporary old-WebView adapter over user events, never commands."""
        if isinstance(page, bool) or not isinstance(page, int) or not 0 <= page <= 50:
            raise ValidationError("activity page is invalid")
        activity_filter = _coerce_activity_filter(filter)
        cursor = None
        feed = await self.activity_feed(user_id, filter=activity_filter, limit=10)
        for _ in range(page):
            cursor = feed.next_cursor
            if cursor is None:
                return ActivityPage(page=page, has_previous=page > 0, filter=activity_filter)
            feed = await self.activity_feed(
                user_id, filter=activity_filter, cursor=cursor, limit=10
            )
        trade_kinds = set(feed_kinds(ActivityFilter.TRADE) or ())
        return ActivityPage(
            items=tuple(
                ActivityItem(
                    category=(
                        ActivityCategory.TRADE
                        if item.kind in trade_kinds
                        else ActivityCategory.SYSTEM
                    ),
                    title=item.text,
                    status=ActivityStatus.COMPLETED,
                    symbol=_safe_activity_symbol(item.facts),
                    occurred_at=item.occurred_at,
                )
                for item in feed.items
            ),
            page=page,
            has_previous=page > 0,
            has_next=feed.next_cursor is not None,
            filter=activity_filter,
        )

    async def _history_environment(self) -> str:
        """History scope environment derived from the active network profile."""
        return await self._environment_name()

    def _require_history(
        self,
    ) -> tuple[EpisodeRepository, EventRepository, HistoryRepository]:
        if self._episodes is None or self._user_events is None or self._history is None:
            raise ServiceUnavailableError("trade history is unavailable")
        return self._episodes, self._user_events, self._history

    async def _quantity_assets(
        self, account_id: str, symbols: Sequence[str]
    ) -> dict[str, str | None]:
        """Per-symbol quantity units; unknown stays None, never guessed."""
        unique = list(dict.fromkeys(symbols))
        if not unique:
            return {}
        result = await self._call_optional(self._runtime, "symbol_assets", account_id, unique)
        if result is _MISSING or not isinstance(result, Mapping):
            return dict.fromkeys(unique)
        assets = quantity_assets(unique, result)
        return {
            symbol: asset if isinstance(asset, str) and asset else None
            for symbol, asset in assets.items()
        }

    async def _trade_money(
        self, scope: HistoryScope, refs: Sequence[str]
    ) -> dict[str, EpisodeMoney]:
        """Proof-driven money for owned refs; empty in, empty out."""
        if not refs:
            return {}
        episodes, _, history = self._require_history()
        batch = await load_episode_money(
            scope, tuple(refs), history_repo=history, episodes_repo=episodes
        )
        return dict(batch.money)

    async def _event_money_map(
        self, scope: HistoryScope, rows: Sequence[StoredEvent]
    ) -> dict[str, EpisodeMoney]:
        """Batch-load proven episode money for POSITION_CLOSED rows (P0-NET-PNL)."""
        refs = list(
            dict.fromkeys(
                row.event.trade_ref
                for row in rows
                if row.event.kind == "POSITION_CLOSED" and row.event.trade_ref
            )
        )
        if not refs:
            return {}
        try:
            return await self._trade_money(scope, refs)
        except (EpisodeMoneyStale, ServiceUnavailableError):
            return {}
        except Exception:  # noqa: BLE001 - presentation-only enrichment
            log.warning(
                "event money enrichment failed account_id=%s refs=%d",
                scope.account_id,
                len(refs),
            )
            return {}

    async def trades(
        self,
        user_id: int,
        *,
        period: str = "7d",
        cursor: str | None = None,
        limit: int | None = None,
        symbol: str | None = None,
    ) -> TradeListPage:
        """Owned closed episodes, newest first, over a stable cursor."""
        try:
            context, _, _ = await self._owned_account(user_id, allow_disabled=True)
            account_id = str(context.account_id)
            episodes, _, history = self._require_history()
            page_limit = self._trade_page_size if limit is None else limit
            if isinstance(page_limit, bool) or not isinstance(page_limit, int):
                raise ValidationError("trade page limit is invalid")
            if not 1 <= page_limit <= 50:
                raise ValidationError("trade page limit is invalid")
            if not isinstance(period, str) or period not in _TRADE_PERIODS:
                raise ValidationError("trade period is invalid")
            if cursor is not None and not isinstance(cursor, str):
                raise ValidationError("trade cursor is invalid")
            if symbol is not None and (not isinstance(symbol, str) or not symbol):
                raise ValidationError("trade symbol filter is invalid")
            days = _TRADE_PERIODS[period]
            since_ms = None
            if days is not None:
                since_ms = int(self._now().timestamp() * 1000) - days * 86_400_000
            scope = HistoryScope(account_id, await self._history_environment())
            try:
                stored, next_cursor = await episodes.list_closed(
                    scope, symbol=symbol, since_ms=since_ms, cursor=cursor, limit=page_limit
                )
            except ValueError as exc:
                raise ValidationError("trade cursor is invalid") from exc
            symbols = [item.episode.symbol for item in stored]
            assets = await self._quantity_assets(account_id, symbols)
            coverage = await history.coverage_from(scope)
            coverage_complete = await history.coverage_complete(
                scope,
                symbol=symbol,
                required_symbols=symbols,
            )
            now = self._now()
            money = await self._trade_money(scope, [item.episode.public_ref for item in stored])
            return TradeListPage(
                items=tuple(
                    present_trade(
                        item.episode,
                        quantity_asset=assets.get(item.episode.symbol),
                        money=money.get(item.episode.public_ref),
                        revision=item.revision,
                        as_of=now,
                    )
                    for item in stored
                ),
                next_cursor=next_cursor,
                as_of=now,
                coverage_from=datetime.fromtimestamp(coverage / 1000, tz=UTC)
                if coverage is not None
                else None,
                coverage_complete=coverage_complete,
            )
        except _SAFE_ERRORS:
            raise
        except Exception:
            raise ServiceUnavailableError("trades are unavailable") from None

    async def trade(self, user_id: int, trade_ref: str) -> TradeDetailDTO | TradeResolutionDTO:
        """One owned episode by opaque ref; foreign and missing read alike."""
        try:
            context, _, _ = await self._owned_account(user_id, allow_disabled=True)
            account_id = str(context.account_id)
            episodes, _, _ = self._require_history()
            if not isinstance(trade_ref, str) or not trade_ref:
                raise ValidationError("trade reference is invalid")
            scope = HistoryScope(account_id, await self._history_environment())
            try:
                owned = await resolve_owned_ref(episodes, scope, trade_ref)
            except ValueError as exc:
                raise ValidationError("trade reference is invalid") from exc
            if owned is None:
                raise TradeUnavailableError("trade is unavailable")
            if isinstance(owned, TradeResolutionDTO):
                return owned
            stored = owned.stored
            assets = await self._quantity_assets(account_id, [stored.episode.symbol])
            now = self._now()
            money = await self._trade_money(scope, [owned.canonical_ref])
            return present_trade_detail(
                stored,
                quantity_asset=assets.get(stored.episode.symbol),
                money=money.get(owned.canonical_ref),
                as_of=now,
            )
        except _SAFE_ERRORS:
            raise
        except Exception:
            raise ServiceUnavailableError("trade is unavailable") from None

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
    ) -> TradeEventsPage:
        """Fills and user events of one owned episode family (C2, plan §23.3)."""
        try:
            context, _, _ = await self._owned_account(user_id, allow_disabled=True)
            account_id = str(context.account_id)
            episodes, events, _ = self._require_history()
            if not isinstance(trade_ref, str) or not trade_ref:
                raise ValidationError("trade reference is invalid")
            if fills_cursor is not None and (not isinstance(fills_cursor, str) or not fills_cursor):
                raise ValidationError("trade events fills cursor is invalid")
            after_seq = events_cursor if events_cursor is not None else cursor
            if isinstance(after_seq, str):
                if not after_seq.isdigit():
                    raise ValidationError("trade events cursor is invalid")
                after_seq = int(after_seq)
            if isinstance(after_seq, bool) or not isinstance(after_seq, int) or after_seq < 0:
                raise ValidationError("trade events cursor is invalid")
            fills_page = self._trade_page_size if fills_limit is None else fills_limit
            if limit is not None and fills_limit is None:
                fills_page = limit
            events_page = self._trade_page_size if events_limit is None else events_limit
            if limit is not None and events_limit is None:
                events_page = limit
            for page in (fills_page, events_page):
                if isinstance(page, bool) or not isinstance(page, int):
                    raise ValidationError("trade events page limit is invalid")
                if not 1 <= page <= 50:
                    raise ValidationError("trade events page limit is invalid")
            scope = HistoryScope(account_id, await self._history_environment())
            try:
                owned = await resolve_owned_ref(episodes, scope, trade_ref)
            except ValueError as exc:
                raise ValidationError("trade reference is invalid") from exc
            if owned is None:
                raise TradeUnavailableError("trade is unavailable")
            if isinstance(owned, TradeResolutionDTO):
                raise TradeSplitError("trade split into several episodes")
            try:
                allocated, next_fills = await episodes.list_allocated_fills(
                    scope, owned.family_refs, fills_cursor, fills_page
                )
            except EpisodeRevisionConflict as exc:
                raise HistoryPageChangedError("trade history changed under this page") from exc
            except ValueError as exc:
                raise ValidationError("trade events fills cursor is invalid") from exc
            rows = await events.list_by_family(
                scope, owned.family_refs, after_seq=after_seq, limit=events_page + 1
            )
            shown = rows[:events_page]
            money = await self._event_money_map(scope, shown)
            next_seq = str(shown[-1].seq) if len(rows) > events_page else None
            return TradeEventsPage(
                fills=tuple(present_allocated_fill(row) for row in allocated),
                events=tuple(
                    present_event(
                        row,
                        money=(
                            money.get(row.event.trade_ref)
                            if row.event.kind == "POSITION_CLOSED" and row.event.trade_ref
                            else None
                        ),
                    )
                    for row in shown
                ),
                next_cursor=next_seq,
                fills_cursor=next_fills,
                events_cursor=next_seq,
                next_fills_cursor=next_fills,
                next_events_cursor=next_seq,
            )
        except _SAFE_ERRORS:
            raise
        except Exception:
            raise ServiceUnavailableError("trade events are unavailable") from None

    async def activity_feed(
        self,
        user_id: int,
        *,
        filter: ActivityFilter | str = ActivityFilter.ALL,
        cursor: int | str | None = 0,
        limit: int | None = None,
    ) -> ActivityFeedPage:
        """Structured user-event feed over a pinned snapshot plus pending ops."""
        try:
            context, _, _ = await self._owned_account(user_id, allow_disabled=True)
            account_id = str(context.account_id)
            _, events, _ = self._require_history()
            activity_filter = _coerce_activity_filter(filter)
            page_limit = self._trade_page_size if limit is None else limit
            if isinstance(page_limit, bool) or not isinstance(page_limit, int):
                raise ValidationError("feed page limit is invalid")
            if not 1 <= page_limit <= 50:
                raise ValidationError("feed page limit is invalid")
            scope = HistoryScope(account_id, await self._history_environment())
            kinds = feed_kinds(activity_filter)

            high_water: int | None = None
            last_occurred_at: int | None = None
            last_seq: int | None = None
            if (
                cursor is None
                or isinstance(cursor, int)
                or (isinstance(cursor, str) and cursor.isdigit())
            ):
                if isinstance(cursor, bool):
                    raise ValidationError("feed cursor is invalid")
                if isinstance(cursor, int) and cursor < 0:
                    raise ValidationError("feed cursor is invalid")
            elif isinstance(cursor, str) and cursor.startswith(_FEED_CURSOR_PREFIX):
                try:
                    scope_token, cursor_filter, high_water, last_occurred_at, last_seq = (
                        _decode_feed_cursor(cursor)
                    )
                except ValueError as exc:
                    raise ValidationError(str(exc)) from exc
                if scope_token != f"{scope.account_id}:{scope.environment}":
                    raise ValidationError("feed cursor scope mismatch")
                if cursor_filter != activity_filter.value:
                    raise ValidationError("feed cursor filter mismatch")
            else:
                raise ValidationError("feed cursor is invalid")

            try:
                rows, returned_water = await events.list_feed_page(
                    scope,
                    kinds=kinds,
                    high_water=high_water,
                    last_occurred_at=last_occurred_at,
                    last_seq=last_seq,
                    limit=page_limit + 1,
                )
            except ValueError as exc:
                raise ValidationError(str(exc)) from exc

            pinned = returned_water if high_water is None else high_water
            latest = await events.max_seq(scope)
            shown = rows[:page_limit]
            money = await self._event_money_map(scope, shown)
            if len(rows) > page_limit:
                last = shown[-1]
                next_cursor: str | None = _encode_feed_cursor(
                    scope=scope,
                    filter_value=activity_filter.value,
                    high_water=pinned,
                    last_occurred_at=last.event.occurred_at,
                    last_seq=last.seq,
                )
            else:
                next_cursor = None
            return ActivityFeedPage(
                items=tuple(
                    present_event(
                        row,
                        money=(
                            money.get(row.event.trade_ref)
                            if row.event.kind == "POSITION_CLOSED" and row.event.trade_ref
                            else None
                        ),
                    )
                    for row in shown
                ),
                next_cursor=next_cursor,
                high_water=pinned,
                latest_seq=latest,
                pending=await self._pending_operations(account_id),
            )
        except _SAFE_ERRORS:
            raise
        except Exception:
            raise ServiceUnavailableError("activity feed is unavailable") from None

    async def _pending_operations(self, account_id: str) -> tuple[PendingOperation, ...]:
        """Unsettled journal commands as safe pending facts, never payloads."""
        if self._commands is None:
            return ()
        rows = await self._commands.in_flight_for(account_id)
        now = self._now()
        pending: list[PendingOperation] = []
        for row in rows:
            symbol = _payload_symbol(_row_value(row, "payload"))
            status = str(_row_value(row, "status", ""))
            moment = _as_datetime(_row_value(row, "updated_at", _row_value(row, "created_at")))
            pending.append(
                PendingOperation(
                    symbol=symbol,
                    operation=_PENDING_OPERATIONS.get(
                        str(_row_value(row, "kind", "")), "operation"
                    ),
                    state="unknown" if status == "UNKNOWN" else "pending",
                    age_seconds=max(int((now - moment).total_seconds()), 0)
                    if moment is not None
                    else 0,
                )
            )
        return tuple(pending)

    async def _record_system_event(
        self, account_id: str, *, kind: str, facts: dict[str, Any]
    ) -> None:
        """Best-effort feed record for a committed application action."""
        try:
            events = self._user_events
            if events is None:
                return
            scope = HistoryScope(account_id, await self._history_environment())
            now_ms = int(self._now().timestamp() * 1000)
            await events.record(
                scope,
                kind=kind,
                occurred_at=now_ms,
                recorded_at=now_ms,
                facts=facts,
                dedup_key=(f"evt:sys:{kind}:{account_id}:{now_ms}:{secrets.token_hex(4)}"),
                trade_ref=None,
                notify_eligible=True,
            )
        except Exception:  # noqa: BLE001 - feed record must not fail the op
            log.exception("system event record failed (kind=%s)", kind)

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
        """Best-effort ENTRY_SKIPPED fact for one risk/planner skip decision."""
        if not account_id or not isinstance(account_id, str):
            raise ValueError("entry skip account required")
        if not symbol or not isinstance(symbol, str):
            raise ValueError("entry skip symbol required")
        if not reason or not isinstance(reason, str):
            raise ValueError("entry skip reason required")
        if not attempt_id or not isinstance(attempt_id, str):
            raise ValueError("entry skip attempt identity required")
        if pos_side is not None and (not isinstance(pos_side, str) or not pos_side):
            raise ValueError("entry skip position side must be text or absent")
        if occurred_at_ms is not None and (type(occurred_at_ms) is not int or occurred_at_ms < 0):
            raise ValueError("entry skip time must be a nonnegative integer")
        try:
            events = self._user_events
            if events is None:
                return
            scope = HistoryScope(account_id, await self._history_environment())
            now_ms = int(self._now().timestamp() * 1000)
            facts: dict[str, str] = {
                "symbol": symbol,
                "reason": reason,
                "attempt_id": attempt_id,
            }
            if pos_side is not None:
                facts["pos_side"] = pos_side
            leg = pos_side if pos_side else "unknown"
            await events.record(
                scope,
                kind="ENTRY_SKIPPED",
                occurred_at=occurred_at_ms if occurred_at_ms is not None else now_ms,
                recorded_at=now_ms,
                facts=facts,
                dedup_key=(
                    f"evt:sys:ENTRY_SKIPPED:{account_id}:{symbol}:{leg}:{reason}:{attempt_id}"
                ),
                trade_ref=None,
                notify_eligible=True,
            )
        except Exception:  # noqa: BLE001 - feed record must not fail the loop
            log.exception("entry skipped record failed (account_id=%s)", account_id)

    async def _record_connectivity(self, account_id: str, *, reachable: bool) -> str | None:
        """Idempotent account connectivity transition; None when unchanged."""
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
        try:
            events = self._user_events
            if events is None:
                return None
            scope = HistoryScope(account_id, await self._history_environment())
            now_ms = int(self._now().timestamp() * 1000)
            await events.record(
                scope,
                kind=kind,
                occurred_at=now_ms,
                recorded_at=now_ms,
                facts={"reachable": reachable},
                dedup_key=f"evt:sys:{kind}:{account_id}:{now_ms}",
                trade_ref=None,
                notify_eligible=True,
            )
        except Exception:  # noqa: BLE001 - feed record must not fail the read
            log.exception("connectivity record failed (account_id=%s)", account_id)
            return None
        self._connectivity[account_id] = reachable
        return kind
