"""Fail-closed collection boundary for signed testnet tests plus shared test helpers."""

from __future__ import annotations

import hashlib
import hmac
import os
import time
from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest

from copytradeaster.config import Settings
from copytradeaster.storage.database import Database

BOT_TOKEN = "123456:TEST-TOKEN"
_DEFAULT_CLOCK = datetime(2026, 8, 23, 12, 0, tzinfo=UTC)


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(items):
    live_root = Path(__file__).parent / "testnet"
    for item in items:
        if not Path(item.path).is_relative_to(live_root):
            continue
        item.add_marker(pytest.mark.testnet)
        if os.environ.get("CT_TESTNET") != "1":
            item.add_marker(pytest.mark.skip(reason="signed tests require CT_TESTNET=1"))


@pytest.fixture(autouse=True)
def serialize_signed_campaign(request):
    """Different pytest processes must not trade the same provisioned accounts."""
    if request.node.get_closest_marker("testnet") is None or os.getenv("CT_TESTNET") != "1":
        yield
        return
    import fcntl

    lock_path = Path(__file__).parents[1] / "data" / "signed-testnet-campaign.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            pytest.fail("another signed pytest campaign already owns these accounts")
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class FakeClock:
    """Deterministic wall and monotonic clock for unit tests."""

    def __init__(self, initial: datetime | None = None, *, mono: float = 0.0) -> None:
        self.value = initial if initial is not None else _DEFAULT_CLOCK
        self.mono = float(mono)

    def __call__(self) -> datetime:
        return self.value

    def ms(self) -> int:
        return int(self.value.timestamp() * 1000)

    def monotonic(self) -> float:
        return self.mono

    def advance(
        self, seconds: float = 0.0, *, minutes: float = 0.0, hours: float = 0.0, days: float = 0.0
    ) -> datetime:
        delta = timedelta(seconds=seconds, minutes=minutes, hours=hours, days=days)
        self.value += delta
        self.mono += delta.total_seconds()
        return self.value


def make_settings(
    tmp_path: Path | None = None, *, name: str = "test", **overrides: Any
) -> Settings:
    """Build isolated Settings ignoring local .env defaults unless overridden."""
    defaults: dict[str, Any] = {
        "_env_file": None,
        "encryption_key": "00" * 32,
        "telegram_bot_token": BOT_TOKEN,
        "miniapp_enabled": True,
    }
    if tmp_path is not None:
        defaults["db_path"] = tmp_path / f"{name}.sqlite3"
        defaults["log_path"] = tmp_path / f"{name}.log"
    defaults.update(overrides)
    return Settings(**defaults)


def make_init_data(
    token: str = BOT_TOKEN,
    user_id: int = 777,
    auth_date: int | None = None,
    *,
    query_id: str = "AAF0000000000",
    first_name: str = "T",
    extra: Mapping[str, str] | None = None,
) -> str:
    """Sign Telegram Mini App initData with HMAC-SHA256 for transport tests."""
    pairs = {
        "auth_date": str(int(time.time()) if auth_date is None else auth_date),
        "query_id": query_id,
        "user": f'{{"id":{user_id},"first_name":"{first_name}"}}',
    }
    if extra:
        pairs.update(extra)
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    sig = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode({**pairs, "hash": sig})


def auth_headers(
    user_id: int = 777,
    *,
    token: str = BOT_TOKEN,
    init_data: str | None = None,
    auth_date: int | None = None,
) -> dict[str, str]:
    """Return the X-Telegram-Init-Data header dict for a Mini App request."""
    raw = init_data if init_data is not None else make_init_data(token, user_id, auth_date)
    return {"X-Telegram-Init-Data": raw}


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    """Isolated, connected, fully migrated SQLite Database in tmp_path."""
    database = Database(tmp_path / "test.sqlite3")
    await database.connect()
    await database.migrate()
    try:
        yield database
    finally:
        await database.close()


@pytest.fixture
def fake_clock() -> FakeClock:
    return FakeClock()
