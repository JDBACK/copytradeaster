"""Shared fixtures and payload builders for Pentagon Signal Bridge and Boost Mode unit tests."""

from __future__ import annotations

from copytradeaster.bridge.protocol import BridgeHeartbeatPayload, BridgeMasterStatePayload
from copytradeaster.domain.models import ActionKind, PositionKey, SkipReason
from copytradeaster.trading.target_builder import SkipRecord


class StubLeverage:
    def __init__(self, vmax: int = 100) -> None:
        self._vmax = vmax

    async def ensure_symbol_max_leverage(self, symbol: str, *, notional=None) -> int:
        del symbol, notional
        return self._vmax

    def is_ready(self, account_id: str, symbol: str) -> bool:
        del account_id, symbol
        return True

    def confirmed(self, account_id: str, symbol: str) -> int:
        del account_id, symbol
        return self._vmax

    def request_prepare(self, account_id: str, symbol: str) -> None:
        del account_id, symbol


def coid_factory(kind: ActionKind, sym: str, seq: int) -> str:
    return f"ct-{sym}-{kind.value[:6]}-{seq}"


async def make_skip_rec(key: PositionKey, reason: SkipReason) -> SkipRecord:
    return SkipRecord(key.symbol, reason, key.pos_side)


async def noop_async_none(*_args, **_kwargs):
    return None


async def noop_async_false(*_args, **_kwargs) -> bool:
    return False


def bridge_pos(
    symbol: str = "BTCUSDT",
    *,
    pos_side: str = "LONG",
    qty: str = "0.100",
    entry: str = "60000",
    mark: str = "60100",
    leverage: int = 50,
    margin: str = "120",
    share: str = "0.12",
    sl: str | None = "59000",
    tp: str | None = "63000",
) -> dict:
    return {
        "symbol": symbol,
        "pos_side": pos_side,
        "margin_type": "ISOLATED",
        "leverage": leverage,
        "qty": qty,
        "entry_price": entry,
        "mark_price": mark,
        "margin_usdt": margin,
        "deposit_share": share,
        "sl_price": sl,
        "tp_price": tp,
    }


def bridge_frame(
    seq: int,
    positions: list[dict],
    *,
    epoch: str = "ep-1",
    live: bool = True,
    is_scrolled: bool = False,
    events: list[dict] | None = None,
    assets_value_usdt: str = "1000",
    ts: int = 1_796_300_000_000,
) -> BridgeMasterStatePayload:
    return BridgeMasterStatePayload.model_validate(
        {
            "schema_version": 1,
            "source": "pentagonstream",
            "epoch": epoch,
            "seq": seq,
            "sent_at_ms": ts + seq * 1000,
            "captured_at_ms": ts + seq * 1000,
            "stream_is_live": live,
            "is_scrolled": is_scrolled,
            "assets_value_usdt": assets_value_usdt,
            "positions": positions,
            "events": events or [],
        }
    )


def bridge_hb(
    seq: int,
    *,
    epoch: str = "ep-1",
    live: bool = True,
    active_positions: int = 1,
    ts: int = 1_796_300_000_000,
) -> BridgeHeartbeatPayload:
    return BridgeHeartbeatPayload.model_validate(
        {
            "schema_version": 1,
            "source": "pentagonstream",
            "epoch": epoch,
            "seq": seq,
            "sent_at_ms": ts + seq * 1000,
            "stream_is_live": live,
            "active_positions": active_positions,
        }
    )
