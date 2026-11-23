"""Follower dashboard, live position summaries, and snapshot freshness helpers."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from copytradeaster.application.audit import (
    _MISSING,
    _SAFE_ERRORS,
    _as_datetime,
    _decimal_or_none,
    _int_or_none,
    _is_connectivity_error,
    _row_value,
)
from copytradeaster.application.models import (
    AccountOverview,
    DashboardDTO,
    PositionPageDTO,
    PositionProtectionState,
    PositionSide,
    PositionSummaryDTO,
    ServiceUnavailableError,
    SnapshotFreshness,
    SystemState,
    UserContext,
    UserRole,
)
from copytradeaster.application.trade_views import build_overview
from copytradeaster.onboarding.models import mask_address


class DashboardMixin:
    """Dashboard, open positions, and cached/refreshed snapshot views."""

    async def _snapshot(self, account_id: str, *, refresh: bool) -> tuple[Any, datetime | None]:
        if not refresh:
            result = await self._call_optional(self._runtime, "cached_snapshot", account_id)
            if result is _MISSING or result is None:
                return None, None
            if isinstance(result, tuple) and len(result) == 2 and isinstance(result[1], datetime):
                return result[0], result[1]
            return result, None
        task = self._refresh_tasks.get(account_id)
        if task is None or task.done():
            task = asyncio.ensure_future(
                self._call_optional(self._runtime, "refresh_snapshot", account_id)
            )
            self._refresh_tasks[account_id] = task
            task.add_done_callback(
                lambda done, key=account_id, expected=task: (
                    self._refresh_tasks.pop(key, None)
                    if self._refresh_tasks.get(key) is expected
                    else None
                )
            )
        # Shielded join: one exchange read serves every concurrent caller,
        # and one cancelled waiter never aborts the others.
        try:
            result = await asyncio.shield(task)
        except Exception as exc:
            if _is_connectivity_error(exc):
                await self._record_connectivity(account_id, reachable=False)
            raise
        if result is _MISSING:
            raise ServiceUnavailableError("account snapshot is unavailable")
        await self._record_connectivity(account_id, reachable=True)
        if result is None:
            return None, None
        if isinstance(result, tuple) and len(result) == 2 and isinstance(result[1], datetime):
            return result[0], result[1]
        return result, self._now()

    def _snapshot_ttl_seconds(self) -> float:
        """Bounded freshness window: ``max(2 * reconcile_interval_s, 30)``."""
        cfg = getattr(self._runtime, "cfg", None)
        reconcile = getattr(cfg, "reconcile_interval_s", None)
        try:
            reconcile_value = int(reconcile) if reconcile is not None else 15
        except (TypeError, ValueError):
            reconcile_value = 15
        return float(max(reconcile_value * 2, 30))

    @staticmethod
    def _position_count(snapshot: Any) -> int | None:
        positions = _row_value(snapshot, "positions", _MISSING)
        if positions is _MISSING or positions is None:
            return None
        values = positions.values() if isinstance(positions, Mapping) else positions
        count = 0
        for position in values:
            qty = _row_value(position, "qty", _row_value(position, "position_amt", 1))
            try:
                if Decimal(str(qty)) != 0:
                    count += 1
            except (InvalidOperation, TypeError, ValueError):
                count += 1
        return count

    @staticmethod
    def _raw_positions(snapshot: Any) -> list[Any]:
        positions_map = _row_value(snapshot, "positions", _MISSING)
        if positions_map is _MISSING or positions_map is None:
            return []
        if isinstance(positions_map, Mapping):
            return list(positions_map.values())
        return list(positions_map)

    @staticmethod
    def _available_usdt(snapshot: Any) -> Decimal | None:
        raw = _row_value(snapshot, "available_usdt", None)
        if raw is None or isinstance(raw, bool):
            return None
        try:
            value = Decimal(str(raw))
        except (InvalidOperation, TypeError, ValueError):
            return None
        return value if value.is_finite() and value >= 0 else None

    async def _identity(self, account_id: str) -> str | None:
        credentials = getattr(self._runtime, "credentials", None)
        try:
            result = await self._call_optional(credentials, "identity", account_id)
        except Exception:
            return None
        if result is _MISSING or result is None:
            return None
        signer = _row_value(result, "signer", _row_value(result, "signer_address"))
        if signer is None:
            return None
        return mask_address(str(signer))

    @staticmethod
    def _parse_position_summary(
        position: Any,
        is_fresh: bool,
        fee_buffer_pct: Decimal = Decimal("0.001"),
    ) -> PositionSummaryDTO | None:
        raw_qty = _row_value(position, "qty", _row_value(position, "position_amt", Decimal(0)))
        try:
            qty_dec = Decimal(str(raw_qty))
        except (InvalidOperation, TypeError, ValueError):
            return None
        if qty_dec == Decimal(0):
            return None

        key = _row_value(position, "key", None)
        pos_side = getattr(key, "pos_side", None) if key else None
        if pos_side is None:
            raw_ps = str(_row_value(position, "position_side", "BOTH")).upper()
        else:
            raw_ps = getattr(pos_side, "value", str(pos_side)).upper()
        if raw_ps == "LONG":
            side = PositionSide.LONG
        elif raw_ps == "SHORT":
            side = PositionSide.SHORT
        else:
            side = PositionSide.LONG if qty_dec > 0 else PositionSide.SHORT

        symbol = str(getattr(key, "symbol", None) or _row_value(position, "symbol", ""))
        entry_price = _decimal_or_none(_row_value(position, "entry_price", Decimal(0))) or Decimal(
            0
        )
        mark_price = _decimal_or_none(_row_value(position, "mark_price", Decimal(0))) or Decimal(0)
        unrealized_profit = _decimal_or_none(
            _row_value(
                position,
                "unrealized_profit",
                _row_value(position, "un_realized_profit", Decimal(0)),
            )
        ) or Decimal(0)
        leverage = _int_or_none(_row_value(position, "leverage", 1)) or 1

        stop_obj = _row_value(position, "stop", None)
        tp_obj = _row_value(position, "take_profit", None)
        extra_stops = _row_value(position, "extra_stops", ()) or ()

        stop_price = _decimal_or_none(_row_value(stop_obj, "stop_price", None))
        tp_price = _decimal_or_none(_row_value(tp_obj, "stop_price", None))

        if stop_obj is None:
            protection_state = PositionProtectionState.MISSING_STOP
        elif len(extra_stops) > 0:
            protection_state = PositionProtectionState.DUPLICATE_STOP
        else:
            stop_side_raw = str(_row_value(stop_obj, "side", "")).upper()
            expected_stop_side = "SELL" if side == PositionSide.LONG else "BUY"
            is_opposing_side = stop_side_raw == expected_stop_side

            close_pos = bool(_row_value(stop_obj, "close_position", False))
            reduce_only = bool(_row_value(stop_obj, "reduce_only", False))
            is_protective_intent = close_pos or reduce_only

            stop_orig_qty = _decimal_or_none(
                _row_value(stop_obj, "orig_qty", Decimal(0))
            ) or Decimal(0)
            abs_qty = abs(qty_dec)

            if not is_opposing_side or not is_protective_intent:
                protection_state = PositionProtectionState.UNCONFIRMED
            elif not close_pos and (stop_orig_qty <= 0 or stop_orig_qty < abs_qty):
                protection_state = (
                    PositionProtectionState.PARTIAL_STOP
                    if stop_orig_qty > 0
                    else PositionProtectionState.UNCONFIRMED
                )
            elif close_pos and stop_orig_qty > 0 and stop_orig_qty < abs_qty:
                protection_state = PositionProtectionState.PARTIAL_STOP
            else:
                ref_price = mark_price if mark_price > 0 else entry_price
                if stop_price is not None and ref_price > 0:
                    if (side == PositionSide.LONG and stop_price >= ref_price) or (
                        side == PositionSide.SHORT and stop_price <= ref_price
                    ):
                        protection_state = PositionProtectionState.UNCONFIRMED
                    else:
                        protection_state = PositionProtectionState.PROTECTED
                elif stop_price is not None:
                    protection_state = PositionProtectionState.PROTECTED
                else:
                    protection_state = PositionProtectionState.MISSING_STOP

        risk_to_stop_usdt: Decimal | None = None
        if (
            is_fresh
            and protection_state == PositionProtectionState.PROTECTED
            and stop_price is not None
        ):
            distance = (
                abs(mark_price - stop_price) if mark_price > 0 else abs(entry_price - stop_price)
            )
            if distance > 0:
                per_unit_loss = distance * (Decimal(1) + fee_buffer_pct)
                risk_to_stop_usdt = abs(qty_dec) * per_unit_loss

        return PositionSummaryDTO(
            symbol=symbol,
            side=side,
            qty=abs(qty_dec),
            entry_price=entry_price,
            mark_price=mark_price,
            unrealized_profit=unrealized_profit,
            leverage=leverage,
            protection_state=protection_state,
            stop_price=stop_price,
            take_profit_price=tp_price,
            risk_to_stop_usdt=risk_to_stop_usdt,
        )

    async def _overview_for(
        self,
        account_id: str,
        snapshot: Any,
        snapshot_captured_at: datetime | None,
        system_state: SystemState,
    ) -> AccountOverview | None:
        """Dashboard aggregate over one consistent snapshot, or None."""
        if snapshot is None:
            return None
        snapshot_ttl_s = self._snapshot_ttl_seconds()
        cache_expired = snapshot_captured_at is not None and (
            (self._now() - snapshot_captured_at).total_seconds() > snapshot_ttl_s
        )
        fresh = (
            snapshot_captured_at is not None
            and not cache_expired
            and system_state is SystemState.READY
        )
        cfg = getattr(self._runtime, "cfg", None)
        fee_buffer_pct = Decimal(str(getattr(cfg, "fee_buffer_pct", "0.001")))
        parsed: list[PositionSummaryDTO] = []
        for position in self._raw_positions(snapshot):
            summary = self._parse_position_summary(
                position, is_fresh=fresh, fee_buffer_pct=fee_buffer_pct
            )
            if summary is not None:
                parsed.append(summary)
        return build_overview(
            parsed,
            available_usdt=self._available_usdt(snapshot),
            as_of=snapshot_captured_at,
            freshness=SnapshotFreshness.FRESH if fresh else SnapshotFreshness.STALE,
        )

    async def _dashboard_for(
        self,
        context: UserContext,
        account_row: Any | None,
        *,
        account_id: str | None,
        snapshot: Any = None,
        snapshot_captured_at: datetime | None = None,
    ) -> DashboardDTO:
        system_state = await self._presentation_state()
        user_row = await self._user_row(context.user_id)
        enabled = bool(_row_value(user_row, "notifications_enabled", 1))
        if account_id is None or account_row is None:
            return DashboardDTO(
                system_state=system_state,
                account_id=None,
                notification_enabled=enabled,
                is_admin=context.role is UserRole.ADMIN,
                message="account is not connected",
            )
        permission, _ = await self._permission(account_id)
        policy = await self._call_optional(self._settings, "get_policy", account_id)
        copy_state, message = await self._copy_state_and_message(
            account_id, account_row, system_state
        )
        if snapshot is None:
            snapshot, _ = await self._snapshot(account_id, refresh=False)
        identity = await self._identity(account_id)
        return DashboardDTO(
            copy_state=copy_state,
            system_state=system_state,
            account_id=account_id,
            account_masked=mask_address(str(_row_value(account_row, "user_address", ""))),
            signer_masked=identity,
            risk_percent=_decimal_or_none(_row_value(policy, "risk_percent")),
            max_leverage=_int_or_none(_row_value(policy, "max_leverage")),
            open_positions=self._position_count(snapshot),
            updated_at=_as_datetime(
                _row_value(account_row, "updated_at", _row_value(account_row, "created_at"))
            ),
            snapshot_captured_at=snapshot_captured_at,
            message=message,
            permission=permission,
            notification_enabled=enabled,
            is_admin=context.role is UserRole.ADMIN,
            builder_verified=await self._builder_verified(account_id),
            overview=await self._overview_for(
                account_id, snapshot, snapshot_captured_at, system_state
            ),
        )

    async def positions(self, user_id: int, refresh: bool = False) -> PositionPageDTO:
        try:
            context = await self._context(user_id)
            account_id = str(context.account_id) if context.account_id else None
            system_state = await self._presentation_state()
            if account_id is None:
                return PositionPageDTO(
                    positions=(),
                    count=0,
                    system_state=system_state,
                    message="account is not connected",
                )
            context, _, _ = await self._owned_account(
                user_id,
                account_id,
                allow_disabled=True,
            )
            snapshot = None
            message = None
            captured_at = None
            refresh_failed = False
            if refresh:
                try:
                    snapshot, captured_at = await self._snapshot(account_id, refresh=True)
                except _SAFE_ERRORS:
                    raise
                except Exception:
                    refresh_failed = True
                    message = "Aster positions are temporarily unavailable"
                    snapshot, captured_at = await self._snapshot(account_id, refresh=False)
            else:
                snapshot, captured_at = await self._snapshot(account_id, refresh=False)
            snapshot_ttl_s = self._snapshot_ttl_seconds()
            cache_expired = captured_at is not None and (
                (self._now() - captured_at).total_seconds() > snapshot_ttl_s
            )
            is_stale = (
                system_state is SystemState.STALE
                or refresh_failed
                or snapshot is None
                or system_state is not SystemState.READY
                or cache_expired
            )
            is_fresh = (
                not is_stale
                and system_state is SystemState.READY
                and captured_at is not None
                and not cache_expired
            )

            cfg = getattr(self._runtime, "cfg", None)
            fee_buffer_pct = Decimal(str(getattr(cfg, "fee_buffer_pct", "0.001")))
            parsed_list: list[PositionSummaryDTO] = []
            for p in self._raw_positions(snapshot):
                summary = self._parse_position_summary(
                    p, is_fresh=is_fresh, fee_buffer_pct=fee_buffer_pct
                )
                if summary is not None:
                    parsed_list.append(summary)

            assets = await self._quantity_assets(account_id, [item.symbol for item in parsed_list])
            parsed_list = [
                replace(item, quantity_asset=assets.get(item.symbol)) for item in parsed_list
            ]
            parsed_list.sort(key=lambda item: (item.symbol, item.side))

            return PositionPageDTO(
                positions=tuple(parsed_list),
                count=len(parsed_list),
                system_state=system_state,
                snapshot_captured_at=captured_at,
                is_stale=is_stale,
                message=message,
            )
        except _SAFE_ERRORS:
            raise
        except Exception:
            raise ServiceUnavailableError("positions are unavailable") from None

    async def dashboard(self, user_id: int, refresh: bool = False) -> DashboardDTO:
        try:
            context = await self._context(user_id)
            account_id = str(context.account_id) if context.account_id else None
            row = None
            if account_id is not None:
                context, row, _ = await self._owned_account(
                    user_id,
                    account_id,
                    allow_disabled=True,
                )
            snapshot = None
            captured_at = None
            if account_id is not None:
                snapshot, captured_at = await self._snapshot(account_id, refresh=refresh)
            return await self._dashboard_for(
                context,
                row,
                account_id=account_id,
                snapshot=snapshot,
                snapshot_captured_at=captured_at,
            )
        except _SAFE_ERRORS:
            raise
        except Exception:
            raise ServiceUnavailableError("dashboard is unavailable") from None
