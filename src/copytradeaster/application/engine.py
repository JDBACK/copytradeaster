"""Stage 2 process composition and bounded lifecycle orchestrator."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from copytradeaster.app import App
from copytradeaster.application.models import ApplicationProtocol
from copytradeaster.config import Settings
from copytradeaster.history.composition import build_history_worker
from copytradeaster.history.worker import HistoryWorker
from copytradeaster.logging_utils import get_logger
from copytradeaster.notifications import delivery, trade_cards
from copytradeaster.notifications.console import ConsoleNotifier
from copytradeaster.notifications.money import SqliteEpisodeMoneyReader
from copytradeaster.notifications.protocol import Notifier
from copytradeaster.notifications.router import NotificationRouter
from copytradeaster.notifications.worker import TelegramOutboxWorker, UserEventRenderer
from copytradeaster.storage import repositories as repos
from copytradeaster.storage.database import Database
from copytradeaster.storage.episodes import EpisodeRepository
from copytradeaster.storage.events import EventRepository
from copytradeaster.storage.history import HistoryRepository, HistoryScope
from copytradeaster.telegram.runtime import TelegramRuntime

NOTIFICATION_RECOVERY_FLOOR_KEY = "stage2_notification_recovery_floor"
logger = get_logger(__name__)


class Stage2BootstrapError(RuntimeError):
    pass


class Stage2TelegramRuntime(Protocol):
    bot: Any

    async def run(self, stop_event: asyncio.Event, *, close_session: bool = False) -> None: ...
    async def shutdown(self, *, close_session: bool = False) -> None: ...
    async def close_session(self) -> None: ...


class Stage2OutboxWorker(Protocol):
    async def start(self) -> None: ...
    async def stop(self, *, drain: bool = False, timeout: float | None = None) -> None: ...


def _build_app(settings: Settings, db: Database, notifier: Notifier) -> App:
    return App(settings, db=db, notifier=notifier)


def _build_application(app: App) -> ApplicationProtocol:
    from copytradeaster.application.adapters import build_stage2_composition

    return build_stage2_composition(app).application


def _build_telegram(settings: Settings, application: ApplicationProtocol) -> TelegramRuntime:
    return TelegramRuntime.build(settings, application)


def build_user_event_renderer(db: Database, *, environment: str | None = None) -> UserEventRenderer:
    episodes, history = EpisodeRepository(db), HistoryRepository(db)
    explicit_env = environment.strip().lower() if isinstance(environment, str) else ""
    if explicit_env and explicit_env not in {"testnet", "mainnet"}:
        raise ValueError("user-event renderer environment must be 'testnet' or 'mainnet'")

    async def render(row: Any, stored_text: str) -> str | None:
        keys = set(row.keys()) if hasattr(row, "keys") else set()
        aid, kind, ref = (
            str(row[k] or "") if k in keys else "" for k in ("account_id", "kind", "trade_ref")
        )
        if kind.removeprefix("user.") != "POSITION_CLOSED" or not aid or not ref:
            return None
        if not (env := explicit_env):
            base = "SELECT environment FROM user_activity_events WHERE account_id=?"
            srow = await db.fetchone(f"{base} AND trade_ref=? LIMIT 1", (aid, ref))
            srow = srow or await db.fetchone(f"{base} LIMIT 1", (aid,))
            env = str(srow["environment"]) if srow is not None else "testnet"
        reader = SqliteEpisodeMoneyReader(episodes, history)
        money = (await reader.money_for(HistoryScope(aid, env), ref)).get(ref)
        if money is None or money.result_state != "net_complete" or money.net is None:
            return None
        rewritten = trade_cards.rewrite_closed_card_with_net(stored_text, money)
        return rewritten if isinstance(rewritten, str) else None

    return render


def _build_worker(
    bot: Any, db: Database, settings: Settings, *, user_events_only: bool = False
) -> TelegramOutboxWorker:
    c, env = settings, settings.network_profile.name.lower()
    renderer = build_user_event_renderer(db, environment=env) if user_events_only else None
    conc = min(4, max(1, int(c.telegram_tasks_concurrency_limit)))
    return TelegramOutboxWorker(
        bot=bot,
        db=db,
        concurrency=conc,
        poll_interval=float(c.telegram_outbox_poll_interval_s),
        webapp_base_url=c.miniapp_public_url or None,
        trade_links_enabled=c.miniapp_enabled,
        user_events_only=user_events_only,
        user_event_renderer=renderer,
    )


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _as_utc(value: datetime) -> datetime:
    return (value.replace(tzinfo=UTC) if value.tzinfo is None else value).astimezone(UTC)


def _parse_floor(value: str) -> datetime:
    try:
        return _as_utc(datetime.fromisoformat(value.replace("Z", "+00:00")))
    except (TypeError, ValueError) as exc:
        raise Stage2BootstrapError("invalid Stage 2 notification recovery floor") from exc


async def bootstrap_telegram_admins(db: Database, admin_ids: list[int] | tuple[int, ...]) -> None:
    ids, bad = set(), "Telegram admin IDs must be positive integers"
    for val in admin_ids:
        try:
            parsed = -1 if isinstance(val, bool) else int(val)
        except (TypeError, ValueError) as exc:
            raise Stage2BootstrapError(bad) from exc
        if parsed <= 0:
            raise Stage2BootstrapError(bad)
        ids.add(parsed)
    if not (normalized := tuple(sorted(ids))):
        return
    users, existing = repos.TelegramUserRepo(db), {}
    chat_q = "SELECT telegram_user_id FROM telegram_users WHERE chat_id=?"
    for uid in normalized:
        row = await users.get(uid)
        if row is not None and str(row["role"]) not in {"USER", "ADMIN"}:
            raise Stage2BootstrapError(f"Telegram admin {uid} has an unsupported role")
        owner = await db.fetchone(chat_q, (uid,))
        if owner is not None and int(owner["telegram_user_id"]) != uid:
            raise Stage2BootstrapError(f"Telegram admin {uid} conflicts with an existing chat")
        existing[uid] = row
    for uid in normalized:
        aid = None if (row := existing[uid]) is None else row["account_id"]
        await users.upsert(uid, uid, role="ADMIN", account_id=aid)


async def recover_notification_outbox(
    db: Database,
    notifier: NotificationRouter | None,
    *,
    now: datetime,
    enable_user_event_delivery: bool = False,
    environment: str = "testnet",
) -> None:
    settings, cur_now = repos.SettingsRepo(db), _as_utc(now)
    if (current := await settings.get_flag(NOTIFICATION_RECOVERY_FLOOR_KEY)) is None:
        await settings.set_flag(NOTIFICATION_RECOVERY_FLOOR_KEY, cur_now.isoformat())
        if enable_user_event_delivery:
            await delivery.ensure_user_event_rollout_floor(db, now=cur_now)
        return
    floor = _parse_floor(current)
    if notifier is not None:
        await notifier.recover_confirmed_commands(repos.CommandRepo(db), since=floor)
    if enable_user_event_delivery:
        await _recover_user_events_durable(db, notifier, now=cur_now, environment=environment)
    await settings.set_flag(NOTIFICATION_RECOVERY_FLOOR_KEY, max(floor, cur_now).isoformat())


async def _recover_user_events_durable(
    db: Database, notifier: NotificationRouter | None, *, now: datetime, environment: str
) -> int:
    if environment not in {"testnet", "mainnet"}:
        raise ValueError("user-event delivery requires an official network environment")
    scopes = [
        HistoryScope(str(r["id"]), environment)
        for r in await repos.AccountRepo(db).get_all("follower")
        if str(r["execution_mode"] or "REAL") == "REAL"
    ]
    floor_ms = await delivery.ensure_user_event_rollout_floor(db, now=now)
    r = await delivery.recover_user_events_durable(
        db, notifier, EventRepository(db), scopes, rollout_floor_ms=floor_ms
    )
    logger.info(
        "user event delivery sweep recovered=%s skipped_ineligible=%s "
        "skipped_no_recipient=%s blocked=%s budget_exhausted=%s",
        r.recovered,
        r.skipped_ineligible,
        r.skipped_no_recipient,
        r.blocked_unrenderable,
        r.budget_exhausted,
    )
    return r.recovered


class Stage2Process:
    def __init__(
        self,
        settings: Settings,
        *,
        db: Database | None = None,
        db_factory: Callable[..., Database] = Database,
        app_factory: Callable[..., App] = _build_app,
        application_factory: Callable[..., ApplicationProtocol] = _build_application,
        telegram_factory: Callable[..., Stage2TelegramRuntime] = _build_telegram,
        worker_factory: Callable[..., Stage2OutboxWorker] = _build_worker,
        clock: Callable[[], datetime] = _utc_now,
        history_factory: Callable[[App], HistoryWorker] = build_history_worker,
        enable_user_event_delivery: bool = False,
    ) -> None:
        self.settings = settings
        self.db = db if db is not None else db_factory(settings.db_path)
        self._app_factory, self._application_factory = app_factory, application_factory
        self._telegram_factory, self._worker_factory = telegram_factory, worker_factory
        self._history_factory, self._clock = history_factory, clock
        self._enable_user_event_delivery = bool(enable_user_event_delivery)
        self.app: Any = None
        self.application = self.telegram = self.miniapp = self.miniapp_live = None
        self.bridge_server: Any | None = None
        self.worker = self.notifier = self.history_worker = self._delivery_task = None
        self._worker_started = self._started = self._shutdown_complete = False
        self._stopped: set[str] = set()
        self._start_lock, self._shutdown_lock = asyncio.Lock(), asyncio.Lock()

    def _env_name(self) -> str:
        return self.settings.network_profile.name.lower()

    def _bind_revocation_hooks(
        self, on_revoked: Any = None, on_disconnected: Any = None, *, suppress: bool = False
    ) -> None:
        if callable(bind := getattr(self.application, "set_revocation_hooks", None)):
            with contextlib.suppress(Exception) if suppress else contextlib.nullcontext():
                bind(on_access_revoked=on_revoked, on_account_disconnected=on_disconnected)

    async def start(self) -> None:
        async with self._start_lock:
            await self._start_once()

    async def _start_once(self) -> None:
        if self._started:
            return
        if self._shutdown_complete:
            raise RuntimeError("Stage 2 process instances cannot be restarted")
        db, cfg, ued = self.db, self.settings, self._enable_user_event_delivery
        try:
            if db.conn is None:
                await db.connect()
            await db.migrate()
            await bootstrap_telegram_admins(db, cfg.telegram_admin_ids)

            router: NotificationRouter | None = None
            if cfg.telegram_notifications_enabled:
                money = SqliteEpisodeMoneyReader(EpisodeRepository(db), HistoryRepository(db))
                router = NotificationRouter(
                    db, admin_ids=cfg.telegram_admin_ids, user_events_only=ued, money=money
                )
            self.notifier = router if router is not None else ConsoleNotifier()
            rec_kw = {"now": self._clock(), "enable_user_event_delivery": ued}
            await recover_notification_outbox(db, router, environment=self._env_name(), **rec_kw)
            self.app = self._app_factory(cfg, db, self.notifier)
            self.application = self._application_factory(self.app)
            self.telegram = self._telegram_factory(cfg, self.application)

            from copytradeaster import application as _app_pkg

            st = (Path(_app_pkg.__file__).parent / "service.py").stat()
            logger.info("code marker application/service.py=%s:%s", st.st_size, int(st.st_mtime))

            await self.app.start()
            self.bridge_server = getattr(self.app, "bridge_server", None)
            if self.bridge_server is not None and getattr(self.bridge_server, "is_running", False):
                logger.info("signal bridge active on %s", self.bridge_server.base_url)
            if cfg.miniapp_enabled:
                from copytradeaster.miniapp.live import MiniAppLiveRuntime

                self.miniapp_live = live = MiniAppLiveRuntime(self.app)
                self.app.history_live_publish = live.publish_history
                self._bind_revocation_hooks(live.evict_user, live.evict_account)
            self.history_worker = self._history_factory(self.app)
            await self.history_worker.start()
            if ued:
                coro = self._deliver_user_events()
                self._delivery_task = asyncio.create_task(coro, name="user-event-delivery")
            if cfg.miniapp_enabled:
                from copytradeaster.miniapp.server import MiniAppServer

                await self.miniapp_live.start()
                self.miniapp = MiniAppServer(cfg, self.application, live=self.miniapp_live)
                await self.miniapp.start()
            if cfg.telegram_notifications_enabled:
                bot, wf = self.telegram.bot, self._worker_factory
                w = (
                    _build_worker(bot, db, cfg, user_events_only=ued)
                    if wf is _build_worker
                    else wf(bot, db, cfg)
                )
                self.worker = w
                await self.worker.start()
                self._worker_started = True
            self._started = True
        except BaseException:
            with contextlib.suppress(BaseException):
                await self.shutdown()
            raise

    async def _deliver_user_events(self) -> None:
        router = self.notifier if isinstance(self.notifier, NotificationRouter) else None
        while True:
            try:
                await _recover_user_events_durable(
                    self.db, router, now=self._clock(), environment=self._env_name()
                )
            except Exception:
                logger.exception("user event delivery sweep failed")
            await asyncio.sleep(2)

    async def run(self) -> None:
        original_error: BaseException | None = None
        try:
            await self.start()
            if self.telegram is None or self.app is None:
                raise RuntimeError("Stage 2 process did not compose Telegram and App")
            try:
                await self.telegram.run(self.app.stop_event, close_session=False)
            except BaseException:
                self.app.stop_event.set()
                raise
        except BaseException as exc:
            original_error = exc
            raise
        finally:
            try:
                await self.shutdown()
            except BaseException:
                if original_error is None:
                    raise

    async def shutdown(self) -> None:
        errors: list[BaseException] = []

        async def _once(
            key: str, obj: Any, fn: Callable[[Any], Any], clear: str | None = None
        ) -> None:
            if obj is None or key in self._stopped:
                return
            try:
                await fn(obj)
            except BaseException as exc:
                errors.append(exc)
            finally:
                self._stopped.add(key)
                if clear:
                    setattr(self, clear, None)
                    if clear == "miniapp_live":
                        self._bind_revocation_hooks(suppress=True)

        async with self._shutdown_lock:
            tg = self.telegram
            await _once("transport", tg, lambda x: x.shutdown(close_session=False))
            if self._delivery_task is not None:
                self._delivery_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._delivery_task
                self._delivery_task = None
            await _once("worker", self.worker, lambda x: x.stop(drain=self._worker_started))
            for key, attr, method, clear in (
                ("miniapp", "miniapp", "stop", "miniapp"),
                ("miniapp_live", "miniapp_live", "stop", "miniapp_live"),
                ("history", "history_worker", "stop", "history_worker"),
                ("app", "app", "stop", "bridge_server"),
                ("bot_session", "telegram", "close_session", None),
            ):
                await _once(
                    key, getattr(self, attr, None), lambda x, m=method: getattr(x, m)(), clear
                )
            await _once("db", self.db if self.db.conn is not None else None, lambda x: x.close())
            self._started, self._shutdown_complete = False, True

        if errors:
            raise errors[0]


def build_stage2_process(
    settings: Settings, *, enable_user_event_delivery: bool = True, **kwargs: Any
) -> Stage2Process:
    return Stage2Process(settings, enable_user_event_delivery=enable_user_event_delivery, **kwargs)
