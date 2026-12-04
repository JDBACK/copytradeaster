"""Recipient routing and durable SQLite notification enqueue boundary."""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

from copytradeaster.domain.coercion import as_utc_datetime
from copytradeaster.domain.models import ActionKind, ExecutionAction
from copytradeaster.logging_utils import get_logger
from copytradeaster.storage.events import StoredEvent
from copytradeaster.storage.history import HistoryScope
from copytradeaster.storage.repositories import (
    CommandRepo,
    NotificationOutboxRepo,
    TelegramUserRepo,
)

from .console import ConsoleNotifier
from .formatter import format_confirmed_action
from .models import NotificationEvent, NotificationSeverity, clip_plain_text
from .money import EpisodeMoneyReader
from .protocol import Notifier, as_notifier
from .trade_cards import event_notification_action, format_user_event

log = get_logger(__name__)
_WARN_KINDS = frozenset({"PROTECTION_UNCONFIRMED", "CONNECTIVITY_LOST"})


class NotificationRouter:
    """Structured notifier fanning events into console and SQLite outbox."""

    def __init__(
        self,
        db: Any,
        *,
        admin_ids: Iterable[int] = (),
        console: Notifier | Any | None = None,
        users: TelegramUserRepo | None = None,
        outbox: NotificationOutboxRepo | None = None,
        user_events_only: bool = False,
        money: EpisodeMoneyReader | None = None,
    ) -> None:
        self._db = db
        self._user_events_only, self._money = user_events_only, money
        self._users = users or TelegramUserRepo(db)
        self._outbox = outbox or NotificationOutboxRepo(db)
        self._admin_ids = frozenset(int(v) for v in admin_ids)
        self._console = as_notifier(console or ConsoleNotifier())

    @staticmethod
    def _deliverable(row: Any | None) -> bool:
        if row is None:
            return False
        d = dict(row)
        return (
            bool(d.get("access_enabled", True))
            and bool(d["notifications_enabled"])
            and d["blocked_at"] is None
        )

    async def _recipients(self, event: NotificationEvent) -> list[Any]:
        found: dict[int, Any] = {}
        if event.account_id is not None:
            owner = await self._users.by_account(event.account_id)
            if self._deliverable(owner):
                found[int(owner["telegram_user_id"])] = owner
            if event.severity != NotificationSeverity.CRITICAL:
                return list(found.values())
        if self._admin_ids:
            for adm in await self._users.notification_recipients(telegram_user_ids=self._admin_ids):
                if self._deliverable(adm):
                    found[int(adm["telegram_user_id"])] = adm
        return list(found.values())

    @staticmethod
    def plan_outbox_rows(
        event: NotificationEvent, recipients: Iterable[Any]
    ) -> list[dict[str, Any]]:
        """Build one durable outbox row per recipient without touching the DB."""
        base = {
            "event_key": event.event_key,
            "account_id": event.account_id,
            "kind": event.kind,
            "severity": str(event.severity),
            "text": clip_plain_text(event.text),
            "created_at": event.created_at,
            "updated_at": event.created_at,
            "trade_ref": event.trade_ref,
            "action": event.action,
        }
        return [
            {**base, "telegram_user_id": int(r["telegram_user_id"]), "chat_id": int(r["chat_id"])}
            for r in recipients
        ]

    async def prepare_user_event_notification(
        self, stored: StoredEvent, *, scope: HistoryScope | None = None
    ) -> tuple[NotificationEvent, list[Any]] | None:
        """Format one stored event and resolve recipients before any commit."""
        rec, money = stored.event, None
        if self._money and rec.kind == "POSITION_CLOSED" and rec.trade_ref and scope is not None:
            try:
                money = (await self._money.money_for(scope, rec.trade_ref)).get(rec.trade_ref)
            except Exception:
                log.warning("episode money lookup failed account_id=%s", scope.account_id)
        sev = NotificationSeverity.WARN if rec.kind in _WARN_KINDS else NotificationSeverity.INFO
        ev = NotificationEvent(
            f"user-event:{rec.event_ref}",
            f"user.{rec.kind}",
            sev,
            format_user_event(rec, money=money),
            datetime.fromtimestamp(rec.occurred_at / 1000, tz=UTC),
            stored.scope.account_id,
            rec.trade_ref,
            event_notification_action(rec.kind),
        )
        return (ev, rcpt) if (rcpt := await self._recipients(ev)) else None

    async def emit(self, event: NotificationEvent) -> None:
        try:
            await self._console.emit(event)
        except Exception:
            log.exception("console notification sink failed")
        if self._user_events_only and event.kind == "execution.confirmed":
            return
        if rcpt := await self._recipients(event):
            if event.action == "reentry_prompt" and event.trade_ref and self._db is not None:
                owner_id = int(rcpt[0]["telegram_user_id"])
                try:
                    await self._db.execute_write(
                        "UPDATE reentry_prompts SET telegram_user_id=? "
                        "WHERE token=? AND telegram_user_id IS NULL",
                        (owner_id, event.trade_ref),
                    )
                except Exception:
                    log.warning(
                        "reentry prompt user binding failed account_id=%s", event.account_id
                    )
            await self._outbox.enqueue_many(self.plan_outbox_rows(event, rcpt))

    async def __call__(self, event: NotificationEvent) -> None:
        await self.emit(event)

    async def backlog(self) -> dict[str, int]:
        return await self._outbox.counts()

    async def recover_confirmed_commands(
        self, commands: CommandRepo, *, since: datetime | str, limit: int = 1000
    ) -> int:
        """Recover recent confirmations after a durable caller-supplied floor."""
        if self._user_events_only:
            return 0
        recovered = 0
        for raw_row in await commands.confirmed(since=since, limit=limit):
            row = dict(raw_row)
            key = f"command:{row['command_key']}"
            if await self._outbox.has_event(key):
                continue
            acct, payload = str(row["account_id"]), {}
            if raw := row.get("payload"):
                with contextlib.suppress(Exception):
                    payload = json.loads(raw) if isinstance(raw, str) else dict(raw)
            try:
                kind = ActionKind(str(row["kind"]))
            except Exception:
                kind = ActionKind.MARKET_OPEN
            act = ExecutionAction(
                kind,
                str(payload.get("symbol") or "symbol"),
                payload,
                row.get("client_order_id"),
                None,
                int(row.get("priority", 1)),
            )
            ts = row.get("updated_at") or row.get("created_at")
            created = as_utc_datetime(ts) if isinstance(ts, (datetime, str)) else None
            await self.emit(
                NotificationEvent(
                    key,
                    "execution.confirmed",
                    NotificationSeverity.INFO,
                    format_confirmed_action(act, account_id=acct),
                    created or datetime.now(UTC),
                    acct,
                )
            )
            recovered += 1
        return recovered
