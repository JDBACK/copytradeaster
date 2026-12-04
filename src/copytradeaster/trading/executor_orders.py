"""Order submission, Builder attribution fallback, and unknown-outcome reconciliation."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from copytradeaster.aster.trading_api import AsterClient, AsterError, PlaceOrderRequest
from copytradeaster.domain.models import (
    ActionKind,
    ExecutionAction,
    ExecutionPlan,
    PosSide,
    Side,
    row_isolated_collateral,
)
from copytradeaster.logging_utils import get_logger
from copytradeaster.trading import builder_attribution as ba
from copytradeaster.trading import recovery as rec
from copytradeaster.trading import recovery_boot as rec_boot

if TYPE_CHECKING:
    from copytradeaster.trading.executor import CommandResult, Executor

log = get_logger(__name__)
PERCENT_PRICE_CODE, MAX_ATTEMPTS = -4131, 3
RISK_REDUCTION_KINDS = frozenset(
    {ActionKind.MARKET_CLOSE, ActionKind.PLACE_STOP, ActionKind.PLACE_TP}
)
_EXPOSURE_KINDS = frozenset(
    {"MARKET_OPEN", "MARKET_CLOSE", "SET_LEVERAGE", "SET_MARGIN_TYPE", "ADJUST_MARGIN"}
)


@dataclass(frozen=True, slots=True)
class PreparedOrder:
    attempt: int
    coid: str
    req: PlaceOrderRequest
    ctx: rec.MarketRecoveryContext | None


def _dec(raw: str | None) -> Decimal | None:
    return Decimal(raw) if raw is not None else None


def payload_for(action: ExecutionAction) -> PlaceOrderRequest:
    if action.kind in (ActionKind.SET_LEVERAGE, ActionKind.SET_MARGIN_TYPE, ActionKind.ADJUST_MARGIN):
        raise ValueError(f"{action.kind.value} is not an order")
    p = action.payload
    ps = PosSide(p["positionSide"]) if "positionSide" in p else PosSide.BOTH
    head = (p["symbol"], Side(p["side"]), p.get("type", "MARKET"))
    qtys = (_dec(p.get("quantity")), _dec(p.get("price")), _dec(p.get("stopPrice")))
    flags = (p.get("reduceOnly") == "true", p.get("closePosition") == "true", ps)
    tail = (action.client_order_id or "", p.get("newOrderRespType", "ACK"), p.get("workingType"))
    return PlaceOrderRequest(*head, *qtys, *flags, *tail)


def with_coid(req: PlaceOrderRequest, coid: str) -> PlaceOrderRequest:
    return dataclasses.replace(req, new_client_order_id=coid)


class OrderSession:
    """Plan-scoped order runner holding shared Executor context and cached Builder decision."""

    def __init__(
        self,
        ex: Executor,
        plan: ExecutionPlan,
        client: AsterClient | None,
        res_cls: Any,
        resolve_fn: Any,
        delay_s: float,
    ) -> None:
        self.ex, self.plan, self.cmd, self.aid = ex, plan, ex._commands, plan.account_id
        self.cli, self.res_cls = ex._client_for(plan, client), res_cls
        self.resolve_outcome, self.retry_delay_s = resolve_fn, delay_s
        self.cached_decision: ba.AttributionDecision | None = None

    async def _resolve_attribution(self) -> ba.AttributionDecision:
        if (provider := self.ex._attribution_provider) is None:
            return ba.AttributionDecision(kind=ba.AttributionKind.DIRECT)
        u = ba.AttributionDecision(ba.AttributionKind.BUILDER_UNAVAILABLE, reason="lookup-failed")
        try:
            fn = getattr(provider, "resolve", None)
            dec = await (fn(self.aid) if callable(fn) else provider(self.aid))
        except Exception:
            log.warning("builder attribution resolve failed account_id=%s", self.aid)
            return u
        return dec if isinstance(dec, ba.AttributionDecision) else u

    async def _invalidate_builder(self) -> None:
        try:
            if self.ex._builder_invalidator is not None:
                await self.ex._builder_invalidator(self.aid)
            elif callable(inv := getattr(self.ex._attribution_provider, "invalidate", None)):
                await inv(self.aid)
        except Exception:
            log.warning("builder proof invalidation failed account_id=%s", self.aid)

    async def _flag(self, key: str, reason: str) -> None:
        if self.ex._settings is not None:
            await self.ex._settings.set_flag("degraded", f"{self.aid}:{key}:{reason}")

    async def _resolve_and_observe(
        self, action: ExecutionAction, key: str, coid: str, ctx: rec.MarketRecoveryContext | None
    ) -> rec.OrderResolution:
        res = await self.resolve_outcome(self.cli, self.aid, action.kind, action.payload, coid, ctx)
        if res.order is not None:
            await rec.observe_order(self.ex._order_observer, self.aid, key, action.kind.value, res.order)
        return res

    async def submit(self, action: ExecutionAction, key: str) -> CommandResult:
        if self.cached_decision is None:
            self.cached_decision = await self._resolve_attribution()
        dec = self.cached_decision
        unavail = dec.kind == ba.AttributionKind.BUILDER_UNAVAILABLE
        if unavail and action.kind == ActionKind.MARKET_OPEN:
            return await self._block_entry(action, key)
        attr = dec.attribution if dec.kind == ba.AttributionKind.BUILDER_VALID else None
        prep = await self._prepare(action, key, attr)
        if isinstance(prep, self.res_cls):
            return prep
        res, rejected = await self._attempt(action, key, prep, attr)
        if rejected:
            kind_u = ba.AttributionKind.BUILDER_UNAVAILABLE
            self.cached_decision = ba.AttributionDecision(kind_u, reason="builder-rejected")
        if unavail and action.kind in RISK_REDUCTION_KINDS:
            reason = f"builder-fallback:{action.kind.value}"
            await self._flag(res.command_key, reason)
            log.warning("command %s builder fallback: %s", res.command_key, reason)
        return res

    async def _block_entry(self, action: ExecutionAction, key: str) -> CommandResult:
        if (existing := await self.cmd.get(key)) is not None:
            st = str(existing["status"])
            if st == "CONFIRMED":
                return self.res_cls(key, st, None)
            if st in ("SENDING", "UNKNOWN", "SUBMITTED"):
                return self.res_cls(key, st, "boot resolution required")
        reason = "builder-unavailable:entry-blocked"
        await self.ex._upsert_pending(self.plan, action, key, existing, coid=None)
        await self.cmd.set_status(key, "FAILED", last_error=reason)
        await self._flag(key, reason)
        log.error("command %s blocked: %s", key, reason)
        return self.res_cls(key, "FAILED", reason)

    async def _prepare(
        self, action: ExecutionAction, key: str, attr: ba.BuilderAttribution | None
    ) -> PreparedOrder | CommandResult:
        if (existing := await self.cmd.get(key)) is not None:
            st = str(existing["status"])
            if st == "CONFIRMED":
                return self.res_cls(key, st, None)
            if st in ("SENDING", "UNKNOWN", "SUBMITTED"):
                if (recovered := await self._recover_in_flight(action, key, existing)) is not None:
                    return recovered
                existing = await self.cmd.get(key)
        if action.kind == ActionKind.MARKET_OPEN:
            for pending in await self.cmd.in_flight(self.aid):
                if pending["command_key"] == key:
                    continue
                p = json.loads(str(pending["payload"]))
                if p.get("symbol") == action.symbol or pending["kind"] in _EXPOSURE_KINDS:
                    return self.res_cls(key, "BLOCKED", "unresolved account exposure")
        attempt = (int(existing["attempts"]) if existing is not None else 0) + 1
        coid = f"ct{key}" + (f"r{attempt}" if attempt > 1 else "")
        await self.ex._upsert_pending(self.plan, action, key, existing, coid=coid)
        base, ctx = payload_for(action), None
        if action.kind in rec.MARKET_KINDS:
            try:
                ctx = await self._capture_ctx(base)
            except Exception as exc:
                err = f"pre-position-unavailable:{rec.safe_error_category(exc)}"
                return await self.ex._degrade(self.plan, key, err)
        req = with_coid(base, coid)
        if attr is not None:
            req = dataclasses.replace(req, builder=attr.builder, fee_rate=attr.fee_rate)
        return PreparedOrder(attempt, coid, req, ctx)

    async def _next_try(
        self, key: str, attempt: int, base: PlaceOrderRequest, err: str | None = None
    ) -> tuple[int, str, PlaceOrderRequest]:
        nxt, coid = attempt + 1, f"ct{key}r{attempt + 1}"
        if err is not None:
            await self.cmd.set_status(key, "PENDING", last_error=err, client_order_id=coid)
        return nxt, coid, with_coid(base, coid)

    async def _record_link(self, action: ExecutionAction, coid: str) -> None:
        tid = action.trade_id if action.trade_id is not None else self.plan.trade_id
        mcoid = action.replaces_client_order_id
        await self.ex._links.add(tid, self.aid, action.kind.value, coid, master_coid=mcoid)

    async def _complete_resolved(
        self, action: ExecutionAction, key: str, coid: str, res: rec.OrderResolution, prefix: str
    ) -> CommandResult:
        qty, err = rec.close_fill_proof(action.kind, res.order), f"{prefix}:{res.reason}"
        await self.cmd.set_status(
            key, "CONFIRMED", client_order_id=coid, last_error=err, executed_qty=qty
        )
        await self._record_link(action, coid)
        await self.ex._notify_confirmed(self.aid, action, key)
        log.info("economic outcome resolved for %s (%s): %s", key, coid, res.reason)
        return self.res_cls(key, "CONFIRMED", None)

    async def _attempt(
        self,
        action: ExecutionAction,
        key: str,
        prep: PreparedOrder,
        attr: ba.BuilderAttribution | None,
    ) -> tuple[CommandResult, bool]:
        attempt, coid, req, ctx = prep.attempt, prep.coid, prep.req, prep.ctx
        sym, cur_attr, invalidated, pct_retried = action.payload["symbol"], attr, False, False
        while True:
            ctx_json = ctx.to_json() if ctx is not None else None
            await self.cmd.set_status(
                key, "SENDING", bump_attempts=True, client_order_id=coid, recovery_context=ctx_json
            )
            order = None
            try:
                order = await self.cli.place_order(self.aid, req)
            except AsterError as exc:
                if cur_attr is not None and ba.is_builder_attribution_rejection(exc):
                    await self._invalidate_builder()
                    invalidated, cur_attr = True, None
                    if action.kind in RISK_REDUCTION_KINDS:
                        reason = f"builder-rejected:{action.kind.value}:{exc.code}"
                        await self._flag(key, reason)
                        log.warning("command %s builder rejected: %s", key, reason)
                        attempt, coid, req = await self._next_try(key, attempt, payload_for(action))
                        continue
                    return await self.ex._fail(self.plan, key, exc), True
                if exc.code == -2022 and await self._already_flat(action):
                    msg, z = f"already-flat:-2022:{rec.safe_error_category(exc)}", Decimal(0)
                    await self.cmd.set_status(key, "CONFIRMED", last_error=msg, executed_qty=z)
                    await self.ex._notify_confirmed(self.aid, action, key)
                    return self.res_cls(key, "CONFIRMED", msg), invalidated
                is_pct = exc.code == PERCENT_PRICE_CODE and action.kind == ActionKind.MARKET_CLOSE
                if is_pct and not pct_retried:
                    pct_retried = True
                    await asyncio.sleep(self.retry_delay_s)
                    err = "retry-percent-price-close"
                    attempt, coid, req = await self._next_try(key, attempt, req, err)
                    continue
                if not rec.is_unknown_error(exc):
                    return await self.ex._fail(self.plan, key, exc), invalidated
            except TimeoutError:
                pass
            if order is None:
                out = await self._reconcile_unknown(action, key, coid, attempt, ctx)
                if isinstance(out, self.res_cls):
                    return out, invalidated
                err = f"proven-not-executed:{out}"
                attempt, coid, req = await self._next_try(key, attempt, req, err)
                continue
            await self.cmd.set_status(key, "SUBMITTED", client_order_id=coid)
            return await self._confirm(key, action, sym, coid, order), invalidated

    async def _reconcile_unknown(
        self, action: ExecutionAction, key: str, coid: str, attempt: int, ctx: Any
    ) -> CommandResult | str:
        await self.cmd.set_status(
            key, "UNKNOWN", last_error="send-outcome-unknown", client_order_id=coid
        )
        res = await self._resolve_and_observe(action, key, coid, ctx)
        if res.outcome == rec.ResolutionOutcome.FOUND:
            return await self._complete_resolved(action, key, coid, res, "resolved-unknown")
        if res.outcome == rec.ResolutionOutcome.UNRESOLVED:
            return await self.ex._mark_unresolved(self.plan, key, "UNKNOWN", res.reason)
        if attempt >= MAX_ATTEMPTS:
            return await self.ex._degrade(self.plan, key, f"not-executed:max-attempts:{res.reason}")
        return res.reason

    async def _recover_in_flight(
        self, action: ExecutionAction, key: str, existing: Any
    ) -> CommandResult | None:
        st = str(existing["status"])
        if not (coid := existing["client_order_id"]):
            return await self.ex._mark_unresolved(self.plan, key, st, "missing-client-order-id")
        ctx = rec.MarketRecoveryContext.from_json(existing["recovery_context"])
        res = await self._resolve_and_observe(action, key, str(coid), ctx)
        if res.outcome == rec.ResolutionOutcome.PROVEN_NOT_EXECUTED:
            await self.cmd.set_status(key, "FAILED", last_error=f"proven-not-executed:{res.reason}")
            return None
        if res.outcome == rec.ResolutionOutcome.UNRESOLVED:
            return await self.ex._mark_unresolved(self.plan, key, st, res.reason)
        return await self._complete_resolved(action, key, str(coid), res, "recovered-in-flight")

    async def _confirm(
        self, key: str, action: ExecutionAction, sym: str, coid: str, order: Any
    ) -> CommandResult:
        await rec.observe_order(self.ex._order_observer, self.aid, key, action.kind.value, order)
        if action.kind not in (ActionKind.PLACE_STOP, ActionKind.PLACE_TP):
            res = rec.resolution_from_order(order, "result", market=True)
            if res.outcome == rec.ResolutionOutcome.UNRESOLVED:
                await self._record_link(action, coid)
                return await self.ex._mark_unresolved(self.plan, key, "SUBMITTED", res.reason)
            if res.outcome == rec.ResolutionOutcome.PROVEN_NOT_EXECUTED:
                await self.cmd.set_status(key, "FAILED", last_error=res.reason)
                return self.res_cls(key, "FAILED", res.reason)
            qty = rec.close_fill_proof(action.kind, res.order)
            await self.cmd.set_status(key, "CONFIRMED", client_order_id=coid, executed_qty=qty)
            await self._record_link(action, coid)
            await self.ex._notify_confirmed(self.aid, action, key)
            return self.res_cls(key, "CONFIRMED", None)
        await self._record_link(action, coid)
        try:
            open_orders = await self.cli.open_orders(self.aid, symbol=sym)
        except Exception as exc:
            reason = f"confirm-open-orders-failed:{rec.safe_error_category(exc)}"
            log.warning("command %s confirm open_orders failed (%s): %s", key, coid, reason)
            await self.cmd.set_status(key, "SUBMITTED", last_error=reason)
            return self.res_cls(key, "SUBMITTED", reason)
        if not any(o.client_order_id == coid for o in open_orders):
            await self.cmd.set_status(key, "SUBMITTED", last_error="not seen in openOrders")
            return self.res_cls(key, "SUBMITTED", None)
        await self.cmd.set_status(key, "CONFIRMED", client_order_id=coid)
        await self.ex._notify_confirmed(self.aid, action, key)
        return self.res_cls(key, "CONFIRMED", None)

    async def _already_flat(self, action: ExecutionAction) -> bool:
        if action.kind != ActionKind.MARKET_CLOSE:
            return False
        try:
            pos_list = await self.cli.position_risk(self.aid, symbol=action.symbol)
        except Exception as exc:
            cat = rec.safe_error_category(exc)
            log.warning("flat-state check failed for %s: %s", self.aid, cat)
            return False
        wanted = action.payload.get("positionSide", PosSide.BOTH.value)
        return all(p.position_amt == 0 for p in pos_list if p.position_side.value == wanted)

    async def _capture_ctx(self, req: PlaceOrderRequest) -> rec.MarketRecoveryContext:
        if req.quantity is None or req.quantity <= 0:
            raise ValueError("MARKET recovery requires positive quantity")
        before = await rec.read_position_amount(self.cli, self.aid, req.symbol, req.position_side)
        delta = req.quantity if req.side == Side.BUY else -req.quantity
        return rec.MarketRecoveryContext(req.symbol, req.position_side, before, delta)


async def submit_adjust_margin(
    ex: Executor,
    plan: ExecutionPlan,
    action: ExecutionAction,
    key: str,
    res_cls: Any,
    *,
    client: AsterClient | None = None,
) -> CommandResult:
    """Submit isolated margin adjustment with pre-send collateral recovery context."""
    cli, existing = ex._client_for(plan, client), await ex._commands.get(key)
    if existing is not None:
        st = str(existing["status"])
        if st == "CONFIRMED":
            return res_cls(key, "CONFIRMED", None)
        if st in ("SENDING", "UNKNOWN", "SUBMITTED"):
            out = await rec_boot.resolve_adjust_margin_boot(lambda _: cli, ex._commands, existing)
            if out == "confirmed":
                return res_cls(key, "CONFIRMED", None)
            if out != "not_applied":
                err = "adjust-margin resolution unresolved"
                await ex._commands.set_status(key, "UNKNOWN", last_error=err)
                return res_cls(key, "UNKNOWN", err)
    p = action.payload
    sym, amt, is_add = p["symbol"], Decimal(str(p["amount"])), str(p.get("type", "1")) == "1"
    ps = PosSide(p["positionSide"]) if p.get("positionSide") else action.position_side
    await ex._upsert_pending(plan, action, key, existing, coid=None)
    try:
        rows = await cli.position_risk(plan.account_id, symbol=sym)
        pre = next(
            (
                row_isolated_collateral(r)
                for r in rows
                if str(getattr(r, "symbol", sym)) == sym
                and getattr(r, "position_side", PosSide.BOTH) == ps
                and Decimal(str(getattr(r, "position_amt", 0))) != 0
            ),
            None,
        )
        if pre is None:
            return await ex._degrade(plan, key, "pre-margin-unavailable:position-missing")
        ctx = {
            "symbol": sym,
            "position_side": ps.value,
            "pre_isolated_margin": format(pre, "f"),
            "expected_delta": format(amt if is_add else -amt, "f"),
        }
        rec_json = json.dumps(ctx, sort_keys=True, separators=(",", ":"))
    except Exception as exc:
        return await ex._degrade(plan, key, f"pre-margin-unavailable:{rec.safe_error_category(exc)}")
    await ex._commands.set_status(key, "SENDING", bump_attempts=True, recovery_context=rec_json)
    try:
        ps_arg = ps.value if ps != PosSide.BOTH else None
        await cli.modify_position_margin(plan.account_id, sym, amt, add=is_add, position_side=ps_arg)
    except (AsterError, TimeoutError, OSError) as exc:
        return await ex._handle_simple_error(plan, key, "adjust-margin", exc)
    return await ex._confirm_simple(plan, action, key)
