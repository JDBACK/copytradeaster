"""Transport-neutral notification value objects."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from copytradeaster.domain.coercion import as_utc_datetime


class NotificationSeverity(StrEnum):
    INFO = "INFO"
    WARN = "WARN"
    CRITICAL = "CRITICAL"


NOTIFICATION_ACTIONS: frozenset[str] = frozenset({"open_trade", "reentry_prompt"})
MAX_NOTIFICATION_TEXT = 4096


@dataclass(frozen=True, slots=True)
class NotificationEvent:
    """Immutable event emitted independently of Telegram delivery."""

    event_key: str
    kind: str
    severity: NotificationSeverity | str
    text: str
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    account_id: str | None = None
    trade_ref: str | None = None
    action: str | None = None
    metadata: Mapping[str, Any] | None = field(default=None, hash=False)

    def __post_init__(self) -> None:
        if not isinstance(self.text, str):
            raise TypeError("notification text must be a string")
        if not self.event_key or not self.kind:
            raise ValueError("notification event_key and kind must not be empty")
        if self.trade_ref is not None and not self.trade_ref:
            raise ValueError("notification trade_ref must be non-empty or None")
        if self.action is not None and (
            self.action not in NOTIFICATION_ACTIONS or self.trade_ref is None
        ):
            raise ValueError(f"invalid notification action/trade_ref: {self.action!r}")
        try:
            sev = NotificationSeverity(str(self.severity).upper())
        except ValueError as exc:
            raise ValueError(f"unsupported notification severity: {self.severity!r}") from exc
        ts = datetime.now(UTC) if self.created_at is None else as_utc_datetime(self.created_at)
        if ts is None:
            raise ValueError(f"invalid notification created_at: {self.created_at!r}")
        object.__setattr__(self, "severity", sev)
        object.__setattr__(self, "created_at", ts)
        if self.metadata is not None:
            object.__setattr__(self, "metadata", MappingProxyType(dict(self.metadata)))


def clip_plain_text(text: str, limit: int = MAX_NOTIFICATION_TEXT) -> str:
    """Bound plain text before Bot API send (parse_mode is always None)."""
    if limit <= 0:
        return ""
    return text if len(text) <= limit else ("…" if limit == 1 else text[: limit - 1] + "…")
