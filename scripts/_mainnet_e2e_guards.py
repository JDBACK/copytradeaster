"""Strict AsterDex Mainnet E2E constants, exceptions, safety caps, and pure helpers."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import ROUND_DOWN, ROUND_HALF_UP
from decimal import Decimal as D
from pathlib import Path
from typing import Any

from eth_account import Account

from copytradeaster.domain.models import Side

REPO_ROOT = Path(__file__).resolve().parents[1]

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
