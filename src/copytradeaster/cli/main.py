"""CLI dispatcher for the copy-trading engine and Stage 2 Telegram runtime."""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any

from copytradeaster.application import control as _control
from copytradeaster.cli import telegram_users as _tg
from copytradeaster.cli import wallet as _wallet
from copytradeaster.config import Settings
from copytradeaster.storage.database import Database
from copytradeaster.storage.history import HistoryScope
from copytradeaster.storage.repositories import AccountRepo, SettingsRepo

CommandHandler = Callable[[argparse.Namespace], Awaitable[int]]
build_close_plan, parse_wallet_file = _control.build_close_plan, _wallet.parse_wallet_file


def _err(msg: str, rc: int = 2) -> int:
    print(msg, file=sys.stderr)
    return rc


def _disable_core_dumps() -> None:
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except (ImportError, OSError, ValueError):
        pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="copytradeaster", description="AsterDex V3 copy-trade bot"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init-db", help="create/migrate SQLite DB")
    p_tg = sub.add_parser("telegram-user", help="manage Telegram allowlist")
    telegram_user_sub = p_tg.add_subparsers(dest="telegram_user_action", required=True)
    p_add = telegram_user_sub.add_parser("add", help="add USER by Telegram ID")
    p_add.add_argument("user_id")
    p_add.add_argument("--chat-id", default=None)
    telegram_user_sub.add_parser("list", help="list Telegram allowlist")
    for act in ("block", "unblock"):
        telegram_user_sub.add_parser(act, help=f"{act} Telegram user").add_argument("user_id")
    p_imp = sub.add_parser("import-wallet", help="import wallet.txt blocks")
    p_imp.add_argument("file", type=Path)
    p_imp.add_argument("--wipe", action="store_true")
    p_app = sub.add_parser("approve-builder", help="approveAgent+approveBuilder")
    p_app.add_argument("--accounts", default="all")
    p_app.add_argument("--max-fee-rate", default=None)
    sub.add_parser("run", help="run core engine")
    sub.add_parser("run-bot", help="run Stage 2 Telegram runtime")
    sub.add_parser("status", help="show engine status")
    sub.add_parser("reconcile", help="force reconcile sweep").add_argument(
        "--account", default=None
    )
    sub.add_parser("pause", help="pause new entries")
    sub.add_parser("resume", help="resume new entries")
    p_em = sub.add_parser("emergency-close-all", help="flatten followers")
    p_em.add_argument("--yes", action="store_true", required=True)
    p_fee = sub.add_parser("prove-builder-fee", help="measure Builder fee on testnet")
    p_fee.add_argument("--account", required=True)
    p_fee.add_argument("--symbol", default="BTCUSDT")
    p_fee.add_argument("--quantity", default="0.001")
    p_fee.add_argument("--yes", action="store_true", required=True)
    p_bf = sub.add_parser("backfill-income", help="import income older than 7d")
    p_bf.add_argument("--account", required=True)
    p_bf.add_argument("--days", type=int, default=30)
    return parser


def main() -> int:
    _disable_core_dumps()
    try:
        return asyncio.run(_dispatch(build_parser().parse_args()))
    except KeyboardInterrupt:
        return _err("interrupted", 130)
    except Exception as exc:
        return _err(f"error: {exc}", 1)


async def _dispatch(args: argparse.Namespace) -> int:
    fn = COMMAND_DISPATCH.get(args.command)
    return _err(f"unknown command {args.command}") if fn is None else await fn(args)


def _load_settings() -> Settings:
    return Settings()


@asynccontextmanager
async def _booted_app(
    cfg: Settings | None = None, *, followers: bool = False, filters: bool = False
) -> AsyncIterator[Any]:
    from copytradeaster.app import App

    app = App(_load_settings() if cfg is None else cfg)
    try:
        await app.db.connect()
        await app.db.migrate()
        await app.credentials.load()
        if followers:
            q = "SELECT * FROM accounts WHERE role='follower' AND enabled=1 ORDER BY id"
            for row in await app.db.fetchall(q):
                await app.follower_registry.publish_new(app.runtime_for_row(row))
        if filters:
            ex = await app.master_client.exchange_info(force=True)
            app._filters_cache = ex.tradable_filters()
        yield app
    finally:
        await app.stop()


async def _init_db() -> int:
    cfg = _load_settings()
    async with Database(cfg.db_path) as db:
        applied = await db.migrate()
    print(f"database ready at {cfg.db_path} (migrations applied: {applied})")
    return 0


async def _telegram_user_set_blocked(user_id: object, *, blocked: bool) -> int:
    return await _tg.telegram_user_set_blocked(
        user_id, blocked=blocked, load_settings=_load_settings
    )


async def _import_wallet(path: Path, wipe: bool = False) -> int:
    return await _wallet.import_wallet(path, wipe=wipe, load_settings=_load_settings)


