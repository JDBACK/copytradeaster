"""Follower dashboard, live position summaries, and snapshot freshness helpers."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from typing import Any

from copytradeaster.application import audit as _a
from copytradeaster.application import models as m
from copytradeaster.application.audit import _decimal_or_none, _row_value, safe_boundary
from copytradeaster.application.trade_views import build_overview
from copytradeaster.aster.trading_api import AsterError
from copytradeaster.onboarding.models import mask_address

_CONNECTIVITY_ASTER_CODES = frozenset({-1000, -1006, -1007})


def _is_connectivity_error(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
        return True
    if not isinstance(exc, AsterError):
        return False
    status = exc.http_status
    if exc.code in _CONNECTIVITY_ASTER_CODES or (type(status) is int and status >= 500):
        return True
    msg = exc.msg.lower() if isinstance(exc.msg, str) else ""
    return exc.code == 0 and ("timeout" in msg or "timed out" in msg)


def _dec0(row: Any, key: str, fallback: Any = 0) -> Decimal:
    return _decimal_or_none(_row_value(row, key, fallback)) or Decimal(0)


def _unpack_snapshot(result: Any, default_ts: datetime | None) -> tuple[Any, datetime | None]:
    if result in (_a._MISSING, None):
        return None, None
    if isinstance(result, tuple) and len(result) == 2 and isinstance(result[1], datetime):
        return result[0], result[1]
    return result, default_ts


def _classify_protection(
    side: m.PositionSide,
    abs_qty: Decimal,
    ref_price: Decimal,
    stop: Any,
    stop_price: Decimal | None,
    extras: Any,
) -> m.PositionProtectionState:
    PS = m.PositionProtectionState
    if stop is None:
        return PS.MISSING_STOP
    if len(extras) > 0:
        return PS.DUPLICATE_STOP
    expected = "SELL" if side == m.PositionSide.LONG else "BUY"
    close_pos = bool(_row_value(stop, "close_position", False))
    reduce_only = bool(_row_value(stop, "reduce_only", False))
    if str(_row_value(stop, "side", "")).upper() != expected or not (close_pos or reduce_only):
        return PS.UNCONFIRMED
    sq = _dec0(stop, "orig_qty")
    if not close_pos and sq <= 0:
        return PS.UNCONFIRMED
    if (not close_pos and sq < abs_qty) or (close_pos and 0 < sq < abs_qty):
        return PS.PARTIAL_STOP
    if stop_price is None:
        return PS.MISSING_STOP
    bad = (side == m.PositionSide.LONG and stop_price >= ref_price) or (
        side == m.PositionSide.SHORT and stop_price <= ref_price
    )
    return PS.UNCONFIRMED if ref_price > 0 and bad else PS.PROTECTED


class DashboardMixin:
    async def _snapshot(self, account_id: str, *, refresh: bool) -> tuple[Any, datetime | None]:
        if not refresh:
            return _unpack_snapshot(
                await self._call_optional(self._runtime, "cached_snapshot", account_id), None
            )
        task = self._refresh_tasks.get(account_id)
        if task is None or task.done():
            task = asyncio.ensure_future(
                self._call_optional(self._runtime, "refresh_snapshot", account_id)
            )
            self._refresh_tasks[account_id] = task
            task.add_done_callback(
                lambda _d, k=account_id, exp=task: (
                    self._refresh_tasks.pop(k, None) if self._refresh_tasks.get(k) is exp else None
                )
            )
        try:
            res = await asyncio.shield(task)
        except Exception as exc:
            if _is_connectivity_error(exc):
                await self._record_connectivity(account_id, reachable=False)
            raise
        if res is _a._MISSING:
            raise m.ServiceUnavailableError("account snapshot is unavailable")
        await self._record_connectivity(account_id, reachable=True)
        return _unpack_snapshot(res, self._now())

    async def _snapshot_with_fallback(
        self, account_id: str, *, refresh: bool
    ) -> tuple[Any, datetime | None, bool]:
        if refresh:
            try:
                return *(await self._snapshot(account_id, refresh=True)), False
            except _a._SAFE_ERRORS:
                raise
            except Exception:
                return *(await self._snapshot(account_id, refresh=False)), True
        return *(await self._snapshot(account_id, refresh=False)), False

    def _snapshot_ttl_seconds(self) -> float:
        raw = getattr(getattr(self._runtime, "cfg", None), "reconcile_interval_s", None)
        val = _a._int_or_none(raw)
        return float(max((15 if val is None else val) * 2, 30))

    def _snapshot_cache_expired(self, captured_at: datetime | None) -> bool:
        return (
            captured_at is not None
            and (self._now() - captured_at).total_seconds() > self._snapshot_ttl_seconds()
        )

    def _snapshot_freshness(self, snap: Any, captured_at: datetime | None) -> m.SnapshotFreshness:
        if snap is None or captured_at is None:
            return m.SnapshotFreshness.UNAVAILABLE
        return (
            m.SnapshotFreshness.STALE
            if self._snapshot_cache_expired(captured_at)
            else m.SnapshotFreshness.FRESH
        )

    @staticmethod
    def _raw_positions(snapshot: Any) -> list[Any]:
        pmap = _row_value(snapshot, "positions", _a._MISSING)
        if pmap in (_a._MISSING, None):
            return []
        return list(pmap.values() if isinstance(pmap, Mapping) else pmap)

    @classmethod
    def _position_count(cls, snapshot: Any) -> int | None:
        if _row_value(snapshot, "positions", _a._MISSING) in (_a._MISSING, None):
            return None
        return sum(
            1
            for p in cls._raw_positions(snapshot)
            if (q := _decimal_or_none(_row_value(p, "qty", _row_value(p, "position_amt", 1))))
            is None
            or q != 0
        )

    @staticmethod
    def _available_usdt(snapshot: Any) -> Decimal | None:
        raw = _row_value(snapshot, "available_usdt", None)
        if raw is None or isinstance(raw, bool):
            return None
        val = _decimal_or_none(raw)
        return val if val is not None and val.is_finite() and val >= 0 else None

    async def _identity(self, account_id: str) -> str | None:
        try:
            res = await self._call_optional(
                getattr(self._runtime, "credentials", None), "identity", account_id
            )
        except Exception:
            return None
        signer = (
            None
            if res in (_a._MISSING, None)
            else _row_value(res, "signer", _row_value(res, "signer_address"))
        )
        return None if signer is None else mask_address(str(signer))

    @staticmethod
    def _parse_position_summary(
        position: Any, is_fresh: bool, fee_buffer_pct: Decimal = Decimal("0.001")
    ) -> m.PositionSummaryDTO | None:
        rv = _row_value
        qty = _decimal_or_none(rv(position, "qty", rv(position, "position_amt", 0)))
        if qty is None or qty == 0:
            return None
        key = rv(position, "key")
        ps = getattr(key, "pos_side", None) if key else None
        raw_ps = (
            str(rv(position, "position_side", "BOTH"))
            if ps is None
            else getattr(ps, "value", str(ps))
        ).upper()
        side = (
            m.PositionSide.LONG
            if raw_ps == "LONG" or (raw_ps != "SHORT" and qty > 0)
            else m.PositionSide.SHORT
        )
        entry, mark = _dec0(position, "entry_price"), _dec0(position, "mark_price")
        upnl = _dec0(position, "unrealized_profit", rv(position, "un_realized_profit", 0))
        stop = rv(position, "stop")
        sp = _decimal_or_none(rv(stop, "stop_price"))
        ref, abs_qty = (mark if mark > 0 else entry), abs(qty)
        prot = _classify_protection(
            side, abs_qty, ref, stop, sp, rv(position, "extra_stops", ()) or ()
        )
        risk = (
            abs_qty * dist * (Decimal(1) + fee_buffer_pct)
            if (
                is_fresh
                and prot == m.PositionProtectionState.PROTECTED
                and sp is not None
                and (dist := abs(ref - sp)) > 0
            )
            else None
        )
        tp = _decimal_or_none(rv(rv(position, "take_profit"), "stop_price"))
        return m.PositionSummaryDTO(
            str(getattr(key, "symbol", None) or rv(position, "symbol", "")),
            side,
            abs_qty,
            entry,
            mark,
            upnl,
            _a._int_or_none(rv(position, "leverage", 1)) or 1,
            prot,
            sp,
            tp,
            risk,
        )

    def _parse_snapshot_positions(self, snap: Any, *, is_fresh: bool) -> list[m.PositionSummaryDTO]:
        fee = Decimal(str(getattr(getattr(self._runtime, "cfg", None), "fee_buffer_pct", "0.001")))
        return [
            s
            for p in self._raw_positions(snap)
            if (s := self._parse_position_summary(p, is_fresh=is_fresh, fee_buffer_pct=fee))
            is not None
        ]

    async def _overview_for(
        self,
        account_id: str,
        snapshot: Any,
        captured_at: datetime | None,
        system_state: m.SystemState,
    ) -> m.AccountOverview | None:
        del account_id
        if snapshot is None:
            return None
        fresh = (
            self._snapshot_freshness(snapshot, captured_at) is m.SnapshotFreshness.FRESH
            and system_state is m.SystemState.READY
        )
        return build_overview(
            self._parse_snapshot_positions(snapshot, is_fresh=fresh),
            available_usdt=self._available_usdt(snapshot),
            as_of=captured_at,
            freshness=m.SnapshotFreshness.FRESH if fresh else m.SnapshotFreshness.STALE,
        )

    async def _dashboard_for(
        self,
        ctx: m.UserContext,
        row: Any | None,
        *,
        account_id: str | None,
        snapshot: Any = None,
        snapshot_captured_at: datetime | None = None,
    ) -> m.DashboardDTO:
        sys_st = await self._presentation_state()
        notif = bool(_row_value(await self._user_row(ctx.user_id), "notifications_enabled", 1))
        if account_id is None or row is None:
            return m.DashboardDTO(
                system_state=sys_st,
                notification_enabled=notif,
                is_admin=ctx.role is m.UserRole.ADMIN,
                message="account is not connected",
            )
        perm, _ = await self._permission(account_id)
        pol = await self._call_optional(self._settings, "get_policy", account_id)
        cstate, msg = await self._copy_state_and_message(account_id, row, sys_st)
        if snapshot is None:
            snapshot, _ = await self._snapshot(account_id, refresh=False)
        upd = _a._as_datetime(_row_value(row, "updated_at", _row_value(row, "created_at")))
        return m.DashboardDTO(
            cstate,
            sys_st,
            account_id,
            mask_address(str(_row_value(row, "user_address", ""))),
            await self._identity(account_id),
            _decimal_or_none(_row_value(pol, "risk_percent")),
            _a._int_or_none(_row_value(pol, "max_leverage")),
            self._position_count(snapshot),
            upd,
            snapshot_captured_at,
            msg,
            perm,
            notif,
            ctx.role is m.UserRole.ADMIN,
            await self._builder_verified(account_id),
            await self._overview_for(account_id, snapshot, snapshot_captured_at, sys_st),
        )

    @safe_boundary("positions are unavailable")
    async def positions(self, user_id: int, refresh: bool = False) -> m.PositionPageDTO:
        _, aid, _, sys_st = await self._account_view_context(user_id)
        if aid is None:
            return m.PositionPageDTO((), 0, sys_st, message="account is not connected")
        snap, ts, failed = await self._snapshot_with_fallback(aid, refresh=refresh)
        stale = (
            failed
            or snap is None
            or sys_st is not m.SystemState.READY
            or self._snapshot_cache_expired(ts)
        )
        parsed = self._parse_snapshot_positions(snap, is_fresh=not stale and ts is not None)
        assets = await self._quantity_assets(aid, [i.symbol for i in parsed])
        ordered = tuple(
            sorted(
                (replace(i, quantity_asset=assets.get(i.symbol)) for i in parsed),
                key=lambda i: (i.symbol, i.side),
            )
        )
        msg = "Aster positions are temporarily unavailable" if failed else None
        return m.PositionPageDTO(ordered, len(ordered), sys_st, ts, stale, msg)

    @safe_boundary("dashboard is unavailable")
    async def dashboard(self, user_id: int, refresh: bool = False) -> m.DashboardDTO:
        ctx = await self._context(user_id)
        aid = str(ctx.account_id) if ctx.account_id else None
        row = snap = ts = None
        if aid is not None:
            ctx, row, _ = await self._owned_account(user_id, aid, allow_disabled=True)
            snap, ts = await self._snapshot(aid, refresh=refresh)
        return await self._dashboard_for(
            ctx, row, account_id=aid, snapshot=snap, snapshot_captured_at=ts
        )
