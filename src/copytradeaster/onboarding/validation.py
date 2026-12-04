"""Shared onboarding validation, EIP-712 param building, and signature checks."""

from __future__ import annotations

import ipaddress
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from urllib.parse import urlsplit

from eth_utils import is_address, to_checksum_address

from copytradeaster.aster.models import AgentDTO, BuilderDTO
from copytradeaster.aster.network_profile import MAINNET_REST_HOST, is_official_combination
from copytradeaster.aster.signing import eip712_json_payload, next_nonce, recover_registration
from copytradeaster.domain.coercion import parse_strict_decimal
from copytradeaster.logging_utils import get_logger
from copytradeaster.storage.repositories import BuilderOnboardingAttempt

from . import models as m
from .errors import OnboardingError as _Err
from .errors import OnboardingErrorCode as _E
from .providers import OnboardingStore

log = get_logger(__name__)
_CONFLICTS = {"owner": _E.OWNER_CONFLICT, "master": _E.MASTER_ADDRESS}


def datetime_from_ms(value_ms: int) -> str:
    return datetime.fromtimestamp(int(value_ms) / 1000, tz=UTC).isoformat()


def normalize_address(value: str) -> str:
    """Validate and checksum an EVM address, failing closed with INVALID_INPUT."""
    if not isinstance(value, str) or not (text := value.strip()) or not is_address(text):
        raise _Err(_E.INVALID_INPUT)
    try:
        return to_checksum_address(text)
    except Exception:
        raise _Err(_E.INVALID_INPUT) from None


def validate_telegram_user_id(user_id: object) -> None:
    if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id <= 0:
        raise _Err(_E.INVALID_INPUT)


def validate_master_not_same(user_address: str, master_user_address: str | None) -> None:
    if not master_user_address:
        return
    try:
        master = to_checksum_address(master_user_address.strip())
    except Exception:
        raise _Err(_E.INVALID_CONFIG) from None
    if user_address.lower() == master.lower():
        raise _Err(_E.MASTER_ADDRESS)


async def check_identity_conflict(
    store: OnboardingStore, telegram_user_id: int, user_address: str, *, context: str
) -> None:
    try:
        conflict = await store.find_identity_conflict(telegram_user_id, user_address)
    except Exception:
        log.error("%s conflict check failed", context)
        raise _Err(_E.COMMIT_FAILED) from None
    if conflict:
        raise _Err(_CONFLICTS.get(conflict, _E.USER_ADDRESS_CONFLICT))


def _tokens(value: str | Iterable[str] | None) -> list[str]:
    if isinstance(value, str):
        return value.split()
    return [s for i in value if (s := str(i).strip())] if isinstance(value, Iterable) else []


def _parse_networks(value: str | Iterable[str] | None) -> list[ipaddress._BaseNetwork]:
    try:
        return [ipaddress.ip_network(t, strict=False) for t in _tokens(value)]
    except ValueError:
        return []


def validate_agent_permissions(
    agent: AgentDTO, signer_address: str, cfg: m.DirectOnboardingConfig, *, checked_at_ms: int
) -> m.AgentValidationSnapshot:
    """Validate one signed Agent response and return its persisted snapshot."""
    if not agent.agent_address or not agent.expired:
        raise _Err(_E.AGENT_INVALID)
    try:
        a_addr = normalize_address(agent.agent_address)
        exp = normalize_address(signer_address)
    except _Err:
        raise _Err(_E.AGENT_INVALID) from None
    for failed, code in (
        (a_addr.lower() != exp.lower(), _E.AGENT_SIGNER_MISMATCH),
        (agent.can_read is not True, _E.AGENT_READ_PERMISSION),
        (agent.can_perp_trade is not True, _E.AGENT_PERP_PERMISSION),
        (agent.can_withdraw is not False, _E.AGENT_WITHDRAW_PERMISSION),
        (int(agent.expired) <= checked_at_ms + cfg.expiry_safety_margin_ms, _E.AGENT_EXPIRED),
    ):
        if failed:
            raise _Err(code)
    if cfg.require_agent_ip_whitelist:
        a_nets = _parse_networks(agent.ip_whitelist)
        e_nets = _parse_networks(cfg.expected_egress_ips)
        ok = all(any(c.version == e.version and e.subnet_of(c) for c in a_nets) for e in e_nets)
        if not a_nets or not e_nets or not ok:
            raise _Err(_E.AGENT_IP_WHITELIST)
    wl = (
        " ".join(_tokens(agent.ip_whitelist)) if isinstance(agent.ip_whitelist, (str, list)) else ""
    )
    return m.AgentValidationSnapshot(
        exp, True, True, False, int(agent.expired), wl, int(checked_at_ms)
    )


