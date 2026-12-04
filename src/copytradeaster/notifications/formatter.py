"""Russian formatting for confirmed trading actions and skip notices."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from copytradeaster.domain.models import ActionKind, ExecutionAction, PosSide, SkipReason
from copytradeaster.notifications.trade_cards import _SKIP_REASON_COPY, format_grouped_decimal

_ActionFmt = Callable[[ExecutionAction, dict[str, Any]], str]


def _format_decimal(value: Any, *, max_decimals: int = 8) -> str:
    formatted = format_grouped_decimal(value, decimal_sep=".", max_decimals=max_decimals)
    return "—" if formatted is None else formatted


def _side_suffix(side: PosSide | str | None) -> str:
    norm = str(side).upper() if side is not None else ""
    return f" ({norm})" if norm in {"LONG", "SHORT"} else ""


def _fmt_market(icon: str, verb: str) -> _ActionFmt:
    def _render(action: ExecutionAction, payload: dict[str, Any]) -> str:
        side = _side_suffix(payload.get("positionSide") or action.position_side.value)
        qty = _format_decimal(payload.get("quantity") or payload.get("origQty"))
        head = f"{icon} {verb} позиция {action.symbol}{side}"
        return head if qty == "—" else f"{head}\nОбъём: {qty}"

    return _render


def _fmt_level(head: str, label: str) -> _ActionFmt:
    return lambda a, p: (
        f"{head} {a.symbol}\n{label}: {_format_decimal(p.get('stopPrice') or p.get('price'))} USDT"
    )


def _fmt_adjust_margin(action: ExecutionAction, payload: dict[str, Any]) -> str:
    side = _side_suffix(payload.get("positionSide") or action.position_side.value)
    amount = _format_decimal(payload.get("amount"))
    sign = "+" if str(payload.get("type", "1")) == "1" else "-"
    return f"💰 Изолированная маржа {action.symbol}{side}: {sign}{amount} USDT"


_ACTION_FORMATTERS: dict[ActionKind, _ActionFmt] = {
    ActionKind.MARKET_OPEN: _fmt_market("🟢", "Открыта"),
    ActionKind.MARKET_CLOSE: _fmt_market("🔴", "Закрыта"),
    ActionKind.PLACE_STOP: _fmt_level("🛡 Установлен защитный стоп", "Уровень стопа"),
    ActionKind.PLACE_TP: _fmt_level("🎯 Установлен тейк-профит", "Уровень тейка"),
    ActionKind.SET_LEVERAGE: lambda a, p: (
        f"⚡️ Плечо {a.symbol} установлено: {p.get('leverage') or '—'}x"
    ),
    ActionKind.SET_MARGIN_TYPE: lambda a, p: (
        f"Режим маржи {a.symbol} установлен: {p.get('marginType') or '—'}"
    ),
    ActionKind.ADJUST_MARGIN: _fmt_adjust_margin,
    ActionKind.CANCEL_ORDER: lambda a, _p: f"🗑 Снят ордер {a.symbol}",
}

_W = "⚠️ Пропуск сделки {symbol}{side_suffix}\nПричина: "
_P = "⏸ Пропуск сделки {symbol}{side_suffix}\nПричина: "
_MIN_LIMIT = f"{_W}объём позиции ниже минимального лимита биржи."
_S = SkipReason
_SKIP_TEMPLATES: dict[SkipReason, str] = {
    _S.NO_STOP: "⏳ Ожидание защитного стопа {symbol}{side_suffix}.",
    _S.INSUFFICIENT_MARGIN: f"{_W}{_SKIP_REASON_COPY['INSUFFICIENT_MARGIN']} на балансе.",
    _S.MARGIN_TYPE_UNKNOWN: (
        f"⚠️ Пропуск сделки {{symbol}}{{side_suffix}}: {_SKIP_REASON_COPY['MARGIN_TYPE_UNKNOWN']}."
    ),
    _S.MARGIN_TYPE_MISMATCH: (
        "⚠️ Пропуск увеличения {symbol}{side_suffix}: режим маржи отличается; "
        "смена возможна после закрытия позиции."
    ),
    _S.BELOW_MIN_QTY: _MIN_LIMIT,
    _S.BELOW_MIN_NOTIONAL: _MIN_LIMIT,
    _S.ENTRY_DEVIATION: f"{_W}цена входа слишком сильно отклонилась от мастера.",
    _S.PAUSED: f"{_P}{_SKIP_REASON_COPY['PAUSED']} в настройках.",
    _S.DISABLED: f"{_P}{_SKIP_REASON_COPY['DISABLED']}.",
    _S.OWN_PROTECTIVE_FILLED: (
        "ℹ️ Пропуск сделки {symbol}{side_suffix}\n"
        "Причина: защитный стоп в текущем эпизоде уже исполнен."
    ),
    _S.STALE_MASTER: f"{_W}{_SKIP_REASON_COPY['STALE_MASTER']}.",
    _S.INTENTIONAL_FLAT: "ℹ️ Фиксация позиции {symbol}{side_suffix}.",
    _S.EXTERNAL_FOLLOWER_CLOSE: (
        "ℹ️ Позиция {symbol}{side_suffix} закрыта вне копитрейдинга.\n"
        "Повторный вход в этой сделке отключён; ожидаем следующую сделку мастера."
    ),
    _S.UPGRADE_FLAT_CAUSE_UNKNOWN: (
        "ℹ️ Позиция {symbol}{side_suffix} была закрыта до обновления движка.\n"
        "Причина не подтверждена; повторный вход отключён до следующей сделки мастера."
    ),
    _S.LEVERAGE_NOT_READY: (
        "⏳ Пропуск сделки {symbol}{side_suffix}\n"
        "Причина: плечо для этого символа ещё не подготовлено на бирже."
    ),
}


def format_confirmed_action(action: ExecutionAction, *, account_id: str | None = None) -> str:
    """Format an executed trading command into a trader-facing message."""
    del account_id
    if (formatter := _ACTION_FORMATTERS.get(action.kind)) is not None:
        return formatter(action, action.payload or {})
    return f"Команда {getattr(action.kind, 'value', action.kind)} для {action.symbol} подтверждена."


def format_skip_reason(
    symbol: str,
    reason: SkipReason | str,
    pos_side: PosSide | str | None = None,
    *,
    account_id: str | None = None,
) -> str:
    """Format an actionable skip notice for the follower chat."""
    del account_id
    try:
        reason_enum: SkipReason | None = SkipReason(reason) if isinstance(reason, str) else reason
    except ValueError:
        reason_enum = None
    side_suffix = _side_suffix(pos_side)
    if reason_enum is not None and (tpl := _SKIP_TEMPLATES.get(reason_enum)) is not None:
        return tpl.format(symbol=symbol, side_suffix=side_suffix)
    return f"⚠️ Пропуск {symbol}{side_suffix}: {getattr(reason, 'value', reason)}."
