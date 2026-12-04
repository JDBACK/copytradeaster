"""Read-only unified Mainnet preflight checklist (signed GETs and local journal only)."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlsplit

from eth_utils import is_address

from copytradeaster.aster.models import ExchangeInfo, LeverageBracketResponse
from copytradeaster.aster.network_profile import AsterNetworkProfile
from copytradeaster.logging_utils import get_logger

from .errors import OnboardingError
from .models import DirectOnboardingConfig
from .providers import SignedReadClient
from .validation import validate_agent_permissions, validate_builder_record

log = get_logger(__name__)
CLOCK_DRIFT_MAX_MS = 2000


class PreflightExchangeReads(SignedReadClient, Protocol):
    async def server_time(self) -> int: ...
    async def exchange_info(self, force: bool = False) -> ExchangeInfo: ...
    async def leverage_bracket(self, account_id: str, symbol: str) -> LeverageBracketResponse: ...


class PreflightSettings(Protocol):
    rest_base_url: str
    ws_user_base: str
    position_mode: str
    allow_mainnet: bool
    symbol_whitelist: list[str]


class PreflightCommands(Protocol):
    async def in_flight(self) -> list: ...


@dataclass(frozen=True, slots=True)
class PreflightCheck:
    name: str
    ok: bool
    blocked: bool
    detail: str


@dataclass(frozen=True, slots=True)
class MainnetPreflightReport:
    profile: str
    account_id: str
    checks: tuple[PreflightCheck, ...]

    @property
    def blocked(self) -> bool:
        return any(c.blocked for c in self.checks)

    @property
    def ready(self) -> bool:
        return not self.blocked and all(c.ok for c in self.checks)

    def blocked_names(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.checks if c.blocked)


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower().rstrip(".")


async def _read[T](coro: Awaitable[T], label: str) -> tuple[bool, T | None]:
    try:
        return True, await coro
    except Exception as exc:
        log.warning("preflight %s read failed (%s)", label, type(exc).__name__)
        return False, None


async def _read_open_orders(
    reads: PreflightExchangeReads, acct: str, whitelist: list[str], positions: list
) -> list:
    scope = {sym for s in whitelist if (sym := str(s).strip().upper()) and sym != "*"} | {
        str(p.symbol).strip().upper() for p in positions if p.position_amt != 0
    }
    try:
        ps = inspect.signature(reads.open_orders).parameters
        has_sym = "symbol" in ps or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in ps.values()
        )
    except (TypeError, ValueError):
        has_sym = False
    if scope and len(scope) < 40 and has_sym:
        return [o for sym in sorted(scope) for o in await reads.open_orders(acct, symbol=sym)]
    return list(await reads.open_orders(acct))


async def run_mainnet_preflight(
    *,
    profile: AsterNetworkProfile,
    settings: PreflightSettings,
    reads: PreflightExchangeReads,
    commands: PreflightCommands,
    account_id: str,
    expected_signer_address: str,
    user_address: str,
    agent_config: DirectOnboardingConfig,
    builder_address: str = "",
    builder_max_fee_rate: str = "0.0001",
    now_ms: Callable[[], int],
    clock_drift_max_ms: int = CLOCK_DRIFT_MAX_MS,
) -> MainnetPreflightReport:
    """Evaluate the 11-item read-only checklist; never raises, never writes orders."""
    checks: list[PreflightCheck] = []
    p, s, a = profile, settings, account_id

    def add(name: str, ok: bool, detail: str, *, warn: bool = False) -> None:
        checks.append(PreflightCheck(name, ok, not ok and not warn, detail))

    h_ok = (_host(s.rest_base_url), _host(s.ws_user_base)) == (
        _host(p.rest_base_url),
        _host(p.ws_user_base),
    )
    if not h_ok:
        add("host_profile", False, f"settings hosts do not match {p.name} profile")
    elif p.is_mainnet and not s.allow_mainnet:
        add("host_profile", False, "MAINNET profile requires allow_mainnet")
    else:
        add("host_profile", True, f"hosts match {p.name} profile")

    ch_ok = p.trading_chain_id == (1666 if p.is_mainnet else 714) and p.registration_chain_id == 56
    add(
        "trading_chain",
        ch_ok,
        f"trading={p.trading_chain_id} registration=56" if ch_ok else f"{p.name} bad chains",
    )

    ok, srv_ms = await _read(reads.server_time(), "clock")
    if not ok or srv_ms is None:
        add("clock", False, "server time unreadable")
    else:
        d = abs(int(srv_ms) - int(now_ms()))
        ok_d = d <= clock_drift_max_ms
        add(
            "clock", ok_d, f"drift {d}ms" if ok_d else f"drift {d}ms exceeds {clock_drift_max_ms}ms"
        )

    ok, agent = await _read(reads.agent(a), "agent")
    if not ok or agent is None:
        add("signer", False, "agent record unreadable")
        add("agent_perms", False, "agent record unreadable")
    else:
        exp = expected_signer_address.strip()
        s_ok = bool((agent.agent_address or "").strip().lower() == exp.lower() and is_address(exp))
        add("signer", s_ok, "agent matches signer" if s_ok else "agent/signer mismatch")
        if not s_ok:
            add("agent_perms", False, "agent/signer mismatch")
        else:
            try:
                validate_agent_permissions(agent, exp, agent_config, checked_at_ms=int(now_ms()))
                add("agent_perms", True, "read+perp granted, no withdraw, unexpired")
            except OnboardingError as exc:
                add("agent_perms", False, f"agent policy rejected: {exc.code.value}")
            except Exception:
                add("agent_perms", False, "agent policy check failed")

    if not builder_address:
        add("builder_proof", True, "no builder configured")
    elif agent is None:
        add("builder_proof", False, "agent record unreadable")
    else:
        ok, recs = await _read(reads.builder(a), "builder")
        if not ok or recs is None:
            add("builder_proof", False, "builder record unreadable")
        else:
            try:
                validate_builder_record(
                    list(recs),
                    user_address=user_address,
                    builder_address=builder_address,
                    max_fee_rate=builder_max_fee_rate,
                )
                add("builder_proof", True, "builder record verified")
            except OnboardingError as exc:
                add("builder_proof", False, f"builder proof rejected: {exc.code.value}")

    want = s.position_mode.strip().upper()
    ok, is_hedge = await _read(reads.get_position_mode(a), "position-mode")
    if not ok:
        # Fail closed on MAINNET; testnet warns because Aster rejects wrong-side orders anyway.
        msg = "mode unreadable on MAINNET" if p.is_mainnet else "mode unreadable; exchange enforces"
        add("position_mode", False, msg, warn=not p.is_mainnet)
    else:
        act = "HEDGE" if is_hedge else "ONE_WAY"
        add("position_mode", act == want, want if act == want else f"exchange={act} want={want}")

    # multiAssetsMargin=true blocks ISOLATED margin (-4168); fail closed on MAINNET.
    get_ma = getattr(reads, "get_multi_assets_mode", None)
    if callable(get_ma):
        ok_ma, multi_assets = await _read(get_ma(a), "multi-assets mode")
        if not ok_ma:
            msg = (
                "multi-assets mode unreadable on MAINNET"
                if p.is_mainnet
                else "multi-assets mode unreadable"
            )
            add("multi_assets_mode", False, msg, warn=not p.is_mainnet)
        elif multi_assets:
            msg = (
                "multiAssetsMargin=true blocks ISOLATED margin (-4168); switch to Single-Asset"
                if p.is_mainnet
                else "multiAssetsMargin=true blocks ISOLATED margin (-4168)"
            )
            add("multi_assets_mode", False, msg, warn=not p.is_mainnet)
        else:
            add("multi_assets_mode", True, "SINGLE_ASSET")
    elif p.is_mainnet:
        add("multi_assets_mode", False, "multi-assets mode check unavailable on MAINNET")

    try:
        bal, pos = list(await reads.balance(a)), list(await reads.position_risk(a))
        ords = await _read_open_orders(reads, a, list(s.symbol_whitelist or ()), pos)
        oq = sum(1 for x in pos if x.position_amt != 0)
        add(
            "follower_readable",
            True,
            f"balances={len(bal)} open_positions={oq} open_orders={len(ords)}",
        )
    except Exception:
        log.warning("preflight follower reads failed")
        add("follower_readable", False, "balance/positions/orders unreadable")

    tradable_names: list[str] = []
    ok, info = await _read(reads.exchange_info(), "exchangeInfo")
    if not ok:
        add("exchange_info", False, "exchangeInfo unreadable")
    else:
        tradable = [
            x for x in (getattr(info, "symbols", []) or []) if getattr(x, "status", "") == "TRADING"
        ]
        tradable_names = [
            sym for x in tradable if (sym := str(getattr(x, "symbol", "")).strip().upper())
        ]
        n_tr = len(tradable)
        add("exchange_info", n_tr > 0, f"TRADING symbols={n_tr}" if n_tr else "no TRADING symbols")

    wl = [sym for x in (s.symbol_whitelist or []) if (sym := str(x).strip().upper()) and sym != "*"]
    probe: str | None = wl[0] if wl else None
    if probe is None and (
        getattr(s, "allow_dynamic_symbols", False) or "*" in (s.symbol_whitelist or ())
    ):
        probe = (
            "BTCUSDT"
            if "BTCUSDT" in tradable_names
            else (sorted(tradable_names)[0] if tradable_names else None)
        )
    if probe is None:
        add("leverage_prep", False, "symbol whitelist is empty")
    else:
        ok, br = await _read(reads.leverage_bracket(a, probe), "leverage bracket")
        cnt = len(getattr(br, "brackets", []) or [])
        add(
            "leverage_prep",
            ok,
            f"{probe} brackets={cnt}" if ok else f"bracket unreadable {probe}",
            warn=not ok,
        )

    ok, rows = await _read(commands.in_flight(), "in-flight")
    if not ok:
        add("no_inflight", False, "command journal unreadable")
    else:
        add(
            "no_inflight",
            not rows,
            f"{len(rows)} unresolved command(s)" if rows else "no unresolved commands",
        )
    return MainnetPreflightReport(p.name, a, tuple(checks))
