"""Shared user-event presenter: one meaning for push, menu and Mini App.

Pure rendering over immutable :class:`StoredEvent` facts. The backend
counts and proves; this module only turns proven facts into Russian
plain-text lines following the §7 examples. No emoji, no BUY/SELL-derived
result signs, no invented units or links: a missing fact omits its line.
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal, InvalidOperation
from typing import Any

from copytradeaster.storage.events import UserEvent

_OPEN_TRADE_ACTION = "open_trade"
_SKIP_FLAT_REASON = "INTENTIONAL_FLAT"

_RESULT_LINE_PREFIXES: tuple[str, ...] = (
    "PnL до комиссий",
    "Итог сделки",
    "Итог уточняется",
    "Результат уточняется",
)

# Engine skip codes turn into plain copy here: the feed is read by the owner, and
# a raw enum (``STALE_MASTER``) means nothing outside the code.  ``INTENTIONAL_FLAT``
# is deliberately absent - a dust flat inside an open episode is not a skip.
_SKIP_REASON_COPY: dict[str, str] = {
    "NO_STOP": "защитный стоп ещё не рассчитан",
    "BELOW_MIN_QTY": "объём меньше минимального лота биржи",
    "BELOW_MIN_NOTIONAL": "объём меньше минимальной суммы ордера",
    "INSUFFICIENT_MARGIN": "недостаточно свободной маржи",
    "ENTRY_DEVIATION": "цена входа слишком далеко ушла от мастера",
    "DISABLED": "аккаунт отключён",
    "PAUSED": "копирование приостановлено",
    "STALE_MASTER": "сигнал мастера устарел",
    "OWN_PROTECTIVE_FILLED": "защитный стоп в этой сделке уже исполнен",
    "EXTERNAL_FOLLOWER_CLOSE": (
        "позиция закрыта вне копитрейдинга; повторный вход отключён до следующей сделки мастера"
    ),
    "UPGRADE_FLAT_CAUSE_UNKNOWN": (
        "причина закрытия до обновления не подтверждена; повторный вход отключён"
    ),
    "LEVERAGE_NOT_READY": "плечо для символа ещё не подготовлено",
    "MARGIN_TYPE_UNKNOWN": "режим маржи мастера не подтверждён",
    "MARGIN_TYPE_MISMATCH": "режим маржи отличается; увеличение позиции остановлено",
}


def format_grouped_decimal(
    value: Any,
    *,
    decimal_sep: str = ",",
    max_decimals: int | None = None,
) -> str | None:
    """Format finite Decimals with space thousands separators; None on missing/non-finite."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        dec = Decimal(text)
    except (InvalidOperation, ValueError):
        return text
    if not dec.is_finite():
        return None
    if dec == dec.to_integral_value():
        grouped = f"{int(dec):,}".replace(",", " ")
    elif max_decimals is not None:
        grouped = f"{dec:,.{max_decimals}f}".replace(",", " ")
        if "." in grouped:
            grouped = grouped.rstrip("0").rstrip(".")
    else:
        raw = format(dec, "f")
        head, _, tail = raw.partition(".")
        sign = "-" if dec < 0 else ""
        grouped = sign + f"{abs(int(head)):,}".replace(",", " ") + "." + tail
        grouped = grouped.rstrip("0").rstrip(".")
    return grouped.replace(".", decimal_sep)


def _num(value: Any) -> str | None:
    """Canonical Russian fact string with thousands grouping; None stays missing."""
    return format_grouped_decimal(value, decimal_sep=",")


def _side_suffix(facts: dict[str, Any]) -> str:
    side = str(facts.get("side") or "").upper()
    if side in ("LONG", "SHORT"):
        return f" · {side}"
    return ""


def _paren_side(facts: dict[str, Any]) -> str:
    """`` (LONG)`` for skip facts, which carry the side as ``pos_side``."""
    side = str(facts.get("side") or facts.get("pos_side") or "").upper()
    return f" ({side})" if side in ("LONG", "SHORT") else ""


def _with_asset(qty: str | None, asset: str | None) -> str | None:
    if qty is None:
        return None
    return f"{qty} {asset}" if asset else qty