def validate_builder_record(
    records: Sequence[BuilderDTO], *, user_address: str, builder_address: str, max_fee_rate: str
) -> BuilderDTO:
    """Select the exact Builder proof for this user/builder/fee cap."""
    try:
        u_low = normalize_address(user_address).lower()
        b_low = normalize_address(builder_address).lower()
        exp_fee = parse_strict_decimal(str(max_fee_rate))
    except (_Err, TypeError, ValueError):
        raise _Err(_E.BUILDER_MISMATCH) from None
    own = [
        r
        for r in records
        if isinstance(r.user_address, str) and r.user_address.strip().lower() == u_low
    ]
    if not own:
        raise _Err(_E.BUILDER_NOT_CONFIRMED)
    match = next(
        (
            r
            for r in own
            if isinstance(r.builder_address, str) and r.builder_address.strip().lower() == b_low
        ),
        None,
    )
    if match is None:
        raise _Err(_E.BUILDER_MISMATCH)
    try:
        actual = parse_strict_decimal(str(match.max_fee_rate))
    except (TypeError, ValueError):
        raise _Err(_E.BUILDER_FEE_MISMATCH) from None
    if actual != exp_fee:
        raise _Err(_E.BUILDER_FEE_MISMATCH)
    return match


def validate_direct_config(cfg: m.DirectOnboardingConfig) -> str:
    p = urlsplit(cfg.base_url)
    if p.scheme != "https" or not is_official_combination(cfg.base_url, cfg.trading_chain_id):
        raise _Err(_E.TESTNET_REQUIRED)
    if cfg.expiry_safety_margin_ms < 0 or cfg.expected_position_mode not in {
        None,
        "ONE_WAY",
        "HEDGE",
    }:
        raise _Err(_E.INVALID_CONFIG)
    return (p.hostname or "").lower().rstrip(".")


def validate_builder_config(cfg: m.BuilderOnboardingConfig) -> None:
    host = validate_direct_config(cfg)
    if cfg.aster_chain != ("Mainnet" if host == MAINNET_REST_HOST else "Testnet"):
        raise _Err(_E.INVALID_CONFIG)
    if not cfg.builder_address:
        raise _Err(_E.BUILDER_CONFIG_MISSING)
    if cfg.agent_expiry_days <= 0 or cfg.approval_ttl_s <= 0:
        raise _Err(_E.INVALID_CONFIG)


def build_approve_agent_params(
    cfg: m.BuilderOnboardingConfig, *, user_address: str, signer_address: str, now_ms: int
) -> tuple[dict, int, int]:
    exp_ms = now_ms + cfg.agent_expiry_days * 86_400_000
    params: dict = {
        "agentName": cfg.agent_name,
        "agentAddress": signer_address,
        "expired": exp_ms,
        "canSpotTrade": False,
        "canPerpTrade": True,
        "canWithdraw": False,
        "builder": cfg.builder_address,
        "maxFeeRate": cfg.max_fee_rate,
        "builderName": cfg.builder_name,
        "asterChain": cfg.aster_chain,
        "user": user_address,
        "nonce": next_nonce(),
    }
    return params, exp_ms, now_ms + cfg.approval_ttl_s * 1000


def attempt_matches_config(
    attempt: BuilderOnboardingAttempt, cfg: m.BuilderOnboardingConfig
) -> bool:
    p = attempt.params
    want = (cfg.builder_name, cfg.max_fee_rate, cfg.agent_name, cfg.aster_chain)
    got = tuple(str(p.get(k, "")) for k in ("builderName", "maxFeeRate", "agentName", "asterChain"))
    return (
        str(p.get("builder", "")).strip().lower() == cfg.builder_address.strip().lower()
        and got == want
    )


def build_builder_prepare_result(
    a: BuilderOnboardingAttempt, cfg: m.BuilderOnboardingConfig
) -> m.BuilderPrepareResult:
    p = a.params
    return m.BuilderPrepareResult(
        a.pending_id,
        m.mask_address(a.user_address),
        m.mask_address(a.signer_address),
        m.mask_address(str(p.get("builder") or cfg.builder_address)),
        str(p.get("builderName") or cfg.builder_name),
        str(p.get("maxFeeRate") or cfg.max_fee_rate),
        "combined_approve_agent",
        bool(p.get("canPerpTrade", True)),
        bool(p.get("canWithdraw", False)),
        a.agent_expires_at_ms,
        a.approval_deadline_ms,
        eip712_json_payload(p, "ApproveAgent", cfg.registration_chain_id),
    )


def verify_wallet_signature(
    attempt: BuilderOnboardingAttempt,
    *,
    expected_user_address: str,
    signature_raw: object,
    registration_chain_id: int,
) -> str:
    sig = signature_raw.strip() if isinstance(signature_raw, str) else ""
    if not sig or len(sig) > 200 or not sig.removeprefix("0x").isalnum():
        raise _Err(_E.INVALID_INPUT)
    try:
        rec = recover_registration(
            attempt.params, sig, "ApproveAgent", chain_id=registration_chain_id
        )
    except Exception:
        raise _Err(_E.SIGNATURE_MISMATCH) from None
    if rec.lower() != expected_user_address.lower():
        raise _Err(_E.SIGNATURE_MISMATCH)
    return sig


def validate_signed_bundle(
    bundle: m.SignedReadBundle, *, expected_position_mode: str | None
) -> None:
    if not bundle.is_flat:
        raise _Err(_E.ACCOUNT_NOT_FLAT)
    if bundle.open_orders:
        raise _Err(_E.OPEN_ORDERS_PRESENT)
    if expected_position_mode is not None and bundle.position_mode != expected_position_mode:
        raise _Err(_E.POSITION_MODE_MISMATCH)
