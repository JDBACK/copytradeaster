"""Unit tests for the v1 Signal Bridge protocol, source projector, and HTTP server."""

from __future__ import annotations

import asyncio
import logging
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from copytradeaster.app import App
from copytradeaster.bridge import (
    HEALTH_PATH,
    HEARTBEAT_PATH,
    MASTER_STATE_PATH,
    BridgeHeartbeatPayload,
    BridgeMasterStatePayload,
    SignalBridgeServer,
    SignalBridgeSource,
)
from copytradeaster.config import Settings
from copytradeaster.domain.models import PositionKey, PosSide, Side
from copytradeaster.master.projector import MasterDelta
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import CopyTradeRepo

SECRET_TOKEN = "bridge-unit-test-secret-token-9f8e7d"


def _wire_position(
    *,
    symbol: str = "BTCUSDT",
    pos_side: str = "LONG",
    margin_type: str = "ISOLATED",
    leverage: int = 50,
    qty: str = "0.5",
    entry_price: str = "65000.0",
    mark_price: str = "65200.0",
    margin_usdt: str = "650.0",
    deposit_share: str | None = "0.25000000",
    tp_price: str | None = "70000.0",
    sl_price: str | None = "64000.0",
    est_liq_price: str | None = "63800.0",
) -> dict[str, Any]:
    """Exact JSON object shape emitted by pentagonstream's build_master_state_payload."""
    return {
        "symbol": symbol,
        "pos_side": pos_side,
        "margin_type": margin_type,
        "leverage": leverage,
        "qty": qty,
        "entry_price": entry_price,
        "mark_price": mark_price,
        "margin_usdt": margin_usdt,
        "deposit_share": deposit_share,
        "tp_price": tp_price,
        "sl_price": sl_price,
        "est_liq_price": est_liq_price,
    }