def _duration(duration_ms: Any) -> str | None:
    try:
        total_seconds = int(duration_ms) // 1000
    except (TypeError, ValueError):
        return None
    if total_seconds < 0:
        return None
    days, rest = divmod(total_seconds, 86_400)
    hours, rest = divmod(rest, 3_600)
    minutes, _ = divmod(rest, 60)
    if days:
        return f"{days} дн {hours} ч"
    if hours:
        return f"{hours} ч {minutes} мин"
    if minutes:
        return f"{minutes} мин"
    return f"{total_seconds} с"


def _slot_word(slot: Any) -> str:
    return "Тейк-профит" if str(slot) == "take_profit" else "Стоп"


def _percent(value: Any) -> str | None:
    """Fraction fact (0.02) becomes a Russian percent (2,0%)."""
    if value is None:
        return None
    try:
        dec = Decimal(str(value)) * 100
    except (InvalidOperation, ValueError):
        return str(value)
    if not dec.is_finite():
        return None
    text = format(dec, "f")
    if "." in text:
        text = text.rstrip("0")
        if text.endswith("."):
            text += "0"
    else:
        text += ".0"
    return text.replace(".", ",") + "%"


def _symbol(facts: dict[str, Any]) -> str:
    return str(facts.get("symbol") or "—")


def _fmt_opened(facts: dict[str, Any], quantity_asset: str | None, _money: Any | None) -> str:
    lines = [f"Открыта {_symbol(facts)}{_side_suffix(facts)}"]
    qty = _with_asset(_num(facts.get("entry_qty")), quantity_asset)
    if qty is not None:
        lines.append(f"Объём: {qty}")
    price = _num(facts.get("entry_price"))
    if price is not None:
        lines.append(f"Средняя цена исполнения: {price}")
    return "\n".join(lines)


def _fmt_increased(facts: dict[str, Any], quantity_asset: str | None, _money: Any | None) -> str:
    lines = [f"Увеличена {_symbol(facts)}{_side_suffix(facts)}"]
    qty = _with_asset(_num(facts.get("added_qty")), quantity_asset)
    price = _num(facts.get("price"))
    if qty is not None and price is not None:
        lines.append(f"Добавлено: {qty} по {price}")
    elif qty is not None:
        lines.append(f"Добавлено: {qty}")
    remaining = _with_asset(_num(facts.get("remaining_qty")), quantity_asset)
    if remaining is not None:
        lines.append(f"Осталось: {remaining}")
    return "\n".join(lines)


def _fmt_reduced(facts: dict[str, Any], quantity_asset: str | None, _money: Any | None) -> str:
    lines = [f"Сокращена {_symbol(facts)}{_side_suffix(facts)}"]
    qty = _with_asset(_num(facts.get("closed_qty")), quantity_asset)
    price = _num(facts.get("close_price"))
    if qty is not None and price is not None:
        lines.append(f"Закрыто: {qty} по {price}")
    elif qty is not None:
        lines.append(f"Закрыто: {qty}")
    remaining = _with_asset(_num(facts.get("remaining_qty")), quantity_asset)
    if remaining is not None:
        lines.append(f"Осталось: {remaining}")
    gross = _num(facts.get("realized_gross"))
    if gross is not None:
        lines.append(f"PnL закрытой части: {gross} USDT до комиссий")
    return "\n".join(lines)


def _closed_result_line(facts: dict[str, Any], money: Any | None) -> str:
    if money is not None and getattr(money, "result_state", None) == "net_complete":
        net = _num(getattr(money, "net", None))
        if net is not None:
            return f"Итог сделки: {net} USDT"
    elif money is not None:
        issues = tuple(getattr(money, "issues", ()) or ())
        if "non_usdt_cost" not in issues:
            return "Итог уточняется: начисления ещё сверяются"
    raw_gross = facts.get("realized_gross")
    if raw_gross is None and money is not None:
        raw_gross = getattr(money, "gross", None)
    gross = _num(raw_gross)
    if gross is not None:
        return f"PnL до комиссий: {gross} USDT"
    return "Результат уточняется"


def _fmt_closed(facts: dict[str, Any], _quantity_asset: str | None, money: Any | None) -> str:
    lines = [f"Закрыта {_symbol(facts)}{_side_suffix(facts)}"]
    entry = _num(facts.get("entry_price"))
    if entry is not None:
        lines.append(f"Средний вход: {entry}")
    exit_price = _num(facts.get("exit_price"))
    if exit_price is not None:
        lines.append(f"Средний выход: {exit_price}")
    lines.append(_closed_result_line(facts, money))
    duration = _duration(facts.get("duration_ms"))
    if duration is not None:
        lines.append(f"В позиции: {duration}")
    return "\n".join(lines)