async def _approve_builder(accounts: str, max_fee_rate: str | None) -> int:
    return await _wallet.approve_builder(accounts, max_fee_rate, load_settings=_load_settings)


async def _run() -> int:
    from copytradeaster.app import App

    await App(_load_settings()).run_until_stopped()
    return 0


async def _run_bot() -> int:
    from copytradeaster.application.engine import build_stage2_process

    await build_stage2_process(_load_settings()).run()
    return 0


async def _status() -> int:
    cfg = _load_settings()
    async with Database(cfg.db_path) as db:
        await db.migrate()
        keys = ("ready", "heartbeat_at", "degraded_active", "degraded_reason", "allow_new_entries")
        f = await SettingsRepo(db).get_flags(keys)
        hb_at = int(f["heartbeat_at"]) if f["heartbeat_at"] and f["heartbeat_at"].isdigit() else 0
        hb_age = max(int(time.time() * 1000) - hb_at, 0)
        stale_ms = max(2 * cfg.reconcile_interval_s, 30) * 1000
        ready = f["ready"] == "true" and hb_at > 0 and hb_age <= stale_ms
        st = "ready" if ready else ("stale" if f["ready"] == "true" else "stopped")
        deg = f["degraded_reason"] if f["degraded_active"] == "true" else "-"
        ent = "true" if f["allow_new_entries"] is None else f["allow_new_entries"]
        r, hb = "true" if ready else "false", hb_age if hb_at else "-"
        print(
            f"ready={r} runtime={st} heartbeat_age_ms={hb} degraded={deg} allow_new_entries={ent}"
        )
        for t in await db.fetchall(
            "SELECT * FROM copy_trades WHERE status='OPEN' ORDER BY trade_id"
        ):
            print(f"trade #{t['trade_id']} {t['symbol']} {t['pos_side']} opened {t['opened_at']}")
        q = "SELECT * FROM execution_commands ORDER BY updated_at DESC LIMIT 10"
        for c in await db.fetchall(q):
            e = c["last_error"] or ""
            print(f"cmd {c['command_key']} {c['kind']} {c['status']} attempts={c['attempts']} {e}")
        for a in await db.fetchall("SELECT id, role, label, enabled FROM accounts ORDER BY id"):
            print(f"account {a['id']} role={a['role']} enabled={a['enabled']}")
    return 0


async def _reconcile(account: str | None) -> int:
    cfg = _load_settings()
    if cfg.master_source == "signal_bridge":
        return _err(
            "refusing: CLI reconcile is unavailable when CT_MASTER_SOURCE=signal_bridge "
            "(no Aster 'main' master wallet; live reconciliation runs inside run-bot)."
        )
    async with _booted_app(cfg, followers=True, filters=True) as app:
        await app.projector.rebuild_full(app.master_client, "main")
        ids = [account] if account else None
        rep = await app.reconciler.reconcile(app.projector.state, account_ids=ids, reason="cli")
        for aid, created in rep.per_account.items():
            print(f"{aid}: commands created: {created}")
    return 0


async def _find_account(db: Database, account: str) -> Any:
    q = "SELECT id, role, label, identity_source FROM accounts WHERE id=? OR label=?"
    return await db.fetchone(q, (account, account))


async def _backfill_income(account: str, days: int) -> int:
    from copytradeaster.history.backfill import backfill_income
    from copytradeaster.history.reader import HistoryReader

    if not 1 <= days <= 365:
        return _err("refusing: --days must be between 1 and 365")
    async with _booted_app(followers=True) as app:
        if (row := await _find_account(app.db, account)) is None or str(row["role"]) != "follower":
            return _err(f"unknown follower account {account!r}")
        aid, now_ms = str(row["id"]), int(time.time() * 1000)
        scope = HistoryScope(aid, app.cfg.network_profile.name.lower())
        start_ms, rdr = now_ms - (7 + days) * 86_400_000, HistoryReader(app._client_for(aid))
        rep = await backfill_income(
            rdr, app.history, scope, start_ms=start_ms, end_ms=now_ms, now_ms=now_ms
        )
        for s in rep.steps:
            rng = f"{s.start_ms}-{s.end_ms}"
            print(f"income window {rng} rows={s.rows} requests={s.requests} complete={s.complete}")
        rng, stp = f"{rep.covered_from_ms}-{rep.covered_to_ms}", rep.stopped_at_ms
        print(
            f"covered {rng} rows={rep.rows} requests={rep.requests} "
            f"stopped_at={stp} reason={rep.reason}"
        )
        return 0 if stp is None else 1


