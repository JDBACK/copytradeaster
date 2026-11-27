"""Standalone, ultra-defensive real-money AsterDex Mainnet S0–S10 E2E runner.

Executes the full PentagonStream Signal Bridge -> CopyTradeAster Mainnet E2E
battery against ``https://fapi.asterdex.com`` (``chainId=1666``,
``CT_ALLOW_MAINNET=true``) using ONLY ``data/mainnet_agent.json`` and an
isolated ``0600`` database ``data/mainnet-e2e.sqlite3`` with an ephemeral
localhost Signal Bridge port (``0``).

Usage (ONLY after audit approval and explicit operator authorization):
    CT_RUN_REAL_MAINNET_E2E=YES_REAL_MONEY uv run python scripts/run_mainnet_pentagon_e2e.py

Safety guarantees:
- Refuses to send ANY live order unless ``CT_RUN_REAL_MAINNET_E2E=YES_REAL_MONEY``.
- Hard loss circuit breaker: aborts and immediately flattens ALL positions and
  orders if ``(start_equity_usdt - current_equity_usdt) > 4.50 USDT`` (checked
  before & after every scenario S0–S10 and during S7 trigger wait).
- Per-symbol hard quantity caps: ``BTCUSDT <= 0.008``, ``ETHUSDT <= 0.005``,
  ``CLUSDT <= 0.08``, ``BZUSDT <= 0.08``, ``XAUUSDT == 0``.
- Unconditional ``try ... finally`` independent raw Mainnet REST flatten + 3-round
  FLAT audit asserting ``0`` open positions and ``0`` open orders across all symbols.
- Never prints ``signer_key`` or any secret to stdout, logs, JSON, or Markdown.
- Never touches ``data/pentagon-live-testnet.sqlite3``, port ``8091``, or any
  external process/repository.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import secrets
import statistics
import sys
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, ROUND_HALF_UP
from decimal import Decimal as D
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
from eth_account import Account

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from copytradeaster.app import App  # noqa: E402
from copytradeaster.application.adapters import build_stage2_composition  # noqa: E402
from copytradeaster.application.engine import Stage2Process  # noqa: E402
from copytradeaster.aster.rate_limits import RateLimits  # noqa: E402
from copytradeaster.aster.trading_api import (  # noqa: E402
    AsterClient,
    AsterError,
    PlaceOrderRequest,
)
from copytradeaster.bridge import HEALTH_PATH  # noqa: E402
from copytradeaster.bridge.protocol import BridgePositionPayload  # noqa: E402
from copytradeaster.bridge.source import _to_position_state  # noqa: E402
from copytradeaster.config import Settings  # noqa: E402
from copytradeaster.credentials.service import SqliteCredentials  # noqa: E402
from copytradeaster.domain.models import (  # noqa: E402
    PosSide,
    RiskPolicy,
    Side,
    normalize_margin_type,
)
from copytradeaster.notifications.worker import reentry_keyboard  # noqa: E402
from copytradeaster.storage.database import Database  # noqa: E402
from copytradeaster.storage.repositories import (  # noqa: E402
    NonceStore,
    SettingsRepo,
    TelegramUserRepo,
)

# ---------------------------------------------------------------------------
# Strict Mainnet constants & hard safety caps
# ---------------------------------------------------------------------------
ENV_GATE_NAME = "CT_RUN_REAL_MAINNET_E2E"
ENV_GATE_VALUE = "YES_REAL_MONEY"

MAINNET_REST_URL = "https://fapi.asterdex.com"
MAINNET_WS_URL = "wss://fstream.asterdex.com/ws"
MAINNET_TRADING_CHAIN_ID = 1666
MAINNET_REGISTRATION_CHAIN_ID = 56

EXPECTED_USER_ADDRESS = "0x255006Ca159F02f887027E1b70B6fA6f57cEE5Dd"
EXPECTED_SIGNER_ADDRESS = "0xf4a8cd6AAA205fe1D65Ec4F9d84Ad9eC17B713fd"
EXPECTED_AGENT_NAME = "pentagonraz"

AGENT_CRED_PATH = REPO_ROOT / "data" / "mainnet_agent.json"
E2E_DB_PATH = REPO_ROOT / "data" / "mainnet-e2e.sqlite3"
E2E_LOG_PATH = REPO_ROOT / "data" / "logs" / "mainnet-e2e.log"
RESULTS_JSON_PATH = REPO_ROOT / "data" / "mainnet_e2e_results.json"
REPORT_MD_PATH = REPO_ROOT / "data" / "mainnet_e2e_report.md"
FORBIDDEN_DB_NAMES = frozenset(
    {
        "pentagon-live-testnet.sqlite3",
        "pentagon-bridge-e2e.sqlite3",
        "copytrade.sqlite3",
    }
)

LIVE_CRASH_LOG_PATH = REPO_ROOT / "data" / "logs" / "pentagon-live-bot.log"
PENTAGON_SRC = Path("/home/jd_ebash/pentagonstram/src")

FOLLOWER_ID = "mainnet-e2e-f01"
OWNER_TG_ID = 777009

HARD_MAX_LOSS_USDT = D("4.50")
WATCHED_SYMBOLS: tuple[str, ...] = (
    "BTCUSDT",
    "ETHUSDT",
    "CLUSDT",
    "BZUSDT",
    "XAUUSDT",
)
QTY_CAPS: dict[str, D] = {
    "BTCUSDT": D("0.008"),
    "ETHUSDT": D("0.005"),
    "CLUSDT": D("0.08"),
    "BZUSDT": D("0.08"),
    "XAUUSDT": D("0"),
}
TIER2_BTC_THRESHOLD_USDT = D("400")


# ---------------------------------------------------------------------------
# Exceptions & pure safety models
# ---------------------------------------------------------------------------
class MainnetGateError(RuntimeError):
    """Raised when the explicit real-money Mainnet execution gate is missing."""


class SafetyCapError(RuntimeError):
    """Raised when any symbol or quantity exceeds the hard Mainnet safety cap."""


class CircuitBreakerTrippedError(RuntimeError):
    """Raised immediately when drawdown exceeds HARD_MAX_LOSS_USDT."""

    def __init__(
        self,
        *,
        stage: str,
        start_equity: D,
        current_equity: D,
        loss: D,
        max_loss: D,
    ) -> None:
        self.stage = stage
        self.start_equity = start_equity
        self.current_equity = current_equity
        self.loss = loss
        self.max_loss = max_loss
        super().__init__(
            f"CIRCUIT BREAKER TRIPPED at {stage}: "
            f"start={start_equity} current={current_equity} "
            f"loss={loss} > cap={max_loss} USDT"
        )


class FlattenVerificationError(RuntimeError):
    """Raised when post-run flatten cannot confirm 0 positions and 0 open orders."""


@dataclass(frozen=True, slots=True)
class MainnetAgentCreds:
    """Secret-safe container for data/mainnet_agent.json."""

    agent_name: str
    user_address: str
    signer_address: str
    signer_key: str = field(repr=False)

    def __repr__(self) -> str:
        return (
            f"MainnetAgentCreds(agent_name={self.agent_name!r}, "
            f"user_address={self.user_address!r}, "
            f"signer_address={self.signer_address!r}, "
            "signer_key='<REDACTED>')"
        )

    def __str__(self) -> str:
        return repr(self)


@dataclass(frozen=True, slots=True)
class EquityCheckpoint:
    stage: str
    timestamp_utc: str
    wallet_balance_usdt: str
    equity_usdt: str
    loss_usdt: str
    breached: bool


class LossCircuitBreaker:
    """Hard cumulative loss circuit breaker checked before & after every scenario."""

    def __init__(self, start_equity_usdt: D, max_loss_usdt: D = HARD_MAX_LOSS_USDT) -> None:
        if not start_equity_usdt.is_finite() or start_equity_usdt <= 0:
            raise ValueError("start_equity_usdt must be finite and positive")
        if not max_loss_usdt.is_finite() or max_loss_usdt <= 0:
            raise ValueError("max_loss_usdt must be finite and positive")
        self.start_equity_usdt = start_equity_usdt
        self.max_loss_usdt = max_loss_usdt
        self.max_observed_loss_usdt = D("0")
        self.tripped_stage: str | None = None
        self.checkpoints: list[EquityCheckpoint] = []

    def evaluate(
        self,
        *,
        stage: str,
        current_equity_usdt: D,
        wallet_balance_usdt: D | None = None,
    ) -> EquityCheckpoint:
        if not current_equity_usdt.is_finite():
            raise ValueError("current_equity_usdt must be finite")
        wallet = current_equity_usdt if wallet_balance_usdt is None else wallet_balance_usdt
        # Use conservative floor across mark-to-market equity and wallet balance.
        effective_equity = min(current_equity_usdt, wallet)
        loss = (self.start_equity_usdt - effective_equity).quantize(D("0.0001"))
        if loss > self.max_observed_loss_usdt:
            self.max_observed_loss_usdt = loss
        breached = loss > self.max_loss_usdt
        cp = EquityCheckpoint(
            stage=stage,
            timestamp_utc=datetime.now(UTC).isoformat(),
            wallet_balance_usdt=format(wallet.quantize(D("0.0001")), "f"),
            equity_usdt=format(current_equity_usdt.quantize(D("0.0001")), "f"),
            loss_usdt=format(loss, "f"),
            breached=breached,
        )
        self.checkpoints.append(cp)
        if breached:
            self.tripped_stage = stage
            raise CircuitBreakerTrippedError(
                stage=stage,
                start_equity=self.start_equity_usdt,
                current_equity=effective_equity,
                loss=loss,
                max_loss=self.max_loss_usdt,
            )
        return cp


@dataclass(frozen=True, slots=True)
class FlatAuditResult:
    is_flat: bool
    flatten_rounds: int
    verification_rounds: int
    canceled_order_ids: list[int]
    closed_positions: list[dict[str, str]]
    remaining_positions: list[dict[str, str]]
    remaining_orders: list[dict[str, Any]]
    watched_symbols_checked: list[str]


@dataclass(frozen=True, slots=True)
class CrashReplayStep:
    step_no: int
    source_timestamp_msk: str
    action: str  # open | partial_close | scale_in | sl_trail | add_margin | close
    source_detail: str
    target_btc_qty: D
    sl_offset_pct: D | None
    extra_margin_delta_usdt: D = D("0")


# ---------------------------------------------------------------------------
# Pure safety guards & helpers (unit-tested offline)
# ---------------------------------------------------------------------------
def require_live_mainnet_gate(environ: dict[str, str] | None = None) -> None:
    """Fail closed unless CT_RUN_REAL_MAINNET_E2E=YES_REAL_MONEY is explicitly set."""
    env = os.environ if environ is None else environ
    actual = str(env.get(ENV_GATE_NAME, "")).strip()
    if actual != ENV_GATE_VALUE:
        raise MainnetGateError(
            f"REFUSED: live Mainnet execution requires {ENV_GATE_NAME}={ENV_GATE_VALUE} "
            f"(got {actual!r})"
        )


def validate_isolated_db_path(db_path: Path) -> Path:
    """Refuse to touch any production/testnet database path."""
    resolved = db_path.resolve()
    if resolved.name in FORBIDDEN_DB_NAMES:
        raise SafetyCapError(f"REFUSED: forbidden DB path {resolved.name!r}")
    if "testnet" in resolved.name.lower() or "prod" in resolved.name.lower():
        raise SafetyCapError(f"REFUSED: unsafe DB name {resolved.name!r}")
    return resolved


def enforce_qty_cap(symbol: str, qty: D, *, allow_zero: bool = False) -> D:
    """Enforce hard per-symbol Mainnet quantity caps before any order/signal."""
    sym = str(symbol or "").strip().upper()
    if sym not in QTY_CAPS:
        raise SafetyCapError(f"REFUSED: symbol {sym!r} is outside allowed Mainnet E2E cap table")
    if not qty.is_finite():
        raise SafetyCapError(f"REFUSED: non-finite qty for {sym}")
    abs_qty = abs(qty)
    if abs_qty == 0 and allow_zero:
        return abs_qty
    cap = QTY_CAPS[sym]
    if cap <= 0:
        raise SafetyCapError(f"REFUSED: {sym} has hard cap 0 (must never open live on Mainnet)")
    if abs_qty > cap:
        raise SafetyCapError(f"REFUSED: {sym} qty {abs_qty} exceeds hard cap {cap}")
    return abs_qty


def load_mainnet_agent(
    path: Path = AGENT_CRED_PATH,
    *,
    expected_user: str = EXPECTED_USER_ADDRESS,
    expected_signer: str = EXPECTED_SIGNER_ADDRESS,
    expected_agent_name: str = EXPECTED_AGENT_NAME,
    check_permissions: bool = True,
) -> MainnetAgentCreds:
    """Load and verify Mainnet agent JSON strictly without exposing signer_key."""
    if not path.exists():
        raise FileNotFoundError(f"Mainnet agent file missing: {path}")
    if check_permissions and os.name == "posix":
        mode = path.stat().st_mode & 0o777
        if mode & 0o077:
            raise PermissionError(
                f"REFUSED: {path.name} has insecure permissions {oct(mode)} (must be 0600)"
            )
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("mainnet_agent.json must be a JSON object")
    agent_name = str(raw.get("agent_name", "")).strip()
    user_address = str(raw.get("user_address", "")).strip()
    signer_address = str(raw.get("signer_address", "")).strip()
    signer_key = str(raw.get("signer_key", "")).strip()

    if agent_name != expected_agent_name:
        raise ValueError(f"unexpected agent_name {agent_name!r} (want {expected_agent_name!r})")
    if user_address.lower() != expected_user.lower():
        raise ValueError("user_address mismatch against pinned Mainnet account")
    if signer_address.lower() != expected_signer.lower():
        raise ValueError("signer_address mismatch against pinned Mainnet signer")
    if not signer_key:
        raise ValueError("signer_key is empty")
    try:
        derived = Account.from_key(signer_key).address
    except Exception as exc:
        raise ValueError("invalid signer_key format") from exc
    if derived.lower() != signer_address.lower():
        raise ValueError("signer_key does not match signer_address")
    return MainnetAgentCreds(
        agent_name=agent_name,
        user_address=user_address,
        signer_address=signer_address,
        signer_key=signer_key,
    )


def sanitize_for_output(obj: Any, secrets_to_scrub: list[str] | tuple[str, ...]) -> Any:
    """Recursively redact any secret substring from structured output."""
    needles: list[str] = []
    for raw in secrets_to_scrub:
        token = str(raw or "").strip()
        if len(token) >= 8:
            needles.append(token)
            stripped = token.removeprefix("0x").removeprefix("0X")
            if len(stripped) >= 8 and stripped != token:
                needles.append(stripped)

    def _scrub_str(text: str) -> str:
        out = text
        for needle in needles:
            if needle in out:
                out = out.replace(needle, "<REDACTED>")
        return out

    if isinstance(obj, str):
        return _scrub_str(obj)
    if isinstance(obj, dict):
        return {_scrub_str(str(k)): sanitize_for_output(v, needles) for k, v in obj.items()}
    if isinstance(obj, list):
        return [sanitize_for_output(v, needles) for v in obj]
    if isinstance(obj, tuple):
        return [sanitize_for_output(v, needles) for v in obj]
    return obj


def round_tick(price: D, tick: D, *, down: bool = False) -> D:
    if tick <= 0:
        return price
    rounding = ROUND_DOWN if down else ROUND_HALF_UP
    return (price / tick).to_integral_value(rounding=rounding) * tick


def compute_slippage_bps(side: Side, reference_mark: D, avg_fill_price: D) -> D:
    """Signed adverse slippage in bps (+ = worse than mark, - = price improvement)."""
    if reference_mark <= 0 or avg_fill_price <= 0:
        return D("0")
    if side == Side.BUY:
        raw = (avg_fill_price - reference_mark) / reference_mark * D("10000")
    else:
        raw = (reference_mark - avg_fill_price) / reference_mark * D("10000")
    return raw.quantize(D("0.01"), rounding=ROUND_HALF_UP)


async def compute_total_equity_usdt(client: Any, account_id: str) -> tuple[D, D]:
    """Return ``(total_equity_usdt, wallet_balance_usdt)`` from live REST."""
    balances = await client.balance(account_id)
    usdt = next((b for b in balances if str(b.asset).upper() == "USDT"), None)
    if usdt is None:
        return D("0"), D("0")
    wallet = D(str(usdt.balance))
    cross_un_pnl = D(str(getattr(usdt, "cross_un_pnl", D("0"))))
    positions = await client.position_risk(account_id)
    iso_un_pnl = sum(
        (
            D(str(p.un_realized_profit))
            for p in positions
            if p.position_amt != 0 and normalize_margin_type(p.margin_type) == "ISOLATED"
        ),
        D("0"),
    )
    return wallet + cross_un_pnl + iso_un_pnl, wallet


async def _collect_all_open_orders(
    client: Any, account_id: str, watched_symbols: tuple[str, ...]
) -> list[Any]:
    """Read open orders across all symbols, falling back to per-symbol reads."""
    seen: dict[tuple[str, int, str], Any] = {}
    try:
        for order in await client.open_orders(account_id):
            seen[(order.symbol, int(order.order_id), str(order.client_order_id))] = order
    except Exception:
        pass
    for sym in watched_symbols:
        with contextlib.suppress(Exception):
            for order in await client.open_orders(account_id, symbol=sym):
                seen[(order.symbol, int(order.order_id), str(order.client_order_id))] = order
    return list(seen.values())


async def flatten_all_mainnet_positions(
    client: Any,
    account_id: str,
    *,
    watched_symbols: tuple[str, ...] = WATCHED_SYMBOLS,
    max_rounds: int = 5,
    verification_rounds: int = 3,
    sleep_s: float = 0.8,
) -> FlatAuditResult:
    """Unconditionally cancel ALL open orders and close ALL positions via raw REST.

    Executes up to ``max_rounds`` cancel+close passes, followed by
    ``verification_rounds`` independent clean checks confirming ZERO open
    positions and ZERO open orders across every symbol + ``watched_symbols``.
    """
    canceled_ids: list[int] = []
    closed_positions: list[dict[str, str]] = []
    flatten_rounds = 0

    for attempt in range(1, max_rounds + 1):
        flatten_rounds = attempt
        open_orders = await _collect_all_open_orders(client, account_id, watched_symbols)
        for order in open_orders:
            coid = str(getattr(order, "client_order_id", "") or "")
            oid = int(getattr(order, "order_id", 0) or 0)
            with contextlib.suppress(Exception):
                if coid:
                    await client.cancel_order(account_id, order.symbol, orig_client_order_id=coid)
                else:
                    await client.cancel_order(account_id, order.symbol, order_id=oid)
                if oid and oid not in canceled_ids:
                    canceled_ids.append(oid)

        positions = await client.position_risk(account_id)
        nonzero = [p for p in positions if p.position_amt != 0]
        for pos in nonzero:
            close_side = Side.SELL if pos.position_amt > 0 else Side.BUY
            req = PlaceOrderRequest(
                symbol=pos.symbol,
                side=close_side,
                type="MARKET",
                quantity=abs(pos.position_amt),
                reduce_only=pos.position_side == PosSide.BOTH,
                position_side=pos.position_side,
                new_client_order_id=f"mnet-flat-{attempt}-{time.time_ns()}"[:36],
                new_order_resp_type="RESULT",
            )
            with contextlib.suppress(Exception):
                res = await client.place_order(account_id, req)
                closed_positions.append(
                    {
                        "symbol": pos.symbol,
                        "pos_side": pos.position_side.value,
                        "qty": str(abs(pos.position_amt)),
                        "order_id": str(getattr(res, "order_id", "")),
                    }
                )

        if not open_orders and not nonzero:
            break
        if sleep_s > 0:
            await asyncio.sleep(sleep_s)

    return await verify_all_flat_mainnet(
        client,
        account_id,
        watched_symbols=watched_symbols,
        verification_rounds=verification_rounds,
        sleep_s=min(sleep_s, 0.5),
        flatten_rounds=flatten_rounds,
        canceled_order_ids=canceled_ids,
        closed_positions=closed_positions,
    )


async def verify_all_flat_mainnet(
    client: Any,
    account_id: str,
    *,
    watched_symbols: tuple[str, ...] = WATCHED_SYMBOLS,
    verification_rounds: int = 3,
    sleep_s: float = 0.5,
    flatten_rounds: int = 0,
    canceled_order_ids: list[int] | None = None,
    closed_positions: list[dict[str, str]] | None = None,
) -> FlatAuditResult:
    """Run ``verification_rounds`` independent signed checks proving 100% FLAT."""
    remaining_positions: list[dict[str, str]] = []
    remaining_orders: list[dict[str, Any]] = []
    rounds_done = 0

    for idx in range(1, max(1, verification_rounds) + 1):
        rounds_done = idx
        positions = await client.position_risk(account_id)
        remaining_positions = [
            {
                "symbol": p.symbol,
                "pos_side": p.position_side.value,
                "qty": str(p.position_amt),
            }
            for p in positions
            if p.position_amt != 0
        ]
        # Also verify every watched symbol explicitly so empty global responses cannot hide legs.
        for sym in watched_symbols:
            for p in await client.position_risk(account_id, sym):
                if p.position_amt != 0:
                    entry = {
                        "symbol": p.symbol,
                        "pos_side": p.position_side.value,
                        "qty": str(p.position_amt),
                    }
                    if entry not in remaining_positions:
                        remaining_positions.append(entry)

        orders = await _collect_all_open_orders(client, account_id, watched_symbols)
        remaining_orders = [
            {
                "symbol": o.symbol,
                "pos_side": o.position_side.value,
                "type": o.type,
                "order_id": int(o.order_id),
                "client_order_id": str(o.client_order_id),
            }
            for o in orders
        ]
        if remaining_positions or remaining_orders:
            raise FlattenVerificationError(
                f"Account {account_id} NOT FLAT on verification round {idx}: "
                f"positions={remaining_positions} orders={remaining_orders}"
            )
        if idx < verification_rounds and sleep_s > 0:
            await asyncio.sleep(sleep_s)

    return FlatAuditResult(
        is_flat=True,
        flatten_rounds=flatten_rounds,
        verification_rounds=rounds_done,
        canceled_order_ids=list(canceled_order_ids or ()),
        closed_positions=list(closed_positions or ()),
        remaining_positions=[],
        remaining_orders=[],
        watched_symbols_checked=list(watched_symbols),
    )


# ---------------------------------------------------------------------------
# Real-data loader for S10 (today's 17:42–18:08 MSK crash sequence)
# ---------------------------------------------------------------------------
_PLAN_RE = re.compile(
    r"^(2026-11-27 (?:17:4[2-9]|17:5\d|18:0[0-2]):\d{2}),\d+\s+INFO\s+"
    r"copytradeaster\.trading\.coordinator:.*plan:\s*(\[.*\])$"
)
_BRIDGE_CLOSE_RE = re.compile(
    r"^(2026-11-27 18:01:\d{2}),\d+\s+INFO\s+copytradeaster\.bridge\.source:\s*"
    r"bridge closed episode 5"
)

_FALLBACK_CRASH_STEPS: tuple[CrashReplayStep, ...] = (
    CrashReplayStep(
        1,
        "2026-11-27 17:42:38",
        "open",
        "MARKET_OPEN 0.202 + SL",
        D("0.002"),
        D("0.035"),
        D("2.80"),
    ),
    CrashReplayStep(
        2,
        "2026-11-27 17:43:44",
        "partial_close",
        "MARKET_CLOSE 0.101 (-50%)",
        D("0.001"),
        D("0.035"),
    ),
    CrashReplayStep(
        3,
        "2026-11-27 17:44:00",
        "scale_in",
        "MARKET_OPEN +0.210",
        D("0.002"),
        D("0.035"),
        D("2.00"),
    ),
    CrashReplayStep(
        4,
        "2026-11-27 17:47:51",
        "scale_in",
        "MARKET_OPEN +0.189",
        D("0.003"),
        D("0.035"),
        D("2.00"),
    ),
    CrashReplayStep(5, "2026-11-27 17:48:55", "sl_trail", "SL trail #1", D("0.003"), D("0.038")),
    CrashReplayStep(6, "2026-11-27 17:51:54", "sl_trail", "SL trail #2", D("0.003"), D("0.041")),
    CrashReplayStep(7, "2026-11-27 17:53:13", "sl_trail", "SL trail #3", D("0.003"), D("0.044")),
    CrashReplayStep(
        8,
        "2026-11-27 18:00:17",
        "add_margin",
        "ADJUST_MARGIN +100 -> +1.50",
        D("0.003"),
        D("0.044"),
        D("1.50"),
    ),
    CrashReplayStep(9, "2026-11-27 18:00:30", "sl_trail", "SL trail #4", D("0.003"), D("0.047")),
    CrashReplayStep(
        10,
        "2026-11-27 18:01:48",
        "close",
        "CANCEL_ORDER + MARKET_CLOSE 0.500",
        D("0"),
        None,
    ),
)


def load_crash_sequence_steps(
    log_path: Path = LIVE_CRASH_LOG_PATH,
) -> tuple[str, list[CrashReplayStep]]:
    """Parse today's real 17:42–18:02 MSK crash sequence from live bridge logs.

    Scales Rast's 0.20 -> 0.10 -> 0.31 -> 0.50 BTC episode safely onto
    ``0.001–0.003 BTC`` (strictly <= ``QTY_CAPS['BTCUSDT']``).
    """
    if not log_path.exists():
        return "embedded-fallback", list(_FALLBACK_CRASH_STEPS)

    parsed: list[CrashReplayStep] = []
    opened = False
    scale_count = 0
    trail_count = 0
    current_qty = D("0")
    current_sl_offset = D("0.035")

    for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if "post-open isolated margin parity plan" in line:
            continue
        m = _PLAN_RE.match(line.strip())
        if not m:
            continue
        ts_msk, plan_str = m.group(1), m.group(2)
        if not opened and "'MARKET_OPEN'" in plan_str and "'PLACE_STOP'" in plan_str:
            opened = True
            current_qty = D("0.002")
            parsed.append(
                CrashReplayStep(
                    len(parsed) + 1,
                    ts_msk,
                    "open",
                    plan_str,
                    current_qty,
                    current_sl_offset,
                    D("2.80"),
                )
            )
        elif opened and "'MARKET_CLOSE'" in plan_str and "'CANCEL_ORDER'" not in plan_str:
            current_qty = D("0.001")
            parsed.append(
                CrashReplayStep(
                    len(parsed) + 1,
                    ts_msk,
                    "partial_close",
                    plan_str,
                    current_qty,
                    current_sl_offset,
                )
            )
        elif opened and "'MARKET_OPEN'" in plan_str and "'PLACE_STOP'" not in plan_str:
            scale_count += 1
            current_qty = min(D("0.003"), current_qty + D("0.001"))
            parsed.append(
                CrashReplayStep(
                    len(parsed) + 1,
                    ts_msk,
                    "scale_in",
                    plan_str,
                    current_qty,
                    current_sl_offset,
                    D("2.00"),
                )
            )
        elif opened and "'PLACE_STOP'" in plan_str and "'CANCEL_ORDER'" in plan_str:
            trail_count += 1
            current_sl_offset = (current_sl_offset + D("0.003")).quantize(D("0.001"))
            parsed.append(
                CrashReplayStep(
                    len(parsed) + 1,
                    ts_msk,
                    "sl_trail",
                    f"trail #{trail_count}: {plan_str}",
                    current_qty,
                    current_sl_offset,
                )
            )
        elif opened and "'ADJUST_MARGIN'" in plan_str:
            parsed.append(
                CrashReplayStep(
                    len(parsed) + 1,
                    ts_msk,
                    "add_margin",
                    plan_str,
                    current_qty,
                    current_sl_offset,
                    D("1.50"),
                )
            )
        elif opened and "'CANCEL_ORDER'" in plan_str and "'MARKET_CLOSE'" in plan_str:
            current_qty = D("0")
            parsed.append(
                CrashReplayStep(
                    len(parsed) + 1,
                    ts_msk,
                    "close",
                    plan_str,
                    D("0"),
                    None,
                )
            )
            break

    actions = [s.action for s in parsed]
    if (
        len(parsed) >= 9
        and actions[0] == "open"
        and "partial_close" in actions
        and actions.count("scale_in") >= 2
        and actions.count("sl_trail") >= 3
        and "add_margin" in actions
        and actions[-1] == "close"
    ):
        for step in parsed:
            if step.target_btc_qty > 0:
                enforce_qty_cap("BTCUSDT", step.target_btc_qty)
        return str(log_path), parsed
    return "embedded-fallback", list(_FALLBACK_CRASH_STEPS)


# ---------------------------------------------------------------------------
# Report rendering (Markdown + secret-scrubbed JSON)
# ---------------------------------------------------------------------------
def render_markdown_report(results: dict[str, Any]) -> str:
    """Render clean human-readable Mainnet E2E Markdown report."""
    summary = results.get("summary", {})
    scenarios = results.get("scenarios", {})
    flat_audit = results.get("flat_audit", {})

    lines = [
        "# AsterDex Mainnet Real-Money E2E Report (S0–S10)",
        "",
        f"- **Generated (UTC):** `{results.get('finished_at_utc', '')}`",
        f"- **Account:** `{results.get('user_address', '')}` "
        f"(signer `{results.get('signer_address', '')}`, agent `{results.get('agent_name', '')}`)",
        f"- **Verdict:** **{summary.get('verdict', 'UNKNOWN')}**",
        f"- **Start Equity:** `{summary.get('start_equity_usdt', '?')} USDT` | "
        f"**End Equity:** `{summary.get('end_equity_usdt', '?')} USDT` | "
        f"**Net Delta:** `{summary.get('net_delta_usdt', '?')} USDT`",
        f"- **Total Commissions (`/fapi/v3/userTrades`):** "
        f"`{summary.get('total_commission_usdt', '?')} USDT` | "
        f"**Max Drawdown:** `{summary.get('max_drawdown_usdt', '?')} USDT` "
        f"(hard cap `<= {HARD_MAX_LOSS_USDT} USDT`)",
        f"- **Circuit Breaker Tripped:** `{summary.get('circuit_breaker_tripped', False)}`",
        f"- **Final Flat Audit:** `is_flat={flat_audit.get('is_flat')}` "
        f"(`remaining_positions={len(flat_audit.get('remaining_positions', []))}`, "
        f"`remaining_orders={len(flat_audit.get('remaining_orders', []))}`, "
        f"`verification_rounds={flat_audit.get('verification_rounds', 0)}`)",
        "",
        "## Scenario Matrix (S0–S10)",
        "",
        "| Scenario | Status | Duration (ms) | Key Metrics / Evidence |",
        "| --- | --- | ---: | --- |",
    ]

    for key in [f"S{i}" for i in range(11)]:
        sc = scenarios.get(key)
        if not isinstance(sc, dict):
            lines.append(f"| {key} | NOT_RUN | - | - |")
            continue
        status = sc.get("status", "UNKNOWN")
        dur = sc.get("duration_ms", "-")
        note = str(sc.get("summary", "")).replace("|", "/")
        lines.append(f"| {key} | **{status}** | {dur} | {note} |")

    slip = summary.get("slippage_summary", {})
    lat = summary.get("latency_summary_ms", {})
    lines.extend(
        [
            "",
            "## Execution Quality (Mainnet Measured)",
            "",
            f"- **End-to-End Bridge -> Exchange Latency (ms):** "
            f"min=`{lat.get('min', '-')}`, median=`{lat.get('median', '-')}`, "
            f"max=`{lat.get('max', '-')}` (n=`{lat.get('count', 0)}`)",
            f"- **Small Fill Slippage (`~$60`, `0.001 BTC`):** "
            f"`{slip.get('small_btc_bps', [])}` bps",
            f"- **Tier-2 Fill Slippage (`~$480`, `0.008 BTC`):** "
            f"`{slip.get('tier2_btc_bps', [])}` bps",
            f"- **Post-Only (`GTX`) Maker Fee Proof:** "
            f"`{scenarios.get('S0', {}).get('gtx_open_commission', '?')}` USDT (open) / "
            f"`{scenarios.get('S0', {}).get('gtx_close_commission', '?')}` USDT (close)",
            "",
            "## Equity Circuit-Breaker Checkpoints",
            "",
            "| Stage | Equity (USDT) | Wallet (USDT) | Cumulative Loss (USDT) | Breached |",
            "| --- | ---: | ---: | ---: | --- |",
        ]
    )
    for cp in results.get("equity_checkpoints", []):
        lines.append(
            f"| {cp['stage']} | {cp['equity_usdt']} | {cp['wallet_balance_usdt']} | "
            f"{cp['loss_usdt']} | {cp['breached']} |"
        )

    if results.get("error"):
        lines.extend(["", "## Error", "", f"```\n{results['error']}\n```"])

    lines.append("")
    return "\n".join(lines)


def _write_secure_file(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if os.name == "posix":
        os.chmod(path, 0o600)


# ---------------------------------------------------------------------------
# PentagonStream import + Mainnet REST helpers
# ---------------------------------------------------------------------------
def _import_pentagonstream():
    if not PENTAGON_SRC.exists():
        raise FileNotFoundError(f"pentagonstream src not found at {PENTAGON_SRC}")
    src_str = str(PENTAGON_SRC)
    if src_str not in sys.path:
        sys.path.insert(0, src_str)
    from pentagonstream.models import MarginMode, PositionData, PositionSnapshot, ScreenState
    from pentagonstream.models import Side as PentagonSide
    from pentagonstream.signal_bridge import SignalBridgePublisher, select_bridge_positions
    from pentagonstream.state import PositionTracker

    return (
        MarginMode,
        PositionData,
        PositionSnapshot,
        ScreenState,
        PentagonSide,
        SignalBridgePublisher,
        select_bridge_positions,
        PositionTracker,
    )


async def _fetch_live_mark(http: httpx.AsyncClient, symbol: str) -> D:
    resp = await http.get(
        f"{MAINNET_REST_URL}/fapi/v3/premiumIndex",
        params={"symbol": symbol},
    )
    resp.raise_for_status()
    return D(str(resp.json()["markPrice"]))


async def _fetch_book_ticker(http: httpx.AsyncClient, symbol: str) -> tuple[D, D]:
    for path in ("/fapi/v1/ticker/bookTicker", "/fapi/v3/ticker/bookTicker"):
        try:
            resp = await http.get(f"{MAINNET_REST_URL}{path}", params={"symbol": symbol})
            resp.raise_for_status()
            data = resp.json()
            bid = D(str(data["bidPrice"]))
            ask = D(str(data["askPrice"]))
            if bid > 0 and ask > 0:
                return bid, ask
        except Exception:
            continue
    raise RuntimeError(f"Failed to fetch bookTicker for {symbol}")


async def _find_pos(client: AsterClient, account_id: str, symbol: str, side: PosSide):
    for p in await client.position_risk(account_id, symbol):
        if p.symbol == symbol and p.position_side == side and p.position_amt != 0:
            return p
    return None


async def _leg_orders(
    client: AsterClient, account_id: str, symbol: str, side: PosSide, order_type: str
) -> list:
    return [
        o
        for o in await client.open_orders(account_id, symbol)
        if o.position_side == side and o.type == order_type and o.client_order_id.startswith("ct")
    ]


async def _fetch_order_fills(
    client: AsterClient,
    account_id: str,
    symbol: str,
    *,
    start_ms: int,
    order_id: int | None = None,
    retries: int = 3,
) -> list[Any]:
    for attempt in range(max(1, retries)):
        trades = await client.user_trades(account_id, symbol, start_time=start_ms, limit=1000)
        matched = (
            trades if order_id is None else [t for t in trades if int(t.order_id) == int(order_id)]
        )
        if matched or order_id is None or attempt == retries - 1:
            return matched
        await asyncio.sleep(0.5)
    return []


def _summarize_fills(fills: list[Any]) -> dict[str, Any]:
    if not fills:
        return {
            "fill_count": 0,
            "qty": "0",
            "quote_qty": "0",
            "avg_price": "0",
            "commission": "0",
            "commission_asset": "USDT",
            "realized_pnl": "0",
        }
    total_qty = sum((D(str(f.qty)) for f in fills), D("0"))
    total_quote = sum((D(str(f.quote_qty)) for f in fills), D("0"))
    total_comm = sum((D(str(f.commission)) for f in fills), D("0"))
    total_rpnl = sum((D(str(f.realized_pnl)) for f in fills), D("0"))
    avg_px = (total_quote / total_qty) if total_qty > 0 else D(str(fills[-1].price))
    return {
        "fill_count": len(fills),
        "qty": format(total_qty, "f"),
        "quote_qty": format(total_quote.quantize(D("0.0001")), "f"),
        "avg_price": format(avg_px.quantize(D("0.01")), "f"),
        "commission": format(total_comm, "f"),
        "commission_asset": str(fills[0].commission_asset),
        "realized_pnl": format(total_rpnl, "f"),
    }


async def _prepare_isolated_mainnet_db(
    db_path: Path,
    encryption_key_bytes: bytes,
    creds: MainnetAgentCreds,
) -> None:
    """Create a fresh 0600 isolated SQLite DB containing ONLY our Mainnet follower."""
    resolved = validate_isolated_db_path(db_path)
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(f"{resolved}{suffix}")
        if candidate.exists():
            candidate.unlink()

    resolved.parent.mkdir(parents=True, exist_ok=True)
    db = Database(resolved)
    await db.connect()
    try:
        await db.migrate()
        store = SqliteCredentials(
            db,
            encryption_key_bytes,
            trading_chain_id=MAINNET_TRADING_CHAIN_ID,
        )
        await store.import_identity(
            account_id=FOLLOWER_ID,
            user=creds.user_address,
            signer_private_key_hex=creds.signer_key,
            role="follower",
            label=FOLLOWER_ID,
        )
        await SettingsRepo(db).upsert_policy(
            RiskPolicy(
                risk_percent=D("0.01"),
                max_leverage=50,
                max_entry_deviation_pct=D("0.10"),
                enabled=True,
                allow_new_entries=True,
            ),
            FOLLOWER_ID,
        )
        await TelegramUserRepo(db).upsert(
            OWNER_TG_ID,
            OWNER_TG_ID,
            role="USER",
            account_id=FOLLOWER_ID,
            notifications_enabled=True,
            access_enabled=True,
        )
    finally:
        await db.close()

    if os.name == "posix":
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(f"{resolved}{suffix}")
            if candidate.exists():
                os.chmod(candidate, 0o600)


async def _place_gtx_with_retries(
    client: AsterClient,
    pub_http: httpx.AsyncClient,
    account_id: str,
    *,
    symbol: str,
    side: Side,
    pos_side: PosSide,
    quantity: D,
    tick_size: D,
    max_attempts: int = 12,
    per_attempt_timeout_s: float = 5.0,
    total_timeout_s: float = 45.0,
    repeg_drift_s: float = 1.2,
    allow_market_fallback: bool = False,
) -> dict[str, Any]:
    """Place a Post-Only (GTX) limit order at top-of-book with active drift re-peg."""
    enforce_qty_cap(symbol, quantity)
    started = time.perf_counter()
    overall_deadline = time.monotonic() + total_timeout_s
    attempts_log: list[dict[str, Any]] = []
    filled_order = None

    for attempt in range(1, max_attempts + 1):
        if time.monotonic() >= overall_deadline:
            break
        bid, ask = await _fetch_book_ticker(pub_http, symbol)
        raw_px = bid if side == Side.BUY else ask
        px = round_tick(raw_px, tick_size, down=(side == Side.BUY))
        if side == Side.BUY and px >= ask:
            px = round_tick(ask - tick_size, tick_size, down=True)
        if side == Side.SELL and px <= bid:
            px = round_tick(bid + tick_size, tick_size, down=False)

        coid = f"mnet-gtx-{side.value.lower()}-{attempt}-{time.time_ns()}"[:36]
        try:
            placed = await client.place_order(
                account_id,
                PlaceOrderRequest(
                    symbol=symbol,
                    side=side,
                    type="LIMIT",
                    quantity=quantity,
                    price=px,
                    position_side=pos_side,
                    time_in_force="GTX",
                    new_client_order_id=coid,
                    new_order_resp_type="RESULT",
                ),
            )
        except AsterError as exc:
            attempts_log.append(
                {
                    "attempt": attempt,
                    "price": format(px, "f"),
                    "bid": format(bid, "f"),
                    "ask": format(ask, "f"),
                    "error_code": exc.code,
                }
            )
            if exc.code == -5022:
                await asyncio.sleep(0.25)
                continue
            raise

        attempt_rec: dict[str, Any] = {
            "attempt": attempt,
            "order_id": int(placed.order_id),
            "price": format(px, "f"),
            "bid": format(bid, "f"),
            "ask": format(ask, "f"),
            "initial_status": placed.status,
        }
        attempts_log.append(attempt_rec)
        if placed.status == "FILLED":
            filled_order = placed
            break
        if placed.status in {"EXPIRED", "CANCELED", "REJECTED"}:
            await asyncio.sleep(0.25)
            continue

        attempt_deadline = min(time.monotonic() + per_attempt_timeout_s, overall_deadline)
        drift_since: float | None = None
        while time.monotonic() < attempt_deadline:
            await asyncio.sleep(0.4)
            queried = await client.query_order(
                account_id, symbol, orig_client_order_id=placed.client_order_id
            )
            if queried is not None and queried.status == "FILLED":
                filled_order = queried
                break
            if queried is not None and queried.status in {"EXPIRED", "CANCELED", "REJECTED"}:
                break
            live_bid, live_ask = await _fetch_book_ticker(pub_http, symbol)
            drifted = (side == Side.BUY and live_bid > px) or (side == Side.SELL and live_ask < px)
            now_mono = time.monotonic()
            if drifted:
                if drift_since is None:
                    drift_since = now_mono
                elif (now_mono - drift_since) >= repeg_drift_s:
                    attempt_rec["repeg_reason"] = (
                        f"book_drift bid={format(live_bid, 'f')} ask={format(live_ask, 'f')}"
                    )
                    break
            else:
                drift_since = None
        if filled_order is not None:
            break

        # Cancel resting unfilled GTX cleanly (checking race where it just filled).
        with contextlib.suppress(AsterError):
            await client.cancel_order(
                account_id, symbol, orig_client_order_id=placed.client_order_id
            )
        post_cancel = await client.query_order(
            account_id, symbol, orig_client_order_id=placed.client_order_id
        )
        if post_cancel is not None and post_cancel.status == "FILLED":
            filled_order = post_cancel
            break
        if post_cancel is not None and post_cancel.executed_qty > 0:
            filled_order = post_cancel
            break

    used_market_fallback = False
    if filled_order is None and allow_market_fallback:
        live_pos = await _find_pos(client, account_id, symbol, pos_side)
        rem_qty = abs(live_pos.position_amt) if live_pos is not None else quantity
        if rem_qty > 0:
            used_market_fallback = True
            filled_order = await client.place_order(
                account_id,
                PlaceOrderRequest(
                    symbol=symbol,
                    side=side,
                    type="MARKET",
                    quantity=rem_qty,
                    position_side=pos_side,
                    new_client_order_id=f"mnet-gtx-fb-{time.time_ns()}"[:36],
                    new_order_resp_type="RESULT",
                ),
            )

    elapsed_ms = round((time.perf_counter() - started) * 1000.0, 1)
    return {
        "filled": filled_order is not None and filled_order.executed_qty > 0,
        "order_id": int(filled_order.order_id) if filled_order is not None else None,
        "client_order_id": filled_order.client_order_id if filled_order is not None else None,
        "status": filled_order.status if filled_order is not None else "UNFILLED",
        "avg_price": format(filled_order.avg_price, "f") if filled_order is not None else None,
        "executed_qty": (
            format(filled_order.executed_qty, "f") if filled_order is not None else "0"
        ),
        "used_market_fallback": used_market_fallback,
        "fill_time_ms": elapsed_ms,
        "attempts": attempts_log,
    }


def _parse_ip_whitelist(raw: str | list[str] | None) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, list):
        tokens = [str(item).strip() for item in raw]
    else:
        tokens = re.split(r"[\s,]+", str(raw).strip())
    return [tok for tok in tokens if tok]


# ---------------------------------------------------------------------------
# Main S0–S10 orchestrator
# ---------------------------------------------------------------------------
async def run_mainnet_e2e() -> dict[str, Any]:
    require_live_mainnet_gate()
    creds = load_mainnet_agent(AGENT_CRED_PATH)
    (
        MarginMode,
        PositionData,
        PositionSnapshot,
        ScreenState,
        PentagonSide,
        SignalBridgePublisher,
        select_bridge_positions,
        PositionTracker,
    ) = _import_pentagonstream()

    enc_key_hex = secrets.token_hex(32)
    bridge_token = f"mnet-e2e-{secrets.token_hex(16)}"
    secrets_to_scrub = [creds.signer_key, enc_key_hex, bridge_token]

    await _prepare_isolated_mainnet_db(E2E_DB_PATH, bytes.fromhex(enc_key_hex), creds)

    run_start_ms = int(time.time() * 1000)
    results: dict[str, Any] = {
        "started_at_utc": datetime.now(UTC).isoformat(),
        "finished_at_utc": None,
        "network": "MAINNET",
        "rest_base_url": MAINNET_REST_URL,
        "trading_chain_id": MAINNET_TRADING_CHAIN_ID,
        "user_address": creds.user_address,
        "signer_address": creds.signer_address,
        "agent_name": creds.agent_name,
        "hard_max_loss_usdt": str(HARD_MAX_LOSS_USDT),
        "qty_caps": {k: str(v) for k, v in QTY_CAPS.items()},
        "scenarios": {},
        "equity_checkpoints": [],
        "flat_audit": {},
        "summary": {},
        "error": None,
    }

    pub_http = httpx.AsyncClient(timeout=httpx.Timeout(15.0))
    audit_http = httpx.AsyncClient(timeout=httpx.Timeout(20.0))
    process: Stage2Process | None = None
    publisher: Any = None
    breaker: LossCircuitBreaker | None = None
    orders_authorized_and_started = False
    latencies_ms: list[float] = []
    small_btc_slippage_bps: list[str] = []
    tier2_btc_slippage_bps: list[str] = []

    async def check_equity(client: AsterClient, stage: str) -> D:
        assert breaker is not None
        eq, wallet = await compute_total_equity_usdt(client, FOLLOWER_ID)
        cp = breaker.evaluate(
            stage=stage,
            current_equity_usdt=eq,
            wallet_balance_usdt=wallet,
        )
        print(
            f"[EQUITY {stage}] equity={cp.equity_usdt} wallet={cp.wallet_balance_usdt} "
            f"loss={cp.loss_usdt}/{HARD_MAX_LOSS_USDT} USDT"
        )
        return eq

    try:
        # =====================================================================
        # S0: Account Bootstrap + Live Post-Only (GTX) Zero-Fee Proof
        # (Runs BEFORE Stage2Process so HEDGE & Single-Asset satisfy preflight!)
        # =====================================================================
        s0_t0 = time.perf_counter()
        s0_start_ms = int(time.time() * 1000)
        pre_db = Database(E2E_DB_PATH)
        await pre_db.connect()
        agent_ip_tokens: list[str] = []
        try:
            pre_creds = SqliteCredentials(
                pre_db,
                bytes.fromhex(enc_key_hex),
                trading_chain_id=MAINNET_TRADING_CHAIN_ID,
            )
            await pre_creds.load()
            pre_client = AsterClient(
                audit_http,
                MAINNET_REST_URL,
                RateLimits(2400, 1200, 300),
                pre_creds,
                pre_creds,
                NonceStore(pre_db),
                dry_run=False,
            )

            # Refuse to run if account is NOT flat at start (never clobber user trades!).
            pre_audit = await verify_all_flat_mainnet(
                pre_client,
                FOLLOWER_ID,
                watched_symbols=WATCHED_SYMBOLS,
                verification_rounds=1,
                sleep_s=0.0,
            )
            assert pre_audit.is_flat
            orders_authorized_and_started = True

            start_equity, start_wallet = await compute_total_equity_usdt(pre_client, FOLLOWER_ID)
            if start_equity < D("18"):
                raise RuntimeError(f"Mainnet starting equity too low for S0–S10: {start_equity}")
            breaker = LossCircuitBreaker(start_equity, HARD_MAX_LOSS_USDT)
            await check_equity(pre_client, "before_S0")

            agent_dto = await pre_client.agent(FOLLOWER_ID)
            agent_ip_tokens = _parse_ip_whitelist(agent_dto.ip_whitelist)
            print(
                f"[S0 AGENT] name={agent_dto.agent_name} read={agent_dto.can_read} "
                f"perp={agent_dto.can_perp_trade} withdraw={agent_dto.can_withdraw} "
                f"ip_whitelist_count={len(agent_ip_tokens)}"
            )

            multi_before = await pre_client.get_multi_assets_mode(FOLLOWER_ID)
            if multi_before:
                await pre_client.set_multi_assets_mode(FOLLOWER_ID, False)
            multi_after = await pre_client.get_multi_assets_mode(FOLLOWER_ID)
            assert multi_after is False, f"S0 multiAssetsMargin stayed {multi_after}"

            dual_before = await pre_client.get_position_mode(FOLLOWER_ID)
            if not dual_before:
                await pre_client.set_position_mode(FOLLOWER_ID, True)
            dual_after = await pre_client.get_position_mode(FOLLOWER_ID)
            assert dual_after is True, f"S0 dualSidePosition stayed {dual_after}"

            await pre_client.set_margin_type(FOLLOWER_ID, "BTCUSDT", "ISOLATED")
            await pre_client.set_leverage(FOLLOWER_ID, "BTCUSDT", 50)

            ex_info = await pre_client.exchange_info(force=True)
            btc_tick = ex_info.tradable_filters()["BTCUSDT"].tick_size

            gtx_open = await _place_gtx_with_retries(
                pre_client,
                pub_http,
                FOLLOWER_ID,
                symbol="BTCUSDT",
                side=Side.BUY,
                pos_side=PosSide.LONG,
                quantity=D("0.001"),
                tick_size=btc_tick,
                max_attempts=12,
                per_attempt_timeout_s=5.0,
                total_timeout_s=45.0,
                repeg_drift_s=1.2,
                allow_market_fallback=False,
            )
            assert gtx_open["filled"] is True, f"S0 GTX open did not fill: {gtx_open}"

            gtx_close = await _place_gtx_with_retries(
                pre_client,
                pub_http,
                FOLLOWER_ID,
                symbol="BTCUSDT",
                side=Side.SELL,
                pos_side=PosSide.LONG,
                quantity=D(gtx_open["executed_qty"]),
                tick_size=btc_tick,
                max_attempts=12,
                per_attempt_timeout_s=5.0,
                total_timeout_s=45.0,
                repeg_drift_s=1.2,
                allow_market_fallback=True,
            )
            assert gtx_close["filled"] is True, f"S0 GTX close failed: {gtx_close}"

            await verify_all_flat_mainnet(
                pre_client,
                FOLLOWER_ID,
                watched_symbols=WATCHED_SYMBOLS,
                verification_rounds=1,
                sleep_s=0.0,
            )
            await asyncio.sleep(0.5)
            open_fills = await _fetch_order_fills(
                pre_client,
                FOLLOWER_ID,
                "BTCUSDT",
                start_ms=s0_start_ms - 5000,
                order_id=gtx_open["order_id"],
            )
            close_fills = await _fetch_order_fills(
                pre_client,
                FOLLOWER_ID,
                "BTCUSDT",
                start_ms=s0_start_ms - 5000,
                order_id=gtx_close["order_id"],
            )
            open_fill_sum = _summarize_fills(open_fills)
            close_fill_sum = _summarize_fills(close_fills)
            assert D(open_fill_sum["commission"]) == D("0"), (
                f"S0 GTX open expected 0.0000 commission, got {open_fill_sum}"
            )
            if not gtx_close["used_market_fallback"]:
                assert D(close_fill_sum["commission"]) == D("0"), (
                    f"S0 GTX close expected 0.0000 commission, got {close_fill_sum}"
                )

            await check_equity(pre_client, "after_S0")
            s0_dur = round((time.perf_counter() - s0_t0) * 1000.0, 1)
            results["scenarios"]["S0"] = {
                "status": "PASS",
                "duration_ms": s0_dur,
                "multi_assets_before": multi_before,
                "multi_assets_after": multi_after,
                "dual_side_before": dual_before,
                "dual_side_after": dual_after,
                "agent_ip_whitelist_configured": bool(agent_ip_tokens),
                "gtx_open": gtx_open,
                "gtx_close": gtx_close,
                "gtx_open_fills": open_fill_sum,
                "gtx_close_fills": close_fill_sum,
                "gtx_open_commission": open_fill_sum["commission"],
                "gtx_close_commission": close_fill_sum["commission"],
                "summary": (
                    f"multiAssets {multi_before}->{multi_after}, "
                    f"dual {dual_before}->{dual_after}, "
                    f"GTX open oid={gtx_open['order_id']} fee={open_fill_sum['commission']} "
                    f"({gtx_open['fill_time_ms']}ms), "
                    f"close oid={gtx_close['order_id']} fee={close_fill_sum['commission']} "
                    f"(fallback={gtx_close['used_market_fallback']})"
                ),
            }
            print(f"[S0 PASS] {results['scenarios']['S0']['summary']}")
        finally:
            await pre_db.close()

        # Re-enforce 0600 on DB + WAL/SHM before Mainnet file hygiene preflight.
        if os.name == "posix":
            for suffix in ("", "-wal", "-shm"):
                p = Path(f"{E2E_DB_PATH}{suffix}")
                if p.exists():
                    os.chmod(p, 0o600)

        # =====================================================================
        # Boot Real Stage2Process on AsterDex Mainnet (ephemeral bridge port 0)
        # =====================================================================
        cfg = Settings(
            _env_file=None,
            encryption_key=enc_key_hex,
            rest_base_url=MAINNET_REST_URL,
            ws_user_base=MAINNET_WS_URL,
            trading_chain_id=MAINNET_TRADING_CHAIN_ID,
            registration_chain_id=MAINNET_REGISTRATION_CHAIN_ID,
            allow_mainnet=True,
            dry_run=False,
            builder_address="",
            db_path=E2E_DB_PATH,
            log_path=E2E_LOG_PATH,
            position_mode="HEDGE",
            master_source="signal_bridge",
            sizing_mode="deposit_share",
            allow_naked_positions=True,
            allow_dynamic_symbols=True,
            symbol_whitelist=["BTCUSDT"],
            deposit_share_margin_cap=D("0.95"),
            margin_sync_min_delta_usdt=D("1.0"),
            bridge_enabled=True,
            bridge_bind_host="127.0.0.1",
            bridge_port=8099,  # Overridden by App(..., bridge_port=0) below!
            bridge_token=bridge_token,
            bridge_stale_seconds=4,
            reentry_prompt_enabled=True,
            telegram_notifications_enabled=True,
            miniapp_enabled=False,
            reconcile_interval_s=3600,
            require_agent_ip_whitelist=bool(agent_ip_tokens),
            aster_egress_ips=agent_ip_tokens,
        )
        assert cfg.is_mainnet is True and cfg.allow_mainnet is True and cfg.dry_run is False

        holder: dict[str, Any] = {}

        def _app_factory(settings: Settings, db: Database, notifier) -> App:
            return App(settings, db=db, notifier=notifier, bridge_port=0)

        def _application_factory(app_obj: App):
            comp = build_stage2_composition(app_obj, admin_ids=[])
            holder["composition"] = comp
            return comp.application

        class _DummyTelegram:
            bot = object()

            async def run(self, stop_event, *, close_session: bool = False) -> None:
                del close_session
                stop_event.set()

            async def shutdown(self, *, close_session: bool = False) -> None:
                del close_session

            async def close_session(self) -> None:
                pass

        class _DummyWorker:
            async def start(self) -> None:
                pass

            async def stop(self, *, drain: bool = False, timeout: float | None = None) -> None:
                del drain, timeout

        process = Stage2Process(
            cfg,
            app_factory=_app_factory,
            application_factory=_application_factory,
            telegram_factory=lambda _cfg, _app: _DummyTelegram(),
            worker_factory=lambda _bot, _db, _cfg: _DummyWorker(),
            history_factory=lambda _app: AsyncMock(),
            enable_user_event_delivery=True,
        )
        await process.start()

        app = process.app
        assert app is not None
        assert app.bridge_server is not None and app.bridge_server.is_running
        assert app.bridge_source is not None
        # Prove ephemeral localhost port does NOT collide with live Testnet bot port 8091.
        assert ":8091" not in app.bridge_server.base_url
        comp = holder["composition"]
        runtime = comp.runtime
        service = comp.application
        audit = AsterClient(
            audit_http,
            MAINNET_REST_URL,
            app.limiter,
            app.credentials,
            app.credentials,
            app.nonces,
            dry_run=False,
        )

        # Pre-initial-state guard
        assert app.ready is False
        assert app.bridge_source.has_initial_state is False
        await runtime.reconcile_all()
        await verify_all_flat_mainnet(
            audit, FOLLOWER_ID, watched_symbols=WATCHED_SYMBOLS, verification_rounds=1, sleep_s=0.0
        )

        filters_map = app._filters()
        btc_flt = filters_map["BTCUSDT"]
        eth_flt = filters_map["ETHUSDT"]
        cl_flt = filters_map["CLUSDT"]
        bz_flt = filters_map["BZUSDT"]

        tracker = PositionTracker(confirm_frames=2)
        active_tracker_ref: list[Any] = [tracker]
        publisher = SignalBridgePublisher(
            base_url=app.bridge_server.base_url,
            token=bridge_token,
            heartbeat_seconds=1.5,
            timeout_seconds=10.0,
            state_provider=lambda: (True, len(active_tracker_ref[0].active_positions)),
        )
        await publisher.start()

        snap_clock = datetime.now(UTC)

        def _next_ts() -> datetime:
            nonlocal snap_clock
            snap_clock = snap_clock + timedelta(seconds=2)
            return snap_clock

        async def push_confirmed(
            positions: list,
            *,
            screen_state=ScreenState.HAS_POSITIONS,
            position_count: int | None = None,
            assets_value_usdt: float = 2500.0,
            stream_is_live: bool = True,
            frames: int = 2,
            tracker_obj: Any = None,
        ) -> tuple[list, float]:
            """Feed ``frames`` into real PositionTracker(confirm_frames=2) -> HTTP -> Mainnet."""
            tr = tracker if tracker_obj is None else tracker_obj
            t0 = time.perf_counter()
            all_events = []
            last_snap = None
            for _ in range(frames):
                snap = PositionSnapshot(
                    captured_at=_next_ts(),
                    screen_state=screen_state,
                    position_count=len(positions) if position_count is None else position_count,
                    assets_value_usdt=assets_value_usdt,
                    positions=list(positions),
                )
                all_events.extend(tr.process_snapshot(snap))
                last_snap = snap
            assert last_snap is not None
            is_scrolled, pos_count, wire_positions = select_bridge_positions(
                last_snap, tr.positions_list()
            )
            publisher.publish_state(
                captured_at=last_snap.captured_at,
                stream_is_live=stream_is_live,
                is_scrolled=is_scrolled,
                position_count=pos_count,
                assets_value_usdt=tr.last_assets_value,
                positions=wire_positions,
                events=all_events,
                active_positions=len(tr.active_positions),
            )
            assert await publisher.wait_until_idle(timeout=15.0)
            await app.wait_master_deltas(timeout_s=60.0)
            await app.executor.wait_until_idle(FOLLOWER_ID)
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            latencies_ms.append(elapsed_ms)
            # Post-step hard cap audit on every active position!
            for pos in await audit.position_risk(FOLLOWER_ID):
                if pos.position_amt != 0:
                    enforce_qty_cap(pos.symbol, pos.position_amt)
            return all_events, elapsed_ms

        def build_scaled_leader_pos(
            symbol: str,
            side,
            *,
            target_follower_qty: D,
            step: D,
            leverage: int,
            entry_price: D,
            mark_price: D | None = None,
            extra_margin_follower_usdt: D = D("0"),
            sl_price: D | None = None,
            tp_price: D | None = None,
            scale_factor: D = D("100"),
        ):
            """Construct leader PositionData sized cleanly to exact follower target qty."""
            enforce_qty_cap(symbol, target_follower_qty)
            mp = entry_price if mark_price is None else mark_price
            # Add +0.35 step headroom so tiny live equity drift never floors below target qty.
            leader_qty = (target_follower_qty + step * D("0.35")) * scale_factor
            leader_base = leader_qty * entry_price / D(leverage)
            extra_leader = (
                extra_margin_follower_usdt * (leader_qty / target_follower_qty)
                if target_follower_qty > 0
                else D("0")
            )
            leader_margin = (leader_base + extra_leader).quantize(D("0.01"))
            return PositionData(
                symbol=symbol,
                side=side,
                margin_mode=MarginMode.ISOLATED,
                leverage=leverage,
                size=float(leader_qty),
                size_asset=symbol.removesuffix("USDT"),
                margin_usdt=float(leader_margin),
                avg_entry_price=float(entry_price),
                mark_price=float(mp),
                pnl_usdt=0.0,
                tp_price=float(tp_price) if tp_price is not None else None,
                sl_price=float(sl_price) if sl_price is not None else None,
            )

        async def latest_exchange_order(symbol: str, kind: str) -> Any | None:
            row = await app.db.fetchone(
                "SELECT client_order_id FROM execution_commands "
                "WHERE account_id=? AND kind=? AND status='CONFIRMED' "
                "AND payload LIKE ? ORDER BY rowid DESC LIMIT 1",
                (FOLLOWER_ID, kind, f'%"{symbol}"%'),
            )
            if row is None or not row["client_order_id"]:
                return None
            return await audit.query_order(
                FOLLOWER_ID, symbol, orig_client_order_id=str(row["client_order_id"])
            )

        # =====================================================================
        # S1: SignalBridge + PositionTracker(2) Open (0.001 BTC LONG 50x) + Margin Parity
        # =====================================================================
        s1_t0 = time.perf_counter()
        s1_start_ms = int(time.time() * 1000)
        eq_s1 = await check_equity(audit, "before_S1")
        btc_mark_s1 = await _fetch_live_mark(pub_http, "BTCUSDT")
        leader_eq_s1 = float((eq_s1 * D("100")).quantize(D("0.01")))

        btc_long_s1 = build_scaled_leader_pos(
            "BTCUSDT",
            PentagonSide.LONG,
            target_follower_qty=D("0.001"),
            step=btc_flt.step_size,
            leverage=50,
            entry_price=btc_mark_s1,
            mark_price=btc_mark_s1,
            extra_margin_follower_usdt=D("1.50"),
            sl_price=None,
            tp_price=None,
        )
        _, s1_lat_ms = await push_confirmed([btc_long_s1], assets_value_usdt=leader_eq_s1)

        assert app.ready is True and app._master_entry_admitted() is True
        pos_s1 = await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG)
        assert pos_s1 is not None and pos_s1.position_amt == D("0.001"), f"S1 pos={pos_s1}"
        assert normalize_margin_type(pos_s1.margin_type) == "ISOLATED"
        assert pos_s1.leverage == 50
        base_im_s1 = D("0.001") * pos_s1.entry_price / D("50")
        assert pos_s1.isolated_wallet is not None and pos_s1.isolated_wallet >= base_im_s1 + D(
            "1.00"
        ), f"S1 margin parity top-up missing: wallet={pos_s1.isolated_wallet} base={base_im_s1}"
        assert await _leg_orders(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG, "STOP_MARKET") == []
        assert (
            await _leg_orders(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG, "TAKE_PROFIT_MARKET")
            == []
        )

        # Steady-state reconcile MUST emit 0 commands (proves uPnL immunity & 0 SAFETY_NAKED).
        await asyncio.sleep(1.0)
        rep_s1 = await app.reconcile_all(reason="s1-steady")
        assert rep_s1.per_account == {FOLLOWER_ID: 0}, f"S1 steady sweep cmds: {rep_s1}"

        s1_open_ord = await latest_exchange_order("BTCUSDT", "MARKET_OPEN")
        s1_open_oid = int(s1_open_ord.order_id) if s1_open_ord is not None else None
        s1_slip = compute_slippage_bps(Side.BUY, btc_mark_s1, pos_s1.entry_price)
        small_btc_slippage_bps.append(str(s1_slip))
        s1_fills = _summarize_fills(
            await _fetch_order_fills(
                audit, FOLLOWER_ID, "BTCUSDT", start_ms=s1_start_ms - 5000, order_id=s1_open_oid
            )
        )
        await check_equity(audit, "after_S1")
        results["scenarios"]["S1"] = {
            "status": "PASS",
            "duration_ms": round((time.perf_counter() - s1_t0) * 1000.0, 1),
            "bridge_latency_ms": s1_lat_ms,
            "order_id": s1_open_oid,
            "qty": str(pos_s1.position_amt),
            "leverage": pos_s1.leverage,
            "entry_price": str(pos_s1.entry_price),
            "ref_mark": str(btc_mark_s1),
            "slippage_bps": str(s1_slip),
            "isolated_wallet": str(pos_s1.isolated_wallet),
            "liquidation_price": str(pos_s1.liquidation_price),
            "steady_sweep_cmds": rep_s1.per_account[FOLLOWER_ID],
            "fills": s1_fills,
            "summary": (
                f"0.001 BTC LONG 50x ISO oid={s1_open_oid} wallet={pos_s1.isolated_wallet} "
                f"slip={s1_slip}bps lat={s1_lat_ms}ms fee={s1_fills['commission']} steady=0"
            ),
        }
        print(f"[S1 PASS] {results['scenarios']['S1']['summary']}")

        # =====================================================================
        # S2: TP/SL Attach + Rapid Replace-Before-Cancel SL Trail x3 + Live Margin Top-Up (+$1.50)
        # =====================================================================
        s2_t0 = time.perf_counter()
        await check_equity(audit, "before_S2")
        btc_mark_s2 = await _fetch_live_mark(pub_http, "BTCUSDT")
        sl1 = round_tick(btc_mark_s2 * D("0.960"), btc_flt.tick_size, down=True)
        tp1 = round_tick(btc_mark_s2 * D("1.060"), btc_flt.tick_size)

        cur_btc_long = btc_long_s1.model_copy(
            update={
                "mark_price": float(btc_mark_s2),
                "sl_price": float(sl1),
                "tp_price": float(tp1),
            }
        )
        await push_confirmed([cur_btc_long], assets_value_usdt=leader_eq_s1)

        stops_s2 = await _leg_orders(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG, "STOP_MARKET")
        tps_s2 = await _leg_orders(
            audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG, "TAKE_PROFIT_MARKET"
        )
        assert len(stops_s2) == 1 and stops_s2[0].stop_price == sl1
        assert len(tps_s2) == 1 and tps_s2[0].stop_price == tp1
        tp1_oid = int(tps_s2[0].order_id)

        trail_evidence: list[dict[str, Any]] = []
        prev_sl_oid = int(stops_s2[0].order_id)
        prev_sl_coid = str(stops_s2[0].client_order_id)
        sl_cur = sl1
        for step_idx in range(1, 4):
            sl_next = round_tick(sl_cur + D("50"), btc_flt.tick_size)
            assert sl_next < btc_mark_s2 * D("0.99")
            cur_btc_long = cur_btc_long.model_copy(update={"sl_price": float(sl_next)})
            _, trail_lat = await push_confirmed([cur_btc_long], assets_value_usdt=leader_eq_s1)

            live_stops = await _leg_orders(
                audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG, "STOP_MARKET"
            )
            live_tps = await _leg_orders(
                audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG, "TAKE_PROFIT_MARKET"
            )
            assert len(live_stops) == 1 and live_stops[0].stop_price == sl_next
            assert int(live_stops[0].order_id) != prev_sl_oid
            assert len(live_tps) == 1 and int(live_tps[0].order_id) == tp1_oid
            old_q = await audit.query_order(
                FOLLOWER_ID, "BTCUSDT", orig_client_order_id=prev_sl_coid
            )
            assert old_q is None or old_q.status in {"CANCELED", "EXPIRED"}

            # Verify replace-before-cancel order in durable execution_commands journal!
            new_row = await app.db.fetchone(
                "SELECT rowid, status FROM execution_commands WHERE client_order_id=?",
                (str(live_stops[0].client_order_id),),
            )
            cancel_row = await app.db.fetchone(
                "SELECT rowid, status FROM execution_commands "
                "WHERE account_id=? AND kind='CANCEL_ORDER' AND payload LIKE ? "
                "ORDER BY rowid DESC LIMIT 1",
                (FOLLOWER_ID, f"%{prev_sl_coid}%"),
            )
            assert new_row is not None and cancel_row is not None
            assert str(new_row["status"]) == "CONFIRMED"
            assert str(cancel_row["status"]) == "CONFIRMED"
            assert int(new_row["rowid"]) < int(cancel_row["rowid"]), (
                f"S2 replace-before-cancel order violation: new={new_row} cancel={cancel_row}"
            )
            trail_evidence.append(
                {
                    "trail": step_idx,
                    "old_oid": prev_sl_oid,
                    "new_oid": int(live_stops[0].order_id),
                    "new_sl": str(sl_next),
                    "latency_ms": trail_lat,
                    "new_before_cancel_proved": True,
                }
            )
            prev_sl_oid = int(live_stops[0].order_id)
            prev_sl_coid = str(live_stops[0].client_order_id)
            sl_cur = sl_next

        # Live Margin Top-Up (+$1.50 follower margin -> lowers liquidationPrice below SL!)
        pos_before_topup = await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG)
        assert pos_before_topup is not None and pos_before_topup.isolated_wallet is not None
        wallet_before_s2 = pos_before_topup.isolated_wallet
        liq_before_s2 = pos_before_topup.liquidation_price

        leader_add_s2 = float(
            (D("1.50") * (D(str(cur_btc_long.size)) / D("0.001"))).quantize(D("0.01"))
        )
        cur_btc_long = cur_btc_long.model_copy(
            update={"margin_usdt": round(cur_btc_long.margin_usdt + leader_add_s2, 2)}
        )
        await push_confirmed([cur_btc_long], assets_value_usdt=leader_eq_s1)

        pos_after_topup = await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG)
        assert pos_after_topup is not None and pos_after_topup.isolated_wallet is not None
        assert pos_after_topup.isolated_wallet >= wallet_before_s2 + D("1.20"), (
            f"S2 margin top-up failed: before={wallet_before_s2} "
            f"after={pos_after_topup.isolated_wallet}"
        )
        assert pos_after_topup.liquidation_price < liq_before_s2, (
            f"S2 liq did not drop: before={liq_before_s2} after={pos_after_topup.liquidation_price}"
        )
        assert pos_after_topup.liquidation_price < sl_cur, (
            f"S2 liq {pos_after_topup.liquidation_price} not below SL {sl_cur}"
        )
        rep_s2 = await app.reconcile_all(reason="s2-steady")
        assert rep_s2.per_account == {FOLLOWER_ID: 0}, f"S2 steady sweep cmds: {rep_s2}"

        await check_equity(audit, "after_S2")
        results["scenarios"]["S2"] = {
            "status": "PASS",
            "duration_ms": round((time.perf_counter() - s2_t0) * 1000.0, 1),
            "tp_oid": tp1_oid,
            "tp_price": str(tp1),
            "sl_trails": trail_evidence,
            "wallet_before": str(wallet_before_s2),
            "wallet_after": str(pos_after_topup.isolated_wallet),
            "liq_before": str(liq_before_s2),
            "liq_after": str(pos_after_topup.liquidation_price),
            "sl_final": str(sl_cur),
            "summary": (
                f"TP oid={tp1_oid}, 3x replace-before-cancel SL trails (0 dupes), "
                f"wallet {wallet_before_s2}->{pos_after_topup.isolated_wallet}, "
                f"liq {liq_before_s2}->{pos_after_topup.liquidation_price} < SL {sl_cur}"
            ),
        }
        print(f"[S2 PASS] {results['scenarios']['S2']['summary']}")

        # =====================================================================
        # S3: Scale-In (0.001 -> 0.002 BTC) w/ Elevated Wallet + Margin Sync + Partial Close
        # =====================================================================
        s3_t0 = time.perf_counter()
        s3_start_ms = int(time.time() * 1000)
        eq_s3 = await check_equity(audit, "before_S3")
        btc_mark_s3 = await _fetch_live_mark(pub_http, "BTCUSDT")
        leader_eq_s3 = float((eq_s3 * D("100")).quantize(D("0.01")))

        # Target 0.002 BTC with total extra margin $4.60 (~$7.00 total wallet > ~$5.40 pre-sync).
        btc_long_s3a = build_scaled_leader_pos(
            "BTCUSDT",
            PentagonSide.LONG,
            target_follower_qty=D("0.002"),
            step=btc_flt.step_size,
            leverage=50,
            entry_price=btc_mark_s3,
            mark_price=btc_mark_s3,
            extra_margin_follower_usdt=D("4.60"),
            sl_price=sl_cur,
            tp_price=tp1,
        )
        _, s3a_lat = await push_confirmed([btc_long_s3a], assets_value_usdt=leader_eq_s3)

        pos_s3a = await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG)
        assert pos_s3a is not None and pos_s3a.position_amt == D("0.002"), (
            f"S3 scale-in failed: pos={pos_s3a}"
        )
        assert pos_s3a.isolated_wallet is not None
        assert pos_s3a.isolated_wallet > pos_after_topup.isolated_wallet + D("2.00"), (
            f"S3 post-scale margin sync missing: wallet={pos_s3a.isolated_wallet} "
            f"prev={pos_after_topup.isolated_wallet}"
        )
        s3a_ord = await latest_exchange_order("BTCUSDT", "MARKET_OPEN")
        rep_s3a = await app.reconcile_all(reason="s3a-steady")
        assert rep_s3a.per_account == {FOLLOWER_ID: 0}, f"S3a steady cmds: {rep_s3a}"

        # Partial Close: 0.002 -> 0.001 BTC
        btc_long_s3b = build_scaled_leader_pos(
            "BTCUSDT",
            PentagonSide.LONG,
            target_follower_qty=D("0.001"),
            step=btc_flt.step_size,
            leverage=50,
            entry_price=btc_mark_s3,
            mark_price=btc_mark_s3,
            extra_margin_follower_usdt=D("1.80"),
            sl_price=sl_cur,
            tp_price=tp1,
        )
        _, s3b_lat = await push_confirmed([btc_long_s3b], assets_value_usdt=leader_eq_s3)
        pos_s3b = await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG)
        assert pos_s3b is not None and pos_s3b.position_amt == D("0.001"), (
            f"S3 partial close failed: pos={pos_s3b}"
        )
        s3b_ord = await latest_exchange_order("BTCUSDT", "MARKET_CLOSE")
        cur_btc_long = btc_long_s3b

        s3_fills = _summarize_fills(
            await _fetch_order_fills(audit, FOLLOWER_ID, "BTCUSDT", start_ms=s3_start_ms - 5000)
        )
        await check_equity(audit, "after_S3")
        results["scenarios"]["S3"] = {
            "status": "PASS",
            "duration_ms": round((time.perf_counter() - s3_t0) * 1000.0, 1),
            "scale_in_oid": int(s3a_ord.order_id) if s3a_ord is not None else None,
            "partial_close_oid": int(s3b_ord.order_id) if s3b_ord is not None else None,
            "qty_scaled": str(pos_s3a.position_amt),
            "wallet_scaled": str(pos_s3a.isolated_wallet),
            "qty_after_partial": str(pos_s3b.position_amt),
            "scale_in_lat_ms": s3a_lat,
            "partial_close_lat_ms": s3b_lat,
            "fills": s3_fills,
            "summary": (
                f"0.001->0.002 (wallet={pos_s3a.isolated_wallet}) -> 0.001 BTC, "
                f"lat={s3a_lat}/{s3b_lat}ms"
            ),
        }
        print(f"[S3 PASS] {results['scenarios']['S3']['summary']}")

        # =====================================================================
        # S4: Simultaneous Hedge Mode (BTC L+S) + Real Mainnet CLUSDT (0.07) & BZUSDT (0.07) 50x
        # =====================================================================
        s4_t0 = time.perf_counter()
        s4_start_ms = int(time.time() * 1000)
        eq_s4 = await check_equity(audit, "before_S4")
        leader_eq_s4 = float((eq_s4 * D("100")).quantize(D("0.01")))
        btc_mark_s4 = await _fetch_live_mark(pub_http, "BTCUSDT")
        cl_mark_s4 = await _fetch_live_mark(pub_http, "CLUSDT")
        bz_mark_s4 = await _fetch_live_mark(pub_http, "BZUSDT")

        short_sl_s4 = round_tick(btc_mark_s4 * D("1.045"), btc_flt.tick_size)
        btc_short_s4 = build_scaled_leader_pos(
            "BTCUSDT",
            PentagonSide.SHORT,
            target_follower_qty=D("0.001"),
            step=btc_flt.step_size,
            leverage=50,
            entry_price=btc_mark_s4,
            mark_price=btc_mark_s4,
            extra_margin_follower_usdt=D("2.40"),
            sl_price=short_sl_s4,
            tp_price=None,
        )
        cl_qty_s4 = D("0.070")
        bz_qty_s4 = D("0.07")
        cl_long_s4 = build_scaled_leader_pos(
            "CLUSDT",
            PentagonSide.LONG,
            target_follower_qty=cl_qty_s4,
            step=cl_flt.step_size,
            leverage=50,
            entry_price=cl_mark_s4,
            mark_price=cl_mark_s4,
            sl_price=None,
            tp_price=None,
        )
        bz_long_s4 = build_scaled_leader_pos(
            "BZUSDT",
            PentagonSide.LONG,
            target_follower_qty=bz_qty_s4,
            step=bz_flt.step_size,
            leverage=50,
            entry_price=bz_mark_s4,
            mark_price=bz_mark_s4,
            sl_price=None,
            tp_price=None,
        )
        _, s4_lat = await push_confirmed(
            [cur_btc_long, btc_short_s4, cl_long_s4, bz_long_s4],
            assets_value_usdt=leader_eq_s4,
        )

        pos_s4_btc_l = await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG)
        pos_s4_btc_s = await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.SHORT)
        pos_s4_cl = await _find_pos(audit, FOLLOWER_ID, "CLUSDT", PosSide.LONG)
        pos_s4_bz = await _find_pos(audit, FOLLOWER_ID, "BZUSDT", PosSide.LONG)
        assert pos_s4_btc_l is not None and pos_s4_btc_l.position_amt == D("0.001")
        assert pos_s4_btc_s is not None and pos_s4_btc_s.position_amt == D("-0.001")
        assert pos_s4_cl is not None and pos_s4_cl.position_amt == cl_qty_s4
        assert pos_s4_bz is not None and pos_s4_bz.position_amt == bz_qty_s4
        assert pos_s4_cl.leverage == 50 and pos_s4_bz.leverage == 50
        assert normalize_margin_type(pos_s4_cl.margin_type) == "ISOLATED"
        assert normalize_margin_type(pos_s4_bz.margin_type) == "ISOLATED"

        cl_liq_dist_pct = (
            (pos_s4_cl.entry_price - pos_s4_cl.liquidation_price) / pos_s4_cl.entry_price * D("100")
        ).quantize(D("0.001"))
        bz_liq_dist_pct = (
            (pos_s4_bz.entry_price - pos_s4_bz.liquidation_price) / pos_s4_bz.entry_price * D("100")
        ).quantize(D("0.001"))

        cl_open_ord = await latest_exchange_order("CLUSDT", "MARKET_OPEN")
        bz_open_ord = await latest_exchange_order("BZUSDT", "MARKET_OPEN")
        cl_open_fills = _summarize_fills(
            await _fetch_order_fills(
                audit,
                FOLLOWER_ID,
                "CLUSDT",
                start_ms=s4_start_ms - 5000,
                order_id=int(cl_open_ord.order_id) if cl_open_ord else None,
            )
        )
        bz_open_fills = _summarize_fills(
            await _fetch_order_fills(
                audit,
                FOLLOWER_ID,
                "BZUSDT",
                start_ms=s4_start_ms - 5000,
                order_id=int(bz_open_ord.order_id) if bz_open_ord else None,
            )
        )
        cl_fee_rate = (
            (D(cl_open_fills["commission"]) / D(cl_open_fills["quote_qty"]) * D("100")).quantize(
                D("0.0001")
            )
            if D(cl_open_fills["quote_qty"]) > 0
            else D("0")
        )
        bz_fee_rate = (
            (D(bz_open_fills["commission"]) / D(bz_open_fills["quote_qty"]) * D("100")).quantize(
                D("0.0001")
            )
            if D(bz_open_fills["quote_qty"]) > 0
            else D("0")
        )

        # Close CLUSDT and BZUSDT cleanly right after recording Mainnet measurements
        # (protects BZUSDT's tight 0.50% liq distance from overnight/intraday oil ticks!).
        await push_confirmed([cur_btc_long, btc_short_s4], assets_value_usdt=leader_eq_s4)
        assert await _find_pos(audit, FOLLOWER_ID, "CLUSDT", PosSide.LONG) is None
        assert await _find_pos(audit, FOLLOWER_ID, "BZUSDT", PosSide.LONG) is None

        await check_equity(audit, "after_S4")
        results["scenarios"]["S4"] = {
            "status": "PASS",
            "duration_ms": round((time.perf_counter() - s4_t0) * 1000.0, 1),
            "bridge_latency_ms": s4_lat,
            "btc_long_qty": str(pos_s4_btc_l.position_amt),
            "btc_short_qty": str(pos_s4_btc_s.position_amt),
            "clusdt": {
                "order_id": int(cl_open_ord.order_id) if cl_open_ord else None,
                "qty": str(pos_s4_cl.position_amt),
                "leverage": pos_s4_cl.leverage,
                "entry_price": str(pos_s4_cl.entry_price),
                "isolated_wallet": str(pos_s4_cl.isolated_wallet),
                "liquidation_price": str(pos_s4_cl.liquidation_price),
                "liq_distance_pct": str(cl_liq_dist_pct),
                "commission": cl_open_fills["commission"],
                "fee_rate_pct": str(cl_fee_rate),
            },
            "bzusdt": {
                "order_id": int(bz_open_ord.order_id) if bz_open_ord else None,
                "qty": str(pos_s4_bz.position_amt),
                "leverage": pos_s4_bz.leverage,
                "entry_price": str(pos_s4_bz.entry_price),
                "isolated_wallet": str(pos_s4_bz.isolated_wallet),
                "liquidation_price": str(pos_s4_bz.liquidation_price),
                "liq_distance_pct": str(bz_liq_dist_pct),
                "commission": bz_open_fills["commission"],
                "fee_rate_pct": str(bz_fee_rate),
            },
            "summary": (
                f"Hedge BTC +0.001/-0.001 + CL 0.070@50x (liq_dist={cl_liq_dist_pct}%, "
                f"fee={cl_fee_rate}%) + BZ 0.07@50x (liq_dist={bz_liq_dist_pct}%, "
                f"fee={bz_fee_rate}%)"
            ),
        }
        print(f"[S4 PASS] {results['scenarios']['S4']['summary']}")

        # =====================================================================
        # S5: Scrolled Viewport Freeze (is_scrolled=True, Kick 1-Card Simulation)
        # =====================================================================
        s5_t0 = time.perf_counter()
        await check_equity(audit, "before_S5")
        short_sl_s5 = round_tick(short_sl_s4 - D("50"), btc_flt.tick_size)
        btc_short_s5 = btc_short_s4.model_copy(update={"sl_price": float(short_sl_s5)})

        # Show ONLY BTCUSDT:SHORT with position_count=2 -> BTCUSDT:LONG is hidden/frozen!
        _, s5_lat = await push_confirmed(
            [btc_short_s5],
            position_count=2,
            assets_value_usdt=leader_eq_s4,
        )
        assert app.bridge_source.state.is_scrolled is True
        pos_s5_long = await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG)
        pos_s5_short = await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.SHORT)
        assert pos_s5_long is not None and pos_s5_long.position_amt == D("0.001")
        assert pos_s5_short is not None and pos_s5_short.position_amt == D("-0.001")
        short_stops_s5 = await _leg_orders(
            audit, FOLLOWER_ID, "BTCUSDT", PosSide.SHORT, "STOP_MARKET"
        )
        assert len(short_stops_s5) == 1 and short_stops_s5[0].stop_price == short_sl_s5

        # Unscroll back cleanly
        await push_confirmed(
            [cur_btc_long, btc_short_s5],
            position_count=2,
            assets_value_usdt=leader_eq_s4,
        )
        assert app.bridge_source.state.is_scrolled is False
        await check_equity(audit, "after_S5")
        results["scenarios"]["S5"] = {
            "status": "PASS",
            "duration_ms": round((time.perf_counter() - s5_t0) * 1000.0, 1),
            "bridge_latency_ms": s5_lat,
            "frozen_btc_long_qty": str(pos_s5_long.position_amt),
            "updated_btc_short_sl": str(short_sl_s5),
            "ghost_closes": 0,
            "summary": (
                f"is_scrolled=True (1-card): hidden BTC LONG={pos_s5_long.position_amt} frozen, "
                f"visible SHORT SL updated -> {short_sl_s5}"
            ),
        }
        print(f"[S5 PASS] {results['scenarios']['S5']['summary']}")

        # =====================================================================
        # S6: Manual External Close Protection (ETHUSDT 0.004 ETH)
        # =====================================================================
        s6_t0 = time.perf_counter()
        eq_s6 = await check_equity(audit, "before_S6")
        leader_eq_s6 = float((eq_s6 * D("100")).quantize(D("0.01")))
        eth_mark_s6 = await _fetch_live_mark(pub_http, "ETHUSDT")
        eth_qty_s6 = D("0.004")
        if eth_qty_s6 * eth_mark_s6 < eth_flt.min_notional:
            eth_qty_s6 = D("0.005")
        enforce_qty_cap("ETHUSDT", eth_qty_s6)

        eth_long_s6 = build_scaled_leader_pos(
            "ETHUSDT",
            PentagonSide.LONG,
            target_follower_qty=eth_qty_s6,
            step=eth_flt.step_size,
            leverage=20,
            entry_price=eth_mark_s6,
            mark_price=eth_mark_s6,
            sl_price=None,
            tp_price=None,
        )
        # Close BTCUSDT:SHORT simultaneously here so S7 has a clean isolated BTCUSDT:LONG leg.
        await push_confirmed(
            [cur_btc_long, eth_long_s6],
            position_count=2,
            assets_value_usdt=leader_eq_s6,
        )
        eth_opened = await _find_pos(audit, FOLLOWER_ID, "ETHUSDT", PosSide.LONG)
        assert eth_opened is not None and eth_opened.position_amt == eth_qty_s6
        assert await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.SHORT) is None

        # Simulate manual user UI close via raw REST outside copytradeaster!
        manual_close = await audit.place_order(
            FOLLOWER_ID,
            PlaceOrderRequest(
                symbol="ETHUSDT",
                side=Side.SELL,
                type="MARKET",
                quantity=abs(eth_opened.position_amt),
                reduce_only=False,
                position_side=PosSide.LONG,
                new_client_order_id=f"mnet-manual-{time.time_ns()}"[:36],
                new_order_resp_type="RESULT",
            ),
        )
        await asyncio.sleep(1.0)
        assert await _find_pos(audit, FOLLOWER_ID, "ETHUSDT", PosSide.LONG) is None

        # Leader scales in on ETHUSDT:LONG -> follower MUST remain 0 FLAT with 0 REENTRY_PROMPT!
        eth_scaled_s6 = eth_long_s6.model_copy(
            update={
                "size": round(eth_long_s6.size * 1.25, 6),
                "margin_usdt": round(eth_long_s6.margin_usdt * 1.25, 2),
            }
        )
        await push_confirmed(
            [cur_btc_long, eth_scaled_s6],
            position_count=2,
            assets_value_usdt=leader_eq_s6,
        )
        await runtime.reconcile_all()

        assert await _find_pos(audit, FOLLOWER_ID, "ETHUSDT", PosSide.LONG) is None
        eth_prompts = await app.db.fetchall(
            "SELECT * FROM reentry_prompts WHERE account_id=? AND symbol='ETHUSDT'",
            (FOLLOWER_ID,),
        )
        eth_outbox = await app.db.fetchall(
            "SELECT * FROM notification_outbox WHERE account_id=? AND kind='REENTRY_PROMPT' "
            "AND text LIKE '%ETHUSDT%'",
            (FOLLOWER_ID,),
        )
        assert len(eth_prompts) == 0 and len(eth_outbox) == 0
        await check_equity(audit, "after_S6")
        results["scenarios"]["S6"] = {
            "status": "PASS",
            "duration_ms": round((time.perf_counter() - s6_t0) * 1000.0, 1),
            "eth_opened_qty": str(eth_qty_s6),
            "manual_close_oid": int(manual_close.order_id),
            "eth_qty_after_scalein": "0",
            "reentry_prompts": 0,
            "summary": (
                f"ETH {eth_qty_s6} manually closed (oid={manual_close.order_id}), "
                f"stayed FLAT after leader scale-in with 0 REENTRY_PROMPT"
            ),
        }
        print(f"[S6 PASS] {results['scenarios']['S6']['summary']}")

        # =====================================================================
        # S7: Real Mainnet STOP_MARKET Trigger + External Close Latch + Re-Entry Prompt + Confirm
        # =====================================================================
        s7_t0 = time.perf_counter()
        s7_start_ms = int(time.time() * 1000)
        await check_equity(audit, "before_S7")
        assert await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG) is not None

        filled_sl_order_id: int | None = None
        filled_sl_coid: str | None = None
        tracked_sl_coids: list[str] = []
        sl_deadline = time.monotonic() + 120.0
        ratchet_step = 0
        last_eq_check = time.monotonic()

        while time.monotonic() < sl_deadline:
            if time.monotonic() - last_eq_check >= 15.0:
                await check_equity(audit, f"S7_wait_{ratchet_step}")
                last_eq_check = time.monotonic()

            live_pos = await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG)
            if live_pos is None:
                for cand_coid in reversed(tracked_sl_coids):
                    q = await audit.query_order(
                        FOLLOWER_ID, "BTCUSDT", orig_client_order_id=cand_coid
                    )
                    if q is not None and str(q.status).upper() == "FILLED":
                        filled_sl_order_id = int(q.order_id)
                        filled_sl_coid = cand_coid
                        break
                if filled_sl_order_id is None:
                    active_tr = await app.trades.active_trade("BTCUSDT", "LONG")
                    if active_tr is not None:
                        for lnk in reversed(await app.links.by_trade(int(active_tr["trade_id"]))):
                            if lnk["account_id"] == FOLLOWER_ID and lnk["kind"] == "PLACE_STOP":
                                coid = str(lnk["follower_client_order_id"])
                                q = await audit.query_order(
                                    FOLLOWER_ID, "BTCUSDT", orig_client_order_id=coid
                                )
                                if q is not None and str(q.status).upper() == "FILLED":
                                    filled_sl_order_id = int(q.order_id)
                                    filled_sl_coid = coid
                                    break
                if filled_sl_order_id is not None:
                    break
                raise AssertionError(
                    "S7: BTCUSDT:LONG became flat without confirmed FILLED bot STOP_MARKET"
                )

            mark_now = await _fetch_live_mark(pub_http, "BTCUSDT")
            elapsed_wait = time.monotonic() - (sl_deadline - 120.0)
            offset = D("5.0") if elapsed_wait < 20.0 else D("2.0")
            tight_sl = round_tick(mark_now - offset, btc_flt.tick_size, down=True)
            if tight_sl >= mark_now - btc_flt.tick_size:
                tight_sl = round_tick(
                    mark_now - btc_flt.tick_size * D("2"), btc_flt.tick_size, down=True
                )

            existing_stops = await _leg_orders(
                audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG, "STOP_MARKET"
            )
            for s_ord in existing_stops:
                if s_ord.client_order_id not in tracked_sl_coids:
                    tracked_sl_coids.append(s_ord.client_order_id)

            need_ratchet = not existing_stops or (
                tight_sl > existing_stops[-1].stop_price + D("1.0")
            )
            if need_ratchet:
                ratchet_step += 1
                cur_btc_long = cur_btc_long.model_copy(
                    update={"mark_price": float(mark_now), "sl_price": float(tight_sl)}
                )
                print(f"[S7 ratchet #{ratchet_step}] mark={mark_now} pushing tight SL={tight_sl}")
                await push_confirmed(
                    [cur_btc_long, eth_scaled_s6],
                    position_count=2,
                    assets_value_usdt=leader_eq_s6,
                )
                for s_ord in await _leg_orders(
                    audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG, "STOP_MARKET"
                ):
                    if s_ord.client_order_id not in tracked_sl_coids:
                        tracked_sl_coids.append(s_ord.client_order_id)

            await asyncio.sleep(2.0)

        assert filled_sl_order_id is not None and filled_sl_coid is not None, (
            "S7 timed out waiting for live Mainnet STOP_MARKET trigger"
        )
        assert await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG) is None

        # Reconcile -> observe own-SL close, keep auto re-entry OFF, emit durable REENTRY_PROMPT!
        await runtime.reconcile_all()
        assert await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG) is None

        pending_prompts = await app.reentry_prompts.pending_for_account(FOLLOWER_ID)
        assert len(pending_prompts) == 1, f"S7 expected 1 prompt, got {pending_prompts}"
        prompt = pending_prompts[0]
        assert prompt.symbol == "BTCUSDT" and prompt.pos_side == "LONG" and prompt.cause == "SL"
        assert prompt.telegram_user_id == OWNER_TG_ID

        outbox_prompts = await app.db.fetchall(
            "SELECT * FROM notification_outbox WHERE account_id=? AND kind='REENTRY_PROMPT'",
            (FOLLOWER_ID,),
        )
        assert len(outbox_prompts) == 1
        assert outbox_prompts[0]["action"] == "reentry_prompt"
        assert outbox_prompts[0]["trade_ref"] == prompt.token
        kb = reentry_keyboard(prompt.token)
        assert kb is not None
        kb_labels = [btn.text for row in kb.inline_keyboard for btn in row]
        assert kb_labels == ["🔄 Перезайти обратно", "⏭ Пропустить"]

        rep_s7_hold = await app.reconcile_all(reason="s7-hold-flat")
        assert rep_s7_hold.per_account == {FOLLOWER_ID: 0}
        assert await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG) is None

        # Restore safe SL on leader (must NOT auto-reenter latched follower!).
        mark_reenter = await _fetch_live_mark(pub_http, "BTCUSDT")
        safe_reenter_sl = round_tick(mark_reenter * D("0.960"), btc_flt.tick_size, down=True)
        cur_btc_long = cur_btc_long.model_copy(
            update={"mark_price": float(mark_reenter), "sl_price": float(safe_reenter_sl)}
        )
        await push_confirmed(
            [cur_btc_long, eth_scaled_s6],
            position_count=2,
            assets_value_usdt=leader_eq_s6,
        )
        assert await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG) is None

        # Operator confirms re-entry -> immediate live Mainnet re-entry + fresh STOP_MARKET!
        decision = await service.confirm_reentry(OWNER_TG_ID, prompt.token)
        assert decision.decision == "confirmed" and decision.cause == "SL"

        pos_s7_re = await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG)
        assert pos_s7_re is not None and pos_s7_re.position_amt == D("0.001")
        re_stops = await _leg_orders(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG, "STOP_MARKET")
        assert len(re_stops) == 1 and re_stops[0].stop_price == safe_reenter_sl
        re_ord = await latest_exchange_order("BTCUSDT", "MARKET_OPEN")
        s7_sl_fills = _summarize_fills(
            await _fetch_order_fills(
                audit,
                FOLLOWER_ID,
                "BTCUSDT",
                start_ms=s7_start_ms - 5000,
                order_id=filled_sl_order_id,
            )
        )

        await check_equity(audit, "after_S7")
        results["scenarios"]["S7"] = {
            "status": "PASS",
            "duration_ms": round((time.perf_counter() - s7_t0) * 1000.0, 1),
            "ratchet_steps": ratchet_step,
            "filled_sl_oid": filled_sl_order_id,
            "filled_sl_fills": s7_sl_fills,
            "kb_labels": kb_labels,
            "reentered_qty": str(pos_s7_re.position_amt),
            "reentered_oid": int(re_ord.order_id) if re_ord is not None else None,
            "reentered_sl_oid": int(re_stops[0].order_id),
            "summary": (
                f"Real Mainnet STOP_MARKET FILLED oid={filled_sl_order_id} "
                f"(ratchets={ratchet_step}), auto-reentry=OFF, REENTRY_PROMPT 2-btn -> "
                f"confirm_reentry re-opened 0.001 BTC + fresh SL oid={re_stops[0].order_id}"
            ),
        }
        print(f"[S7 PASS] {results['scenarios']['S7']['summary']}")

        # =====================================================================
        # S8: Stale Heartbeat Watchdog (4s -> Close-Only blocking XAUUSDT -> Recovery READY)
        # =====================================================================
        s8_t0 = time.perf_counter()
        await check_equity(audit, "before_S8")
        await publisher.close()
        publisher = None

        stale_deadline = time.monotonic() + 12.0
        while time.monotonic() < stale_deadline:
            await app._check_bridge_health()
            if not app.ready and not app._master_entry_admitted():
                break
            await asyncio.sleep(0.5)
        assert app.ready is False and app._master_entry_admitted() is False
        assert await app.settings.get_flag("degraded_reason") == "bridge-stale"

        auth_headers = {"Authorization": f"Bearer {bridge_token}"}
        async with httpx.AsyncClient(base_url=app.bridge_server.base_url, timeout=5.0) as bcli:
            health_stale = (await bcli.get(HEALTH_PATH, headers=auth_headers)).json()
            assert health_stale["bridge_stale"] is True

        # Attempt reconcile with new XAUUSDT leg while stale -> MUST block entry (0 XAUUSDT)!
        xau_mark = await _fetch_live_mark(pub_http, "XAUUSDT")
        stale_snap = app.bridge_source.state.snapshot_copy()
        xau_key, xau_pos_state = _to_position_state(
            BridgePositionPayload.model_validate(
                {
                    "symbol": "XAUUSDT",
                    "pos_side": "LONG",
                    "margin_type": "ISOLATED",
                    "leverage": 10,
                    "qty": "0.1",
                    "entry_price": format(xau_mark, "f"),
                    "mark_price": format(xau_mark, "f"),
                    "margin_usdt": "500",
                    "deposit_share": "0.20000000",
                }
            )
        )
        stale_snap.positions[xau_key] = xau_pos_state
        await app.reconciler.reconcile(stale_snap, reason="s8-stale-block-xau")
        assert await _find_pos(audit, FOLLOWER_ID, "XAUUSDT", PosSide.LONG) is None

        # Restart publisher -> new-epoch heartbeat alone MUST keep bridge stale until resync!
        publisher = SignalBridgePublisher(
            base_url=app.bridge_server.base_url,
            token=bridge_token,
            heartbeat_seconds=1.5,
            timeout_seconds=10.0,
            state_provider=lambda: (True, len(active_tracker_ref[0].active_positions)),
        )
        await publisher.start()
        hb_deadline = time.monotonic() + 6.0
        while time.monotonic() < hb_deadline:
            if app.bridge_source._resync_required:
                break
            await asyncio.sleep(0.15)
        assert app.bridge_source._resync_required is True
        assert app.bridge_source.is_fresh() is False
        assert app.ready is False and app._master_entry_admitted() is False

        # Deliver fresh master-state frame under the new epoch -> resync & recover READY!
        await push_confirmed(
            [cur_btc_long, eth_scaled_s6],
            position_count=2,
            assets_value_usdt=leader_eq_s6,
        )
        rec_deadline = time.monotonic() + 10.0
        while time.monotonic() < rec_deadline:
            if app.ready and app._master_entry_admitted() and app.bridge_source.is_fresh():
                break
            await asyncio.sleep(0.2)
        assert app.bridge_source._resync_required is False
        assert app.bridge_source.is_fresh() is True
        assert app.ready is True and app._master_entry_admitted() is True

        # Clean close all legs before S9 Tier-2 size test so full ~24 USDT equity is free!
        await push_confirmed(
            [],
            screen_state=ScreenState.NO_POSITIONS,
            position_count=0,
            assets_value_usdt=leader_eq_s6,
        )
        await verify_all_flat_mainnet(
            audit, FOLLOWER_ID, watched_symbols=WATCHED_SYMBOLS, verification_rounds=1, sleep_s=0.0
        )
        await check_equity(audit, "after_S8")
        results["scenarios"]["S8"] = {
            "status": "PASS",
            "duration_ms": round((time.perf_counter() - s8_t0) * 1000.0, 1),
            "stale_blocked_xau": True,
            "new_epoch_hb_required_resync": True,
            "recovered_ready": True,
            "summary": (
                "bridge_stale=4s -> Close-Only blocked XAUUSDT -> new-epoch hb held stale -> "
                "master-state resync READY"
            ),
        }
        print(f"[S8 PASS] {results['scenarios']['S8']['summary']}")

        # =====================================================================
        # S9: REAL TIER-2 SIZE (0.008 BTC > $400) + Mid-Profit Hedge Parity (0.004 L / -0.004 S)
        # =====================================================================
        s9_t0 = time.perf_counter()
        s9a_start_ms = int(time.time() * 1000)
        eq_s9a = await check_equity(audit, "before_S9a")
        leader_eq_s9a = float((eq_s9a * D("100")).quantize(D("0.01")))
        btc_mark_s9a = await _fetch_live_mark(pub_http, "BTCUSDT")

        s9a_qty = D("0.008")
        enforce_qty_cap("BTCUSDT", s9a_qty)
        assert s9a_qty * btc_mark_s9a > TIER2_BTC_THRESHOLD_USDT, (
            f"0.008 BTC notional {s9a_qty * btc_mark_s9a} <= $400 Tier-2 threshold"
        )
        s9a_entry = round_tick(btc_mark_s9a * D("0.994"), btc_flt.tick_size)
        s9a_sl = round_tick(btc_mark_s9a * D("0.985"), btc_flt.tick_size, down=True)
        s9a_tp = round_tick(btc_mark_s9a * D("1.060"), btc_flt.tick_size)

        s9a_pos_data = build_scaled_leader_pos(
            "BTCUSDT",
            PentagonSide.LONG,
            target_follower_qty=s9a_qty,
            step=btc_flt.step_size,
            leverage=50,
            entry_price=s9a_entry,
            mark_price=btc_mark_s9a,
            extra_margin_follower_usdt=D("0.60"),
            sl_price=s9a_sl,
            tp_price=s9a_tp,
        )
        _, s9a_lat = await push_confirmed([s9a_pos_data], assets_value_usdt=leader_eq_s9a)

        p9a = await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG)
        assert p9a is not None and p9a.position_amt == s9a_qty, f"S9a qty mismatch: {p9a}"
        assert p9a.leverage == 50 and normalize_margin_type(p9a.margin_type) == "ISOLATED"
        s9a_notional = (p9a.position_amt * p9a.entry_price).quantize(D("0.01"))
        assert s9a_notional > TIER2_BTC_THRESHOLD_USDT
        base_im_s9a = s9a_notional / D("50")
        assert p9a.isolated_wallet is not None and p9a.isolated_wallet > base_im_s9a + D("2.00"), (
            f"S9a entry_offset top-up missing: wallet={p9a.isolated_wallet} base={base_im_s9a}"
        )
        assert p9a.liquidation_price > 0 and p9a.liquidation_price < s9a_sl, (
            f"S9a Tier-2 liq={p9a.liquidation_price} MUST be safely below SL={s9a_sl}"
        )
        rep_s9a = await app.reconcile_all(reason="s9a-tier2-steady")
        assert rep_s9a.per_account == {FOLLOWER_ID: 0}, f"S9a steady cmds: {rep_s9a}"

        s9a_open_ord = await latest_exchange_order("BTCUSDT", "MARKET_OPEN")
        s9a_slip = compute_slippage_bps(Side.BUY, btc_mark_s9a, p9a.entry_price)
        tier2_btc_slippage_bps.append(str(s9a_slip))

        # Close Tier-2 0.008 BTC cleanly -> verify FLAT!
        btc_mark_s9a_close = await _fetch_live_mark(pub_http, "BTCUSDT")
        await push_confirmed(
            [],
            screen_state=ScreenState.NO_POSITIONS,
            position_count=0,
            assets_value_usdt=leader_eq_s9a,
        )
        await verify_all_flat_mainnet(
            audit, FOLLOWER_ID, watched_symbols=WATCHED_SYMBOLS, verification_rounds=1, sleep_s=0.0
        )
        s9a_close_ord = await latest_exchange_order("BTCUSDT", "MARKET_CLOSE")
        s9a_close_slip = (
            compute_slippage_bps(Side.SELL, btc_mark_s9a_close, s9a_close_ord.avg_price)
            if s9a_close_ord is not None and s9a_close_ord.avg_price > 0
            else D("0")
        )
        tier2_btc_slippage_bps.append(str(s9a_close_slip))
        s9a_fills = _summarize_fills(
            await _fetch_order_fills(audit, FOLLOWER_ID, "BTCUSDT", start_ms=s9a_start_ms - 5000)
        )

        # S9b: Mid-Profit Hedge Parity (0.004 LONG + -0.004 SHORT)
        eq_s9b = await check_equity(audit, "mid_S9b_before_hedge")
        leader_eq_s9b = float((eq_s9b * D("100")).quantize(D("0.01")))
        btc_mark_s9b = await _fetch_live_mark(pub_http, "BTCUSDT")
        s9b_qty = D("0.004")
        enforce_qty_cap("BTCUSDT", s9b_qty)

        l_entry = round_tick(btc_mark_s9b * D("0.985"), btc_flt.tick_size)
        l_sl = round_tick(btc_mark_s9b * D("0.978"), btc_flt.tick_size, down=True)
        l_tp = round_tick(btc_mark_s9b * D("1.060"), btc_flt.tick_size)
        s_entry = round_tick(btc_mark_s9b * D("1.003"), btc_flt.tick_size)
        s_sl = round_tick(btc_mark_s9b * D("1.015"), btc_flt.tick_size)
        s_tp = round_tick(btc_mark_s9b * D("0.960"), btc_flt.tick_size, down=True)

        s9b_long = build_scaled_leader_pos(
            "BTCUSDT",
            PentagonSide.LONG,
            target_follower_qty=s9b_qty,
            step=btc_flt.step_size,
            leverage=50,
            entry_price=l_entry,
            mark_price=btc_mark_s9b,
            extra_margin_follower_usdt=D("0.50"),
            sl_price=l_sl,
            tp_price=l_tp,
        )
        s9b_short = build_scaled_leader_pos(
            "BTCUSDT",
            PentagonSide.SHORT,
            target_follower_qty=s9b_qty,
            step=btc_flt.step_size,
            leverage=50,
            entry_price=s_entry,
            mark_price=btc_mark_s9b,
            extra_margin_follower_usdt=D("0.60"),
            sl_price=s_sl,
            tp_price=s_tp,
        )
        _, s9b_lat = await push_confirmed([s9b_long, s9b_short], assets_value_usdt=leader_eq_s9b)

        p9b_l = await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG)
        p9b_s = await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.SHORT)
        assert p9b_l is not None and p9b_l.position_amt == s9b_qty
        assert p9b_s is not None and p9b_s.position_amt == -s9b_qty
        assert p9b_l.leverage == 50 and p9b_s.leverage == 50
        assert p9b_l.liquidation_price > 0 and p9b_l.liquidation_price < l_sl, (
            f"S9b Long liq={p9b_l.liquidation_price} not below SL={l_sl}"
        )
        assert p9b_s.liquidation_price > s_sl, (
            f"S9b Short liq={p9b_s.liquidation_price} not above SL={s_sl}"
        )
        rep_s9b = await app.reconcile_all(reason="s9b-hedge-steady")
        assert rep_s9b.per_account == {FOLLOWER_ID: 0}, f"S9b steady cmds: {rep_s9b}"

        # Close BOTH hedge legs cleanly -> verify FLAT!
        await push_confirmed(
            [],
            screen_state=ScreenState.NO_POSITIONS,
            position_count=0,
            assets_value_usdt=leader_eq_s9b,
        )
        await verify_all_flat_mainnet(
            audit, FOLLOWER_ID, watched_symbols=WATCHED_SYMBOLS, verification_rounds=1, sleep_s=0.0
        )
        await check_equity(audit, "after_S9")
        results["scenarios"]["S9"] = {
            "status": "PASS",
            "duration_ms": round((time.perf_counter() - s9_t0) * 1000.0, 1),
            "tier2_0008": {
                "open_oid": int(s9a_open_ord.order_id) if s9a_open_ord else None,
                "close_oid": int(s9a_close_ord.order_id) if s9a_close_ord else None,
                "qty": str(p9a.position_amt),
                "notional_usdt": str(s9a_notional),
                "entry_price": str(p9a.entry_price),
                "isolated_wallet": str(p9a.isolated_wallet),
                "liquidation_price": str(p9a.liquidation_price),
                "sl_price": str(s9a_sl),
                "open_slippage_bps": str(s9a_slip),
                "close_slippage_bps": str(s9a_close_slip),
                "latency_ms": s9a_lat,
                "fills": s9a_fills,
            },
            "mid_profit_hedge_0004": {
                "long_qty": str(p9b_l.position_amt),
                "short_qty": str(p9b_s.position_amt),
                "long_wallet": str(p9b_l.isolated_wallet),
                "long_liq": str(p9b_l.liquidation_price),
                "long_sl": str(l_sl),
                "short_wallet": str(p9b_s.isolated_wallet),
                "short_liq": str(p9b_s.liquidation_price),
                "short_sl": str(s_sl),
                "latency_ms": s9b_lat,
            },
            "summary": (
                f"Tier-2 0.008 BTC (${s9a_notional}>$400) wallet={p9a.isolated_wallet} "
                f"liq={p9a.liquidation_price}<SL={s9a_sl} slip={s9a_slip}/{s9a_close_slip}bps; "
                f"Hedge +0.004/-0.004 liq parity verified"
            ),
        }
        print(f"[S9 PASS] {results['scenarios']['S9']['summary']}")

        # =====================================================================
        # S10: Real-Data Mini-Replay of Today's 17:42–18:08 MSK Crash Sequence (0.001–0.003 BTC)
        # =====================================================================
        s10_t0 = time.perf_counter()
        s10_start_ms = int(time.time() * 1000)
        eq_s10 = await check_equity(audit, "before_S10")
        leader_eq_s10 = float((eq_s10 * D("100")).quantize(D("0.01")))
        crash_source, crash_steps = load_crash_sequence_steps(LIVE_CRASH_LOG_PATH)

        replay_tracker = PositionTracker(confirm_frames=2)
        active_tracker_ref[0] = replay_tracker
        s10_step_records: list[dict[str, Any]] = []
        cum_extra_margin = D("0")
        s10_anchor_mark = await _fetch_live_mark(pub_http, "BTCUSDT")
        prev_s10_wallet: D | None = None
        prev_s10_liq: D | None = None

        for step in crash_steps:
            live_mark = await _fetch_live_mark(pub_http, "BTCUSDT")
            if step.action == "close":
                _, step_lat = await push_confirmed(
                    [],
                    screen_state=ScreenState.NO_POSITIONS,
                    position_count=0,
                    assets_value_usdt=leader_eq_s10,
                    tracker_obj=replay_tracker,
                )
                assert await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG) is None
                close_ord = await latest_exchange_order("BTCUSDT", "MARKET_CLOSE")
                close_slip = (
                    compute_slippage_bps(Side.SELL, live_mark, close_ord.avg_price)
                    if close_ord is not None and close_ord.avg_price > 0
                    else D("0")
                )
                s10_step_records.append(
                    {
                        "step": step.step_no,
                        "source_ts_msk": step.source_timestamp_msk,
                        "action": step.action,
                        "qty": "0",
                        "order_id": int(close_ord.order_id) if close_ord else None,
                        "latency_ms": step_lat,
                        "slippage_bps": str(close_slip),
                    }
                )
                continue

            if step.action == "open":
                cum_extra_margin = step.extra_margin_delta_usdt
            elif step.action == "partial_close":
                cum_extra_margin = (cum_extra_margin * D("0.5")).quantize(D("0.01"))
            elif step.action in {"scale_in", "add_margin"}:
                cum_extra_margin = (cum_extra_margin + step.extra_margin_delta_usdt).quantize(
                    D("0.01")
                )

            sl_px = (
                round_tick(
                    s10_anchor_mark * (D("1") - step.sl_offset_pct),
                    btc_flt.tick_size,
                    down=True,
                )
                if step.sl_offset_pct is not None
                else None
            )
            if sl_px is not None and sl_px >= live_mark * D("0.99"):
                sl_px = round_tick(live_mark * D("0.97"), btc_flt.tick_size, down=True)

            step_pos = build_scaled_leader_pos(
                "BTCUSDT",
                PentagonSide.LONG,
                target_follower_qty=step.target_btc_qty,
                step=btc_flt.step_size,
                leverage=50,
                entry_price=s10_anchor_mark,
                mark_price=live_mark,
                extra_margin_follower_usdt=cum_extra_margin,
                sl_price=sl_px,
                tp_price=None,
            )
            _, step_lat = await push_confirmed(
                [step_pos],
                assets_value_usdt=leader_eq_s10,
                tracker_obj=replay_tracker,
            )
            live_p = await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG)
            assert live_p is not None and live_p.position_amt == step.target_btc_qty, (
                f"S10 step {step.step_no} ({step.action}) qty={live_p} != {step.target_btc_qty}"
            )
            if step.action == "add_margin" and prev_s10_wallet is not None:
                assert (
                    live_p.isolated_wallet is not None
                    and live_p.isolated_wallet >= prev_s10_wallet + D("1.00")
                ), (
                    f"S10 defensive margin top-up missing: "
                    f"before={prev_s10_wallet} after={live_p.isolated_wallet}"
                )
                if prev_s10_liq is not None and prev_s10_liq > 0:
                    assert live_p.liquidation_price < prev_s10_liq
            prev_s10_wallet = live_p.isolated_wallet
            prev_s10_liq = live_p.liquidation_price
            rec: dict[str, Any] = {
                "step": step.step_no,
                "source_ts_msk": step.source_timestamp_msk,
                "action": step.action,
                "qty": str(live_p.position_amt),
                "isolated_wallet": str(live_p.isolated_wallet),
                "liquidation_price": str(live_p.liquidation_price),
                "sl_price": str(sl_px) if sl_px is not None else None,
                "latency_ms": step_lat,
            }
            if step.action in {"open", "scale_in"}:
                ord_obj = await latest_exchange_order("BTCUSDT", "MARKET_OPEN")
                rec["order_id"] = int(ord_obj.order_id) if ord_obj else None
                if ord_obj is not None and ord_obj.avg_price > 0:
                    rec["slippage_bps"] = str(
                        compute_slippage_bps(Side.BUY, live_mark, ord_obj.avg_price)
                    )
            elif step.action == "partial_close":
                ord_obj = await latest_exchange_order("BTCUSDT", "MARKET_CLOSE")
                rec["order_id"] = int(ord_obj.order_id) if ord_obj else None
                if ord_obj is not None and ord_obj.avg_price > 0:
                    rec["slippage_bps"] = str(
                        compute_slippage_bps(Side.SELL, live_mark, ord_obj.avg_price)
                    )
            elif step.action == "sl_trail":
                stops = await _leg_orders(
                    audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG, "STOP_MARKET"
                )
                assert len(stops) == 1 and stops[0].stop_price == sl_px
                rec["stop_order_id"] = int(stops[0].order_id)
            s10_step_records.append(rec)

        await verify_all_flat_mainnet(
            audit, FOLLOWER_ID, watched_symbols=WATCHED_SYMBOLS, verification_rounds=1, sleep_s=0.0
        )
        s10_fills = _summarize_fills(
            await _fetch_order_fills(audit, FOLLOWER_ID, "BTCUSDT", start_ms=s10_start_ms - 5000)
        )
        await check_equity(audit, "after_S10")
        results["scenarios"]["S10"] = {
            "status": "PASS",
            "duration_ms": round((time.perf_counter() - s10_t0) * 1000.0, 1),
            "crash_sequence_source": crash_source,
            "steps_executed": len(s10_step_records),
            "steps": s10_step_records,
            "fills": s10_fills,
            "summary": (
                f"{len(s10_step_records)} crash steps replayed ({crash_source}), "
                f"total fee={s10_fills['commission']} USDT, 100% FLAT"
            ),
        }
        print(f"[S10 PASS] {results['scenarios']['S10']['summary']}")

    except BaseException as exc:
        results["error"] = f"{type(exc).__name__}: {exc}"
        print(f"[ABORT / ERROR] {results['error']}", file=sys.stderr)
        raise
    finally:
        # ---------------------------------------------------------------------
        # UNCONDITIONAL TEARDOWN + INDEPENDENT RAW MAINNET FLATTEN & FLAT AUDIT
        # ---------------------------------------------------------------------
        if publisher is not None:
            with contextlib.suppress(Exception):
                await publisher.close()
        if process is not None:
            with contextlib.suppress(Exception):
                await process.shutdown()

        cleanup_db = Database(E2E_DB_PATH)
        await cleanup_db.connect()
        try:
            cleanup_creds = SqliteCredentials(
                cleanup_db,
                bytes.fromhex(enc_key_hex),
                trading_chain_id=MAINNET_TRADING_CHAIN_ID,
            )
            await cleanup_creds.load()
            cleanup_client = AsterClient(
                audit_http,
                MAINNET_REST_URL,
                RateLimits(2400, 1200, 300),
                cleanup_creds,
                cleanup_creds,
                NonceStore(cleanup_db),
                dry_run=False,
            )
            if orders_authorized_and_started:
                flat_res = await flatten_all_mainnet_positions(
                    cleanup_client,
                    FOLLOWER_ID,
                    watched_symbols=WATCHED_SYMBOLS,
                    max_rounds=5,
                    verification_rounds=3,
                    sleep_s=0.8,
                )
            else:
                flat_res = FlatAuditResult(
                    is_flat=False,
                    flatten_rounds=0,
                    verification_rounds=0,
                    canceled_order_ids=[],
                    closed_positions=[],
                    remaining_positions=[],
                    remaining_orders=[],
                    watched_symbols_checked=list(WATCHED_SYMBOLS),
                )
            results["flat_audit"] = {
                "is_flat": flat_res.is_flat,
                "flatten_rounds": flat_res.flatten_rounds,
                "verification_rounds": flat_res.verification_rounds,
                "canceled_order_ids": flat_res.canceled_order_ids,
                "closed_positions": flat_res.closed_positions,
                "remaining_positions": flat_res.remaining_positions,
                "remaining_orders": flat_res.remaining_orders,
                "watched_symbols_checked": flat_res.watched_symbols_checked,
            }

            end_equity, end_wallet = await compute_total_equity_usdt(cleanup_client, FOLLOWER_ID)
            all_trades_by_symbol: dict[str, Any] = {}
            total_comm = D("0")
            total_rpnl = D("0")
            total_trade_count = 0
            all_order_ids: set[int] = set()
            for sym in ("BTCUSDT", "ETHUSDT", "CLUSDT", "BZUSDT"):
                with contextlib.suppress(Exception):
                    sym_trades = await cleanup_client.user_trades(
                        FOLLOWER_ID, sym, start_time=run_start_ms - 5000, limit=1000
                    )
                    sym_sum = _summarize_fills(sym_trades)
                    all_trades_by_symbol[sym] = sym_sum
                    total_comm += D(sym_sum["commission"])
                    total_rpnl += D(sym_sum["realized_pnl"])
                    total_trade_count += int(sym_sum["fill_count"])
                    for tr in sym_trades:
                        all_order_ids.add(int(tr.order_id))

            start_eq_val = breaker.start_equity_usdt if breaker is not None else end_equity
            net_delta = (end_equity - start_eq_val).quantize(D("0.0001"))
            all_11_passed = all(
                results["scenarios"].get(f"S{i}", {}).get("status") == "PASS" for i in range(11)
            )
            verdict = (
                "GO"
                if (
                    all_11_passed
                    and flat_res.is_flat
                    and (breaker is None or breaker.tripped_stage is None)
                    and results["error"] is None
                )
                else "NO-GO"
            )
            results["finished_at_utc"] = datetime.now(UTC).isoformat()
            results["equity_checkpoints"] = [
                {
                    "stage": cp.stage,
                    "timestamp_utc": cp.timestamp_utc,
                    "wallet_balance_usdt": cp.wallet_balance_usdt,
                    "equity_usdt": cp.equity_usdt,
                    "loss_usdt": cp.loss_usdt,
                    "breached": cp.breached,
                }
                for cp in (breaker.checkpoints if breaker is not None else [])
            ]
            results["user_trades_summary"] = all_trades_by_symbol
            results["summary"] = {
                "verdict": verdict,
                "scenarios_passed": sum(
                    1
                    for i in range(11)
                    if results["scenarios"].get(f"S{i}", {}).get("status") == "PASS"
                ),
                "scenarios_total": 11,
                "start_equity_usdt": format(start_eq_val.quantize(D("0.0001")), "f"),
                "end_equity_usdt": format(end_equity.quantize(D("0.0001")), "f"),
                "end_wallet_usdt": format(end_wallet.quantize(D("0.0001")), "f"),
                "net_delta_usdt": format(net_delta, "f"),
                "total_commission_usdt": format(total_comm, "f"),
                "total_realized_pnl_usdt": format(total_rpnl, "f"),
                "total_user_trades": total_trade_count,
                "unique_filled_order_ids": sorted(all_order_ids),
                "max_drawdown_usdt": (
                    format(breaker.max_observed_loss_usdt, "f") if breaker is not None else "0"
                ),
                "circuit_breaker_tripped": bool(
                    breaker is not None and breaker.tripped_stage is not None
                ),
                "circuit_breaker_stage": breaker.tripped_stage if breaker is not None else None,
                "latency_summary_ms": {
                    "count": len(latencies_ms),
                    "min": min(latencies_ms) if latencies_ms else None,
                    "median": round(statistics.median(latencies_ms), 1) if latencies_ms else None,
                    "max": max(latencies_ms) if latencies_ms else None,
                },
                "slippage_summary": {
                    "small_btc_bps": small_btc_slippage_bps,
                    "tier2_btc_bps": tier2_btc_slippage_bps,
                },
            }

            safe_results = sanitize_for_output(results, secrets_to_scrub)
            _write_secure_file(
                RESULTS_JSON_PATH,
                json.dumps(safe_results, indent=2, sort_keys=True) + "\n",
            )
            _write_secure_file(
                REPORT_MD_PATH,
                sanitize_for_output(render_markdown_report(safe_results), secrets_to_scrub),
            )
            print(
                f"\n[MAINNET E2E COMPLETE] verdict={verdict} "
                f"start={results['summary']['start_equity_usdt']} "
                f"end={results['summary']['end_equity_usdt']} "
                f"delta={results['summary']['net_delta_usdt']} "
                f"fees={results['summary']['total_commission_usdt']} "
                f"flat={flat_res.is_flat} "
                f"report={REPORT_MD_PATH}"
            )
        finally:
            with contextlib.suppress(Exception):
                await cleanup_db.close()
            with contextlib.suppress(Exception):
                await audit_http.aclose()
            with contextlib.suppress(Exception):
                await pub_http.aclose()

    return results


def main() -> int:
    try:
        asyncio.run(run_mainnet_e2e())
        return 0
    except MainnetGateError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"MAINNET E2E FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