def _fmt_protection_set(facts: dict[str, Any], _asset: str | None, _money: Any | None) -> str:
    slot = _slot_word(facts.get("slot"))
    price = _num(facts.get("new_price"))
    suffix = f": {price}" if price is not None else ""
    return f"{slot} {_symbol(facts)} установлен{suffix}"


def _fmt_protection_changed(facts: dict[str, Any], _asset: str | None, _money: Any | None) -> str:
    slot = _slot_word(facts.get("slot"))
    old = _num(facts.get("old_price"))
    new = _num(facts.get("new_price"))
    if old is not None and new is not None:
        return f"{slot} {_symbol(facts)} изменён: {old} → {new}"
    if new is not None:
        return f"{slot} {_symbol(facts)} изменён: {new}"
    return f"{slot} {_symbol(facts)} изменён"


def _fmt_protection_unconfirmed(
    facts: dict[str, Any], _asset: str | None, _money: Any | None
) -> str:
    return f"{_slot_word(facts.get('slot'))} {_symbol(facts)} не подтверждён"


def _fmt_risk_changed(facts: dict[str, Any], _asset: str | None, _money: Any | None) -> str:
    new = _percent(facts.get("risk_percent"))
    old = _percent(facts.get("previous_percent"))
    if new is not None and old is not None:
        return f"Риск на сделку изменён: {old} → {new}"
    if new is not None:
        return f"Риск на сделку: {new}"
    return "Риск на сделку изменён"


def _fmt_entry_skipped(facts: dict[str, Any], _asset: str | None, _money: Any | None) -> str:
    reason = str(facts.get("reason") or "").strip()
    if reason == _SKIP_FLAT_REASON:
        return f"Фиксация позиции {_symbol(facts)}{_paren_side(facts)}"
    lines = [f"Вход {_symbol(facts)}{_paren_side(facts)} пропущен"]
    reason_copy = _SKIP_REASON_COPY.get(reason)
    if reason_copy is not None:
        lines.append(f"Причина: {reason_copy}")
    return "\n".join(lines)


def _static_formatter(text: str) -> Callable[[dict[str, Any], str | None, Any | None], str]:
    def _render(_facts: dict[str, Any], _asset: str | None, _money: Any | None) -> str:
        return text

    return _render


_EVENT_FORMATTERS: dict[str, Callable[[dict[str, Any], str | None, Any | None], str]] = {
    "POSITION_OPENED": _fmt_opened,
    "POSITION_INCREASED": _fmt_increased,
    "POSITION_REDUCED": _fmt_reduced,
    "POSITION_CLOSED": _fmt_closed,
    "PROTECTION_SET": _fmt_protection_set,
    "PROTECTION_CHANGED": _fmt_protection_changed,
    "PROTECTION_UNCONFIRMED": _fmt_protection_unconfirmed,
    "RISK_CHANGED": _fmt_risk_changed,
    "COPY_PAUSED": _static_formatter(
        "Копирование приостановлено. Открытые позиции и защита продолжают работать."
    ),
    "COPY_RESUMED": _static_formatter("Копирование возобновлено."),
    "CONNECTIVITY_LOST": _static_formatter("Связь с биржей потеряна. Проверяем состояние позиций."),
    "CONNECTIVITY_RESTORED": _static_formatter("Связь с биржей восстановлена."),
    "HISTORY_CORRECTED": _static_formatter(
        "История сделки уточнена. Откройте детали для актуального результата."
    ),
    "ENTRY_SKIPPED": _fmt_entry_skipped,
}


def format_user_event(
    event: UserEvent,
    *,
    quantity_asset: str | None = None,
    money: Any | None = None,
) -> str:
    """Render one stored user event as Russian plain text."""
    formatter = _EVENT_FORMATTERS.get(event.kind)
    if formatter is None:
        raise ValueError(f"unsupported user event kind: {event.kind!r}")
    facts = dict(event.facts)
    asset = quantity_asset or facts.get("quantity_asset")
    return formatter(facts, asset, money)


