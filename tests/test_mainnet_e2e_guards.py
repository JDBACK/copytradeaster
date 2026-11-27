"""Offline safety-guard unit tests for scripts/run_mainnet_pentagon_e2e.py.

Verifies zero-network safety invariants before any real Mainnet order is allowed:
- Explicit env gate CT_RUN_REAL_MAINNET_E2E=YES_REAL_MONEY fail-closed check.
- Isolated DB guard refusing testnet/prod DB filenames.
- Hard per-symbol quantity caps (BTC<=0.008, ETH<=0.005, CL<=0.08, BZ<=0.08, XAU==0).
- Hard 4.50 USDT equity drawdown circuit breaker (before/after & conservative floor).
- Multi-round unconditional flatten & 3-round flat verification audit.
- Secret redaction ensuring signer_key / tokens can NEVER leak into repr/JSON/Markdown.
- Mainnet agent JSON loader validation (0600 permission check, key/address mismatch).
- S10 real-data crash sequence parser & safety caps.
"""

from __future__ import annotations

import importlib.util
import json
import os
from dataclasses import dataclass
from decimal import Decimal as D
from pathlib import Path

import pytest
from eth_account import Account

from copytradeaster.domain.models import PosSide, Side

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "run_mainnet_pentagon_e2e.py"


