from __future__ import annotations

import asyncio
import random
import time
from decimal import Decimal
from typing import Any

import _common as _cm
import httpx
from eth_account import Account
from eth_account.messages import encode_typed_data

from copytradeaster.aster.management_api import ManagementError, post_signed_registration
from copytradeaster.aster.rate_limits import RateLimits
from copytradeaster.aster.signing import next_nonce, recover_registration, registration_typed_data
from copytradeaster.aster.trading_api import AsterClient
from copytradeaster.config import Settings
from copytradeaster.storage.repositories import AgentValidation

FAUCET_BASE = "https://www.asterdex-testnet.com"
FAUCET_HEADERS = {
    "Clienttype": "web",
    "subclienttype": "pc",
    "Origin": FAUCET_BASE,
    "Referer": f"{FAUCET_BASE}/en/faucet",
}
MIN_FUNDED_USDT = Decimal("100")


def _with_0x(h: str) -> str:
    return h if h.startswith("0x") else f"0x{h}"


def _signed_approve_agent(
    cfg: Settings, user: str, signer: str, mkey: str, agent_name: str, exp_ms: int
) -> dict[str, Any]:
    params: dict[str, Any] = {
        "agentName": agent_name,
        "agentAddress": signer,
        "expired": int(exp_ms),
        "canSpotTrade": False,
        "canPerpTrade": True,
        "canWithdraw": False,
    }
    if cfg.builder_address.strip():
        params["builder"] = cfg.builder_address.strip()
        params["maxFeeRate"] = cfg.max_fee_rate.strip()
        params["builderName"] = cfg.builder_name.strip()
    params.update(asterChain="Testnet", user=user, nonce=int(next_nonce()))
    cid = cfg.registration_chain_id
    typed = registration_typed_data(params, "ApproveAgent", chain_id=cid)
    sig = Account.sign_message(typed, mkey).signature.hex().removeprefix("0x")
    if recover_registration(params, sig, "ApproveAgent", chain_id=cid).lower() != user.lower():
        raise RuntimeError("ApproveAgent signature self-verification failed")
    return {**params, "signature": sig, "signatureChainId": str(cid)}


def _signed_faucet_claim(addr: str, mkey: str, nonce_ms: int) -> dict[str, Any]:
    domain = {"name": "Aster", "version": "1", "chainId": 56, "verifyingContract": "0x" + "00" * 20}
    spec = (
        ("AsterChain", "string"),
        ("AsterAmount", "string"),
        ("USDTAmount", "string"),
        ("Nonce", "uint256"),
    )
    types = {"ClaimTestnetToken": [{"name": n, "type": t} for n, t in spec]}
    msg = {"AsterChain": "Testnet", "AsterAmount": "1000", "USDTAmount": "1000", "Nonce": nonce_ms}
    sig = Account.sign_message(
        encode_typed_data(domain_data=domain, message_types=types, message_data=msg), mkey
    ).signature.hex()
    return {"address": addr, "nonce": nonce_ms, "signatureChainId": 56, "signature": _with_0x(sig)}


def generate_wallet_pair() -> tuple[str, str, str, str]:
    m, s = Account.create(), Account.create()
    return m.address, _with_0x(m.key.hex()), s.address, _with_0x(s.key.hex())


async def _backoff(base: float, attempt: int) -> None:
    await asyncio.sleep(base * (attempt + 1) + random.uniform(0.15, 0.5))


async def approve_agent_with_retry(
    http: httpx.AsyncClient,
    base_url: str,
    limiter: RateLimits,
    *,
    user_address: str,
    signer_address: str,
    main_key: str,
    agent_name: str,
    expired_ms: int,
    cfg: Settings,
) -> None:
    last_exc: Exception | None = None
    for i in range(4):
        sub = _signed_approve_agent(
            cfg, user_address, signer_address, main_key, agent_name, expired_ms
        )
        try:
            await post_signed_registration(
                http, base_url, limiter, "/fapi/v3/approveAgent", sub, weight=50
            )
            return
        except ManagementError as exc:
            last_exc = exc
            if not exc.outcome_unknown and exc.code not in {429, -1003, -1000, -1006, -1007}:
                raise
            await _backoff(1.0, i)
    detail = _cm.sanitize_error_message(last_exc) if last_exc else "unknown error"
    raise RuntimeError(f"approveAgent failed after retries: {detail}")


