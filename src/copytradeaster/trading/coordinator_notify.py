"""Coordinator notification emission, deduplication, skip reporting, and failure tracking."""

from __future__ import annotations

import hashlib
import inspect
import json
from collections.abc import Awaitable, Callable, Mapping
from typing import TYPE_CHECKING, Any

from copytradeaster.domain.models import PositionKey, SkipReason
from copytradeaster.logging_utils import error_category, get_logger, safe_fragment
from copytradeaster.master.projector import MasterState
from copytradeaster.notifications.formatter import format_skip_reason
from copytradeaster.notifications.models import NotificationEvent, NotificationSeverity
from copytradeaster.trading.target_builder import SkipRecord

if TYPE_CHECKING:
    from copytradeaster.trading.coordinator import Coordinator, FollowerRuntime

log = get_logger(__name__)
NOTIFICATION_KEY_CACHE_MAX = 4096
_SILENT = frozenset(
    {SkipReason.PAUSED, SkipReason.INTENTIONAL_FLAT, SkipReason.OWN_PROTECTIVE_FILLED}
)
_POS = (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)


def callback_accepts_event(callback: Callable[..., Awaitable[None]] | None) -> bool:
    if callback is None or hasattr(callback, "emit"):
        return callback is not None
    try:
        params = list(inspect.signature(callback).parameters.values())
    except (TypeError, ValueError):
        return False
    if any(p.kind is inspect.Parameter.VAR_POSITIONAL for p in params):
        return True
    pos = [p for p in params if p.kind in _POS]
    return bool(pos) and (
        pos[0].name in {"event", "notification", "notification_event"}
        or pos[0].annotation is NotificationEvent
        or str(pos[0].annotation).endswith("NotificationEvent")
    )


async def emit_notification(
    coord: Coordinator,
    text: str,
    *,
    event_key: str | None = None,
    account_id: str | None = None,
    kind: str = "engine.info",
    severity: NotificationSeverity = NotificationSeverity.INFO,
    trade_ref: str | None = None,
    action: str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> None:
    key = event_key or f"{kind}:{safe_fragment(account_id)}"
    if key in coord._notification_keys_seen:
        return
    ev = NotificationEvent(
        key,
        kind,
        severity,
        text,
        account_id=account_id,
        trade_ref=trade_ref,
        action=action,
        metadata=metadata,
    )
    if coord._notifier is None and coord._on_notify is None:
        return
    try:
        if coord._notifier is not None:
            await coord._notifier.emit(ev)
        else:
            assert coord._on_notify is not None
            await coord._on_notify(ev if coord._on_notify_accepts_event else text)
    except Exception:
        log.exception("notification dispatch failed (event_key=%s kind=%s)", key, kind)
        return
    coord._notification_keys_seen.add(key)
    coord._notification_key_order.append(key)
    while len(coord._notification_key_order) > NOTIFICATION_KEY_CACHE_MAX:
        coord._notification_keys_seen.discard(coord._notification_key_order.popleft())


def skip_episode_token(skip: SkipRecord, master: MasterState) -> str:
    if skip.trade_id is not None:
        return f"trade-{skip.trade_id}"
    pos = master.positions.get(PositionKey(skip.symbol, skip.pos_side))
    mat = {
        "symbol": skip.symbol,
        "pos_side": skip.pos_side.value,
        "qty": str(pos.qty) if pos else None,
        "entry": str(pos.entry_price) if pos else None,
        "stop": str(pos.stop.stop_price) if pos and pos.stop else None,
        "tp": str(pos.take_profit.stop_price) if pos and pos.take_profit else None,
    }
    raw = json.dumps(mat, sort_keys=True, separators=(",", ":")).encode()
    return f"state-{hashlib.sha256(raw).hexdigest()[:16]}"


async def emit_skips(
    coord: Coordinator, account_id: str, skips: list[SkipRecord], master: MasterState
) -> None:
    sa = safe_fragment(account_id)
    for sk in skips:
        if sk.reason in _SILENT:
            continue
        ss, sr = safe_fragment(sk.symbol), safe_fragment(sk.reason.value)
        ep = skip_episode_token(sk, master)
        ek = f"skip:{sa}:{ss}:{safe_fragment(sk.pos_side.value)}:{sr}:{ep}"
        msg = format_skip_reason(sk.symbol, sk.reason, sk.pos_side, account_id=account_id)
        await coord._notify(msg, event_key=ek, account_id=account_id, kind="copy.skip")
        if (hook := coord._entry_skipped_hook) is not None:
            try:
                await hook(account_id, sk.symbol, sk.reason.value, ep, sk.pos_side.value)
            except Exception:
                log.exception("entry skipped hook failed (account_id=%s)", account_id)


async def notify_command_results(coord: Coordinator, account_id: str, results: list) -> None:
    sa, sev = safe_fragment(account_id), NotificationSeverity.WARN
    for r in results:
        if r.status == "CONFIRMED":
            continue
        st, reason = safe_fragment(r.status), safe_fragment(r.error or r.status)
        ek = f"degraded:command:{sa}:{safe_fragment(r.command_key)}:{st}:{reason}"
        msg = f"Follower {sa}: команда не подтверждена ({st}, категория: {reason})."
        kw = dict(event_key=ek, account_id=account_id, kind="execution.degraded", severity=sev)
        await coord._notify(msg, **kw)


async def handle_recompute_failure(coord: Coordinator, fr: FollowerRuntime, exc: Exception) -> None:
    aid = fr.account_id
    streak = coord._error_streaks[aid] = coord._error_streaks.get(aid, 0) + 1
    cat = error_category(exc)
    log.error("follower %s recompute failed (%d): %s", aid, streak, cat)
    if streak >= 3:
        await coord._app_flags.set_flag("degraded", f"{aid}:recompute:{cat}")
    if streak not in (1, 3):
        return
    inc = coord._error_incidents.get(aid, 0 if streak == 1 else 1) + (streak == 1)
    if streak == 1:
        coord._error_incidents[aid] = inc
    sa, sev = safe_fragment(aid), NotificationSeverity.WARN
    ek = f"degraded:recompute:{sa}:incident-{inc}:streak-{streak}:{cat}"
    msg = f"Сверка follower {sa} не выполнена (категория: {cat}, инцидент {inc}, streak {streak})."
    kw = dict(event_key=ek, account_id=aid, kind="follower.recompute_failed", severity=sev)
    await coord._notify(msg, **kw)