def _load_runner_module():
    spec = importlib.util.spec_from_file_location("run_mainnet_pentagon_e2e", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    import sys

    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


M = _load_runner_module()


@dataclass
class _FakeBalance:
    asset: str
    balance: D
    cross_un_pnl: D = D("0")


@dataclass
class _FakePosition:
    symbol: str
    position_side: PosSide
    position_amt: D
    margin_type: str = "ISOLATED"
    un_realized_profit: D = D("0")


@dataclass
class _FakeOrder:
    symbol: str
    position_side: PosSide
    type: str
    order_id: int
    client_order_id: str


class _FakeMainnetClient:
    """Offline fake AsterClient simulating stubborn positions/orders across flatten rounds."""

    def __init__(
        self,
        *,
        positions: list[_FakePosition] | None = None,
        orders: list[_FakeOrder] | None = None,
        close_fails_first_n: int = 0,
        unscoped_open_orders_raises: bool = False,
        stubborn_forever: bool = False,
    ) -> None:
        self.positions: list[_FakePosition] = list(positions or ())
        self.orders: list[_FakeOrder] = list(orders or ())
        self.close_fails_first_n = close_fails_first_n
        self.unscoped_open_orders_raises = unscoped_open_orders_raises
        self.stubborn_forever = stubborn_forever
        self.cancel_calls: list[tuple[str, str | None, int | None]] = []
        self.place_calls: list[tuple[str, Side, PosSide, D, bool]] = []
        self.position_risk_calls = 0

    async def balance(self, _account_id: str):
        return [_FakeBalance("USDT", D("24.99"), D("0"))]

    async def position_risk(self, _account_id: str, symbol: str | None = None):
        self.position_risk_calls += 1
        if symbol is None:
            return list(self.positions)
        return [p for p in self.positions if p.symbol == symbol]

    async def open_orders(self, _account_id: str, symbol: str | None = None):
        if symbol is None and self.unscoped_open_orders_raises:
            raise RuntimeError("simulated -1000 unscoped openOrders error")
        if symbol is None:
            return list(self.orders)
        return [o for o in self.orders if o.symbol == symbol]

    async def cancel_order(
        self,
        _account_id: str,
        symbol: str,
        *,
        orig_client_order_id: str | None = None,
        order_id: int | None = None,
    ):
        self.cancel_calls.append((symbol, orig_client_order_id, order_id))
        if not self.stubborn_forever:
            self.orders = [
                o
                for o in self.orders
                if not (
                    o.symbol == symbol
                    and (
                        (orig_client_order_id and o.client_order_id == orig_client_order_id)
                        or (order_id is not None and o.order_id == order_id)
                    )
                )
            ]

    async def place_order(self, _account_id: str, req):
        self.place_calls.append(
            (req.symbol, req.side, req.position_side, req.quantity, req.reduce_only)
        )
        if self.close_fails_first_n > 0:
            self.close_fails_first_n -= 1
            raise RuntimeError("transient close error")
        if not self.stubborn_forever:
            for p in self.positions:
                if p.symbol == req.symbol and p.position_side == req.position_side:
                    p.position_amt = D("0")
        return _FakeOrder(
            symbol=req.symbol,
            position_side=req.position_side,
            type=req.type,
            order_id=9000 + len(self.place_calls),
            client_order_id=req.new_client_order_id,
        )


def test_env_gate_blocks_without_exact_confirmation() -> None:
    with pytest.raises(M.MainnetGateError):
        M.require_live_mainnet_gate({})
    with pytest.raises(M.MainnetGateError):
        M.require_live_mainnet_gate({M.ENV_GATE_NAME: "1"})
    with pytest.raises(M.MainnetGateError):
        M.require_live_mainnet_gate({M.ENV_GATE_NAME: "yes_real_money"})
    # Only exact uppercase sentinel passes.
    M.require_live_mainnet_gate({M.ENV_GATE_NAME: "YES_REAL_MONEY"})


def test_isolated_db_guard_forbids_testnet_and_prod_dbs() -> None:
    for bad in (
        Path("data/pentagon-live-testnet.sqlite3"),
        Path("data/pentagon-bridge-e2e.sqlite3"),
        Path("data/copytrade.sqlite3"),
        Path("data/my-prod.sqlite3"),
    ):
        with pytest.raises(M.SafetyCapError):
            M.validate_isolated_db_path(bad)
    ok = M.validate_isolated_db_path(Path("data/mainnet-e2e.sqlite3"))
    assert ok.name == "mainnet-e2e.sqlite3"


def test_per_symbol_hard_qty_caps() -> None:
    assert M.enforce_qty_cap("BTCUSDT", D("0.008")) == D("0.008")
    assert M.enforce_qty_cap("BTCUSDT", D("-0.004")) == D("0.004")
    assert M.enforce_qty_cap("ETHUSDT", D("0.005")) == D("0.005")
    assert M.enforce_qty_cap("CLUSDT", D("0.08")) == D("0.08")
    assert M.enforce_qty_cap("BZUSDT", D("0.08")) == D("0.08")

    with pytest.raises(M.SafetyCapError):
        M.enforce_qty_cap("BTCUSDT", D("0.009"))
    with pytest.raises(M.SafetyCapError):
        M.enforce_qty_cap("ETHUSDT", D("0.006"))
    with pytest.raises(M.SafetyCapError):
        M.enforce_qty_cap("CLUSDT", D("0.09"))
    with pytest.raises(M.SafetyCapError):
        M.enforce_qty_cap("BZUSDT", D("0.09"))
    with pytest.raises(M.SafetyCapError):
        M.enforce_qty_cap("XAUUSDT", D("0.001"))
    with pytest.raises(M.SafetyCapError):
        M.enforce_qty_cap("SOLUSDT", D("0.01"))


def test_loss_circuit_breaker_triggers_above_4_50_usdt() -> None:
    cb = M.LossCircuitBreaker(D("24.99"), D("4.50"))
    cp1 = cb.evaluate(
        stage="after_S1", current_equity_usdt=D("23.50"), wallet_balance_usdt=D("23.80")
    )
    assert cp1.breached is False
    assert cp1.loss_usdt == "1.4900"

    # Exactly 4.50 USDT loss does not breach (> 4.50 trips).
    cp2 = cb.evaluate(
        stage="after_S2", current_equity_usdt=D("20.49"), wallet_balance_usdt=D("20.49")
    )
    assert cp2.breached is False

    # 4.51 USDT loss MUST immediately trip!
    with pytest.raises(M.CircuitBreakerTrippedError) as exc_info:
        cb.evaluate(
            stage="after_S3", current_equity_usdt=D("20.48"), wallet_balance_usdt=D("20.99")
        )
    assert exc_info.value.stage == "after_S3"
    assert exc_info.value.loss == D("4.5100")
    assert cb.tripped_stage == "after_S3"
    assert cb.checkpoints[-1].breached is True


def test_loss_circuit_breaker_uses_conservative_wallet_or_equity_floor() -> None:
    cb = M.LossCircuitBreaker(D("24.99"), D("4.50"))
    with pytest.raises(M.CircuitBreakerTrippedError):
        cb.evaluate(
            stage="uPnL_spike", current_equity_usdt=D("20.00"), wallet_balance_usdt=D("24.50")
        )


async def test_compute_total_equity_includes_isolated_upnl() -> None:
    class _Client:
        async def balance(self, _aid):
            return [_FakeBalance("USDT", D("24.50"), D("0.10"))]

        async def position_risk(self, _aid):
            return [
                _FakePosition("BTCUSDT", PosSide.LONG, D("0.001"), "ISOLATED", D("-0.35")),
                _FakePosition("CLUSDT", PosSide.LONG, D("0.070"), "ISOLATED", D("0.05")),
                _FakePosition("ETHUSDT", PosSide.LONG, D("0"), "ISOLATED", D("9.99")),
            ]

    eq, wallet = await M.compute_total_equity_usdt(_Client(), "f1")
    assert wallet == D("24.50")
    assert eq == D("24.30")


async def test_flatten_retries_transient_error_and_falls_back_per_symbol_orders() -> None:
    fake = _FakeMainnetClient(
        positions=[
            _FakePosition("BTCUSDT", PosSide.LONG, D("0.002")),
            _FakePosition("BTCUSDT", PosSide.SHORT, D("-0.001")),
            _FakePosition("BZUSDT", PosSide.LONG, D("0.07")),
        ],
        orders=[
            _FakeOrder("BTCUSDT", PosSide.LONG, "STOP_MARKET", 101, "ct-stop-1"),
            _FakeOrder("ETHUSDT", PosSide.LONG, "LIMIT", 102, "mnet-gtx-1"),
        ],
        close_fails_first_n=1,
        unscoped_open_orders_raises=True,
    )
    audit = await M.flatten_all_mainnet_positions(
        fake,
        "f1",
        max_rounds=4,
        verification_rounds=3,
        sleep_s=0.0,
    )
    assert audit.is_flat is True
    assert audit.verification_rounds == 3
    assert set(audit.canceled_order_ids) == {101, 102}
    assert audit.remaining_positions == []
    assert audit.remaining_orders == []
    # Verify HEDGE close sides: LONG -> SELL (reduce_only=False), SHORT -> BUY (reduce_only=False)
    sides_by_leg = {(sym, ps): (side, ro) for sym, side, ps, _q, ro in fake.place_calls}
    assert sides_by_leg[("BTCUSDT", PosSide.LONG)] == (Side.SELL, False)
    assert sides_by_leg[("BTCUSDT", PosSide.SHORT)] == (Side.BUY, False)
    assert sides_by_leg[("BZUSDT", PosSide.LONG)] == (Side.SELL, False)


async def test_flatten_raises_loudly_if_position_refuses_to_close() -> None:
    fake = _FakeMainnetClient(
        positions=[_FakePosition("BTCUSDT", PosSide.LONG, D("0.001"))],
        stubborn_forever=True,
    )
    with pytest.raises(M.FlattenVerificationError):
        await M.flatten_all_mainnet_positions(
            fake,
            "f1",
            max_rounds=2,
            verification_rounds=2,
            sleep_s=0.0,
        )


def test_load_mainnet_agent_enforces_0600_and_never_prints_secret(tmp_path: Path) -> None:
    acct = Account.create()
    secret_hex = acct.key.hex()
    cred_file = tmp_path / "agent.json"
    cred_file.write_text(
        json.dumps(
            {
                "agent_name": "pentagonraz",
                "user_address": M.EXPECTED_USER_ADDRESS,
                "signer_address": acct.address,
                "signer_key": secret_hex,
            }
        ),
        encoding="utf-8",
    )
    os.chmod(cred_file, 0o644)
    with pytest.raises(PermissionError):
        M.load_mainnet_agent(
            cred_file,
            expected_signer=acct.address,
            check_permissions=True,
        )

    os.chmod(cred_file, 0o600)
    creds = M.load_mainnet_agent(cred_file, expected_signer=acct.address)
    assert secret_hex not in repr(creds)
    assert secret_hex not in str(creds)
    assert "<REDACTED>" in repr(creds)


def test_sanitize_for_output_scrubs_secrets_recursively() -> None:
    fake_key = "0x" + "ab" * 32
    payload = {
        "error": f"bad stuff with {fake_key} and {fake_key[2:]}",
        "nested": [{"msg": f"token={fake_key}"}],
    }
    cleaned = M.sanitize_for_output(payload, [fake_key])
    dumped = json.dumps(cleaned)
    assert fake_key not in dumped
    assert fake_key[2:] not in dumped
    assert "<REDACTED>" in dumped


def test_slippage_bps_signs_and_crash_sequence_loader() -> None:
    # BUY above mark = positive adverse slippage; SELL below mark = positive adverse slippage.
    assert M.compute_slippage_bps(Side.BUY, D("60000"), D("60006")) == D("1.00")
    assert M.compute_slippage_bps(Side.BUY, D("60000"), D("59994")) == D("-1.00")
    assert M.compute_slippage_bps(Side.SELL, D("60000"), D("59994")) == D("1.00")
    assert M.compute_slippage_bps(Side.SELL, D("60000"), D("60006")) == D("-1.00")

    src, steps = M.load_crash_sequence_steps()
    assert len(steps) >= 9
    actions = [s.action for s in steps]
    assert actions[0] == "open"
    assert "partial_close" in actions
    assert actions.count("scale_in") >= 2
    assert actions.count("sl_trail") >= 3
    assert "add_margin" in actions
    assert actions[-1] == "close"
    for st in steps:
        assert st.target_btc_qty <= M.QTY_CAPS["BTCUSDT"]
    assert src != ""
