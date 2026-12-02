"""Unit tests for ADR 0004 External Close classification and Re-Entry Prompt lifecycle."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from copytradeaster.application.models import (
    AuthorizationError,
    ConfirmationExpiredError,
    GlobalPauseActiveError,
    StaleOperationError,
)
from copytradeaster.application.service import UserApplicationService
from copytradeaster.domain.models import (
    PositionKey,
    PositionState,
    PosSide,
    ProtectiveOrder,
    RiskPolicy,
    Side,
)
from copytradeaster.master.projector import MasterState
from copytradeaster.notifications.models import NotificationEvent
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import (
    AccountRepo,
    CommandRepo,
    CopyTradeRepo,
    OrderLinkRepo,
    ReentryPromptRepo,
    SettingsRepo,
    SyncBasisRepo,
    TelegramUserRepo,
)
from copytradeaster.trading.coordinator import Coordinator, FollowerRuntime
from copytradeaster.trading.executor import Executor
from copytradeaster.trading.external_close import (
    ExternalCloseCategory,
    ExternalCloseCause,
    classify_external_close_cause,
)
from copytradeaster.trading.leverage import LeverageManager
from copytradeaster.trading.reconciler import Reconciler
from copytradeaster.trading.registry import FollowerRegistry
from tests.integration.fake_aster import FakeAster, FakeOrder, btc_filters


def _master_btc(
    *,
    qty: str = "1.0",
    entry: str = "100000",
    mark: str | None = None,
    leverage: int = 50,
    pos_side: PosSide = PosSide.BOTH,
    deposit_share: str = "0.25",
    stop: str | None = "98500",
    tp: str | None = "105000",
) -> PositionState:
    key = PositionKey("BTCUSDT", pos_side)
    qty_dec = D(qty)
    close_side = (
        Side.SELL
        if (pos_side == PosSide.LONG or (pos_side == PosSide.BOTH and qty_dec > 0))
        else Side.BUY
    )
    stop_order = (
        ProtectiveOrder(
            client_order_id="m-sl-btc",
            order_id=1,
            type="STOP_MARKET",
            side=close_side,
            stop_price=D(stop),
            reduce_only=pos_side == PosSide.BOTH,
            close_position=True,
            working_type="MARK_PRICE",
        )
        if stop is not None
        else None
    )
    tp_order = (
        ProtectiveOrder(
            client_order_id="m-tp-btc",
            order_id=2,
            type="TAKE_PROFIT_MARKET",
            side=close_side,
            stop_price=D(tp),
            reduce_only=pos_side == PosSide.BOTH,
            close_position=True,
            working_type="MARK_PRICE",
        )
        if tp is not None
        else None
    )
    return PositionState(
        key=key,
        qty=qty_dec,
        entry_price=D(entry),
        leverage=leverage,
        mark_price=D(mark if mark is not None else entry),
        liquidation_price=D("0"),
        stop=stop_order,
        take_profit=tp_order,
        margin_type="ISOLATED",
        deposit_share=D(deposit_share),
    )


class _ReentryRuntimeStub:
    """Minimal Stage2RuntimeAdapter stub wired to the real SQLite DB and Reconciler."""

    testnet = True
    ready = True

    def __init__(self, db: Database, reconciler: Reconciler, master_box: list[MasterState]) -> None:
        self.db = db
        self._reconciler = reconciler
        self._master_box = master_box
        self.reconciled_accounts: list[str] = []

    async def reconcile_account(self, account_id: str) -> None:
        self.reconciled_accounts.append(account_id)
        await self._reconciler.reconcile(self._master_box[0], reason="reentry_confirm")

    async def current_master_state(self) -> MasterState:
        return self._master_box[0]


async def _build_stack(
    tmp_path,
    *,
    reentry_prompt_enabled: bool = True,
    reentry_prompt_ttl_s: int = 600,
    allow_naked_positions: bool = True,
    auto_reentry_on_stop_out: bool = False,
    auto_reentry_max_attempts_per_episode: int = 3,
    auto_reentry_cooldown_s: int = 30,
    owner_user_id: int = 777,
    clock_box: list[datetime] | None = None,
):
    tmp_path.mkdir(parents=True, exist_ok=True)
    db = Database(tmp_path / "reentry.sqlite3")
    await db.connect()
    await db.migrate()

    fake = FakeAster(fill_price=D("100000"))
    fake.deduct_used_margin = True
    fake.add_account("main", D("10000"))
    fake.add_account("copyc1", D("1000"))
    fake.symbol_prices["BTCUSDT"] = D("100000")
    fake.max_leverages["BTCUSDT"] = 100
    filters_map = {"BTCUSDT": btc_filters()}

    await AccountRepo(db).upsert(
        "copyc1", "follower", "copyc1", "0x1111111111111111111111111111111111111111"
    )
    await TelegramUserRepo(db).upsert(owner_user_id, owner_user_id, account_id="copyc1")
    settings = SettingsRepo(db)
    await settings.upsert_policy(
        RiskPolicy(
            risk_percent=D("0.01"),
            max_leverage=50,
            max_entry_deviation_pct=D("0.05"),
        ),
        "copyc1",
    )

    commands = CommandRepo(db)
    trades = CopyTradeRepo(db)
    links = OrderLinkRepo(db)
    basis = SyncBasisRepo(db)
    prompts = ReentryPromptRepo(db)
    events: list[NotificationEvent] = []

    async def collect_event(event: NotificationEvent) -> None:
        events.append(event)

    fr = FollowerRuntime(account_id="copyc1", client=fake, identity=None)
    registry = FollowerRegistry([fr])
    executor = Executor(lambda _aid: fake, commands, links, {}, settings=settings)
    leverage = LeverageManager(
        client_for=lambda _aid: fake,
        symbols=("BTCUSDT",),
        accounts=lambda: ["copyc1"],
        catalog_account="main",
        pacing_s=0.0,
    )
    coordinator = Coordinator(
        followers=registry,
        settings=settings,
        executor=executor,
        trades=trades,
        links=links,
        filters_provider=lambda: filters_map,
        app_flags=settings,
        symbol_whitelist=["BTCUSDT"],
        fee_buffer_pct=D("0.001"),
        working_type="MARK_PRICE",
        notifier=collect_event,
        basis=basis,
        leverage=leverage,
        sizing_mode="deposit_share",
        allow_naked_positions=allow_naked_positions,
        reentry_prompt_enabled=reentry_prompt_enabled,
        reentry_prompt_ttl_s=reentry_prompt_ttl_s,
        reentry_prompts=prompts,
        auto_reentry_on_stop_out=auto_reentry_on_stop_out,
        auto_reentry_max_attempts_per_episode=auto_reentry_max_attempts_per_episode,
        auto_reentry_cooldown_s=auto_reentry_cooldown_s,
    )
    reconciler = Reconciler(coordinator)
    master_box: list[MasterState] = [
        MasterState(available_usdt=D("7500"), equity_usdt=D("10000"), positions={})
    ]
    runtime = _ReentryRuntimeStub(db, reconciler, master_box)
    now_box = clock_box if clock_box is not None else [datetime.now(UTC)]
    service = UserApplicationService(
        runtime,  # type: ignore[arg-type]
        clock=lambda: now_box[0],
    )
    return SimpleNamespace(
        db=db,
        fake=fake,
        settings=settings,
        commands=commands,
        trades=trades,
        links=links,
        basis=basis,
        prompts=prompts,
        events=events,
        coordinator=coordinator,
        reconciler=reconciler,
        master_box=master_box,
        runtime=runtime,
        service=service,
        owner_user_id=owner_user_id,
        now_box=now_box,
    )


async def test_manual_external_close_stays_latched_and_emits_zero_reentry_prompt(tmp_path):
    stack = await _build_stack(tmp_path, reentry_prompt_enabled=True)
    try:
        pos = _master_btc()
        trade_id = await stack.trades.open_trade("BTCUSDT", "BOTH", None, direction=1)
        master = MasterState(
            available_usdt=D("7500"), equity_usdt=D("10000"), positions={pos.key: pos}
        )
        stack.master_box[0] = master
        await stack.reconciler.reconcile(master, reason="open")
        assert stack.fake.positions[("copyc1", "BTCUSDT:BOTH")] == D("0.125")

        # User manually closes position on AsterDex (ordinary market close, NOT SL/TP/liquidation).
        stack.fake.positions.pop(("copyc1", "BTCUSDT:BOTH"), None)
        stack.fake.entry_prices.pop(("copyc1", "BTCUSDT:BOTH"), None)
        stack.fake._seq += 1
        stack.fake.orders["copyc1|manual-web-close"] = FakeOrder(
            symbol="BTCUSDT",
            side=Side.SELL,
            type="MARKET",
            orig_qty=D("0.125"),
            executed_qty=D("0.125"),
            status="FILLED",
            position_side=PosSide.BOTH,
            client_order_id="manual-web-close",
            order_id=stack.fake._seq,
            update_seq=stack.fake._seq,
        )

        for sweep in range(3):
            await stack.reconciler.reconcile(master, reason=f"manual-sweep-{sweep}")

        # Follower remains latched flat and NEVER emits a Re-Entry Prompt.
        assert ("copyc1", "BTCUSDT:BOTH") not in stack.fake.positions
        row = await stack.basis.get("copyc1", "BTCUSDT", "BOTH")
        assert row is not None
        assert int(row["episode_trade_id"]) == trade_id
        assert int(row["external_close_blocked"]) == 1
        assert int(row["own_protective_filled"]) == 0
        reentry_events = [e for e in stack.events if e.kind == "REENTRY_PROMPT"]
        assert reentry_events == []
        assert await stack.prompts.latest_for_leg("copyc1", "BTCUSDT", "BOTH", trade_id) is None
    finally:
        await stack.db.close()


async def test_own_sl_fill_emits_exactly_one_reentry_prompt_deduped_across_three_sweeps(tmp_path):
    stack = await _build_stack(tmp_path, reentry_prompt_enabled=True)
    try:
        pos = _master_btc(stop="98500", tp="105000", deposit_share="0.25")
        trade_id = await stack.trades.open_trade("BTCUSDT", "BOTH", None, direction=1)
        master = MasterState(
            available_usdt=D("7500"), equity_usdt=D("10000"), positions={pos.key: pos}
        )
        stack.master_box[0] = master
        await stack.reconciler.reconcile(master, reason="open")
        assert stack.fake.positions[("copyc1", "BTCUSDT:BOTH")] == D("0.125")

        # Local stop-loss fills on follower while leader stays open.
        stack.fake.trigger_stop_fill("copyc1")
        assert ("copyc1", "BTCUSDT:BOTH") not in stack.fake.positions

        for sweep in range(3):
            await stack.reconciler.reconcile(master, reason=f"sl-sweep-{sweep}")

        # Automatic re-entry stays OFF across all 3 sweeps.
        assert ("copyc1", "BTCUSDT:BOTH") not in stack.fake.positions
        reentry_events = [e for e in stack.events if e.kind == "REENTRY_PROMPT"]
        assert len(reentry_events) == 1
        evt = reentry_events[0]
        assert evt.action == "reentry_prompt"
        assert evt.trade_ref is not None
        assert evt.metadata is not None
        assert evt.metadata["account_id"] == "copyc1"
        assert evt.metadata["symbol"] == "BTCUSDT"
        assert evt.metadata["pos_side"] == "BOTH"
        assert evt.metadata["trade_id"] == trade_id
        assert evt.metadata["cause"] == "SL"
        assert evt.metadata["leader_entry"] == "100000"
        assert evt.metadata["leader_sl"] == "98500"
        assert evt.metadata["leader_tp"] == "105000"
        assert evt.metadata["deposit_share"] == "0.25"
        assert "стоп-лосс" in evt.text.lower()

        row = await stack.basis.get("copyc1", "BTCUSDT", "BOTH")
        assert row is not None
        assert int(row["own_protective_filled"]) == 1
        assert row["own_protective_cause"] == "SL"
        assert int(row["reentry_prompted_trade_id"]) == trade_id
    finally:
        await stack.db.close()


@pytest.mark.parametrize(
    ("liq_type", "liq_coid"),
    [
        ("LIQUIDATION", "liq-order-901"),
        ("LIMIT", "autoclose-1764231234567"),
        ("MARKET", "adl_autoclose_99"),
    ],
)
async def test_exchange_liquidation_and_adl_emit_reentry_prompt_and_hold_flat(
    tmp_path, liq_type: str, liq_coid: str
):
    stack = await _build_stack(tmp_path, reentry_prompt_enabled=True)
    try:
        # Naked position (no SL) so liquidation is the only exit provenance.
        pos = _master_btc(stop=None, tp=None, deposit_share="0.20")
        trade_id = await stack.trades.open_trade("BTCUSDT", "BOTH", None, direction=1)
        master = MasterState(
            available_usdt=D("8000"), equity_usdt=D("10000"), positions={pos.key: pos}
        )
        stack.master_box[0] = master
        await stack.reconciler.reconcile(master, reason="open-naked")
        assert stack.fake.positions[("copyc1", "BTCUSDT:BOTH")] == D("0.100")

        # Simulate exchange liquidation / ADL closing the follower leg.
        stack.fake.positions.pop(("copyc1", "BTCUSDT:BOTH"), None)
        stack.fake.entry_prices.pop(("copyc1", "BTCUSDT:BOTH"), None)
        stack.fake._seq += 1
        stack.fake.orders[f"copyc1|{liq_coid}"] = FakeOrder(
            symbol="BTCUSDT",
            side=Side.SELL,
            type=liq_type,
            orig_qty=D("0.100"),
            executed_qty=D("0.100"),
            status="FILLED",
            position_side=PosSide.BOTH,
            client_order_id=liq_coid,
            order_id=stack.fake._seq,
            update_seq=stack.fake._seq,
        )

        for sweep in range(3):
            await stack.reconciler.reconcile(master, reason=f"liq-sweep-{sweep}")

        assert ("copyc1", "BTCUSDT:BOTH") not in stack.fake.positions
        reentry_events = [e for e in stack.events if e.kind == "REENTRY_PROMPT"]
        assert len(reentry_events) == 1
        assert reentry_events[0].metadata is not None
        assert reentry_events[0].metadata["cause"] == "LIQUIDATION"
        assert reentry_events[0].metadata["trade_id"] == trade_id
        assert "ликвидация" in reentry_events[0].text.lower()
    finally:
        await stack.db.close()


async def test_unreadable_exchange_history_fails_closed_to_manual_with_zero_prompt(
    tmp_path, monkeypatch
):
    stack = await _build_stack(tmp_path, reentry_prompt_enabled=True)
    try:
        pos = _master_btc(stop=None, tp=None)
        await stack.trades.open_trade("BTCUSDT", "BOTH", None, direction=1)
        master = MasterState(
            available_usdt=D("7500"), equity_usdt=D("10000"), positions={pos.key: pos}
        )
        stack.master_box[0] = master
        await stack.reconciler.reconcile(master, reason="open")

        stack.fake.positions.pop(("copyc1", "BTCUSDT:BOTH"), None)

        async def broken_all_orders(*_args, **_kwargs):
            raise TimeoutError("exchange history unavailable")

        monkeypatch.setattr(stack.fake, "all_orders", broken_all_orders)
        await stack.reconciler.reconcile(master, reason="history-down")

        # Must fail closed to MANUAL_EXTERNAL_CLOSE and emit ZERO prompt.
        row = await stack.basis.get("copyc1", "BTCUSDT", "BOTH")
        assert row is not None
        assert int(row["external_close_blocked"]) == 1
        assert int(row["own_protective_filled"]) == 0
        assert [e for e in stack.events if e.kind == "REENTRY_PROMPT"] == []
    finally:
        await stack.db.close()


async def test_confirm_reentry_clears_latch_and_reenters_immediately_and_supports_fresh_stopout(
    tmp_path,
):
    stack = await _build_stack(tmp_path, reentry_prompt_enabled=True)
    try:
        pos = _master_btc(stop="98500", tp="105000", deposit_share="0.25")
        trade_id = await stack.trades.open_trade("BTCUSDT", "BOTH", None, direction=1)
        master = MasterState(
            available_usdt=D("7500"), equity_usdt=D("10000"), positions={pos.key: pos}
        )
        stack.master_box[0] = master
        await stack.reconciler.reconcile(master, reason="open")
        assert stack.fake.positions[("copyc1", "BTCUSDT:BOTH")] == D("0.125")

        # Follower SL hits -> stays flat + emits ONE prompt.
        stack.fake.trigger_stop_fill("copyc1")
        await stack.reconciler.reconcile(master, reason="sl-hit")
        assert ("copyc1", "BTCUSDT:BOTH") not in stack.fake.positions
        reentry_events = [e for e in stack.events if e.kind == "REENTRY_PROMPT"]
        assert len(reentry_events) == 1
        token = str(reentry_events[0].trade_ref)

        # Operator confirms re-entry directly through UserApplicationService (no Telegram Bot API).
        decision = await stack.service.confirm_reentry(stack.owner_user_id, token)
        assert decision.decision == "confirmed"
        assert decision.account_id == "copyc1"
        assert decision.symbol == "BTCUSDT"
        assert decision.trade_id == trade_id
        assert stack.runtime.reconciled_accounts == ["copyc1"]

        # Follower immediately re-entered at current Deposit Share (0.125 BTC) with fresh SL/TP!
        assert stack.fake.positions[("copyc1", "BTCUSDT:BOTH")] == D("0.125")
        open_orders = await stack.fake.open_orders("copyc1", "BTCUSDT")
        assert {o.type for o in open_orders} == {"STOP_MARKET", "TAKE_PROFIT_MARKET"}

        # Replay of the same token is strictly rejected.
        with pytest.raises(ConfirmationExpiredError):
            await stack.service.confirm_reentry(stack.owner_user_id, token)

        # Steady-state sweep emits NO extra prompt.
        await stack.reconciler.reconcile(master, reason="post-reentry-steady")
        assert len([e for e in stack.events if e.kind == "REENTRY_PROMPT"]) == 1

        # A fresh stop-out on the new stop in the same episode emits a generation-1 prompt!
        stack.fake.trigger_stop_fill("copyc1")
        await stack.reconciler.reconcile(master, reason="second-sl-hit")
        assert ("copyc1", "BTCUSDT:BOTH") not in stack.fake.positions
        reentry_events = [e for e in stack.events if e.kind == "REENTRY_PROMPT"]
        assert len(reentry_events) == 2
        assert reentry_events[1].trade_ref != token
        assert reentry_events[1].metadata is not None
        assert reentry_events[1].metadata["generation"] == 1
    finally:
        await stack.db.close()


async def test_confirm_reentry_after_liquidation_reenters_without_relatching_old_liq(tmp_path):
    stack = await _build_stack(tmp_path, reentry_prompt_enabled=True)
    try:
        pos = _master_btc(stop=None, tp=None, deposit_share="0.20")
        await stack.trades.open_trade("BTCUSDT", "BOTH", None, direction=1)
        master = MasterState(
            available_usdt=D("8000"), equity_usdt=D("10000"), positions={pos.key: pos}
        )
        stack.master_box[0] = master
        await stack.reconciler.reconcile(master, reason="open")

        stack.fake.positions.pop(("copyc1", "BTCUSDT:BOTH"), None)
        stack.fake._seq += 1
        stack.fake.orders["copyc1|autoclose-500"] = FakeOrder(
            symbol="BTCUSDT",
            side=Side.SELL,
            type="LIQUIDATION",
            orig_qty=D("0.100"),
            executed_qty=D("0.100"),
            status="FILLED",
            position_side=PosSide.BOTH,
            client_order_id="autoclose-500",
            order_id=stack.fake._seq,
            update_seq=stack.fake._seq,
        )
        await stack.reconciler.reconcile(master, reason="liq")
        token = str([e for e in stack.events if e.kind == "REENTRY_PROMPT"][0].trade_ref)

        decision = await stack.service.confirm_reentry(stack.owner_user_id, token)
        assert decision.decision == "confirmed"
        assert decision.cause == "LIQUIDATION"
        assert stack.fake.positions[("copyc1", "BTCUSDT:BOTH")] == D("0.100")
    finally:
        await stack.db.close()


async def test_confirm_reentry_rejects_stale_trade_when_leader_closed(tmp_path):
    stack = await _build_stack(tmp_path, reentry_prompt_enabled=True)
    try:
        pos = _master_btc()
        trade_id = await stack.trades.open_trade("BTCUSDT", "BOTH", None, direction=1)
        master = MasterState(
            available_usdt=D("7500"), equity_usdt=D("10000"), positions={pos.key: pos}
        )
        stack.master_box[0] = master
        await stack.reconciler.reconcile(master, reason="open")

        stack.fake.trigger_stop_fill("copyc1")
        await stack.reconciler.reconcile(master, reason="sl")
        token = str([e for e in stack.events if e.kind == "REENTRY_PROMPT"][0].trade_ref)

        # Leader closes the episode before the operator clicks confirm.
        await stack.trades.close_trade(trade_id)
        stack.master_box[0] = MasterState(
            available_usdt=D("10000"), equity_usdt=D("10000"), positions={}
        )

        with pytest.raises(StaleOperationError):
            await stack.service.confirm_reentry(stack.owner_user_id, token)

        assert stack.runtime.reconciled_accounts == []
        assert ("copyc1", "BTCUSDT:BOTH") not in stack.fake.positions
        stored = await stack.prompts.get(token)
        assert stored is not None and stored.status == "EXPIRED"
    finally:
        await stack.db.close()


async def test_skip_reentry_keeps_episode_latch_intact_and_rejects_replay(tmp_path):
    stack = await _build_stack(tmp_path, reentry_prompt_enabled=True)
    try:
        pos = _master_btc()
        trade_id = await stack.trades.open_trade("BTCUSDT", "BOTH", None, direction=1)
        master = MasterState(
            available_usdt=D("7500"), equity_usdt=D("10000"), positions={pos.key: pos}
        )
        stack.master_box[0] = master
        await stack.reconciler.reconcile(master, reason="open")

        stack.fake.trigger_stop_fill("copyc1")
        await stack.reconciler.reconcile(master, reason="sl")
        token = str([e for e in stack.events if e.kind == "REENTRY_PROMPT"][0].trade_ref)

        decision = await stack.service.skip_reentry(stack.owner_user_id, token)
        assert decision.decision == "skipped"
        assert decision.trade_id == trade_id
        assert stack.runtime.reconciled_accounts == []

        # Latch stays intact on subsequent sweeps and ZERO extra prompts are sent.
        await stack.reconciler.reconcile(master, reason="after-skip")
        assert ("copyc1", "BTCUSDT:BOTH") not in stack.fake.positions
        assert await stack.basis.is_own_protective_filled("copyc1", "BTCUSDT", "BOTH", trade_id)
        assert len([e for e in stack.events if e.kind == "REENTRY_PROMPT"]) == 1

        # Token cannot be replayed for confirm or skip.
        with pytest.raises(ConfirmationExpiredError):
            await stack.service.confirm_reentry(stack.owner_user_id, token)
        with pytest.raises(ConfirmationExpiredError):
            await stack.service.skip_reentry(stack.owner_user_id, token)
    finally:
        await stack.db.close()


async def test_reentry_prompt_disabled_emits_zero_prompts_and_keeps_latch(tmp_path):
    stack = await _build_stack(tmp_path, reentry_prompt_enabled=False)
    try:
        pos = _master_btc()
        trade_id = await stack.trades.open_trade("BTCUSDT", "BOTH", None, direction=1)
        master = MasterState(
            available_usdt=D("7500"), equity_usdt=D("10000"), positions={pos.key: pos}
        )
        stack.master_box[0] = master
        await stack.reconciler.reconcile(master, reason="open")

        stack.fake.trigger_stop_fill("copyc1")
        for sweep in range(3):
            await stack.reconciler.reconcile(master, reason=f"disabled-sweep-{sweep}")

        assert ("copyc1", "BTCUSDT:BOTH") not in stack.fake.positions
        assert await stack.basis.is_own_protective_filled("copyc1", "BTCUSDT", "BOTH", trade_id)
        assert [e for e in stack.events if e.kind == "REENTRY_PROMPT"] == []
        assert await stack.prompts.latest_for_leg("copyc1", "BTCUSDT", "BOTH", trade_id) is None
    finally:
        await stack.db.close()


async def test_confirm_reentry_rejects_paused_account_global_pause_wrong_user_and_expired(tmp_path):
    now_box = [datetime.now(UTC)]
    stack = await _build_stack(
        tmp_path,
        reentry_prompt_enabled=True,
        reentry_prompt_ttl_s=600,
        clock_box=now_box,
    )
    try:
        # Register second user owning another account to verify cross-user isolation.
        await AccountRepo(stack.db).upsert(
            "copyc2", "follower", "copyc2", "0x2222222222222222222222222222222222222222"
        )
        await TelegramUserRepo(stack.db).upsert(888, 888, account_id="copyc2")

        pos = _master_btc()
        trade_id = await stack.trades.open_trade("BTCUSDT", "BOTH", None, direction=1)
        master = MasterState(
            available_usdt=D("7500"), equity_usdt=D("10000"), positions={pos.key: pos}
        )
        stack.master_box[0] = master
        await stack.reconciler.reconcile(master, reason="open")

        stack.fake.trigger_stop_fill("copyc1")
        await stack.reconciler.reconcile(master, reason="sl")
        token = str([e for e in stack.events if e.kind == "REENTRY_PROMPT"][0].trade_ref)

        # Wrong user is rejected WITHOUT burning the owner's token.
        with pytest.raises(AuthorizationError):
            await stack.service.confirm_reentry(888, token)
        stored = await stack.prompts.get(token)
        assert stored is not None and stored.status == "PENDING"

        # Account paused rejects confirm safely.
        await stack.settings.patch_policy("copyc1", allow_new_entries=False)
        with pytest.raises(StaleOperationError):
            await stack.service.confirm_reentry(stack.owner_user_id, token)
        await stack.settings.patch_policy("copyc1", allow_new_entries=True)

        # Global pause rejects confirm safely.
        await stack.settings.set_flag("allow_new_entries", "false")
        with pytest.raises(GlobalPauseActiveError):
            await stack.service.confirm_reentry(stack.owner_user_id, token)
        await stack.settings.set_flag("allow_new_entries", "true")

        # Expired token rejects safely.
        now_box[0] = datetime.now(UTC) + timedelta(seconds=601)
        with pytest.raises(ConfirmationExpiredError):
            await stack.service.confirm_reentry(stack.owner_user_id, token)
        assert stack.runtime.reconciled_accounts == []

        # clear_episode_reentry_block refuses wrong trade_id and only clears exact trade_id.
        assert not await stack.basis.clear_episode_reentry_block(
            "copyc1", "BTCUSDT", "BOTH", trade_id + 999
        )
        assert await stack.basis.is_own_protective_filled("copyc1", "BTCUSDT", "BOTH", trade_id)
    finally:
        await stack.db.close()


async def test_prior_episode_liquidation_does_not_misclassify_later_manual_close(tmp_path):
    stack = await _build_stack(tmp_path, reentry_prompt_enabled=True)
    try:
        # Episode 1 had a liquidation order (order_id=1).
        t1 = await stack.trades.open_trade("BTCUSDT", "BOTH", None, direction=1)
        stack.fake._seq += 1
        stack.fake.orders["copyc1|autoclose-ep1"] = FakeOrder(
            symbol="BTCUSDT",
            side=Side.SELL,
            type="LIQUIDATION",
            orig_qty=D("0.1"),
            executed_qty=D("0.1"),
            status="FILLED",
            position_side=PosSide.BOTH,
            client_order_id="autoclose-ep1",
            order_id=stack.fake._seq,
            update_seq=stack.fake._seq,
        )
        await stack.trades.close_trade(t1)

        # Episode 2 opens (order_id=2 > 1), then user closes manually.
        pos = _master_btc(stop=None, tp=None)
        t2 = await stack.trades.open_trade("BTCUSDT", "BOTH", None, direction=1)
        master = MasterState(
            available_usdt=D("7500"), equity_usdt=D("10000"), positions={pos.key: pos}
        )
        stack.master_box[0] = master
        await stack.reconciler.reconcile(master, reason="ep2-open")
        assert stack.fake.positions[("copyc1", "BTCUSDT:BOTH")] == D("0.125")

        stack.fake.positions.pop(("copyc1", "BTCUSDT:BOTH"), None)
        classification = await classify_external_close_cause(
            "copyc1",
            pos.key,
            basis=stack.basis,
            trades=stack.trades,
            links=stack.links,
            client_lookup=lambda _aid: stack.fake,
            previous_qty=D("0.125"),
        )
        assert classification.category is ExternalCloseCategory.MANUAL_EXTERNAL_CLOSE
        assert classification.cause is ExternalCloseCause.MANUAL
        assert classification.trade_id == t2
    finally:
        await stack.db.close()


async def test_partial_liquidation_then_manual_close_stays_manual_with_zero_prompt(tmp_path):
    """P0 regression: partial liquidation (0.01) followed by user manual close (0.09)
    must classify as MANUAL_EXTERNAL_CLOSE and NEVER emit a Re-Entry Prompt."""
    stack = await _build_stack(tmp_path, reentry_prompt_enabled=True)
    try:
        pos = _master_btc(stop=None, tp=None, deposit_share="0.20")
        trade_id = await stack.trades.open_trade("BTCUSDT", "BOTH", None, direction=1)
        master = MasterState(
            available_usdt=D("8000"), equity_usdt=D("10000"), positions={pos.key: pos}
        )
        stack.master_box[0] = master
        await stack.reconciler.reconcile(master, reason="open")
        assert stack.fake.positions[("copyc1", "BTCUSDT:BOTH")] == D("0.100")

        # Partial liquidation closes 0.01, leaving 0.09 open.
        stack.fake.positions[("copyc1", "BTCUSDT:BOTH")] = D("0.090")
        stack.fake._seq += 1
        stack.fake.orders["copyc1|autoclose-partial"] = FakeOrder(
            symbol="BTCUSDT",
            side=Side.SELL,
            type="LIQUIDATION",
            orig_qty=D("0.010"),
            executed_qty=D("0.010"),
            status="FILLED",
            position_side=PosSide.BOTH,
            client_order_id="autoclose-partial",
            order_id=stack.fake._seq,
            update_seq=stack.fake._seq,
        )
        await stack.basis.observe_episode_qty(
            "copyc1", "BTCUSDT", "BOTH", trade_id, D("0.090"), None
        )

        # Even before manual order appears, partial liq (0.01) cannot cover previous_qty (0.09).
        under_covered = await classify_external_close_cause(
            "copyc1",
            pos.key,
            basis=stack.basis,
            trades=stack.trades,
            links=stack.links,
            client_lookup=lambda _aid: stack.fake,
            previous_qty=D("0.090"),
        )
        assert under_covered.category is ExternalCloseCategory.MANUAL_EXTERNAL_CLOSE
        assert under_covered.cause is ExternalCloseCause.MANUAL

        # User manually market-closes the remaining 0.09 on AsterDex.
        stack.fake.positions.pop(("copyc1", "BTCUSDT:BOTH"), None)
        stack.fake.entry_prices.pop(("copyc1", "BTCUSDT:BOTH"), None)
        stack.fake._seq += 1
        stack.fake.orders["copyc1|manual-close-rem"] = FakeOrder(
            symbol="BTCUSDT",
            side=Side.SELL,
            type="MARKET",
            orig_qty=D("0.090"),
            executed_qty=D("0.090"),
            status="FILLED",
            position_side=PosSide.BOTH,
            client_order_id="manual-close-rem",
            order_id=stack.fake._seq,
            update_seq=stack.fake._seq,
        )

        for sweep in range(3):
            await stack.reconciler.reconcile(master, reason=f"partial-liq-manual-{sweep}")

        row = await stack.basis.get("copyc1", "BTCUSDT", "BOTH")
        assert row is not None
        assert int(row["external_close_blocked"]) == 1
        assert int(row["own_protective_filled"]) == 0
        assert [e for e in stack.events if e.kind == "REENTRY_PROMPT"] == []
    finally:
        await stack.db.close()


async def test_missing_open_anchor_with_zero_update_time_fails_closed_to_manual(tmp_path):
    """P1 regression: when min_order_id == 0 (no MARKET_OPEN in all_orders window),
    a liquidation order with update_time == 0 must fail closed to MANUAL_EXTERNAL_CLOSE."""
    stack = await _build_stack(tmp_path, reentry_prompt_enabled=True)
    try:
        pos = _master_btc(stop=None, tp=None, deposit_share="0.20")
        trade_id = await stack.trades.open_trade("BTCUSDT", "BOTH", None, direction=1)
        await stack.basis.observe_episode_qty(
            "copyc1", "BTCUSDT", "BOTH", trade_id, D("0.100"), None
        )

        # No bot MARKET_OPEN order exists in all_orders (min_order_id == 0),
        # and the liquidation order carries update_time == 0.
        stack.fake._seq += 1
        stack.fake.orders["copyc1|autoclose-zero-ts"] = FakeOrder(
            symbol="BTCUSDT",
            side=Side.SELL,
            type="LIQUIDATION",
            orig_qty=D("0.100"),
            executed_qty=D("0.100"),
            status="FILLED",
            position_side=PosSide.BOTH,
            client_order_id="autoclose-zero-ts",
            order_id=stack.fake._seq,
            update_time=0,
            update_seq=stack.fake._seq,
        )

        stale_ts_result = await classify_external_close_cause(
            "copyc1",
            pos.key,
            basis=stack.basis,
            trades=stack.trades,
            links=stack.links,
            client_lookup=lambda _aid: stack.fake,
            previous_qty=D("0.100"),
        )
        assert stale_ts_result.category is ExternalCloseCategory.MANUAL_EXTERNAL_CLOSE
        assert stale_ts_result.cause is ExternalCloseCause.MANUAL

        # With a valid real epoch-ms update_time >= episode opened_at, provenance succeeds!
        now_ms = int(datetime.now(UTC).timestamp() * 1000) + 1_000
        stack.fake.orders["copyc1|autoclose-zero-ts"].update_time = now_ms
        valid_ts_result = await classify_external_close_cause(
            "copyc1",
            pos.key,
            basis=stack.basis,
            trades=stack.trades,
            links=stack.links,
            client_lookup=lambda _aid: stack.fake,
            previous_qty=D("0.100"),
        )
        assert valid_ts_result.category is ExternalCloseCategory.OWN_PROTECTIVE_OR_LIQ_CLOSE
        assert valid_ts_result.cause is ExternalCloseCause.LIQUIDATION
    finally:
        await stack.db.close()


async def test_breached_sl_and_offline_stream_defer_auto_prompt_until_leader_updates_sl(tmp_path):
    """2026-12-01 BTCUSDT Short regression:
    1) When stream is offline or leader SL is already breached by live mark price, automatic
       Re-Entry Prompt is deferred (no dead prompt with breached SL);
    2) Once stream is live and leader moves SL to a valid level, prompt emits immediately."""
    stack = await _build_stack(tmp_path, reentry_prompt_enabled=True)
    try:
        pos_open = _master_btc(
            qty="-0.2",
            entry="59652",
            mark="59652",
            pos_side=PosSide.SHORT,
            stop="60600",
            tp="43210",
            deposit_share="0.14",
        )
        stack.fake.fill_price = D("59652")
        stack.fake.symbol_prices["BTCUSDT"] = D("59652")
        trade_id = await stack.trades.open_trade("BTCUSDT", "SHORT", None, direction=-1)
        master_open = MasterState(
            available_usdt=D("8600"), equity_usdt=D("10000"), positions={pos_open.key: pos_open}
        )
        stack.master_box[0] = master_open
        await stack.reconciler.reconcile(master_open, reason="open-short")
        assert ("copyc1", "BTCUSDT:SHORT") in stack.fake.positions

        # Follower hits SL 60,600 while live mark moved above 60,600 (60,620).
        stack.fake.trigger_stop_fill("copyc1")
        pos_breached = _master_btc(
            qty="-0.2",
            entry="59652",
            mark="60620",
            pos_side=PosSide.SHORT,
            stop="60600",
            tp="43210",
            deposit_share="0.14",
        )
        master_breached = MasterState(
            available_usdt=D("8600"),
            equity_usdt=D("10000"),
            positions={pos_breached.key: pos_breached},
            stream_is_live=True,
        )
        stack.master_box[0] = master_breached
        await stack.reconciler.reconcile(master_breached, reason="sl-breached")
        assert [e for e in stack.events if e.kind == "REENTRY_PROMPT"] == []

        # Stream offline with valid SL also defers automatic prompt.
        pos_valid_offline = _master_btc(
            qty="-0.3",
            entry="60107",
            mark="60620",
            pos_side=PosSide.SHORT,
            stop="61900",
            tp="58600",
            deposit_share="0.37",
        )
        master_offline = MasterState(
            available_usdt=D("6300"),
            equity_usdt=D("10000"),
            positions={pos_valid_offline.key: pos_valid_offline},
            stream_is_live=False,
        )
        stack.master_box[0] = master_offline
        await stack.reconciler.reconcile(master_offline, reason="offline-valid-sl")
        assert [e for e in stack.events if e.kind == "REENTRY_PROMPT"] == []

        # Stream back LIVE with valid SL 61,900 -> automatic Re-Entry Prompt emits once!
        master_live = MasterState(
            available_usdt=D("6300"),
            equity_usdt=D("10000"),
            positions={pos_valid_offline.key: pos_valid_offline},
            stream_is_live=True,
        )
        stack.master_box[0] = master_live
        await stack.reconciler.reconcile(master_live, reason="live-valid-sl")
        prompts = [e for e in stack.events if e.kind == "REENTRY_PROMPT"]
        assert len(prompts) == 1
        assert prompts[0].metadata is not None
        assert prompts[0].metadata["trade_id"] == trade_id
        assert prompts[0].metadata["leader_sl"] == "61900"
        assert prompts[0].metadata["leader_entry"] == "60107"
    finally:
        await stack.db.close()


async def test_expired_prompt_refreshes_once_on_new_leader_sl_respects_skip_and_reenters_cleanly(
    tmp_path,
):
    """Expired prompt auto-refreshes when leader updates SL/entry, dedupes if terms stay unchanged,
    never auto-refreshes after explicit SKIP, and supports a fresh stop-out after confirming g1."""
    now_box = [datetime(2026, 12, 1, 4, 30, tzinfo=UTC)]
    stack = await _build_stack(
        tmp_path,
        reentry_prompt_enabled=True,
        reentry_prompt_ttl_s=600,
        clock_box=now_box,
    )
    try:
        pos0 = _master_btc(stop="98500", tp="105000", deposit_share="0.25")
        trade_id = await stack.trades.open_trade("BTCUSDT", "BOTH", None, direction=1)
        master0 = MasterState(
            available_usdt=D("7500"), equity_usdt=D("10000"), positions={pos0.key: pos0}
        )
        stack.master_box[0] = master0
        await stack.reconciler.reconcile(master0, reason="open")
        stack.fake.trigger_stop_fill("copyc1")

        # Initial g0 prompt fires.
        await stack.reconciler.reconcile(master0, reason="stop-g0")
        reentry_events = [e for e in stack.events if e.kind == "REENTRY_PROMPT"]
        assert len(reentry_events) == 1
        token_g0 = str(reentry_events[0].trade_ref)

        # Expire g0 explicitly (simulating operator asleep past 10-min TTL).
        await stack.prompts.mark_expired(token_g0, now=now_box[0] + timedelta(minutes=11))

        # Same SL/entry -> NO spam refresh!
        await stack.reconciler.reconcile(master0, reason="expired-same-terms")
        assert len([e for e in stack.events if e.kind == "REENTRY_PROMPT"]) == 1

        # Leader updates SL 98,500 -> 98,800 (within 50x collateral) -> emits ONE fresh g1 prompt!
        pos1 = _master_btc(stop="98800", tp="105000", deposit_share="0.25")
        master1 = MasterState(
            available_usdt=D("7500"), equity_usdt=D("10000"), positions={pos1.key: pos1}
        )
        stack.master_box[0] = master1
        await stack.reconciler.reconcile(master1, reason="new-sl-1")
        await stack.reconciler.reconcile(master1, reason="new-sl-2")
        reentry_events = [e for e in stack.events if e.kind == "REENTRY_PROMPT"]
        assert len(reentry_events) == 2
        assert reentry_events[1].metadata is not None
        assert reentry_events[1].metadata["generation"] == 1
        assert reentry_events[1].metadata["leader_sl"] == "98800"
        token_g1 = str(reentry_events[1].trade_ref)

        # Operator confirms g1 -> re-enters and bumps sync_basis.reentry_generation past g1 (>= 2).
        now_box[0] = datetime.now(UTC)
        decision = await stack.service.confirm_reentry(777, token_g1)
        assert decision.decision == "confirmed"
        assert ("copyc1", "BTCUSDT:BOTH") in stack.fake.positions
        basis_row = await stack.basis.get("copyc1", "BTCUSDT", "BOTH")
        assert basis_row is not None and int(basis_row["reentry_generation"]) >= 2

        # Fresh second stop-out in the same trade_id -> emits g2 cleanly!
        stack.fake.trigger_stop_fill("copyc1")
        await stack.reconciler.reconcile(master1, reason="second-stop")
        reentry_events = [e for e in stack.events if e.kind == "REENTRY_PROMPT"]
        assert len(reentry_events) == 3
        token_g2 = str(reentry_events[2].trade_ref)
        assert reentry_events[2].metadata is not None
        assert reentry_events[2].metadata["generation"] >= 2

        # Operator explicitly SKIPS g2 -> even if leader changes SL again, auto-prompt stays silent!
        skip_dec = await stack.service.skip_reentry(777, token_g2)
        assert skip_dec.decision == "skipped"
        pos2 = _master_btc(stop="98900", tp="105000", deposit_share="0.25")
        master2 = MasterState(
            available_usdt=D("7500"), equity_usdt=D("10000"), positions={pos2.key: pos2}
        )
        stack.master_box[0] = master2
        await stack.reconciler.reconcile(master2, reason="after-explicit-skip")
        assert len([e for e in stack.events if e.kind == "REENTRY_PROMPT"]) == 3

        # On-demand list_reentry_prompts (/reentry) still lets operator reconsider and re-enter!
        candidates = await stack.service.list_reentry_prompts(777)
        assert len(candidates) == 1
        cand = candidates[0]
        assert cand.trade_id == trade_id
        assert cand.leader_sl == "98900"
        assert cand.sl_valid is True
        dec3 = await stack.service.confirm_reentry(777, cand.token)
        assert dec3.decision == "confirmed"
        assert ("copyc1", "BTCUSDT:BOTH") in stack.fake.positions
    finally:
        await stack.db.close()


async def test_auto_reentry_on_stop_out_reenters_defers_breached_sl_and_respects_cap(tmp_path):
    """When auto_reentry_on_stop_out is enabled, proven SL stop-outs automatically re-enter 1:1
    when leader SL is usable, defer while SL is breached, cap per-episode attempts, and never
    auto-reenter manual closes."""
    stack = await _build_stack(
        tmp_path,
        reentry_prompt_enabled=True,
        auto_reentry_on_stop_out=True,
        auto_reentry_max_attempts_per_episode=2,
        auto_reentry_cooldown_s=0,
    )
    try:
        pos = _master_btc(stop="98500", tp="105000", deposit_share="0.25")
        await stack.trades.open_trade("BTCUSDT", "BOTH", None, direction=1)
        master = MasterState(
            available_usdt=D("7500"), equity_usdt=D("10000"), positions={pos.key: pos}
        )
        stack.master_box[0] = master
        await stack.reconciler.reconcile(master, reason="initial-open")
        assert stack.fake.positions[("copyc1", "BTCUSDT:BOTH")] == D("0.125")

        # 1. Stop-out while venue mark is BELOW leader SL (98,400 <= 98,500) -> must DEFER!
        stack.fake.trigger_stop_fill("copyc1")
        stack.fake.symbol_prices["BTCUSDT"] = D("98400")

        async def _fake_mark_prices(symbols):
            return {
                s: stack.fake.symbol_prices[s] for s in symbols if s in stack.fake.symbol_prices
            }

        stack.fake.mark_prices = _fake_mark_prices  # type: ignore[attr-defined]
        await stack.reconciler.reconcile(master, reason="stop-out-breached")
        assert ("copyc1", "BTCUSDT:BOTH") not in stack.fake.positions
        assert not [e for e in stack.events if e.kind == "risk.auto_reentry"]

        # 2. Price recovers above leader SL (100,000 > 98,500) -> auto-reentry attempt #1 fires!
        stack.fake.symbol_prices["BTCUSDT"] = D("100000")
        await stack.reconciler.reconcile(master, reason="stop-out-recovered")
        assert stack.fake.positions[("copyc1", "BTCUSDT:BOTH")] > D(0)
        auto_evts = [e for e in stack.events if e.kind == "risk.auto_reentry"]
        assert len(auto_evts) == 1

        # 3. Second stop-out -> auto-reentry attempt #2 fires (reaches max_attempts=2).
        stack.fake.trigger_stop_fill("copyc1")
        await stack.reconciler.reconcile(master, reason="second-stop-out")
        assert stack.fake.positions[("copyc1", "BTCUSDT:BOTH")] > D(0)
        auto_evts = [e for e in stack.events if e.kind == "risk.auto_reentry"]
        assert len(auto_evts) == 2

        # 4. Third stop-out -> cap reached (2/2): NO auto-reentry, falls back to manual prompt!
        stack.fake.trigger_stop_fill("copyc1")
        await stack.reconciler.reconcile(master, reason="third-stop-out-capped")
        assert ("copyc1", "BTCUSDT:BOTH") not in stack.fake.positions
        assert len([e for e in stack.events if e.kind == "risk.auto_reentry"]) == 2
        assert len([e for e in stack.events if e.kind == "REENTRY_PROMPT"]) == 1
    finally:
        await stack.db.close()


async def test_auto_reentry_never_fires_on_manual_close(tmp_path):
    """Manual close by follower MUST stay latched even when auto_reentry_on_stop_out=True."""
    stack = await _build_stack(
        tmp_path,
        reentry_prompt_enabled=True,
        auto_reentry_on_stop_out=True,
        auto_reentry_max_attempts_per_episode=3,
        auto_reentry_cooldown_s=0,
    )
    try:
        pos = _master_btc(stop="98500", tp="105000", deposit_share="0.25")
        await stack.trades.open_trade("BTCUSDT", "BOTH", None, direction=1)
        master = MasterState(
            available_usdt=D("7500"), equity_usdt=D("10000"), positions={pos.key: pos}
        )
        await stack.reconciler.reconcile(master, reason="open")
        assert stack.fake.positions[("copyc1", "BTCUSDT:BOTH")] == D("0.125")

        # Manual close (no protective fill on exchange).
        stack.fake.positions.pop(("copyc1", "BTCUSDT:BOTH"), None)
        await stack.reconciler.reconcile(master, reason="manual-close")
        assert ("copyc1", "BTCUSDT:BOTH") not in stack.fake.positions
        assert not [e for e in stack.events if e.kind == "risk.auto_reentry"]
        assert not [e for e in stack.events if e.kind == "REENTRY_PROMPT"]
    finally:
        await stack.db.close()


async def test_auto_reentry_blocked_on_stale_master_and_missing_leader_sl(tmp_path):
    """Regression (#17): auto-reentry must NOT clear own_protective_filled, burn a generation,
    or emit risk.auto_reentry when master is stale (even with master_fresh=None) or when leader
    SL is missing while allow_naked_positions=False."""
    from copytradeaster.master.projector import MasterDelta

    # 1) Stale master passed via recompute_follower(..., master_fresh=None)
    stack1 = await _build_stack(
        tmp_path / "stale",
        allow_naked_positions=False,
        auto_reentry_on_stop_out=True,
        auto_reentry_max_attempts_per_episode=3,
        auto_reentry_cooldown_s=0,
    )
    try:
        tid1 = await stack1.trades.open_trade("BTCUSDT", "BOTH", None, direction=1)
        await stack1.basis.observe_episode_qty("copyc1", "BTCUSDT", "BOTH", tid1, D("0"), None)
        await stack1.basis.mark_own_protective_filled(
            "copyc1", "BTCUSDT", "BOTH", tid1, cause="SL", evidence="ct-sl-1"
        )
        pos1 = _master_btc(stop="98500", tp="105000", deposit_share="0.25")
        stale_ms = int((datetime.now(UTC) - timedelta(minutes=10)).timestamp() * 1000)
        stale_master = MasterState(
            available_usdt=D("7500"),
            equity_usdt=D("10000"),
            event_time=stale_ms,
            stream_is_live=True,
            positions={pos1.key: pos1},
        )
        fr = next(f for f in stack1.coordinator.followers if f.account_id == "copyc1")
        assert fr is not None
        await stack1.coordinator.recompute_follower(
            fr, MasterDelta(frozenset({"BTCUSDT"}), stale_master)
        )
        obs1 = await stack1.basis.episode_observation("copyc1", "BTCUSDT", "BOTH", tid1)
        assert obs1 is not None
        assert int(obs1["own_protective_filled"]) == 1
        assert int(obs1["reentry_generation"]) == 0
        assert not [e for e in stack1.events if e.kind == "risk.auto_reentry"]
    finally:
        await stack1.db.close()

    # 2) Fresh master without leader SL while allow_naked_positions=False
    stack2 = await _build_stack(
        tmp_path / "no-sl",
        allow_naked_positions=False,
        auto_reentry_on_stop_out=True,
        auto_reentry_max_attempts_per_episode=3,
        auto_reentry_cooldown_s=0,
    )
    try:
        tid2 = await stack2.trades.open_trade("BTCUSDT", "BOTH", None, direction=1)
        await stack2.basis.observe_episode_qty("copyc1", "BTCUSDT", "BOTH", tid2, D("0"), None)
        await stack2.basis.mark_own_protective_filled(
            "copyc1", "BTCUSDT", "BOTH", tid2, cause="SL", evidence="ct-sl-2"
        )
        pos2 = _master_btc(stop=None, tp="105000", deposit_share="0.25")
        fresh_ms = int(datetime.now(UTC).timestamp() * 1000)
        naked_master = MasterState(
            available_usdt=D("7500"),
            equity_usdt=D("10000"),
            event_time=fresh_ms,
            stream_is_live=True,
            positions={pos2.key: pos2},
        )
        await stack2.reconciler.reconcile(naked_master, reason="auto-reentry-no-stop")
        obs2 = await stack2.basis.episode_observation("copyc1", "BTCUSDT", "BOTH", tid2)
        assert obs2 is not None
        assert int(obs2["own_protective_filled"]) == 1
        assert int(obs2["reentry_generation"]) == 0
        assert not [e for e in stack2.events if e.kind == "risk.auto_reentry"]
    finally:
        await stack2.db.close()