def _wire_master_state(
    *,
    epoch: str = "ps-20261127T113000Z-a1b2c3d4",
    seq: int = 1,
    sent_at_ms: int = 1795692600000,
    captured_at_ms: int = 1795692599500,
    stream_is_live: bool = True,
    is_scrolled: bool = False,
    position_count: int | None = None,
    assets_value_usdt: str | None = "2600.0",
    positions: list[dict[str, Any]] | None = None,
    events: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    pos_list = positions if positions is not None else [_wire_position()]
    return {
        "schema_version": 1,
        "source": "pentagonstream",
        "epoch": epoch,
        "seq": seq,
        "sent_at_ms": sent_at_ms,
        "captured_at_ms": captured_at_ms,
        "stream_is_live": stream_is_live,
        "is_scrolled": is_scrolled,
        "position_count": len(pos_list)
        if position_count is None and not is_scrolled
        else position_count,
        "assets_value_usdt": assets_value_usdt,
        "positions": pos_list,
        "events": events if events is not None else [],
    }


def _wire_heartbeat(
    *,
    epoch: str = "ps-20261127T113000Z-a1b2c3d4",
    seq: int = 0,
    sent_at_ms: int = 1795692605000,
    stream_is_live: bool = True,
    active_positions: int = 0,
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "source": "pentagonstream",
        "epoch": epoch,
        "seq": seq,
        "sent_at_ms": sent_at_ms,
        "stream_is_live": stream_is_live,
        "active_positions": active_positions,
    }


class _ManualClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


async def _make_source(
    tmp_path: Path,
    *,
    stale_seconds: float = 45.0,
    clock: _ManualClock | None = None,
):
    db = Database(tmp_path / "bridge.sqlite3")
    await db.connect()
    await db.migrate()
    trades = CopyTradeRepo(db)
    deltas: list[MasterDelta] = []
    contacts: list[tuple[bool, bool]] = []
    manual_clock = clock or _ManualClock()

    async def on_delta(delta: MasterDelta) -> None:
        deltas.append(delta)

    async def on_contact(is_initial: bool, recovered: bool) -> None:
        contacts.append((is_initial, recovered))

    source = SignalBridgeSource(
        trades=trades,
        on_delta=on_delta,
        stale_seconds=stale_seconds,
        on_contact=on_contact,
        clock=manual_clock,
    )
    return db, trades, source, deltas, contacts, manual_clock


class TestBridgeProtocolValidation:
    def test_accepts_exact_pentagonstream_wire_payload_shape(self):
        raw_state = _wire_master_state(
            positions=[
                _wire_position(
                    symbol="BTCUSDT",
                    pos_side="LONG",
                    margin_type="ISOLATED",
                    leverage=50,
                    qty="0.5",
                    entry_price="65000",
                    mark_price="65123.5",
                    margin_usdt="650.0",
                    deposit_share="0.25000000",
                    tp_price="70000",
                    sl_price="64000",
                    est_liq_price="63812.4",
                ),
                _wire_position(
                    symbol="CLUSDT",
                    pos_side="SHORT",
                    margin_type="CROSSED",
                    leverage=25,
                    qty="12.5",
                    entry_price="72.1",
                    mark_price="71.9",
                    margin_usdt="36.05",
                    deposit_share=None,
                    tp_price=None,
                    sl_price=None,
                    est_liq_price=None,
                ),
            ],
            events=[
                {
                    "event_type": "opened",
                    "symbol": "BTCUSDT",
                    "pos_side": "LONG",
                    "occurred_at_ms": 1795692599500,
                }
            ],
        )
        parsed = BridgeMasterStatePayload.model_validate(raw_state)
        assert parsed.schema_version == 1
        assert parsed.source == "pentagonstream"
        assert parsed.assets_value_usdt == D("2600.0")
        assert len(parsed.positions) == 2
        assert parsed.positions[0].deposit_share == D("0.25000000")
        assert parsed.positions[1].tp_price is None
        assert parsed.positions[1].sl_price is None
        assert len(parsed.events) == 1

        hb = BridgeHeartbeatPayload.model_validate(_wire_heartbeat(seq=0, active_positions=2))
        assert hb.seq == 0
        assert hb.active_positions == 2

    @pytest.mark.parametrize(
        "mutator",
        [
            lambda d: d.update({"schema_version": 2}),
            lambda d: d.update({"schema_version": True}),
            lambda d: d.update({"seq": 0}),
            lambda d: d.update({"seq": -1}),
            lambda d: d.update({"seq": True}),
            lambda d: d.update({"stream_is_live": "true"}),
            lambda d: d.update({"is_scrolled": 1}),
            lambda d: d.update({"assets_value_usdt": "-10"}),
            lambda d: d.update({"assets_value_usdt": "NaN"}),
            lambda d: d.update({"assets_value_usdt": "Infinity"}),
            lambda d: d.update({"assets_value_usdt": 1000.5}),
            lambda d: d.update({"unexpected": "boom"}),
            lambda d: d["positions"][0].update({"pos_side": "BOTH"}),
            lambda d: d["positions"][0].update({"pos_side": "long"}),
            lambda d: d["positions"][0].update({"margin_type": "CROSS"}),
            lambda d: d["positions"][0].update({"qty": "0"}),
            lambda d: d["positions"][0].update({"qty": "-0.1"}),
            lambda d: d["positions"][0].update({"qty": 0.5}),
            lambda d: d["positions"][0].update({"entry_price": "-65000"}),
            lambda d: d["positions"][0].update({"entry_price": "NaN"}),
            lambda d: d["positions"][0].update({"mark_price": "-1"}),
            lambda d: d["positions"][0].update({"mark_price": "Infinity"}),
            lambda d: d["positions"][0].update({"sl_price": "-100"}),
            lambda d: d["positions"][0].update({"sl_price": "0"}),
            lambda d: d["positions"][0].update({"tp_price": "-1"}),
            lambda d: d["positions"][0].update({"margin_usdt": "-5"}),
            lambda d: d["positions"][0].update({"deposit_share": "-0.1"}),
            lambda d: d["positions"][0].update({"leverage": 0}),
            lambda d: d["positions"][0].update({"symbol": "BAD SYMBOL!"}),
            lambda d: d["positions"].append(_wire_position()),  # duplicate key
        ],
    )
    def test_rejects_malformed_decimals_sides_and_schema(self, mutator):
        raw = _wire_master_state()
        mutator(raw)
        with pytest.raises(ValidationError):
            BridgeMasterStatePayload.model_validate(raw)

    def test_allows_deposit_share_above_one_under_drawdown(self):
        raw = _wire_master_state(
            assets_value_usdt="500.0",
            positions=[_wire_position(margin_usdt="650.0", deposit_share="1.30000000")],
        )
        parsed = BridgeMasterStatePayload.model_validate(raw)
        assert parsed.positions[0].deposit_share == D("1.30000000")


class TestSignalBridgeSource:
    async def test_exact_position_mapping_and_equity_preservation(self, tmp_path):
        db, trades, source, deltas, contacts, _ = await _make_source(tmp_path)
        try:
            payload = BridgeMasterStatePayload.model_validate(
                _wire_master_state(
                    seq=1,
                    assets_value_usdt="10000.0",
                    positions=[
                        _wire_position(
                            symbol="BTCUSDT",
                            pos_side="LONG",
                            margin_type="ISOLATED",
                            leverage=50,
                            qty="1.25",
                            entry_price="100000",
                            mark_price="100500",
                            margin_usdt="2500",
                            deposit_share="0.25000000",
                            sl_price="98500",
                            tp_price="105000",
                            est_liq_price="98100",
                        ),
                        _wire_position(
                            symbol="CLUSDT",
                            pos_side="SHORT",
                            margin_type="ISOLATED",
                            leverage=25,
                            qty="10",
                            entry_price="75.0",
                            mark_price="74.5",
                            margin_usdt="30",
                            deposit_share="0.00300000",
                            sl_price=None,
                            tp_price=None,
                            est_liq_price=None,
                        ),
                    ],
                )
            )
            res = await source.apply_master_state(payload)
            assert res.status == "applied"
            assert res.is_initial is True
            assert res.active_positions == 2
            assert contacts == [(True, False)]
            assert len(deltas) == 1
            assert deltas[0].changed_symbols == frozenset({"*"})

            btc_key = PositionKey("BTCUSDT", PosSide.LONG)
            cl_key = PositionKey("CLUSDT", PosSide.SHORT)
            btc = source.state.positions[btc_key]
            cl = source.state.positions[cl_key]

            assert btc.qty == D("1.25")
            assert btc.entry_price == D("100000")
            assert btc.mark_price == D("100500")
            assert btc.leverage == 50
            assert btc.margin_type == "ISOLATED"
            assert btc.isolated_margin == D("2500")
            assert btc.isolated_wallet == D("2500")
            assert btc.deposit_share == D("0.25000000")
            assert btc.liquidation_price == D("98100")
            assert btc.stop is not None
            assert btc.stop.type == "STOP_MARKET"
            assert btc.stop.side == Side.SELL
            assert btc.stop.stop_price == D("98500")
            assert btc.take_profit is not None
            assert btc.take_profit.type == "TAKE_PROFIT_MARKET"
            assert btc.take_profit.side == Side.SELL
            assert btc.take_profit.stop_price == D("105000")

            assert cl.qty == D("-10")
            assert cl.stop is None
            assert cl.take_profit is None
            assert cl.liquidation_price == D("0")
            assert source.state.equity_usdt == D("10000.0")

            open_trades = await trades.all_open()
            assert {(r["symbol"], r["pos_side"], int(r["direction"])) for r in open_trades} == {
                ("BTCUSDT", "LONG", 1),
                ("CLUSDT", "SHORT", -1),
            }

            # Frame with assets_value_usdt=None must preserve last known equity_usdt
            payload2 = BridgeMasterStatePayload.model_validate(
                _wire_master_state(
                    seq=2,
                    assets_value_usdt=None,
                    positions=[
                        _wire_position(symbol="BTCUSDT", pos_side="LONG", deposit_share=None)
                    ],
                )
            )
            await source.apply_master_state(payload2)
            assert source.state.equity_usdt == D("10000.0")
        finally:
            await db.close()

    async def test_epoch_seq_dedup_refreshes_contact_and_restart_resets_watermark(self, tmp_path):
        db, _, source, deltas, _, clock = await _make_source(tmp_path, stale_seconds=30.0)
        try:
            r1 = await source.apply_master_state(
                BridgeMasterStatePayload.model_validate(_wire_master_state(epoch="ep-1", seq=5))
            )
            assert r1.status == "applied"
            assert len(deltas) == 1

            # Advance clock near stale boundary and replay seq=5 (duplicate) + seq=4 (older)
            clock.advance(25.0)
            r_dup = await source.apply_master_state(
                BridgeMasterStatePayload.model_validate(
                    _wire_master_state(epoch="ep-1", seq=5, positions=[])
                )
            )
            assert r_dup.status == "duplicate"
            assert r_dup.seq == 5
            assert r_dup.active_positions == 1  # state untouched
            assert len(deltas) == 1
            assert source.last_contact_monotonic == 1025.0

            # 20s more passes (45s from original, 20s from duplicate refresh) -> still fresh!
            clock.advance(20.0)
            assert source.is_fresh() is True

            r_old = await source.apply_master_state(
                BridgeMasterStatePayload.model_validate(
                    _wire_master_state(epoch="ep-1", seq=4, positions=[])
                )
            )
            assert r_old.status == "duplicate"
            assert source.active_position_count() == 1
            assert len(deltas) == 1

            # New publisher epoch resets watermark and accepts seq=1
            r_restart = await source.apply_master_state(
                BridgeMasterStatePayload.model_validate(
                    _wire_master_state(epoch="ep-2", seq=1, positions=[])
                )
            )
            assert r_restart.status == "applied"
            assert r_restart.epoch == "ep-2"
            assert r_restart.seq == 1
            assert r_restart.active_positions == 0
            assert len(deltas) == 2
            assert deltas[-1].changed_symbols == frozenset({"*"})
        finally:
            await db.close()

    async def test_scrolled_viewport_freezes_unseen_and_opens_visible(self, tmp_path):
        db, trades, source, deltas, _, _ = await _make_source(tmp_path)
        try:
            await source.apply_master_state(
                BridgeMasterStatePayload.model_validate(
                    _wire_master_state(
                        seq=1,
                        is_scrolled=False,
                        positions=[
                            _wire_position(symbol="BTCUSDT", pos_side="LONG", qty="1"),
                            _wire_position(symbol="CLUSDT", pos_side="SHORT", qty="10"),
                        ],
                    )
                )
            )
            assert source.active_position_count() == 2

            # Scrolled frame shows ONLY new XAUUSDT:LONG; BTCUSDT & CLUSDT are off-screen
            await source.apply_master_state(
                BridgeMasterStatePayload.model_validate(
                    _wire_master_state(
                        seq=2,
                        is_scrolled=True,
                        position_count=3,
                        positions=[_wire_position(symbol="XAUUSDT", pos_side="LONG", qty="2")],
                    )
                )
            )
            assert source.state.is_scrolled is True
            assert source.state.visible_keys == frozenset({PositionKey("XAUUSDT", PosSide.LONG)})
            assert set(source.state.positions) == {
                PositionKey("BTCUSDT", PosSide.LONG),
                PositionKey("CLUSDT", PosSide.SHORT),
                PositionKey("XAUUSDT", PosSide.LONG),
            }
            assert len(await trades.all_open()) == 3

            # Unscrolled frame confirms CLUSDT closed while BTCUSDT + XAUUSDT remain open
            await source.apply_master_state(
                BridgeMasterStatePayload.model_validate(
                    _wire_master_state(
                        seq=3,
                        is_scrolled=False,
                        positions=[
                            _wire_position(symbol="BTCUSDT", pos_side="LONG", qty="1"),
                            _wire_position(symbol="XAUUSDT", pos_side="LONG", qty="2"),
                        ],
                    )
                )
            )
            assert source.state.is_scrolled is False
            assert source.state.visible_keys is None
            assert set(source.state.positions) == {
                PositionKey("BTCUSDT", PosSide.LONG),
                PositionKey("XAUUSDT", PosSide.LONG),
            }
            open_legs = {(r["symbol"], r["pos_side"]) for r in await trades.all_open()}
            assert open_legs == {("BTCUSDT", "LONG"), ("XAUUSDT", "LONG")}
            assert "CLUSDT" in deltas[-1].changed_symbols
        finally:
            await db.close()

    async def test_overnight_stream_offline_preserves_active_positions(self, tmp_path):
        db, trades, source, deltas, _, clock = await _make_source(tmp_path)
        try:
            await source.apply_master_state(
                BridgeMasterStatePayload.model_validate(
                    _wire_master_state(
                        seq=1,
                        stream_is_live=True,
                        positions=[_wire_position(symbol="BTCUSDT", pos_side="LONG", qty="1")],
                    )
                )
            )
            assert len(deltas) == 1

            # Heartbeat reports Twitch stream offline overnight
            clock.advance(5.0)
            hb_res = await source.apply_heartbeat(
                BridgeHeartbeatPayload.model_validate(
                    _wire_heartbeat(seq=1, stream_is_live=False, active_positions=1)
                )
            )
            assert hb_res.stream_is_live is False
            assert hb_res.bridge_stale is False
            assert source.active_position_count() == 1

            # Even a master-state frame with stream_is_live=False & positions=[] MUST NOT close
            clock.advance(5.0)
            res = await source.apply_master_state(
                BridgeMasterStatePayload.model_validate(
                    _wire_master_state(
                        seq=2,
                        stream_is_live=False,
                        is_scrolled=False,
                        positions=[],
                    )
                )
            )
            assert res.status == "applied"
            assert res.active_positions == 1
            assert PositionKey("BTCUSDT", PosSide.LONG) in source.state.positions
            assert len(await trades.all_open()) == 1
            assert len(deltas) == 1  # zero spurious close delta

            # Next morning stream is live again and position is genuinely gone -> closes cleanly
            clock.advance(5.0)
            res_close = await source.apply_master_state(
                BridgeMasterStatePayload.model_validate(
                    _wire_master_state(
                        seq=3,
                        stream_is_live=True,
                        is_scrolled=False,
                        positions=[],
                    )
                )
            )
            assert res_close.active_positions == 0
            assert await trades.all_open() == []
            assert len(deltas) == 2
        finally:
            await db.close()

    async def test_stale_watchdog_and_heartbeat_recovery(self, tmp_path):
        db, _, source, deltas, contacts, clock = await _make_source(tmp_path, stale_seconds=10.0)
        try:
            # Before first master-state: not fresh even after a heartbeat
            assert source.has_initial_state is False
            assert source.is_fresh() is False
            hb0 = await source.apply_heartbeat(
                BridgeHeartbeatPayload.model_validate(_wire_heartbeat(seq=0))
            )
            assert hb0.bridge_stale is False
            assert source.has_initial_state is False
            assert source.is_fresh() is False

            # First master-state establishes initial state and freshness
            await source.apply_master_state(
                BridgeMasterStatePayload.model_validate(_wire_master_state(seq=1))
            )
            assert source.has_initial_state is True
            assert source.is_fresh() is True
            assert contacts == [(True, False)]

            # Exceed stale timeout
            clock.advance(10.5)
            assert source.is_fresh() is False
            assert source.health().bridge_stale is True

            # Heartbeat recovers freshness and fires recovery contact + delta
            hb1 = await source.apply_heartbeat(
                BridgeHeartbeatPayload.model_validate(_wire_heartbeat(seq=1, active_positions=1))
            )
            assert hb1.bridge_stale is False
            assert hb1.recovered_from_stale is True
            assert source.is_fresh() is True
            assert contacts == [(True, False), (False, True)]
            assert len(deltas) == 2
        finally:
            await db.close()

    async def test_coalesced_close_and_reopen_rotates_copy_trade_episode(self, tmp_path):
        db, trades, source, _, _, _ = await _make_source(tmp_path)
        try:
            await source.apply_master_state(
                BridgeMasterStatePayload.model_validate(
                    _wire_master_state(
                        seq=1,
                        positions=[_wire_position(symbol="BTCUSDT", pos_side="LONG", qty="1")],
                    )
                )
            )
            first_trade = await trades.active_trade("BTCUSDT", "LONG")
            assert first_trade is not None
            first_id = int(first_trade["trade_id"])

            await source.apply_master_state(
                BridgeMasterStatePayload.model_validate(
                    _wire_master_state(
                        seq=2,
                        positions=[_wire_position(symbol="BTCUSDT", pos_side="LONG", qty="1")],
                        events=[
                            {
                                "event_type": "closed",
                                "symbol": "BTCUSDT",
                                "pos_side": "LONG",
                                "occurred_at_ms": 1795692601000,
                            },
                            {
                                "event_type": "opened",
                                "symbol": "BTCUSDT",
                                "pos_side": "LONG",
                                "occurred_at_ms": 1795692602000,
                            },
                        ],
                    )
                )
            )
            second_trade = await trades.active_trade("BTCUSDT", "LONG")
            assert second_trade is not None
            assert int(second_trade["trade_id"]) > first_id
            assert len(await trades.all_open()) == 1
        finally:
            await db.close()


class TestSignalBridgeHttpServer:
    async def test_auth_401_200_health_body_cap_invalid_decimal_and_no_token_leak(
        self, tmp_path, caplog
    ):
        caplog.set_level(logging.DEBUG)
        db, _, source, _, _, clock = await _make_source(tmp_path, stale_seconds=10.0)
        server = SignalBridgeServer(
            source,
            token=SECRET_TOKEN,
            host="127.0.0.1",
            port=0,
            max_body_bytes=4096,
        )
        await server.start()
        try:
            assert server.is_running is True
            assert server.port > 0
            assert SECRET_TOKEN not in repr(server)

            async with httpx.AsyncClient(base_url=server.base_url, timeout=5.0) as client:
                # Missing / invalid auth -> 401 on all endpoints
                for method, path in (
                    ("POST", MASTER_STATE_PATH),
                    ("POST", HEARTBEAT_PATH),
                    ("GET", HEALTH_PATH),
                ):
                    r_no_auth = await client.request(method, path)
                    assert r_no_auth.status_code == 401
                    assert r_no_auth.headers.get("WWW-Authenticate") == "Bearer"

                    r_bad = await client.request(
                        method, path, headers={"Authorization": "Bearer wrong-token"}
                    )
                    assert r_bad.status_code == 401

                auth = {"Authorization": f"Bearer {SECRET_TOKEN}"}

                # Health before initial state
                r_h0 = await client.get(HEALTH_PATH, headers=auth)
                assert r_h0.status_code == 200
                assert r_h0.json() == {
                    "ok": True,
                    "has_initial_state": False,
                    "bridge_stale": True,
                    "epoch": None,
                    "last_seq": 0,
                    "stream_is_live": False,
                    "active_positions": 0,
                }

                # Invalid JSON, non-object JSON, NaN constant, invalid decimal -> 400
                r_bad_json = await client.post(
                    MASTER_STATE_PATH,
                    headers={**auth, "Content-Type": "application/json"},
                    content=b"{not-json",
                )
                assert r_bad_json.status_code == 400

                r_list = await client.post(MASTER_STATE_PATH, headers=auth, json=[1, 2, 3])
                assert r_list.status_code == 400

                r_nan = await client.post(
                    MASTER_STATE_PATH,
                    headers={**auth, "Content-Type": "application/json"},
                    content=b'{"schema_version":1,"assets_value_usdt":NaN}',
                )
                assert r_nan.status_code == 400

                bad_dec = _wire_master_state()
                bad_dec["positions"][0]["entry_price"] = "-500"
                r_neg = await client.post(MASTER_STATE_PATH, headers=auth, json=bad_dec)
                assert r_neg.status_code == 400

                # Oversized body -> 413 for authenticated, 401 for unauthenticated
                big_payload = b'{"pad":"' + b"x" * 5000 + b'"}'
                r_big_unauth = await client.post(
                    MASTER_STATE_PATH,
                    headers={"Authorization": "Bearer wrong"},
                    content=big_payload,
                )
                assert r_big_unauth.status_code == 401

                r_big = await client.post(
                    MASTER_STATE_PATH,
                    headers={**auth, "Content-Type": "application/json"},
                    content=big_payload,
                )
                assert r_big.status_code == 413

                # Valid master-state -> 200 applied, replay -> 200 duplicate
                valid = _wire_master_state(seq=1)
                r_ok = await client.post(MASTER_STATE_PATH, headers=auth, json=valid)
                assert r_ok.status_code == 200
                assert r_ok.json() == {
                    "ok": True,
                    "status": "applied",
                    "epoch": valid["epoch"],
                    "seq": 1,
                    "active_positions": 1,
                }

                r_dup = await client.post(MASTER_STATE_PATH, headers=auth, json=valid)
                assert r_dup.status_code == 200
                assert r_dup.json()["status"] == "duplicate"

                # Heartbeat -> 200
                r_hb = await client.post(
                    HEARTBEAT_PATH,
                    headers=auth,
                    json=_wire_heartbeat(seq=1, active_positions=1),
                )
                assert r_hb.status_code == 200
                assert r_hb.json() == {
                    "ok": True,
                    "bridge_stale": False,
                    "last_seq": 1,
                    "active_positions": 1,
                }

                # Health after stale timeout
                clock.advance(11.0)
                r_h_stale = await client.get(HEALTH_PATH, headers=auth)
                assert r_h_stale.status_code == 200
                assert r_h_stale.json()["bridge_stale"] is True
                assert r_h_stale.json()["has_initial_state"] is True

            assert all(SECRET_TOKEN not in rec.getMessage() for rec in caplog.records)
        finally:
            await server.stop()
            assert server.is_running is False
            await db.close()

    async def test_binds_non_loopback_0_0_0_0_and_rejects_missing_token(self, tmp_path):
        db, _, source, _, _, _ = await _make_source(tmp_path)
        try:
            with pytest.raises(ValueError, match="token"):
                SignalBridgeServer(source, token="   ", host="0.0.0.0", port=0)

            with pytest.raises(ValueError, match="CT_BRIDGE_TOKEN"):
                App(
                    Settings(
                        _env_file=None,
                        encryption_key="ab" * 32,
                        db_path=tmp_path / "no_tok.sqlite3",
                        master_source="signal_bridge",
                        bridge_token=None,
                    )
                )

            server = SignalBridgeServer(source, token=SECRET_TOKEN, host="0.0.0.0", port=0)
            await server.start()
            try:
                assert server.host == "0.0.0.0"
                assert server.port > 0
                async with httpx.AsyncClient(
                    base_url=f"http://127.0.0.1:{server.port}", timeout=5.0
                ) as client:
                    resp = await client.get(
                        HEALTH_PATH, headers={"Authorization": f"Bearer {SECRET_TOKEN}"}
                    )
                    assert resp.status_code == 200
                    assert resp.json()["ok"] is True
            finally:
                await server.stop()
        finally:
            await db.close()

    async def test_retry_after_transient_sync_episodes_failure_applies_and_does_not_wedge_boot(
        self, tmp_path
    ):
        db, _, source, deltas, contacts, _ = await _make_source(tmp_path)
        orig_sync = source._sync_episodes
        fail_once = {"armed": True}

        async def flaky_sync(*args, **kwargs):
            if fail_once["armed"]:
                fail_once["armed"] = False
                raise RuntimeError("transient sqlite busy")
            return await orig_sync(*args, **kwargs)

        source._sync_episodes = flaky_sync  # type: ignore[method-assign]
        server = SignalBridgeServer(source, token=SECRET_TOKEN, host="127.0.0.1", port=0)
        await server.start()
        try:
            auth = {"Authorization": f"Bearer {SECRET_TOKEN}"}
            payload = _wire_master_state(epoch="ep-retry", seq=1)
            async with httpx.AsyncClient(base_url=server.base_url, timeout=5.0) as client:
                r_fail = await client.post(MASTER_STATE_PATH, headers=auth, json=payload)
                assert r_fail.status_code == 500
                assert source.has_initial_state is False
                assert source.epoch is None
                assert source.last_seq == 0
                assert source.generation == 0
                assert source.last_contact_monotonic is None
                assert deltas == []
                assert contacts == []

                # Retrying exact same (epoch, seq=1) must apply cleanly, NOT return duplicate!
                r_retry = await client.post(MASTER_STATE_PATH, headers=auth, json=payload)
                assert r_retry.status_code == 200
                assert r_retry.json() == {
                    "ok": True,
                    "status": "applied",
                    "epoch": "ep-retry",
                    "seq": 1,
                    "active_positions": 1,
                }
                assert source.has_initial_state is True
                assert source.is_fresh() is True
                assert source.epoch == "ep-retry"
                assert source.last_seq == 1
                assert source.generation == 1
                assert len(deltas) == 1
                assert contacts == [(True, False)]
        finally:
            await server.stop()
            await db.close()

    async def test_signal_bridge_requires_hedge_position_mode(self, tmp_path):
        for extra in ({}, {"position_mode": "ONE_WAY"}):
            with pytest.raises(
                ValueError,
                match=r"CT_MASTER_SOURCE=signal_bridge requires CT_POSITION_MODE=HEDGE",
            ):
                App(
                    Settings(
                        _env_file=None,
                        encryption_key="ab" * 32,
                        db_path=tmp_path / "oneway.sqlite3",
                        master_source="signal_bridge",
                        bridge_token=SECRET_TOKEN,
                        **extra,
                    )
                )

        app = App(
            Settings(
                _env_file=None,
                encryption_key="ab" * 32,
                db_path=tmp_path / "hedge.sqlite3",
                master_source="signal_bridge",
                position_mode="HEDGE",
                bridge_token=SECRET_TOKEN,
            )
        )
        try:
            assert app.bridge_source is not None
            assert app.bridge_server is not None
        finally:
            await app.stop()

    async def test_bridge_symbol_alias_maps_sp500_to_spy_with_divisor_and_venue_guard(
        self, tmp_path
    ):
        from decimal import Decimal

        from copytradeaster.bridge.source import parse_bridge_symbol_aliases

        aliases = parse_bridge_symbol_aliases("SP500USDT:SPYUSDT:10")
        assert aliases["SP500USDT"].target_symbol == "SPYUSDT"
        assert aliases["SP500USDT"].price_divisor == Decimal("10")

        with pytest.raises(ValueError):
            parse_bridge_symbol_aliases("SP500USDT:SPYUSDT:0")

        # 1) Mainnet: SP500USDT absent, SPYUSDT present -> SP500USDT -> SPYUSDT (/10 px, *10 qty)
        db = Database(tmp_path / "alias_mainnet.sqlite3")
        await db.connect()
        await db.migrate()
        trades = CopyTradeRepo(db)
        deltas: list[MasterDelta] = []

        async def on_delta(d: MasterDelta) -> None:
            deltas.append(d)

        try:
            source = SignalBridgeSource(
                trades=trades,
                on_delta=on_delta,
                symbol_aliases=aliases,
                known_symbols_provider=lambda: ("BTCUSDT", "SPYUSDT"),
            )
            await source.apply_master_state(
                BridgeMasterStatePayload.model_validate(
                    _wire_master_state(
                        seq=1,
                        positions=[
                            _wire_position(
                                symbol="SP500USDT",
                                pos_side="SHORT",
                                leverage=50,
                                qty="0.777",
                                entry_price="7346.4",
                                mark_price="7340.0",
                                margin_usdt="114.2",
                                deposit_share="0.06000000",
                                tp_price="6700.0",
                                sl_price="7495.0",
                                est_liq_price="7490.0",
                            )
                        ],
                    )
                )
            )
            key = PositionKey("SPYUSDT", PosSide.SHORT)
            assert key in source.state.positions
            pos = source.state.positions[key]
            assert pos.qty == Decimal("-7.770")
            assert pos.entry_price == Decimal("734.64")
            assert pos.mark_price == Decimal("734.0")
            assert pos.stop is not None and pos.stop.stop_price == Decimal("749.5")
            assert pos.take_profit is not None and pos.take_profit.stop_price == Decimal("670.0")
            assert pos.isolated_margin == Decimal("114.2")
            assert pos.deposit_share == Decimal("0.06000000")
            assert await trades.active_trade("SPYUSDT", "SHORT") is not None

            # Closed event on SP500USDT cleanly closes SPYUSDT episode
            await source.apply_master_state(
                BridgeMasterStatePayload.model_validate(
                    _wire_master_state(
                        seq=2,
                        positions=[],
                        events=[
                            {
                                "event_type": "closed",
                                "symbol": "SP500USDT",
                                "pos_side": "SHORT",
                                "occurred_at_ms": 1795692605000,
                            }
                        ],
                    )
                )
            )
            assert await trades.active_trade("SPYUSDT", "SHORT") is None

            # 2) Testnet: neither SP500USDT nor SPYUSDT listed -> leaves symbol untouched
            source_tn = SignalBridgeSource(
                trades=trades,
                on_delta=on_delta,
                symbol_aliases=aliases,
                known_symbols_provider=lambda: ("BTCUSDT", "CLUSDT"),
            )
            await source_tn.apply_master_state(
                BridgeMasterStatePayload.model_validate(
                    _wire_master_state(
                        seq=1,
                        positions=[_wire_position(symbol="SP500USDT", pos_side="SHORT", qty="0.5")],
                    )
                )
            )
            assert PositionKey("SP500USDT", PosSide.SHORT) in source_tn.state.positions
            assert PositionKey("SPYUSDT", PosSide.SHORT) not in source_tn.state.positions

            # 3) Live episode-latched ratio tracks dividend/basis drift (10.20) with zero churn
            mark_calls: list[str] = []
            live_spy = Decimal("720.00")  # 7344 / 720 = 10.2000 (+2% drift vs fixed 10)

            async def fake_mark(sym: str) -> Decimal | None:
                mark_calls.append(sym)
                return live_spy

            source_live = SignalBridgeSource(
                trades=trades,
                on_delta=on_delta,
                symbol_aliases=aliases,
                known_symbols_provider=lambda: ("BTCUSDT", "SPYUSDT"),
                live_mark_provider=fake_mark,
            )
            await source_live.apply_master_state(
                BridgeMasterStatePayload.model_validate(
                    _wire_master_state(
                        seq=1,
                        positions=[
                            _wire_position(
                                symbol="SP500USDT",
                                pos_side="SHORT",
                                leverage=50,
                                qty="0.5",
                                entry_price="7344.0",
                                mark_price="7344.0",
                                margin_usdt="100.0",
                                deposit_share="0.05000000",
                                sl_price="7497.0",  # 7497 / 10.20 = 735.00
                            )
                        ],
                    )
                )
            )
            assert mark_calls == ["SPYUSDT"]
            pos_live = source_live.state.positions[PositionKey("SPYUSDT", PosSide.SHORT)]
            assert pos_live.entry_price == Decimal("720")
            assert pos_live.stop is not None and pos_live.stop.stop_price == Decimal("735")

            # Subsequent tick: venue mark moves, ratio stays latched (0 fetches, 0 SL drift)
            live_spy = Decimal("710.00")
            await source_live.apply_master_state(
                BridgeMasterStatePayload.model_validate(
                    _wire_master_state(
                        seq=2,
                        positions=[
                            _wire_position(
                                symbol="SP500USDT",
                                pos_side="SHORT",
                                leverage=50,
                                qty="0.5",
                                entry_price="7344.0",
                                mark_price="7242.0",
                                margin_usdt="100.0",
                                deposit_share="0.05000000",
                                sl_price="7497.0",
                            )
                        ],
                    )
                )
            )
            assert mark_calls == ["SPYUSDT"]
            pos_live2 = source_live.state.positions[PositionKey("SPYUSDT", PosSide.SHORT)]
            assert pos_live2.stop is not None and pos_live2.stop.stop_price == Decimal("735")

            # Close clears latch; next episode re-latches fresh ratio (and rejects wild glitch)
            await source_live.apply_master_state(
                BridgeMasterStatePayload.model_validate(_wire_master_state(seq=3, positions=[]))
            )
            live_spy = Decimal("100.00")  # ratio 73.44 outside [8.5, 11.5] -> fallback 10
            await source_live.apply_master_state(
                BridgeMasterStatePayload.model_validate(
                    _wire_master_state(
                        seq=4,
                        positions=[
                            _wire_position(
                                symbol="SP500USDT",
                                pos_side="SHORT",
                                leverage=50,
                                qty="0.5",
                                entry_price="7340.0",
                                mark_price="7340.0",
                                sl_price="7490.0",
                            )
                        ],
                    )
                )
            )
            assert mark_calls == ["SPYUSDT", "SPYUSDT"]
            pos_fb = source_live.state.positions[PositionKey("SPYUSDT", PosSide.SHORT)]
            assert pos_fb.entry_price == Decimal("734")
            assert pos_fb.stop is not None and pos_fb.stop.stop_price == Decimal("749")

            # 4) Fallback divisor latches for the episode AND survives restart via SQLite (#15)
            live_spy = Decimal("737.67")  # valid live mark returns on frame 2 -> must NOT shift!
            await source_live.apply_master_state(
                BridgeMasterStatePayload.model_validate(
                    _wire_master_state(
                        seq=5,
                        positions=[
                            _wire_position(
                                symbol="SP500USDT",
                                pos_side="SHORT",
                                leverage=50,
                                qty="0.5",
                                entry_price="7340.0",
                                mark_price="7340.0",
                                sl_price="7490.0",
                            )
                        ],
                    )
                )
            )
            assert mark_calls == ["SPYUSDT", "SPYUSDT"]
            pos_fb2 = source_live.state.positions[PositionKey("SPYUSDT", PosSide.SHORT)]
            assert pos_fb2.entry_price == Decimal("734")
            assert pos_fb2.stop is not None and pos_fb2.stop.stop_price == Decimal("749")

            source_restarted = SignalBridgeSource(
                trades=trades,
                on_delta=on_delta,
                symbol_aliases=aliases,
                known_symbols_provider=lambda: ("BTCUSDT", "SPYUSDT"),
                live_mark_provider=fake_mark,
            )
            await source_restarted.apply_master_state(
                BridgeMasterStatePayload.model_validate(
                    _wire_master_state(
                        seq=6,
                        positions=[
                            _wire_position(
                                symbol="SP500USDT",
                                pos_side="SHORT",
                                leverage=50,
                                qty="0.5",
                                entry_price="7340.0",
                                mark_price="7340.0",
                                sl_price="7490.0",
                            )
                        ],
                    )
                )
            )
            assert mark_calls == ["SPYUSDT", "SPYUSDT"]
            pos_restarted = source_restarted.state.positions[PositionKey("SPYUSDT", PosSide.SHORT)]
            assert pos_restarted.entry_price == Decimal("734")
            assert pos_restarted.stop is not None
            assert pos_restarted.stop.stop_price == Decimal("749")

            # 5) Offline frame (stream_is_live=False) with stale closed event preserves ratio (#16)
            await source_restarted.apply_master_state(
                BridgeMasterStatePayload.model_validate(
                    _wire_master_state(
                        seq=7,
                        stream_is_live=False,
                        positions=[
                            _wire_position(
                                symbol="SP500USDT",
                                pos_side="SHORT",
                                leverage=50,
                                qty="0.5",
                                entry_price="7340.0",
                                mark_price="7340.0",
                                sl_price="7490.0",
                            )
                        ],
                        events=[
                            {
                                "event_type": "closed",
                                "symbol": "SP500USDT",
                                "pos_side": "SHORT",
                                "occurred_at_ms": 1795692610000,
                            }
                        ],
                    )
                )
            )
            assert source_restarted._episode_alias_ratios == {
                PositionKey("SPYUSDT", PosSide.SHORT): Decimal("10")
            }

            # 6) Concurrent close -> reopen executes live mark fetch under lock (no TOCTOU) (#16)
            reopen_fetches = 0

            async def _reopen_mark(sym: str) -> Decimal | None:
                nonlocal reopen_fetches
                reopen_fetches += 1
                return Decimal("700.00") if sym == "SPYUSDT" else None

            source_restarted._live_mark_provider = _reopen_mark
            orig_sync = source_restarted._sync_episodes
            in_lock = asyncio.Event()
            release = asyncio.Event()

            async def _paused_sync(*args, **kwargs):
                if not in_lock.is_set():
                    in_lock.set()
                    await release.wait()
                return await orig_sync(*args, **kwargs)

            source_restarted._sync_episodes = _paused_sync  # type: ignore[method-assign]
            t_close = asyncio.create_task(
                source_restarted.apply_master_state(
                    BridgeMasterStatePayload.model_validate(_wire_master_state(seq=8, positions=[]))
                )
            )
            await in_lock.wait()
            t_reopen = asyncio.create_task(
                source_restarted.apply_master_state(
                    BridgeMasterStatePayload.model_validate(
                        _wire_master_state(
                            seq=9,
                            positions=[
                                _wire_position(
                                    symbol="SP500USDT",
                                    pos_side="SHORT",
                                    leverage=50,
                                    qty="0.5",
                                    entry_price="7340.0",
                                    mark_price="7340.0",
                                )
                            ],
                        )
                    )
                )
            )
            await asyncio.sleep(0.01)
            release.set()
            await asyncio.gather(t_close, t_reopen)
            assert reopen_fetches == 1
            assert source_restarted._episode_alias_ratios == {
                PositionKey("SPYUSDT", PosSide.SHORT): Decimal("10.4857")
            }
        finally:
            await db.close()


class TestFollowerSnapshotEndpoint:
    async def test_follower_snapshot_auth_and_payload(self, tmp_path):
        db, _trades, source, _deltas, _contacts, _clock = await _make_source(tmp_path)
        calls: list[tuple[str | None, bool]] = []

        async def _provider(account_id: str | None, refresh: bool):
            calls.append((account_id, refresh))
            return {
                "account_id": account_id or "pbe-f01",
                "venue": "AsterDex Testnet",
                "is_mainnet": False,
                "equity_usdt": "23.60",
                "wallet_usdt": "23.21",
                "available_usdt": "18.34",
                "unrealized_pnl_usdt": "0.38",
                "last_fill_note": "MARKET_OPEN BTCUSDT 0.005",
                "positions": [
                    {
                        "symbol": "BTCUSDT",
                        "side": "Long",
                        "margin_mode": "Isolated",
                        "leverage": 60,
                        "qty": "0.005",
                        "margin_usdt": "4.87",
                        "entry_price": "51343.14",
                        "mark_price": "51420.00",
                        "est_liq_price": "50494.64",
                        "unrealized_pnl_usdt": "0.38",
                        "tp_price": "51777",
                        "sl_price": "51160",
                    }
                ],
            }

        server = SignalBridgeServer(
            source,
            token="secret-token",
            host="127.0.0.1",
            port=0,
            follower_snapshot_provider=_provider,
        )
        await server.start()
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                r_unauth = await client.get(f"{server.base_url}/bridge/v1/follower-snapshot")
                assert r_unauth.status_code == 401

                r_ok = await client.get(
                    f"{server.base_url}/bridge/v1/follower-snapshot?account_id=pbe-f01&refresh=1",
                    headers={"Authorization": "Bearer secret-token"},
                )
                assert r_ok.status_code == 200
                body = r_ok.json()
                assert body["ok"] is True
                assert body["account_id"] == "pbe-f01"
                assert body["venue"] == "AsterDex Testnet"
                assert body["equity_usdt"] == "23.60"
                assert len(body["positions"]) == 1
                assert calls == [("pbe-f01", True)]
        finally:
            await server.stop()
            await db.close()