async def _prove_builder_fee(account: str, symbol: str, quantity: str) -> int:
    from copytradeaster.history import builder_fee_proof as bfp

    cfg = _load_settings()
    if not cfg.is_testnet:
        return _err("refusing: builder-fee proof is a testnet measurement")
    if not (baddr := str(cfg.builder_address or "").strip()).startswith("0x"):
        return _err("refusing: CT_BUILDER_ADDRESS is not configured")
    async with _booted_app(cfg) as app:
        if (row := await _find_account(app.db, account)) is None:
            return _err(f"unknown account {account!r}")
        aid = str(row["id"])
        if str(row["identity_source"] or "") != "builder":
            return _err(f"account {aid} is not a Builder account; nothing to measure")
        cli = app._client_for(aid)
        entries = await cli.builder(aid)
        if not any(str(e.builder_address or "").casefold() == baddr.casefold() for e in entries):
            return _err(f"account {aid} has not approved builder {baddr[:10]}…")
        try:
            hedge = await cli.get_position_mode(aid)
            p = await bfp.measure_builder_fee_policy(
                client=cli,
                account_id=aid,
                symbol=symbol,
                quantity=Decimal(quantity),
                builder_address=baddr,
                fee_rate=Decimal(cfg.max_fee_rate),
                hedge=hedge,
            )
        except bfp.BuilderFeeProofError as exc:
            return _err(f"measurement failed: {exc}", 1)
        inc = ",".join(p.income_types)
        print(
            f"policy={p.policy} attributed={p.attributed_rate} control={p.control_rate} "
            f"feeRate={p.fee_rate} fills={p.attributed_fills}/{p.control_fills} income={inc}"
        )
        print(f"detail: {p.detail}")
        if p.policy != "included_in_commission" or not p.matches_fee_rate:
            print("policy not stamped: the measurement did not prove the expected delta")
            return 1
        stamp = bfp.policy_stamp(p, app.cfg.network_profile.name.lower())
        await AccountRepo(app.db).set_builder_fee_policy(aid, stamp)
        print(f"stamped account_id={aid} policy={stamp}")
        return 0


async def _set_pause(paused: bool) -> int:
    async with Database(_load_settings().db_path) as db:
        await db.migrate()
        flags = {"allow_new_entries": "false"}
        if not paused:
            flags = {"allow_new_entries": "true", "emergency_active": "false"}
        await SettingsRepo(db).set_flags(flags)
    print("paused" if paused else "resumed")
    return 0


async def _emergency_close_all() -> int:
    from copytradeaster.application.adapters import AppEmergencyStateAdapter

    async with _booted_app(followers=True, filters=True) as app:
        ctrl = _control.EmergencyController(
            lifecycle_factory=app.follower_lifecycle,
            executor=app.executor,
            state=AppEmergencyStateAdapter(app),
        )
        rep = await ctrl.emergency_global(f.account_id for f in app.followers)
        for acc in rep.accounts:
            st, aid = "flat" if acc.success else f"failed:{acc.failure.value}", acc.account_id
            print(f"[{aid}] emergency {st}; passes={acc.passes} flat_proofs={acc.flat_proofs}")
        outcome = "flat verified twice" if rep.success else "FAILED"
        print(f"emergency operation {rep.operation_id}: {outcome}; entries remain paused")
        return 0 if rep.success else 1


async def _dispatch_tg(args: argparse.Namespace) -> int:
    fn = _TG_DISPATCH.get(args.telegram_user_action)
    return _err("error: unknown telegram-user action") if fn is None else await fn(args)


async def _yes(args: argparse.Namespace, call: Callable[[], Awaitable[int]]) -> int:
    return _err("refusing without --yes") if not args.yes else await call()


_TG_DISPATCH: dict[str, CommandHandler] = {
    "add": lambda a: _tg.telegram_user_add(a.user_id, a.chat_id, load_settings=_load_settings),
    "list": lambda _a: _tg.telegram_user_list(load_settings=_load_settings),
    "block": lambda a: _telegram_user_set_blocked(a.user_id, blocked=True),
    "unblock": lambda a: _telegram_user_set_blocked(a.user_id, blocked=False),
}
COMMAND_DISPATCH: dict[str, CommandHandler] = {
    "init-db": lambda _a: _init_db(),
    "telegram-user": _dispatch_tg,
    "import-wallet": lambda a: _import_wallet(a.file, wipe=a.wipe),
    "approve-builder": lambda a: _approve_builder(a.accounts, a.max_fee_rate),
    "run": lambda _a: _run(),
    "run-bot": lambda _a: _run_bot(),
    "status": lambda _a: _status(),
    "reconcile": lambda a: _reconcile(a.account),
    "pause": lambda _a: _set_pause(True),
    "resume": lambda _a: _set_pause(False),
    "emergency-close-all": lambda a: _yes(a, _emergency_close_all),
    "backfill-income": lambda a: _backfill_income(a.account, a.days),
    "prove-builder-fee": lambda a: _yes(
        a, lambda: _prove_builder_fee(a.account, a.symbol, a.quantity)
    ),
}

if __name__ == "__main__":
    raise SystemExit(main())
