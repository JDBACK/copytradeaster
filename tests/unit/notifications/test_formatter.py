from __future__ import annotations

import pytest

from copytradeaster.domain.models import ActionKind, ExecutionAction, PosSide, SkipReason
from copytradeaster.notifications.formatter import format_confirmed_action, format_skip_reason


@pytest.mark.parametrize(
    ("kind", "payload", "coid", "prio", "ps", "snippets"),
    [
        pytest.param(
            ActionKind.MARKET_OPEN,
            {"symbol": "BTCUSDT", "side": "BUY", "quantity": "0.039", "positionSide": "LONG"},
            "ct-1",
            1,
            PosSide.LONG,
            ("🟢 Открыта позиция BTCUSDT (LONG)", "Объём: 0.039"),
            id="market_open",
        ),
        pytest.param(
            ActionKind.MARKET_CLOSE,
            {"symbol": "BTCUSDT", "side": "SELL", "quantity": "0.039", "positionSide": "LONG"},
            "ct-2",
            1,
            PosSide.LONG,
            ("🔴 Закрыта позиция BTCUSDT (LONG)", "Объём: 0.039"),
            id="market_close",
        ),
        pytest.param(
            ActionKind.PLACE_STOP,
            {"symbol": "BTCUSDT", "stopPrice": "78646.16", "positionSide": "LONG"},
            "ct-3",
            1,
            PosSide.LONG,
            ("🛡 Установлен защитный стоп BTCUSDT", "78 646.16 USDT"),
            id="place_stop",
        ),
        pytest.param(
            ActionKind.PLACE_TP,
            {"symbol": "BTCUSDT", "stopPrice": "79500.00", "positionSide": "LONG"},
            "ct-4",
            1,
            PosSide.LONG,
            ("🎯 Установлен тейк-профит BTCUSDT", "79 500 USDT"),
            id="place_tp",
        ),
        pytest.param(
            ActionKind.SET_LEVERAGE,
            {"symbol": "BTCUSDT", "leverage": "200"},
            None,
            0,
            PosSide.BOTH,
            ("⚡️ Плечо BTCUSDT установлено: 200x",),
            id="set_leverage",
        ),
        pytest.param(
            ActionKind.SET_MARGIN_TYPE,
            {"symbol": "BTCUSDT", "marginType": "ISOLATED"},
            None,
            0,
            PosSide.BOTH,
            ("ISOLATED",),
            id="margin_mode",
        ),
        pytest.param(
            ActionKind.CANCEL_ORDER,
            {"symbol": "BTCUSDT", "origClientOrderId": "ct-old"},
            None,
            1,
            PosSide.BOTH,
            ("🗑 Снят ордер BTCUSDT",),
            id="cancel_order",
        ),
    ],
)
def test_format_confirmed_action(
    kind: ActionKind,
    payload: dict[str, str],
    coid: str | None,
    prio: int,
    ps: PosSide,
    snippets: tuple[str, ...],
) -> None:
    text = format_confirmed_action(
        ExecutionAction(kind, "BTCUSDT", payload, coid, None, prio, position_side=ps)
    )
    for s in snippets:
        assert s in text


def test_format_skips() -> None:
    assert (
        format_skip_reason("BTCUSDT", SkipReason.NO_STOP, PosSide.LONG)
        == "⏳ Ожидание защитного стопа BTCUSDT (LONG)."
    )
    for reason, expected in (
        (SkipReason.INSUFFICIENT_MARGIN, "недостаточно свободной маржи"),
        (SkipReason.ENTRY_DEVIATION, "отклонилась от мастера"),
        (SkipReason.PAUSED, "приостановлено"),
        (SkipReason.MARGIN_TYPE_UNKNOWN, "режим маржи мастера"),
        (SkipReason.MARGIN_TYPE_MISMATCH, "режим маржи отличается"),
    ):
        assert expected in format_skip_reason("BTCUSDT", reason, PosSide.LONG)
    ext = format_skip_reason("BTCUSDT", SkipReason.EXTERNAL_FOLLOWER_CLOSE, PosSide.LONG)
    assert "закрыта вне копитрейдинга" in ext and "следующую сделку мастера" in ext
    leg = format_skip_reason("BTCUSDT", SkipReason.UPGRADE_FLAT_CAUSE_UNKNOWN, PosSide.LONG)
    assert "причина не подтверждена" in leg.lower() and "следующей сделки мастера" in leg
