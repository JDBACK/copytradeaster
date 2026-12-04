"""Signed live acceptance gate for Stage 3 Part 2 read-only Positions."""

from __future__ import annotations

import contextlib
import time
from decimal import ROUND_CEILING
from decimal import Decimal as D

import pytest
from aiohttp.test_utils import TestClient

from copytradeaster.app import App
from copytradeaster.aster.trading_api import AsterClient
from copytradeaster.domain.models import PosSide, RiskPolicy, Side
from copytradeaster.storage.repositories import SettingsRepo
from tests.testnet.support.live_acceptance import (
    DEFAULT_POLICY,
    SYMBOL,
    TEST_USER_ID,
    flatten,
    place,
)
from tests.testnet.support.live_acceptance import live_app_stack as _live_app_stack
from tests.testnet.test_builder_engine_attribution_live import _open_master_with_stop, _order

pytestmark = pytest.mark.testnet


@pytest.fixture
async def live_app_stack(tmp_path):
    async with _live_app_stack(tmp_path, name="live-positions") as stack:
        try:
            yield stack
        finally:
            with contextlib.suppress(Exception):
                await SettingsRepo(stack["db"]).upsert_policy(DEFAULT_POLICY, "copyc1")


async def test_live_production_positions_acceptance_gate(live_app_stack, monkeypatch):
    app: App = live_app_stack["app"]
    client: AsterClient = live_app_stack["client"]
    http_client: TestClient = live_app_stack["http_client"]
    hedge_master = live_app_stack["hedge_master"]
    headers = {"X-Dev-User-Id": str(TEST_USER_ID), "Content-Type": "application/json"}
    pos_side = PosSide.LONG if hedge_master else PosSide.BOTH

    async def post_positions() -> dict:
        resp = await http_client.post(
            "/miniapp/api/positions", headers=headers, json={"refresh": True}
        )
        assert resp.status == 200
        return await resp.json()

    data0 = await post_positions()
    assert data0["count"] == 0 and len(data0["positions"]) == 0

    risks_init = await client.position_risk("main", SYMBOL)
    ref_mark = (
        risks_init[0].mark_price if risks_init and risks_init[0].mark_price > 0 else D("60000")
    )
    stop_est = (ref_mark * D("0.95")).quantize(D("0.1"))
    step_size = app._filters()[SYMBOL].step_size
    copy_usdt = next((b for b in await client.balance("copyc1") if b.asset == "USDT"), None)
    live_distance = ref_mark - stop_est
    if copy_usdt is None or copy_usdt.available_balance <= 0 or live_distance <= 0:
        pytest.skip("cannot calibrate follower sizing: no balance or bad distance")
    risk_raw = live_distance * (4 * step_size) * D("1.001") / copy_usdt.available_balance
    if risk_raw > D("0.10"):
        pytest.skip("copyc1 equity too small for stable multi-step sizing")
    risk_pct = (risk_raw * 10000).to_integral_value(rounding=ROUND_CEILING) / 10000
    await SettingsRepo(app.db).upsert_policy(RiskPolicy(risk_pct, 20, D("1")), "copyc1")

    skip_reasons: list[tuple[str, str]] = []
    coordinator = app.reconciler._coordinator
    orig_skip = coordinator._skip_record

    async def _spy_skip(key, reason):
        skip_reasons.append((str(key.symbol), str(reason)))
        return await orig_skip(key, reason)

    monkeypatch.setattr(coordinator, "_skip_record", _spy_skip)

    ts = int(time.time() * 1000)
    ref_mark, stop_price = await _open_master_with_stop(
        client, hedge_master, D("0.002"), f"live-m-open-{ts}", f"live-m-stop-{ts}"
    )
    assert [x for x in await client.position_risk("main", SYMBOL) if x.position_amt != 0], (
        "master leg did not open"
    )

    entry_report = None
    for _ in range(3):
        await app.projector.rebuild_full(client, "main")
        entry_report = await app.reconcile_follower("copyc1", reason="test_live_open")
        if (entry_report.per_account.get("copyc1") or 0) > 0:
            break
    else:
        lev = app.leverage.confirmed("copyc1", SYMBOL)
        lev_ready = app.leverage.is_ready("copyc1", SYMBOL)
        pytest.fail(f"entry no-cmds: {entry_report} skips={skip_reasons} lev={lev}/{lev_ready}")

    data1 = await post_positions()
    if data1["count"] != 1:
        basis = await app.db.fetchall(
            "SELECT symbol, pos_side, master_ref_abs, issued_target, zero_target "
            "FROM sync_basis WHERE account_id=?",
            ("copyc1",),
        )
        atrades = await app.db.fetchall(
            "SELECT trade_id, symbol, pos_side, status FROM copy_trades WHERE closed_at IS NULL"
        )
        pytest.fail(
            f"follower leg missing: copyc1 risks={await client.position_risk('copyc1', SYMBOL)} "
            f"orders={await client.open_orders('copyc1', symbol=SYMBOL)} "
            f"main={await client.position_risk('main', SYMBOL)} "
            f"basis={basis} active_trades={atrades} skips={skip_reasons}"
        )
    assert data1["count"] == 1 and data1["is_stale"] is False
    assert data1["snapshot_captured_at"] is not None

    pos_dto = data1["positions"][0]
    assert pos_dto["symbol"] == SYMBOL and pos_dto["side"] == "LONG"
    assert D(str(pos_dto["qty"])) > 0 and pos_dto["protection_state"] == "protected"
    assert pos_dto["stop_price"] is not None and D(str(pos_dto["stop_price"])) == stop_price
    assert pos_dto["risk_to_stop_usdt"] is not None and D(str(pos_dto["risk_to_stop_usdt"])) > 0
    assert D(str(pos_dto["qty"])) >= 3 * step_size, "sizing calibration failed"

    matching = next(r for r in await client.position_risk("copyc1", SYMBOL) if r.position_amt != 0)
    assert abs(matching.position_amt) == D(str(pos_dto["qty"]))
    stop_order = next(
        o for o in await client.open_orders("copyc1", symbol=SYMBOL) if o.type == "STOP_MARKET"
    )
    assert stop_order.stop_price == stop_price

    new_stop = (ref_mark * D("0.96")).quantize(D("0.1"))
    new_tp = (ref_mark * D("1.05")).quantize(D("0.1"))
    for o in await client.open_orders("main", symbol=SYMBOL):
        with contextlib.suppress(Exception):
            await client.cancel_order("main", SYMBOL, orig_client_order_id=o.client_order_id)
    for kind, px, tag in (
        ("STOP_MARKET", new_stop, "stop2"),
        ("TAKE_PROFIT_MARKET", new_tp, "tp2"),
    ):
        await place(
            client,
            "main",
            _order(
                Side.SELL,
                kind,
                None,
                f"live-m-{tag}-{ts}",
                stop_price=px,
                close_position=True,
                position_side=pos_side,
            ),
        )
    await app.projector.rebuild_full(client, "main")
    await app.reconcile_follower("copyc1", reason="test_live_stop_move")
    pos_dto2 = (await post_positions())["positions"][0]
    assert (
        D(str(pos_dto2["stop_price"])) == new_stop and pos_dto2["protection_state"] == "protected"
    )
    assert pos_dto2["take_profit_price"] is not None
    assert D(str(pos_dto2["take_profit_price"])) == new_tp

    await place(
        client,
        "main",
        _order(
            Side.SELL,
            "MARKET",
            D("0.001"),
            f"live-m-partial-{ts}",
            position_side=pos_side,
            reduce_only=not hedge_master,
        ),
    )
    await app.projector.rebuild_full(client, "main")
    await app.reconcile_follower("copyc1", reason="test_live_partial")
    assert D(str((await post_positions())["positions"][0]["qty"])) < D(str(pos_dto["qty"]))

    for o in await client.open_orders("copyc1", symbol=SYMBOL):
        if o.type == "STOP_MARKET":
            await client.cancel_order("copyc1", SYMBOL, orig_client_order_id=o.client_order_id)
    pos_dto4 = (await post_positions())["positions"][0]
    assert pos_dto4["protection_state"] == "missing_stop"
    assert pos_dto4["risk_to_stop_usdt"] is None and pos_dto4["stop_price"] is None

    await flatten(client, "main", hedge_master, "final-m")
    await flatten(client, "copyc1", live_app_stack["hedge_follower"], "final-f")
    data5 = await post_positions()
    assert data5["count"] == 0 and len(data5["positions"]) == 0
