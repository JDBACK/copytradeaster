"""Shared user-event presenter for Telegram pushes, menu, and Mini App."""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal, InvalidOperation
from typing import Any

from copytradeaster.storage.events import UserEvent

_OPEN_TRADE_ACTION = "open_trade"
_SKIP_FLAT_REASON = "INTENTIONAL_FLAT"
_OPEN_TRADE_KINDS = frozenset(
    {"POSITION_OPENED", "POSITION_INCREASED", "POSITION_REDUCED", "POSITION_CLOSED"}
)
_RESULT_LINE_PREFIXES = (
    "PnL до комиссий",
    "Итог сделки",
    "Итог уточняется",
    "Результат уточняется",
)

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
_STATIC_COPY: dict[str, str] = {
    "COPY_PAUSED": "Копирование приостановлено. Открытые позиции и защита продолжают работать.",
    "COPY_RESUMED": "Копирование возобновлено.",
    "CONNECTIVITY_LOST": "Связь с биржей потеряна. Проверяем состояние позиций.",
    "CONNECTIVITY_RESTORED": "Связь с биржей восстановлена.",
    "HISTORY_CORRECTED": "История сделки уточнена. Откройте детали для актуального результата.",
}


def format_grouped_decimal(
    value: Any, *, decimal_sep: str = ",", max_decimals: int | None = None
) -> str | None:
    """Format finite Decimals with space thousands separators; None on missing/non-finite."""
    if value is None or not (text := str(value).strip()):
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
        g = f"{dec:,.{max_decimals}f}".replace(",", " ")
        grouped = g.rstrip("0").rstrip(".") if "." in g else g
    else:
        head, _, tail = format(dec, "f").partition(".")
        sign = "-" if dec < 0 else ""
        grouped = f"{sign}{abs(int(head)):,}.{tail}".replace(",", " ").rstrip("0").rstrip(".")
    return grouped.replace(".", decimal_sep)


def _num(value: Any) -> str | None:
    return format_grouped_decimal(value, decimal_sep=",")


def _head(prefix: str, f: dict[str, Any], *, paren: bool = False) -> str:
    sym = str(f.get("symbol") or "—")
    side = str(f.get("side") or (f.get("pos_side") if paren else None) or "").upper()
    sfx = (f" ({side})" if paren else f" · {side}") if side in ("LONG", "SHORT") else ""
    return f"{prefix} {sym}{sfx}"


def _qty(f: dict[str, Any], key: str, asset: str | None) -> str | None:
    return None if (v := _num(f.get(key))) is None else (f"{v} {asset}" if asset else v)


def _duration(ms: Any) -> str | None:
    try:
        secs = int(ms) // 1000
    except (TypeError, ValueError):
        return None
    if secs < 0:
        return None
    d, r = divmod(secs, 86_400)
    h, r = divmod(r, 3_600)
    m = r // 60
    return f"{d} дн {h} ч" if d else f"{h} ч {m} мин" if h else f"{m} мин" if m else f"{secs} с"


def _percent(value: Any) -> str | None:
    if value is None:
        return None
    try:
        dec = Decimal(str(value)) * 100
    except (InvalidOperation, ValueError):
        return str(value)
    if not dec.is_finite():
        return None
    raw = format(dec, "f")
    s = raw.rstrip("0") if "." in raw else f"{raw}."
    return (f"{s}0" if s.endswith(".") else s).replace(".", ",") + "%"


def _fmt_opened(f: dict[str, Any], asset: str | None, _m: Any | None) -> str:
    q, p = _qty(f, "entry_qty", asset), _num(f.get("entry_price"))
    out = [_head("Открыта", f)]
    out += [f"Объём: {q}"] if q is not None else []
    out += [f"Средняя цена исполнения: {p}"] if p is not None else []
    return "\n".join(out)


def _fmt_delta(
    title: str, verb: str, qk: str, pk: str, *, gross: bool = False
) -> Callable[[dict[str, Any], str | None, Any | None], str]:
    def _render(f: dict[str, Any], asset: str | None, _m: Any | None) -> str:
        out = [_head(title, f)]
        if (q := _qty(f, qk, asset)) is not None:
            p = _num(f.get(pk))
            out.append(f"{verb}: {q} по {p}" if p is not None else f"{verb}: {q}")
        if (rem := _qty(f, "remaining_qty", asset)) is not None:
            out.append(f"Осталось: {rem}")
        if gross and (g := _num(f.get("realized_gross"))) is not None:
            out.append(f"PnL закрытой части: {g} USDT до комиссий")
        return "\n".join(out)

    return _render


def _fmt_closed(f: dict[str, Any], _a: str | None, money: Any | None) -> str:
    res: str | None = None
    if money is not None and getattr(money, "result_state", None) == "net_complete":
        if (net := _num(getattr(money, "net", None))) is not None:
            res = f"Итог сделки: {net} USDT"
    elif money is not None and "non_usdt_cost" not in tuple(getattr(money, "issues", ()) or ()):
        res = "Итог уточняется: начисления ещё сверяются"
    if res is None:
        raw = f.get("realized_gross")
        raw = getattr(money, "gross", None) if raw is None and money is not None else raw
        res = (
            f"PnL до комиссий: {g} USDT" if (g := _num(raw)) is not None else "Результат уточняется"
        )
    out = [_head("Закрыта", f)]
    if (en := _num(f.get("entry_price"))) is not None:
        out.append(f"Средний вход: {en}")
    if (ex := _num(f.get("exit_price"))) is not None:
        out.append(f"Средний выход: {ex}")
    out.append(res)
    if (dur := _duration(f.get("duration_ms"))) is not None:
        out.append(f"В позиции: {dur}")
    return "\n".join(out)