def rewrite_closed_card_with_net(stored_text: str, money: Any) -> str | None:
    """Replace any pending/gross/prior result line with one formatted net-PnL line.

    Strips all four result-line prefixes (``PnL до комиссий``, ``Итог сделки``,
    ``Итог уточняется``, ``Результат уточняется``), formats ``money.net`` via
    :func:`_num`, and preserves card ordering by inserting the net result line
    immediately before ``В позиции:`` when present. Returns ``None`` when
    ``money`` is not proven ``net_complete`` or ``stored_text`` has no body.
    """
    if money is None or getattr(money, "result_state", None) != "net_complete":
        return None
    net = _num(getattr(money, "net", None))
    if net is None:
        return None
    kept = [line for line in stored_text.splitlines() if not line.startswith(_RESULT_LINE_PREFIXES)]
    if not kept:
        return None
    net_line = f"Итог сделки: {net} USDT"
    insert_at = next(
        (idx for idx, line in enumerate(kept) if line.startswith("В позиции:")),
        len(kept),
    )
    kept.insert(insert_at, net_line)
    return "\n".join(kept)


def event_notification_action(kind: str) -> str | None:
    """Typed keyboard action for an event kind; trade opens link the trade."""
    if kind in ("POSITION_OPENED", "POSITION_INCREASED", "POSITION_REDUCED", "POSITION_CLOSED"):
        return _OPEN_TRADE_ACTION
    return None


_REENTRY_CAUSE_COPY: dict[str, str] = {
    "SL": "сработал стоп-лосс (SL)",
    "TP": "сработал тейк-профит (TP)",
    "LIQUIDATION": "ликвидация / ADL на бирже",
}


def format_reentry_prompt(
    *,
    symbol: str,
    pos_side: str | None = None,
    cause: str,
    leader_entry: Any | None = None,
    leader_sl: Any | None = None,
    leader_tp: Any | None = None,
    deposit_share: Any | None = None,
    sl_valid: bool = True,
) -> str:
    """Render an operator Re-Entry Prompt card in Russian plain text."""
    side = str(pos_side or "").strip().upper()
    side_suffix = f" · {side}" if side in ("LONG", "SHORT") else ""
    cause_key = str(cause or "").strip().upper()
    cause_label = _REENTRY_CAUSE_COPY.get(cause_key, "защитное закрытие на бирже")
    lines = [
        f"Запрос перезахода · {symbol}{side_suffix}",
        f"Причина закрытия: {cause_label}",
        "Позиция лидера всё ещё открыта. Автоперезаход отключён.",
    ]
    entry_text = _num(leader_entry)
    if entry_text is not None:
        lines.append(f"Вход лидера: {entry_text}")
    sl_text = _num(leader_sl)
    if sl_text is not None:
        lines.append(f"SL лидера: {sl_text}")
    tp_text = _num(leader_tp)
    if tp_text is not None:
        lines.append(f"TP лидера: {tp_text}")
    share_text = _percent(deposit_share)
    if share_text is not None:
        lines.append(f"Доля депозита: {share_text}")
    if not sl_valid:
        lines.append("⚠️ Внимание: текущий SL лидера уже пробит рыночной ценой.")
    lines.append("Перезайти обратно в текущую сделку лидера?")
    return "\n".join(lines)


def format_reentry_decision(
    *,
    decision: str,
    symbol: str,
    pos_side: str | None = None,
) -> str:
    """Render post-decision edit text after operator clicks confirm or skip."""
    side = str(pos_side or "").strip().upper()
    side_suffix = f" · {side}" if side in ("LONG", "SHORT") else ""
    if decision == "confirmed":
        return (
            f"🔄 Перезаход подтверждён: {symbol}{side_suffix}.\n"
            "Запущена немедленная синхронизация с позицией лидера."
        )
    return (
        f"⏭ Перезаход пропущен: {symbol}{side_suffix}.\n"
        "Повторный вход в текущем эпизоде остаётся отключён."
    )


__all__ = [
    "_EVENT_FORMATTERS",
    "_REENTRY_CAUSE_COPY",
    "_RESULT_LINE_PREFIXES",
    "_SKIP_REASON_COPY",
    "_num",
    "event_notification_action",
    "format_grouped_decimal",
    "format_reentry_decision",
    "format_reentry_prompt",
    "format_user_event",
    "rewrite_closed_card_with_net",
]
