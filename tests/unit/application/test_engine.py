"""Offline lifecycle tests for the bounded Stage 2 process."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

import copytradeaster.application.adapters as adapters_mod
import copytradeaster.application.engine as engine_mod
from copytradeaster.application.engine import (
    NOTIFICATION_RECOVERY_FLOOR_KEY as FLOOR_KEY,
)
from copytradeaster.application.engine import (
    Stage2BootstrapError,
    Stage2Process,
    _as_utc,
    _build_app,
    _build_application,
    _build_worker,
    _parse_floor,
    bootstrap_telegram_admins,
    build_stage2_process,
    recover_notification_outbox,
)
from copytradeaster.config import Settings
from copytradeaster.notifications.console import ConsoleNotifier
from copytradeaster.storage.database import Database
from copytradeaster.storage.events import EventRepository
from copytradeaster.storage.history import HistoryScope
from copytradeaster.storage.repositories import (
    AccountRepo,
    CommandRepo,
    NotificationOutboxRepo,
    SettingsRepo,
    TelegramUserRepo,
)
from tests.conftest import make_settings as _base_settings

_N5_FACTS = {
    "symbol": "BTCUSDT",
    "side": "LONG",
    "entry_price": "62400",
    "exit_price": "64100",
    "realized_gross": "18.42",
    "duration_ms": 8_280_000,
}


def _dt(day: int, month: int = 1, year: int = 2030) -> datetime:
    return datetime(year, month, day, tzinfo=UTC)


class FakeApp:
    def __init__(self, db: Database, trace: list[str], *, fail_start: bool = False) -> None:
        self.db, self.trace = db, trace
        self.stop_event, self.fail_start = asyncio.Event(), fail_start

    async def start(self) -> None:
        self.trace.append("app.start")
        if self.fail_start:
            raise RuntimeError("app start failed")

    async def stop(self) -> None:
        self.trace.append("app.stop")
        await self.db.close()


class FakeTelegram:
    def __init__(self, trace: list[str], *, fail_polling: bool = False) -> None:
        self.trace, self.bot, self.fail_polling, self.close_calls = trace, object(), fail_polling, 0

    async def run(self, stop_event: asyncio.Event, *, close_session: bool = False) -> None:
        assert close_session is False
        self.trace.append("telegram.run")
        if self.fail_polling:
            raise RuntimeError("polling failed")
        stop_event.set()

    async def shutdown(self, *, close_session: bool = False) -> None:
        assert close_session is False
        self.trace.append("telegram.shutdown")

    async def close_session(self) -> None:
        self.close_calls += 1
        self.trace.append("bot.close")


class FakeWorker:
    def __init__(self, bot: object, trace: list[str], *, fail_stop: bool = False) -> None:
        self.bot, self.trace, self.fail_stop = bot, trace, fail_stop

    async def start(self) -> None:
        self.trace.append("worker.start")

    async def stop(self, *, drain: bool = False, timeout: float | None = None) -> None:
        self.trace.append(f"worker.stop:{drain}")
        if self.fail_stop:
            raise RuntimeError("worker stop failed")


def _cfg(path: Path, *, admin_ids: list[int] | None = None, notifications: bool = True) -> Settings:
    return _base_settings(
        db_path=path,
        encryption_key="ab" * 32,
        telegram_admin_ids=admin_ids or [],
        telegram_notifications_enabled=notifications,
        telegram_bot_token="123:token",
        miniapp_enabled=False,
    )


def _proc(
    settings: Settings,
    trace: list[str] | None = None,
    *,
    clock: datetime | None = None,
    production: bool = False,
    enable_user_event_delivery: bool = True,
    fail_app: bool = False,
    fail_polling: bool = False,
    fail_worker_stop: bool = False,
    telegram_factory: Any = None,
    worker_factory: Any = None,
) -> tuple[Stage2Process, dict[str, Any]]:
    tr = [] if trace is None else trace
    built: dict[str, Any] = {}

    def app_f(_s: Settings, db: Database, _n: object) -> FakeApp:
        built["app"] = FakeApp(db, tr, fail_start=fail_app)
        return built["app"]

    def svc_f(app: FakeApp) -> object:
        built["application_app"] = app
        return object()

    def tg_f(_s: Settings, _a: object) -> FakeTelegram:
        built["telegram"] = FakeTelegram(tr, fail_polling=fail_polling)
        return built["telegram"]

    def wk_f(bot: object, _d: Database, _s: Settings) -> FakeWorker:
        built["worker"] = FakeWorker(bot, tr, fail_stop=fail_worker_stop)
        return built["worker"]

    kw: dict[str, Any] = {
        "app_factory": app_f,
        "application_factory": svc_f,
        "telegram_factory": telegram_factory or tg_f,
        "worker_factory": worker_factory or wk_f,
    }
    if clock is not None:
        kw["clock"] = lambda: clock
    if production:
        proc = build_stage2_process(
            settings, **kw, enable_user_event_delivery=enable_user_event_delivery
        )
        proc._history_factory = lambda _app: AsyncMock()
    else:
        proc = Stage2Process(settings, **kw, history_factory=lambda _app: AsyncMock())
    return proc, built


async def _boot(
    path: Path, day: int, *, admin_ids: list[int] | None = None, production: bool = False
) -> dict[str, Any]:
    proc, built = _proc(_cfg(path, admin_ids=admin_ids), clock=_dt(day), production=production)
    await proc.start()
    await proc.shutdown()
    return built


async def test_process_order_shared_bot_and_idempotent_close(tmp_path: Path) -> None:
    trace, floor_t, path = [], _dt(1), tmp_path / "stage2.sqlite3"
    proc, built = _proc(_cfg(path, admin_ids=[99]), trace, clock=floor_t)
    await proc.run()
    await proc.shutdown()
    assert trace == [
        "app.start",
        "worker.start",
        "telegram.run",
        "telegram.shutdown",
        "worker.stop:True",
        "app.stop",
        "bot.close",
    ]
    assert built["worker"].bot is built["telegram"].bot and built["telegram"].close_calls == 1
    assert proc.db.conn is None
    async with Database(path) as db:
        row = await db.fetchone(
            "SELECT chat_id, role FROM telegram_users WHERE telegram_user_id=99"
        )
        assert row is not None and row["chat_id"] == 99 and row["role"] == "ADMIN"
        assert await SettingsRepo(db).get_flag(FLOOR_KEY) == floor_t.isoformat()


async def test_concurrent_start_is_serialized_and_composes_once(tmp_path: Path) -> None:
    trace: list[str] = []
    proc, _ = _proc(_cfg(tmp_path / "concurrent-start.sqlite3"), trace)
    await asyncio.gather(proc.start(), proc.start(), proc.start())
    assert trace.count("app.start") == 1 and trace.count("worker.start") == 1
    assert proc.db.conn is not None
    await proc.shutdown()


async def test_polling_failure_sets_app_stop_and_preserves_failure(tmp_path: Path) -> None:
    trace: list[str] = []
    proc, built = _proc(
        _cfg(tmp_path / "failure.sqlite3"), trace, fail_polling=True, fail_worker_stop=True
    )
    with pytest.raises(RuntimeError, match="polling failed"):
        await proc.run()
    assert built["app"].stop_event.is_set() and built["telegram"].close_calls == 1
    assert trace.index("worker.stop:True") < trace.index("app.stop") < trace.index("bot.close")


async def test_partial_app_start_failure_cleans_bot_and_db(tmp_path: Path) -> None:
    trace: list[str] = []
    proc, built = _proc(_cfg(tmp_path / "partial.sqlite3"), trace, fail_app=True)
    with pytest.raises(RuntimeError, match="app start failed"):
        await proc.start()
    assert built["app"].stop_event.is_set() is False and proc.db.conn is None
    assert trace == ["app.start", "telegram.shutdown", "app.stop", "bot.close"]


async def test_admin_bootstrap_promotes_metadata_and_preserves_ownership(tmp_path: Path) -> None:
    path = tmp_path / "admin-conflict.sqlite3"
    async with Database(path) as db:
        await db.migrate()
        await TelegramUserRepo(db).upsert(42, 420, role="USER")
    assert "app" in await _boot(path, 1, admin_ids=[42])
    async with Database(path) as db:
        row = await TelegramUserRepo(db).get(42)
        assert row is not None and row["role"] == "ADMIN" and row["chat_id"] == 42


async def test_first_floor_skips_stage1_and_next_boot_recovers_since_floor(tmp_path: Path) -> None:
    path = tmp_path / "floor.sqlite3"
    async with Database(path) as db:
        await db.migrate()
        await AccountRepo(db).upsert("tg-7", "follower", "owner", "0x" + "1" * 40)
        await TelegramUserRepo(db).upsert(7, 700, account_id="tg-7")
        await CommandRepo(db).insert("old-command", "tg-7", None, "MARKET_OPEN", "{}", 1, None)
        old_t = _dt(1, 12, 2029).isoformat()
        await db.execute_write(
            "UPDATE execution_commands SET status='CONFIRMED', created_at=?, updated_at=?"
            " WHERE command_key='old-command'",
            (old_t, old_t),
        )

    await _boot(path, 1, admin_ids=[99])
    async with Database(path) as db:
        assert await db.fetchone("SELECT 1 FROM notification_outbox") is None
        assert await SettingsRepo(db).get_flag(FLOOR_KEY) == _dt(1).isoformat()
        await db.execute_write(
            "UPDATE execution_commands SET updated_at=? WHERE command_key='old-command'",
            (_dt(2).isoformat(),),
        )

    p2, _ = _proc(_cfg(path, admin_ids=[99]), clock=_dt(3))
    await p2.start()
    out = await p2.db.fetchall(
        "SELECT event_key, telegram_user_id FROM notification_outbox ORDER BY id"
    )
    assert [(r["event_key"], r["telegram_user_id"]) for r in out] == [("command:old-command", 7)]
    await p2.shutdown()
    async with Database(path) as db:
        assert await SettingsRepo(db).get_flag(FLOOR_KEY) == _dt(3).isoformat()


async def test_notifications_disabled_is_console_only_and_has_no_worker(tmp_path: Path) -> None:
    proc, built = _proc(_cfg(tmp_path / "console.sqlite3", notifications=False), clock=_dt(1))
    await proc.start()
    assert proc.worker is None and proc.notifier.__class__.__name__ == "ConsoleNotifier"
    assert "worker" not in built
    await proc.shutdown()


@pytest.mark.parametrize("bad_ids", [[True], ["not-an-id"], [-1]])
async def test_admin_bootstrap_rejects_invalid_ids(db: Database, bad_ids: list[Any]) -> None:
    with pytest.raises(Stage2BootstrapError, match="positive integers"):
        await bootstrap_telegram_admins(db, bad_ids)


async def test_admin_bootstrap_repairs_chat_and_preserves_follower_ownership(db: Database) -> None:
    users = TelegramUserRepo(db)
    await users.upsert(5, 500, role="ADMIN")
    await bootstrap_telegram_admins(db, [5])
    rep = await users.get(5)
    assert rep is not None and rep["chat_id"] == 5 and rep["role"] == "ADMIN"
    await users.upsert(6, 7, role="USER")
    with pytest.raises(Stage2BootstrapError, match="existing chat"):
        await bootstrap_telegram_admins(db, [7])
    await AccountRepo(db).upsert("tg-5", "follower", "owner", "0x" + "1" * 40)
    await db.execute_write("UPDATE telegram_users SET account_id='tg-5' WHERE telegram_user_id=5")
    await bootstrap_telegram_admins(db, [5])
    own = await users.get(5)
    assert own is not None and own["role"] == "ADMIN" and own["account_id"] == "tg-5"


async def test_recovery_floor_rejects_corruption_and_does_not_advance_on_failure(
    db: Database,
) -> None:
    repo = SettingsRepo(db)
    await repo.set_flag(FLOOR_KEY, "not-a-date")
    with pytest.raises(Stage2BootstrapError, match="recovery floor"):
        await recover_notification_outbox(db, None, now=_dt(1))
    assert await repo.get_flag(FLOOR_KEY) == "not-a-date"

    await repo.set_flag(FLOOR_KEY, _dt(1).isoformat())

    class _FailRecovery:
        async def recover_confirmed_commands(self, _cmds: Any, *, since: Any) -> None:
            raise RuntimeError("recovery backend failed")

    fail_rec: Any = _FailRecovery()
    with pytest.raises(RuntimeError, match="recovery backend failed"):
        await recover_notification_outbox(db, fail_rec, now=_dt(2))
    assert await repo.get_flag(FLOOR_KEY) == _dt(1).isoformat()
    await recover_notification_outbox(db, None, now=_dt(3))
    assert await repo.get_flag(FLOOR_KEY) == _dt(3).isoformat()


def test_engine_factory_boundaries_and_utc_floor_parsing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _as_utc(datetime(2030, 1, 1)).tzinfo is UTC
    assert _parse_floor("2030-01-01T00:00:00").tzinfo is UTC
    with pytest.raises(Stage2BootstrapError):
        _parse_floor("broken")

    cfg = _cfg(tmp_path / "factory.sqlite3")
    db = Database(cfg.db_path)
    app = _build_app(cfg, db, ConsoleNotifier())
    assert app.db is db
    asyncio.run(app.http.aclose())
    expected = object()
    monkeypatch.setattr(
        adapters_mod, "build_stage2_composition", lambda _c: SimpleNamespace(application=expected)
    )
    assert _build_application(app) is expected and _build_worker(object(), db, cfg) is not None
    assert isinstance(build_stage2_process(cfg, db=db), Stage2Process)
    asyncio.run(db.close())


async def test_history_worker_stops_before_app_closes_database(tmp_path: Path) -> None:
    trace: list[str] = []
    proc, _ = _proc(_cfg(tmp_path / "history.sqlite3"), trace)
    hist = AsyncMock()

    async def start() -> None:
        trace.append("history.start")

    async def stop() -> None:
        assert proc.db.conn is not None
        trace.append("history.stop")

    hist.start.side_effect, hist.stop.side_effect = start, stop
    proc._history_factory = lambda _app: hist
    await proc.start()
    await proc.shutdown()
    assert trace.index("app.start") < trace.index("history.start")
    assert trace.index("history.stop") < trace.index("app.stop")
    hist.stop.assert_awaited_once()


async def test_production_factory_enables_durable_delivery_and_low_level_seam_keeps_legacy(
    tmp_path: Path,
) -> None:
    for name, flag in (("n5-factory.sqlite3", True), ("n5-legacy.sqlite3", False)):
        proc, _ = _proc(
            _cfg(tmp_path / name, admin_ids=[99]),
            clock=_dt(1),
            production=True,
            enable_user_event_delivery=flag,
        )
        assert proc._enable_user_event_delivery is flag
        await proc.start()
        assert (proc._delivery_task is not None) is flag
        assert proc.notifier is not None and proc.notifier._user_events_only is flag
        await proc.shutdown()


async def test_two_boots_sweep_over_1000_events_without_duplicates(tmp_path: Path) -> None:
    path = tmp_path / "n5-boots.sqlite3"
    async with Database(path) as db:
        await db.migrate()
        await AccountRepo(db).upsert("a1", "follower", "a1", "0x" + "1" * 40)
        await TelegramUserRepo(db).upsert(1, 1, account_id="a1")

    await _boot(path, 1, admin_ids=[99], production=True)
    async with Database(path) as db:
        ev, scope, base_ms = (
            EventRepository(db),
            HistoryScope("a1", "testnet"),
            int(_dt(2).timestamp() * 1000),
        )
        for i in range(1001):
            await ev.record(
                scope,
                kind="POSITION_CLOSED",
                occurred_at=base_ms + i,
                recorded_at=base_ms + i,
                facts=dict(_N5_FACTS),
                dedup_key=f"n5:boot:{i}",
                trade_ref=f"ref-{i}",
                notify_eligible=True,
            )

    for day in (3, 4):
        await _boot(path, day, admin_ids=[99], production=True)
        async with Database(path) as db:
            cnt = await db.fetchone("SELECT COUNT(*) AS n FROM notification_outbox")
            assert cnt is not None and int(cnt["n"]) == 1001
            if day == 3:
                dupes = await db.fetchall(
                    "SELECT event_key, COUNT(*) AS n FROM notification_outbox"
                    " GROUP BY event_key, telegram_user_id HAVING n > 1"
                )
                assert dupes == []


async def test_delivery_task_is_cancelled_before_database_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proc, _ = _proc(_cfg(tmp_path / "n5-task.sqlite3"), clock=_dt(1), production=True)
    await proc.start()
    task = proc._delivery_task
    assert task is not None
    alive, orig_close = [], proc.db.close

    async def probe_close() -> None:
        alive.append(proc._delivery_task is not None)
        await orig_close()

    monkeypatch.setattr(proc.db, "close", probe_close)
    await proc.shutdown()
    assert alive == [False] and task.done()


async def test_delivery_sweep_failure_retries_without_killing_the_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proc, _ = _proc(_cfg(tmp_path / "n5-retry.sqlite3"), clock=_dt(1), production=True)
    attempts, retried, real_sleep = [], asyncio.Event(), asyncio.sleep

    async def failing_then_ok(_db: Any, _r: Any, *, now: Any, environment: str) -> int:
        assert environment == "testnet"
        attempts.append(len(attempts) + 1)
        if len(attempts) == 1:
            raise RuntimeError("sweep failed")
        retried.set()
        return 0

    async def fast_sleep(_d: float) -> None:
        await real_sleep(0)

    monkeypatch.setattr(engine_mod, "_recover_user_events_durable", failing_then_ok)
    monkeypatch.setattr(asyncio, "sleep", fast_sleep)
    await proc.start()
    try:
        await asyncio.wait_for(retried.wait(), timeout=5)
    finally:
        monkeypatch.setattr(asyncio, "sleep", real_sleep)
        await proc.shutdown()
    assert len(attempts) >= 2 and proc._delivery_task is None


async def test_durable_delivery_suppresses_legacy_command_duplicates(tmp_path: Path) -> None:
    path = tmp_path / "n5-duplicates.sqlite3"
    async with Database(path) as db:
        await db.migrate()
        await AccountRepo(db).upsert("a1", "follower", "a1", "0x" + "1" * 40)
        await TelegramUserRepo(db).upsert(1, 1, account_id="a1")
        await CommandRepo(db).insert("cmd-1", "a1", None, "MARKET_OPEN", "{}", 1, None)
        old_iso = _dt(31, 12, 2029).isoformat()
        await db.execute_write(
            "UPDATE execution_commands SET status='CONFIRMED', created_at=?, updated_at=?"
            " WHERE command_key='cmd-1'",
            (old_iso, old_iso),
        )
        await NotificationOutboxRepo(db).enqueue(
            "command:cmd-old", 1, 1, "execution.confirmed", "INFO", "legacy", account_id="a1"
        )

    await _boot(path, 1, admin_ids=[99], production=True)
    async with Database(path) as db:
        base_ms = int(_dt(2).timestamp() * 1000)
        await EventRepository(db).record(
            HistoryScope("a1", "testnet"),
            kind="POSITION_CLOSED",
            occurred_at=base_ms,
            recorded_at=base_ms,
            facts=dict(_N5_FACTS),
            dedup_key="n5:dup:event",
            trade_ref="ref-1",
            notify_eligible=True,
        )

    class _CaptureBot:
        async def send_message(self, **_kw: Any) -> dict[str, Any]:
            return {"ok": True}

    trace: list[str] = []

    def capture_tg(_s: Settings, _a: object) -> FakeTelegram:
        tg = FakeTelegram(trace)
        tg.bot = _CaptureBot()
        return tg

    p2, _ = _proc(
        _cfg(path, admin_ids=[99]),
        trace,
        clock=_dt(3),
        production=True,
        telegram_factory=capture_tg,
        worker_factory=_build_worker,
    )
    await p2.start()
    try:
        assert p2.worker is not None
        for _ in range(20):
            row = await p2.db.fetchone(
                "SELECT status FROM notification_outbox WHERE event_key='command:cmd-old'"
            )
            if row is not None and str(row["status"]) in {"SENT", "FAILED", "DEAD"}:
                break
            await asyncio.sleep(0.05)
        rows = await p2.db.fetchall(
            "SELECT event_key, kind, status, last_error FROM notification_outbox ORDER BY id"
        )
    finally:
        await p2.shutdown()

    by_key = {str(r["event_key"]): r for r in rows}
    assert "command:cmd-1" not in by_key
    assert by_key["command:cmd-old"]["status"] == "FAILED"
    assert by_key["command:cmd-old"]["last_error"] == "superseded_by_user_events"
    user_rows = [r for r in rows if str(r["kind"]) == "user.POSITION_CLOSED"]
    assert len(user_rows) == 1 and str(user_rows[0]["event_key"]).startswith("user-event:")