def _fmt_protection(kind: str) -> Callable[[dict[str, Any], str | None, Any | None], str]:
    def _render(f: dict[str, Any], _a: str | None, _m: Any | None) -> str:
        slot = "Тейк-профит" if str(f.get("slot")) == "take_profit" else "Стоп"
        sym = f.get("symbol") or "—"
        if kind == "unconfirmed":
            return f"{slot} {sym} не подтверждён"
        new = _num(f.get("new_price"))
        if kind == "set":
            return f"{slot} {sym} установлен" if new is None else f"{slot} {sym} установлен: {new}"
        old = _num(f.get("old_price"))
        if old is not None and new is not None:
            return f"{slot} {sym} изменён: {old} → {new}"
        return f"{slot} {sym} изменён: {new}" if new is not None else f"{slot} {sym} изменён"

    return _render


def _fmt_risk_changed(f: dict[str, Any], _a: str | None, _m: Any | None) -> str:
    new, old = _percent(f.get("risk_percent")), _percent(f.get("previous_percent"))
    if new is not None and old is not None:
        return f"Риск на сделку изменён: {old} → {new}"
    return f"Риск на сделку: {new}" if new is not None else "Риск на сделку изменён"


def _fmt_entry_skipped(f: dict[str, Any], _a: str | None, _m: Any | None) -> str:
    reason = str(f.get("reason") or "").strip()
    if reason == _SKIP_FLAT_REASON:
        return _head("Фиксация позиции", f, paren=True)
    head = f"{_head('Вход', f, paren=True)} пропущен"
    return f"{head}\nПричина: {copy}" if (copy := _SKIP_REASON_COPY.get(reason)) else head


_EVENT_FORMATTERS: dict[str, Callable[[dict[str, Any], str | None, Any | None], str]] = {
    "POSITION_OPENED": _fmt_opened,
    "POSITION_INCREASED": _fmt_delta("Увеличена", "Добавлено", "added_qty", "price"),
    "POSITION_REDUCED": _fmt_delta("Сокращена", "Закрыто", "closed_qty", "close_price", gross=True),
    "POSITION_CLOSED": _fmt_closed,
    "PROTECTION_SET": _fmt_protection("set"),
    "PROTECTION_CHANGED": _fmt_protection("changed"),
    "PROTECTION_UNCONFIRMED": _fmt_protection("unconfirmed"),
    "RISK_CHANGED": _fmt_risk_changed,
    "ENTRY_SKIPPED": _fmt_entry_skipped,
    **{k: (lambda _f, _a, _m, _t=v: _t) for k, v in _STATIC_COPY.items()},
}


def format_user_event(
    event: UserEvent, *, quantity_asset: str | None = None, money: Any | None = None
) -> str:
    """Render one stored user event as Russian plain text."""
    if (formatter := _EVENT_FORMATTERS.get(event.kind)) is None:
        raise ValueError(f"unsupported user event kind: {event.kind!r}")
    facts = dict(event.facts)
    return formatter(facts, quantity_asset or facts.get("quantity_asset"), money)


def rewrite_closed_card_with_net(stored_text: str, money: Any) -> str | None:
    """Replace any pending/gross/prior result line with one formatted net-PnL line."""
    if money is None or getattr(money, "result_state", None) != "net_complete":
        return None
    if (net := _num(getattr(money, "net", None))) is None:
        return None
    kept = [ln for ln in stored_text.splitlines() if not ln.startswith(_RESULT_LINE_PREFIXES)]
    if not kept:
        return None
    idx = next((i for i, ln in enumerate(kept) if ln.startswith("В позиции:")), len(kept))
    kept.insert(idx, f"Итог сделки: {net} USDT")
    return "\n".join(kept)


def event_notification_action(kind: str) -> str | None:
    """Return typed keyboard action for episode events."""
    return _OPEN_TRADE_ACTION if kind in _OPEN_TRADE_KINDS else None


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
    side_sfx = f" · {side}" if side in ("LONG", "SHORT") else ""
    cause_label = _REENTRY_CAUSE_COPY.get(
        str(cause or "").strip().upper(), "защитное закрытие на бирже"
    )
    lines = [
        f"Запрос перезахода · {symbol}{side_sfx}",
        f"Причина закрытия: {cause_label}",
        "Позиция лидера всё ещё открыта. Автоперезаход отключён.",
    ]
    for label, text in (
        ("Вход лидера", _num(leader_entry)),
        ("SL лидера", _num(leader_sl)),
        ("TP лидера", _num(leader_tp)),
        ("Доля депозита", _percent(deposit_share)),
    ):
        if text is not None:
            lines.append(f"{label}: {text}")
    if not sl_valid:
        lines.append("⚠️ Внимание: текущий SL лидера уже пробит рыночной ценой.")
    lines.append("Перезайти обратно в текущую сделку лидера?")
    return "\n".join(lines)


def format_reentry_decision(
    *, decision: str, symbol: str, pos_side: str | None = None
) -> str:
    """Render post-decision edit text after operator clicks confirm or skip."""
    side = str(pos_side or "").strip().upper()
    side_sfx = f" · {side}" if side in ("LONG", "SHORT") else ""
    if decision == "confirmed":
        return (
            f"🔄 Перезаход подтверждён: {symbol}{side_sfx}.\n"
            "Запущена немедленная синхронизация с позицией лидера."
        )
    return (
        f"⏭ Перезаход пропущен: {symbol}{side_sfx}.\n"
        "Повторный вход в текущем эпизоде остаётся отключён."
    )