async def claim_faucet_with_retry(
    http: httpx.AsyncClient, *, main_address: str, main_key: str
) -> dict[str, Any]:
    last_err = "unknown faucet failure"
    info_url = f"{FAUCET_BASE}/bapi/futures/v1/public/future/faucet/info"
    claim_url = f"{FAUCET_BASE}/bapi/futures/v1/public/future/faucet/claim"
    for i in range(4):
        try:
            info = await http.get(
                info_url, params={"address": main_address}, headers=FAUCET_HEADERS
            )
            if info.status_code >= 500 or info.status_code == 429:
                last_err = f"faucet/info HTTP {info.status_code}"
                await _backoff(1.5, i)
                continue
            if str(info.json().get("code")) == "099050":
                last_err = "faucet/info 099050 (account propagation lag)"
                await _backoff(2.0, i)
                continue
            payload = _signed_faucet_claim(main_address, main_key, int(time.time() * 1000))
            hdrs = {**FAUCET_HEADERS, "Content-Type": "application/json"}
            resp = await http.post(claim_url, json=payload, headers=hdrs)
            if resp.status_code >= 500 or resp.status_code == 429:
                last_err = f"faucet/claim HTTP {resp.status_code}"
                await _backoff(2.0, i)
                continue
            body = resp.json()
            code = str(body.get("code", ""))
            if body.get("success") is True or code in {"000000", "0"}:
                return {"claimed": True, "code": code}
            msg = str(body.get("message") or body.get("msg") or "")
            if "already" in msg.lower() or "claimed" in msg.lower():
                return {"claimed": False, "code": code, "already_claimed": True}
            last_err = (
                f"faucet/claim code={code!r} msg={_cm.sanitize_error_text(msg, max_len=120)!r}"
            )
        except (httpx.HTTPError, ValueError) as exc:
            last_err = _cm.sanitize_error_message(exc)
        await _backoff(2.0, i)
    raise RuntimeError(f"faucet claim failed after retries: {last_err}")


async def read_balances(client: AsterClient, aid: str) -> tuple[Decimal, Decimal]:
    by_a = {i.asset.upper(): i.available_balance for i in await client.balance(aid)}
    return by_a.get("USDT", Decimal(0)), by_a.get("ASTER", Decimal(0))


async def wait_for_faucet_credit(
    client: AsterClient, aid: str, timeout_s: float = 20.0
) -> tuple[Decimal, Decimal]:
    deadline, usdt, aster = time.monotonic() + timeout_s, Decimal(0), Decimal(0)
    while time.monotonic() < deadline:
        usdt, aster = await read_balances(client, aid)
        if usdt >= MIN_FUNDED_USDT:
            return usdt, aster
        await asyncio.sleep(1.5)
    return usdt, aster


async def verify_and_normalize(
    client: AsterClient, aid: str, want_dual: bool, expected_builder: str
) -> dict[str, Any]:
    dto = await client.agent(aid)
    if not (dto.can_read is True and dto.can_perp_trade is True and dto.can_withdraw is False):
        raise RuntimeError(
            f"unexpected agent permissions for {aid}: "
            f"read={dto.can_read}, perp={dto.can_perp_trade}, wd={dto.can_withdraw}"
        )
    b_ok = False
    if expected_builder:
        builders = await client.builder(aid)
        b_ok = any(
            (b.builder_address or "").strip().lower() == expected_builder.lower() for b in builders
        )
        if not b_ok:
            raise RuntimeError(f"builder {_cm.mask_address(expected_builder)} not confirmed")
    usdt, aster = await read_balances(client, aid)
    dual = await client.get_position_mode(aid)
    if dual != want_dual:
        await client.set_position_mode(aid, want_dual)
        dual = await client.get_position_mode(aid)
    return {
        "usdt": usdt,
        "aster": aster,
        "builder_verified": b_ok,
        "position_mode": "HEDGE" if dual else "ONE_WAY",
        "multi_assets": await client.get_multi_assets_mode(aid),
        "agent_expires_at_ms": dto.expired,
        "agent_dto": dto,
    }


def build_agent_validation(
    dto: Any, signer_address: str, default_expiry_ms: int, checked_at: str
) -> AgentValidation:
    ip_wl = getattr(dto, "ip_whitelist", None)
    wl = (
        ",".join(str(x).strip() for x in ip_wl if str(x).strip())
        if isinstance(ip_wl, list)
        else str(ip_wl or "")
    )
    exp = getattr(dto, "expired", None)
    return AgentValidation(
        signer_address=str(getattr(dto, "agent_address", None) or signer_address),
        can_read=bool(getattr(dto, "can_read", True)),
        can_perp_trade=bool(getattr(dto, "can_perp_trade", True)),
        can_withdraw=bool(getattr(dto, "can_withdraw", False)),
        expired_ms=int(exp) if exp else default_expiry_ms,
        ip_whitelist=wl,
        status="VALID",
        checked_at=checked_at,
        last_error_code=None,
    )
