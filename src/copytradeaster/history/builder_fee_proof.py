"""Measure the real Builder fee policy on an exchange account via paired round trips."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from copytradeaster.aster.models import UserTradeDTO
from copytradeaster.aster.trading_api import AsterClient, PlaceOrderRequest
from copytradeaster.domain.models import PosSide, Side
from copytradeaster.logging_utils import get_logger

log = get_logger(__name__)
LEDGER_WAIT_S = 12.0
ROUND_TRIP_PAUSE_S = 4.0
Policy = Literal["included_in_commission", "separate", "unknown"]


@dataclass(frozen=True, slots=True)
class BuilderFeeProof:
    policy: Policy
    attributed_rate: Decimal
    control_rate: Decimal
    fee_rate: Decimal
    attributed_fills: int
    control_fills: int
    income_types: tuple[str, ...]
    detail: str

    @property
    def matches_fee_rate(self) -> bool:
        return self.attributed_rate == self.control_rate + self.fee_rate


class BuilderFeeProofError(RuntimeError):
    """The Builder fee measurement could not be taken."""


def _uniform_rate(fills: Sequence[UserTradeDTO], label: str) -> Decimal:
    def _one(f: UserTradeDTO) -> Decimal:
        if f.quote_qty == 0:
            raise BuilderFeeProofError("fill has zero notional")
        return (f.commission / f.quote_qty).quantize(Decimal("0.00000001"))

    rate = _one(fills[0])
    if any(_one(f) != rate for f in fills[1:]):
        raise BuilderFeeProofError(f"{label} fills disagree on the effective rate")
    return rate


async def measure_builder_fee_policy(
    *,
    client: AsterClient,
    account_id: str,
    symbol: str,
    quantity: Decimal,
    builder_address: str,
    fee_rate: Decimal,
    hedge: bool,
) -> BuilderFeeProof:
    """Measure the policy with two round trips on a flat, approved account."""

    async def _flat() -> bool:
        pos = await client.position_risk(account_id, symbol)
        return all(p.position_amt == 0 for p in pos) and not await client.open_orders(
            account_id, symbol
        )

    async def _place(
        side: Side,
        qty: Decimal,
        coid: str,
        pos_side: PosSide,
        *,
        ro: bool = False,
        attr: bool = False,
    ) -> str:
        opt: dict[str, Any] = {"reduce_only": True} if ro else {"position_side": pos_side}
        if attr:
            opt["builder"], opt["fee_rate"] = builder_address, fee_rate
        req = PlaceOrderRequest(
            symbol=symbol,
            side=side,
            type="MARKET",
            quantity=qty,
            new_order_resp_type="RESULT",
            new_client_order_id=coid,
            **opt,
        )
        return str((await client.place_order(account_id, req)).order_id)

    async def _flatten() -> None:
        for o in await client.open_orders(account_id, symbol):
            try:
                await client.cancel_order(
                    account_id, symbol, orig_client_order_id=o.client_order_id
                )
            except Exception:
                log.warning("builder-fee proof cancel failed account_id=%s", account_id)
        for p in await client.position_risk(account_id, symbol):
            if p.position_amt == 0:
                continue
            s = Side.SELL if p.position_amt > 0 else Side.BUY
            coid = f"feeproofflat-{int(time.time() * 1000)}"
            try:
                await _place(
                    s,
                    abs(p.position_amt),
                    coid,
                    p.position_side,
                    ro=p.position_side is PosSide.BOTH,
                )
            except Exception:
                log.warning("builder-fee proof flatten failed account_id=%s", account_id)

    async def _round_trip(sized: Decimal, side: PosSide, tag: str, *, attr: bool) -> list[str]:
        ids: list[str] = []
        for leg, oside in (("open", Side.BUY), ("close", Side.SELL)):
            coid = f"feeproof-{tag}-{leg}-{int(time.time() * 1000)}"
            ro = side is PosSide.BOTH and leg == "close"
            ids.append(await _place(oside, sized, coid, side, ro=ro, attr=attr))
            if leg == "open":
                for _ in range(20):
                    if any(
                        p.position_amt != 0 for p in await client.position_risk(account_id, symbol)
                    ):
                        break
                    await asyncio.sleep(0.5)
                else:
                    raise BuilderFeeProofError("attributed open order produced no position")
        return ids

    if not builder_address.startswith("0x"):
        raise BuilderFeeProofError("builder address is not configured")
    if not fee_rate.is_finite() or fee_rate <= 0:
        raise BuilderFeeProofError("builder fee rate must be a positive Decimal")
    if not await _flat():
        raise BuilderFeeProofError(
            f"{symbol} must be flat with no open orders before the measurement"
        )
    flt = (await client.exchange_info()).tradable_filters().get(symbol)
    if flt is None or flt.step_size <= 0:
        raise BuilderFeeProofError(f"no tradable filters for {symbol}")
    sized = (quantity // flt.step_size) * flt.step_size
    if sized <= 0:
        raise BuilderFeeProofError(f"quantity is below the {symbol} step size")
    side, start_ms = (PosSide.LONG if hedge else PosSide.BOTH), int(time.time() * 1000) - 60_000
    try:
        a_ids = await _round_trip(sized, side, "b", attr=True)
        await asyncio.sleep(ROUND_TRIP_PAUSE_S)
        c_ids = await _round_trip(sized, side, "c", attr=False)
    finally:
        if not await _flat():
            await _flatten()

    await asyncio.sleep(LEDGER_WAIT_S)
    end_ms = int(time.time() * 1000) + 1_000
    fills = await client.user_trades(
        account_id, symbol, start_time=start_ms, end_time=end_ms, limit=1000
    )
    flows = await client.income_history(
        account_id, start_time=start_ms, end_time=end_ms, limit=1000
    )
    attr = [f for f in fills if str(f.order_id) in set(a_ids)]
    ctrl = [f for f in fills if str(f.order_id) in set(c_ids)]
    if not attr or not ctrl:
        raise BuilderFeeProofError("the attributed or the control fills were not reported back")
    ar, cr = _uniform_rate(attr, "attributed"), _uniform_rate(ctrl, "control")
    inc: dict[str, Decimal] = {}
    for fl in flows:
        if fl.income_type == "COMMISSION" and fl.trade_id:
            inc[fl.trade_id] = inc.get(fl.trade_id, Decimal(0)) + fl.income
    for f in attr + ctrl:
        signed = inc.get(str(f.trade_id))
        if signed is None:
            raise BuilderFeeProofError(f"no COMMISSION income for trade {f.trade_id}")
        if f.commission != abs(signed):
            raise BuilderFeeProofError(
                f"fill commission {f.commission} does not match COMMISSION income {signed}"
            )
    types = tuple(sorted({fl.income_type for fl in flows}))
    delta = ar - cr
    if delta == fee_rate:
        pol: Policy = "included_in_commission"
        detail = (
            f"attributed {ar} = control {cr} + feeRate {fee_rate}; income types {', '.join(types)}"
        )
    elif delta == 0:
        pol = "unknown"
        detail = (
            f"attributed and control rates are identical ({cr}); the attributed "
            "feeRate was not charged, so no policy can be claimed"
        )
    else:
        pol = "separate"
        detail = (
            f"attributed {ar} differs from control {cr} by {delta}, which is not feeRate {fee_rate}"
        )
    return BuilderFeeProof(pol, ar, cr, fee_rate, len(attr), len(ctrl), types, detail)


def policy_stamp(proof: BuilderFeeProof, environment: str) -> str:
    """Colon-delimited stamp (policy:environment:epoch_s) for accounts.builder_fee_policy."""
    if proof.policy == "unknown":
        raise BuilderFeeProofError("an unknown policy must never be stamped")
    return f"{proof.policy}:{environment}:{int(time.time())}"
