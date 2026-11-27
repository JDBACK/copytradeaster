"""High-craft Russian formatting for trading and system notifications."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from copytradeaster.domain.models import ActionKind, ExecutionAction, PosSide, SkipReason
from copytradeaster.notifications.trade_cards import _SKIP_REASON_COPY, format_grouped_decimal


def _format_decimal(value: Any, *, max_decimals: int = 8) -> str:
    """Format finite decimal numbers cleanly with thousands separators."""
    formatted = format_grouped_decimal(value, decimal_sep=".", max_decimals=max_decimals)
    return "—" if formatted is None else formatted


def _pos_side_label(side: PosSide | str | None) -> str:
    if side is None:
        return ""
    normalized = str(side).upper()
    if normalized == "LONG":
        return "LONG"
    if normalized == "SHORT":
        return "SHORT"
    return ""


def _fmt_market_order(
    icon: str,
    verb: str,
) -> Callable[[ExecutionAction, dict[str, Any]], str]:
    def _render(action: ExecutionAction, payload: dict[str, Any]) -> str:
        pos_side = payload.get("positionSide") or action.position_side.value
        side_label = _pos_side_label(pos_side)
        side_suffix = f" ({side_label})" if side_label else ""
        qty = payload.get("quantity") or payload.get("origQty")
        qty_formatted = _format_decimal(qty)
        lines = [f"{icon} {verb} позиция {action.symbol}{side_suffix}"]
        if qty_formatted != "—":
            lines.append(f"Объём: {qty_formatted}")
        return "\n".join(lines)

    return _render


def _fmt_place_stop(action: ExecutionAction, payload: dict[str, Any]) -> str:
    stop_price = payload.get("stopPrice") or payload.get("price")
    return (
        f"🛡 Установлен защитный стоп {action.symbol}\n"
        f"Уровень стопа: {_format_decimal(stop_price)} USDT"
    )


def _fmt_place_tp(action: ExecutionAction, payload: dict[str, Any]) -> str:
    tp_price = payload.get("stopPrice") or payload.get("price")
    return (
        f"🎯 Установлен тейк-профит {action.symbol}\n"
        f"Уровень тейка: {_format_decimal(tp_price)} USDT"
    )


def _fmt_set_leverage(action: ExecutionAction, payload: dict[str, Any]) -> str:
    leverage = payload.get("leverage") or "—"
    return f"⚡️ Плечо {action.symbol} установлено: {leverage}x"


def _fmt_set_margin_type(action: ExecutionAction, payload: dict[str, Any]) -> str:
    margin_type = payload.get("marginType") or "—"
    return f"Режим маржи {action.symbol} установлен: {margin_type}"


def _fmt_adjust_margin(action: ExecutionAction, payload: dict[str, Any]) -> str:
    pos_side = payload.get("positionSide") or action.position_side.value
    side_label = _pos_side_label(pos_side)
    side_suffix = f" ({side_label})" if side_label else ""
    amount = _format_decimal(payload.get("amount"))
    sign = "+" if str(payload.get("type", "1")) == "1" else "-"
    return f"💰 Изолированная маржа {action.symbol}{side_suffix}: {sign}{amount} USDT"


def _fmt_cancel_order(action: ExecutionAction, _payload: dict[str, Any]) -> str:
    return f"🗑 Снят ордер {action.symbol}"


_ACTION_FORMATTERS: dict[ActionKind, Callable[[ExecutionAction, dict[str, Any]], str]] = {
    ActionKind.MARKET_OPEN: _fmt_market_order("🟢", "Открыта"),
    ActionKind.MARKET_CLOSE: _fmt_market_order("🔴", "Закрыта"),
    ActionKind.PLACE_STOP: _fmt_place_stop,
    ActionKind.PLACE_TP: _fmt_place_tp,
    ActionKind.SET_LEVERAGE: _fmt_set_leverage,
    ActionKind.SET_MARGIN_TYPE: _fmt_set_margin_type,
    ActionKind.ADJUST_MARGIN: _fmt_adjust_margin,
    ActionKind.CANCEL_ORDER: _fmt_cancel_order,
}

_SKIP_TEMPLATES: dict[SkipReason, str] = {
    SkipReason.NO_STOP: "⏳ Ожидание защитного стопа {symbol}{side_suffix}.",
    SkipReason.INSUFFICIENT_MARGIN: (
        "⚠️ Пропуск сделки {symbol}{side_suffix}\n"
        f"Причина: {_SKIP_REASON_COPY['INSUFFICIENT_MARGIN']} на балансе."
    ),
    SkipReason.MARGIN_TYPE_UNKNOWN: (
        f"⚠️ Пропуск сделки {{symbol}}{{side_suffix}}: {_SKIP_REASON_COPY['MARGIN_TYPE_UNKNOWN']}."
    ),
    SkipReason.MARGIN_TYPE_MISMATCH: (
        "⚠️ Пропуск увеличения {symbol}{side_suffix}: режим маржи отличается; "
        "смена возможна после закрытия позиции."
    ),
    SkipReason.BELOW_MIN_QTY: (
        "⚠️ Пропуск сделки {symbol}{side_suffix}\n"
        "Причина: объём позиции ниже минимального лимита биржи."
    ),
    SkipReason.BELOW_MIN_NOTIONAL: (
        "⚠️ Пропуск сделки {symbol}{side_suffix}\n"
        "Причина: объём позиции ниже минимального лимита биржи."
    ),
    SkipReason.ENTRY_DEVIATION: (
        "⚠️ Пропуск сделки {symbol}{side_suffix}\n"
        "Причина: цена входа слишком сильно отклонилась от мастера."
    ),
    SkipReason.PAUSED: (
        "⏸ Пропуск сделки {symbol}{side_suffix}\n"
        f"Причина: {_SKIP_REASON_COPY['PAUSED']} в настройках."
    ),
    SkipReason.DISABLED: (
        f"⏸ Пропуск сделки {{symbol}}{{side_suffix}}\nПричина: {_SKIP_REASON_COPY['DISABLED']}."
    ),
    SkipReason.OWN_PROTECTIVE_FILLED: (
        "ℹ️ Пропуск сделки {symbol}{side_suffix}\n"
        "Причина: защитный стоп в текущем эпизоде уже исполнен."
    ),
    SkipReason.STALE_MASTER: (
        f"⚠️ Пропуск сделки {{symbol}}{{side_suffix}}\nПричина: {_SKIP_REASON_COPY['STALE_MASTER']}."
    ),
    SkipReason.INTENTIONAL_FLAT: "ℹ️ Фиксация позиции {symbol}{side_suffix}.",
    SkipReason.EXTERNAL_FOLLOWER_CLOSE: (
        "ℹ️ Позиция {symbol}{side_suffix} закрыта вне копитрейдинга.\n"
        "Повторный вход в этой сделке отключён; ожидаем следующую сделку мастера."
    ),
    SkipReason.UPGRADE_FLAT_CAUSE_UNKNOWN: (
        "ℹ️ Позиция {symbol}{side_suffix} была закрыта до обновления движка.\n"
        "Причина не подтверждена; повторный вход отключён до следующей сделки мастера."
    ),
    SkipReason.LEVERAGE_NOT_READY: (
        "⏳ Пропуск сделки {symbol}{side_suffix}\n"
        "Причина: плечо для этого символа ещё не подготовлено на бирже."
    ),
}


def format_confirmed_action(
    action: ExecutionAction,
    *,
    account_id: str | None = None,
) -> str:
    """Format an executed trading command into a clean trader-facing message."""
    del account_id
    payload = action.payload or {}
    formatter = _ACTION_FORMATTERS.get(action.kind)
    if formatter is not None:
        return formatter(action, payload)
    safe_kind = str(action.kind.value if hasattr(action.kind, "value") else action.kind)
    return f"Команда {safe_kind} для {action.symbol} подтверждена."


def format_skip_reason(
    symbol: str,
    reason: SkipReason | str,
    pos_side: PosSide | str | None = None,
    *,
    account_id: str | None = None,
) -> str:
    """Format an actionable skip notice for the follower chat."""
    del account_id
    if isinstance(reason, str):
        try:
            reason_enum: SkipReason | None = SkipReason(reason)
        except ValueError:
            reason_enum = None
    else:
        reason_enum = reason

    side_label = _pos_side_label(pos_side)
    side_suffix = f" ({side_label})" if side_label else ""
    template = _SKIP_TEMPLATES.get(reason_enum) if reason_enum is not None else None
    if template is not None:
        return template.format(symbol=symbol, side_suffix=side_suffix)

    safe_reason = str(reason.value if hasattr(reason, "value") else reason)
    return f"⚠️ Пропуск {symbol}{side_suffix}: {safe_reason}."


__all__ = [
    "_ACTION_FORMATTERS",
    "_SKIP_TEMPLATES",
    "format_confirmed_action",
    "format_skip_reason",
]
