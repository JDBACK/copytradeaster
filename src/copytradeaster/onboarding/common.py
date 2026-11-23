"""Shared onboarding validation, signing, and signed-read helpers.

Keeps Direct and Builder onboarding (including same-signer reauthorization)
consistent on address normalization, conflict checks, agent permission checks,
Builder proof selection, signed bundle reads, ApproveAgent submission, and
``APPROVAL_SENT`` recovery without duplicating state-machine logic.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from inspect import isawaitable
from urllib.parse import urlsplit

from eth_utils import is_address, to_checksum_address

from copytradeaster.aster.management_api import (
    ManagementError,
    is_unknown_registration_outcome,
    post_signed_registration,
)
from copytradeaster.aster.models import AgentDTO, BuilderDTO
from copytradeaster.aster.network_profile import MAINNET_REST_HOST, is_official_combination
from copytradeaster.aster.signing import (
    eip712_json_payload,
    next_nonce,
    recover_registration,
)
from copytradeaster.logging_utils import get_logger
from copytradeaster.onboarding.errors import OnboardingError, OnboardingErrorCode
from copytradeaster.onboarding.models import (
    AgentValidationSnapshot,
    BuilderOnboardingConfig,
    BuilderPrepareResult,
    DirectOnboardingConfig,
    SignedReadBundle,
    mask_address,
)
from copytradeaster.onboarding.providers import (
    ActivationCallback,
    OnboardingStore,
    SignedReadClient,
)
from copytradeaster.storage.repositories import BuilderOnboardingAttempt

log = get_logger(__name__)


def datetime_from_ms(value_ms: int) -> str:
    """Format a millisecond timestamp as an ISO UTC string for durable rows."""
    return datetime.fromtimestamp(int(value_ms) / 1000, tz=UTC).isoformat()


def normalize_address(value: str) -> str:
    """Validate and checksum an EVM address, failing closed with INVALID_INPUT."""
    if not isinstance(value, str) or not value.strip() or not is_address(value.strip()):
        raise OnboardingError(OnboardingErrorCode.INVALID_INPUT)
    try:
        return to_checksum_address(value.strip())
    except Exception:
        raise OnboardingError(OnboardingErrorCode.INVALID_INPUT) from None


def validate_telegram_user_id(telegram_user_id: object) -> None:
    if (
        isinstance(telegram_user_id, bool)
        or not isinstance(telegram_user_id, int)
        or telegram_user_id <= 0
    ):
        raise OnboardingError(OnboardingErrorCode.INVALID_INPUT)


def validate_master_not_same(user_address: str, master_user_address: str | None) -> None:
    if not master_user_address:
        return
    try:
        normalized_master = to_checksum_address(master_user_address.strip())
    except Exception:
        raise OnboardingError(OnboardingErrorCode.INVALID_CONFIG) from None
    if user_address.lower() == normalized_master.lower():
        raise OnboardingError(OnboardingErrorCode.MASTER_ADDRESS)


async def check_identity_conflict(
    store: OnboardingStore,
    telegram_user_id: int,
    user_address: str,
    *,
    context: str,
) -> None:
    try:
        conflict = await store.find_identity_conflict(telegram_user_id, user_address)
    except Exception:
        log.error("%s conflict check failed", context)
        raise OnboardingError(OnboardingErrorCode.COMMIT_FAILED) from None
    if conflict == "owner":
        raise OnboardingError(OnboardingErrorCode.OWNER_CONFLICT)
    if conflict == "master":
        raise OnboardingError(OnboardingErrorCode.MASTER_ADDRESS)
    if conflict:
        raise OnboardingError(OnboardingErrorCode.USER_ADDRESS_CONFLICT)


def _ip_whitelist_text(value: str | list[str] | None) -> str:
    if isinstance(value, str):
        return " ".join(value.split())
    if isinstance(value, list):
        return " ".join(str(item).strip() for item in value if str(item).strip())
    return ""


def _parse_networks(value: str | Iterable[str] | None) -> list[ipaddress._BaseNetwork]:
    if value is None:
        return []
    tokens = value.split() if isinstance(value, str) else [str(item).strip() for item in value]
    out: list[ipaddress._BaseNetwork] = []
    for token in tokens:
        if not token:
            continue
        try:
            out.append(ipaddress.ip_network(token, strict=False))
        except ValueError:
            return []
    return out


def _network_covers(candidate: ipaddress._BaseNetwork, expected: ipaddress._BaseNetwork) -> bool:
    return candidate.version == expected.version and expected.subnet_of(candidate)


def validate_agent_permissions(
    agent: AgentDTO,
    signer_address: str,
    config: DirectOnboardingConfig,
    *,
    checked_at_ms: int,
) -> AgentValidationSnapshot:
    """Validate one signed Agent response and return its safe persisted snapshot.

    Direct onboarding, Builder onboarding, and later resume/status refreshes
    enforce the exact same signer, permission, expiry, and whitelist policy.
    """
    if not agent.agent_address or not agent.expired:
        raise OnboardingError(OnboardingErrorCode.AGENT_INVALID)
    try:
        agent_address = normalize_address(agent.agent_address)
        expected_signer = normalize_address(signer_address)
    except OnboardingError:
        raise OnboardingError(OnboardingErrorCode.AGENT_INVALID) from None
    if agent_address.lower() != expected_signer.lower():
        raise OnboardingError(OnboardingErrorCode.AGENT_SIGNER_MISMATCH)
    if agent.can_read is not True:
        raise OnboardingError(OnboardingErrorCode.AGENT_READ_PERMISSION)
    if agent.can_perp_trade is not True:
        raise OnboardingError(OnboardingErrorCode.AGENT_PERP_PERMISSION)
    if agent.can_withdraw is not False:
        raise OnboardingError(OnboardingErrorCode.AGENT_WITHDRAW_PERMISSION)
    if int(agent.expired) <= checked_at_ms + config.expiry_safety_margin_ms:
        raise OnboardingError(OnboardingErrorCode.AGENT_EXPIRED)

    if config.require_agent_ip_whitelist:
        agent_networks = _parse_networks(agent.ip_whitelist)
        expected_networks = _parse_networks(config.expected_egress_ips)
        if not agent_networks or not expected_networks:
            raise OnboardingError(OnboardingErrorCode.AGENT_IP_WHITELIST)
        if not all(
            any(_network_covers(candidate, expected) for candidate in agent_networks)
            for expected in expected_networks
        ):
            raise OnboardingError(OnboardingErrorCode.AGENT_IP_WHITELIST)

    return AgentValidationSnapshot(
        signer_address=expected_signer,
        can_read=True,
        can_perp_trade=True,
        can_withdraw=False,
        expired_ms=int(agent.expired),
        ip_whitelist=_ip_whitelist_text(agent.ip_whitelist),
        checked_at_ms=int(checked_at_ms),
    )


def validate_builder_record(
    records: Sequence[BuilderDTO],
    *,
    user_address: str,
    builder_address: str,
    max_fee_rate: str,
) -> BuilderDTO:
    """Select the exact Builder proof for this user/builder/fee cap.

    The builder address is the security identity; the display name is only
    presentation metadata and never participates in selection.  Fee caps are
    compared as Decimals — never float.  Any mismatch fails closed with a
    typed error and no exchange payload.
    """
    try:
        expected_user = normalize_address(user_address)
        expected_builder = normalize_address(builder_address)
        expected_fee = Decimal(str(max_fee_rate))
    except (OnboardingError, InvalidOperation, ValueError, TypeError, AttributeError):
        raise OnboardingError(OnboardingErrorCode.BUILDER_MISMATCH) from None
    if not expected_user or not expected_builder or not expected_fee.is_finite():
        raise OnboardingError(OnboardingErrorCode.BUILDER_MISMATCH)

    own = [
        record
        for record in records
        if isinstance(record.user_address, str)
        and record.user_address.strip().lower() == expected_user.lower()
    ]
    if not own:
        raise OnboardingError(OnboardingErrorCode.BUILDER_NOT_CONFIRMED)
    match = next(
        (
            record
            for record in own
            if isinstance(record.builder_address, str)
            and record.builder_address.strip().lower() == expected_builder.lower()
        ),
        None,
    )
    if match is None:
        raise OnboardingError(OnboardingErrorCode.BUILDER_MISMATCH)
    try:
        actual_fee = Decimal(str(match.max_fee_rate))
    except (InvalidOperation, ValueError, TypeError, AttributeError):
        raise OnboardingError(OnboardingErrorCode.BUILDER_FEE_MISMATCH) from None
    if not actual_fee.is_finite() or actual_fee != expected_fee:
        raise OnboardingError(OnboardingErrorCode.BUILDER_FEE_MISMATCH)
    return match


def validate_builder_config(config: BuilderOnboardingConfig) -> None:
    parsed = urlsplit(config.base_url)
    if parsed.scheme != "https" or not is_official_combination(
        config.base_url, config.trading_chain_id
    ):
        raise OnboardingError(OnboardingErrorCode.TESTNET_REQUIRED)
    host = (parsed.hostname or "").lower().rstrip(".")
    expected_chain = "Mainnet" if host == MAINNET_REST_HOST else "Testnet"
    if config.aster_chain != expected_chain:
        raise OnboardingError(OnboardingErrorCode.INVALID_CONFIG)
    if not config.builder_address:
        raise OnboardingError(OnboardingErrorCode.BUILDER_CONFIG_MISSING)
    if config.agent_expiry_days <= 0 or config.approval_ttl_s <= 0:
        raise OnboardingError(OnboardingErrorCode.INVALID_CONFIG)
    if config.expiry_safety_margin_ms < 0:
        raise OnboardingError(OnboardingErrorCode.INVALID_CONFIG)
    if config.expected_position_mode not in {None, "ONE_WAY", "HEDGE"}:
        raise OnboardingError(OnboardingErrorCode.INVALID_CONFIG)


def permission_config_from_builder(config: BuilderOnboardingConfig) -> DirectOnboardingConfig:
    return DirectOnboardingConfig(
        base_url=config.base_url,
        trading_chain_id=config.trading_chain_id,
        expected_egress_ips=config.expected_egress_ips,
        require_agent_ip_whitelist=config.require_agent_ip_whitelist,
        expiry_safety_margin_ms=config.expiry_safety_margin_ms,
        expected_position_mode=config.expected_position_mode,
        master_user_address=config.master_user_address,
    )


def build_approve_agent_params(
    config: BuilderOnboardingConfig,
    *,
    user_address: str,
    signer_address: str,
    now_ms: int,
) -> tuple[dict, int, int]:
    agent_expires_at_ms = now_ms + config.agent_expiry_days * 86_400_000
    params: dict = {
        "agentName": config.agent_name,
        "agentAddress": signer_address,
        "expired": agent_expires_at_ms,
        "canSpotTrade": False,
        "canPerpTrade": True,
        "canWithdraw": False,
        "builder": config.builder_address,
        "maxFeeRate": config.max_fee_rate,
        "builderName": config.builder_name,
        "asterChain": config.aster_chain,
        "user": user_address,
        "nonce": next_nonce(),
    }
    deadline_ms = now_ms + config.approval_ttl_s * 1000
    return params, agent_expires_at_ms, deadline_ms


def attempt_matches_config(
    attempt: BuilderOnboardingAttempt, config: BuilderOnboardingConfig
) -> bool:
    params = attempt.params
    return (
        str(params.get("builder", "")).strip().lower() == config.builder_address.strip().lower()
        and str(params.get("builderName", "")) == config.builder_name
        and str(params.get("maxFeeRate", "")) == config.max_fee_rate
        and str(params.get("agentName", "")) == config.agent_name
        and str(params.get("asterChain", "")) == config.aster_chain
    )


def build_builder_prepare_result(
    attempt: BuilderOnboardingAttempt, config: BuilderOnboardingConfig
) -> BuilderPrepareResult:
    """Build DTO fields directly from ``attempt.params`` so UI & EIP-712 cannot diverge."""
    params = attempt.params
    builder_address = str(params.get("builder") or config.builder_address)
    builder_name = str(params.get("builderName") or config.builder_name)
    max_fee_rate = str(params.get("maxFeeRate") or config.max_fee_rate)
    return BuilderPrepareResult(
        pending_id=attempt.pending_id,
        masked_user_address=mask_address(attempt.user_address),
        masked_signer_address=mask_address(attempt.signer_address),
        builder_masked=mask_address(builder_address),
        builder_name=builder_name,
        max_fee_rate=max_fee_rate,
        signature_plan="combined_approve_agent",
        can_perp_trade=bool(params.get("canPerpTrade", True)),
        can_withdraw=bool(params.get("canWithdraw", False)),
        agent_expires_at_ms=attempt.agent_expires_at_ms,
        approval_expires_at_ms=attempt.approval_deadline_ms,
        eip712=eip712_json_payload(params, "ApproveAgent", config.registration_chain_id),
    )


def verify_wallet_signature(
    attempt: BuilderOnboardingAttempt,
    *,
    expected_user_address: str,
    signature_raw: object,
    registration_chain_id: int,
) -> str:
    signature = signature_raw.strip() if isinstance(signature_raw, str) else ""
    if not signature or len(signature) > 200 or not signature.removeprefix("0x").isalnum():
        raise OnboardingError(OnboardingErrorCode.INVALID_INPUT)
    try:
        recovered = recover_registration(
            attempt.params,
            signature,
            "ApproveAgent",
            chain_id=registration_chain_id,
        )
    except Exception:
        raise OnboardingError(OnboardingErrorCode.SIGNATURE_MISMATCH) from None
    if recovered.lower() != expected_user_address.lower():
        raise OnboardingError(OnboardingErrorCode.SIGNATURE_MISMATCH)
    return signature


async def submit_approve_agent(
    http,
    limiter,
    store: OnboardingStore,
    config: BuilderOnboardingConfig,
    attempt: BuilderOnboardingAttempt,
    signature: str,
    *,
    context: str,
) -> None:
    """Persist ``APPROVAL_SENT``, POST ``/fapi/v3/approveAgent``, and handle outcomes."""
    attempt.state = "APPROVAL_SENT"
    await store.update_builder_attempt_state(attempt.pending_id, "APPROVAL_SENT")

    submitted: dict = dict(attempt.params)
    submitted["signature"] = signature.removeprefix("0x")
    submitted["signatureChainId"] = str(config.registration_chain_id)
    try:
        await post_signed_registration(
            http,
            config.base_url,
            limiter,
            "/fapi/v3/approveAgent",
            submitted,
        )
        attempt.state = "APPROVED"
        await store.update_builder_attempt_state(attempt.pending_id, "APPROVED")
    except ManagementError as exc:
        exchange_code = exc.code if isinstance(exc.code, int) else None
        if is_unknown_registration_outcome(exc):
            log.warning(
                "%s outcome unknown class=%s code=%s",
                context,
                type(exc).__name__,
                exchange_code,
            )
            await store.update_builder_attempt_state(
                attempt.pending_id,
                "APPROVAL_SENT",
                last_error_code=str(exchange_code or "APPROVAL_STATUS_UNKNOWN"),
            )
            raise OnboardingError(
                OnboardingErrorCode.APPROVAL_STATUS_UNKNOWN,
                exchange_code=exchange_code,
            ) from None
        log.warning(
            "%s rejected class=%s code=%s",
            context,
            type(exc).__name__,
            exchange_code,
        )
        attempt.state = "PREPARED"
        await store.update_builder_attempt_state(
            attempt.pending_id,
            "PREPARED",
            last_error_code=str(exchange_code or "AGENT_SUBMIT_FAILED"),
        )
        raise OnboardingError(
            OnboardingErrorCode.AGENT_SUBMIT_FAILED, exchange_code=exchange_code
        ) from None
    except Exception as exc:
        log.warning("%s outcome unknown class=%s", context, type(exc).__name__)
        await store.update_builder_attempt_state(
            attempt.pending_id,
            "APPROVAL_SENT",
            last_error_code="APPROVAL_STATUS_UNKNOWN",
        )
        raise OnboardingError(OnboardingErrorCode.APPROVAL_STATUS_UNKNOWN) from None


async def recover_approval_sent(
    client: SignedReadClient,
    store: OnboardingStore,
    attempt: BuilderOnboardingAttempt,
    account_id: str,
    *,
    now_ms: int,
    context: str,
) -> None:
    """Promote ``APPROVAL_SENT`` to ``APPROVED`` via signed ``/agent`` read."""
    try:
        await client.agent(account_id)
        attempt.state = "APPROVED"
        await store.update_builder_attempt_state(attempt.pending_id, "APPROVED")
    except OnboardingError as exc:
        if exc.code == OnboardingErrorCode.AGENT_NOT_CONFIRMED:
            next_state = "PREPARED" if now_ms > attempt.approval_deadline_ms else "APPROVAL_SENT"
            attempt.state = next_state
            await store.update_builder_attempt_state(
                attempt.pending_id,
                next_state,
                last_error_code=exc.code.value,
            )
            raise OnboardingError(OnboardingErrorCode.AGENT_NOT_CONFIRMED) from None
        raise
    except Exception as exc:
        code = getattr(exc, "code", None)
        log.warning("%s agent verify failed class=%s code=%s", context, type(exc).__name__, code)
        if code in {-2015, -2016}:
            next_state = "PREPARED" if now_ms > attempt.approval_deadline_ms else "APPROVAL_SENT"
            attempt.state = next_state
            await store.update_builder_attempt_state(
                attempt.pending_id,
                next_state,
                last_error_code=str(code),
            )
            raise OnboardingError(
                OnboardingErrorCode.AGENT_NOT_CONFIRMED, exchange_code=code
            ) from None
        raise OnboardingError(
            OnboardingErrorCode.SIGNED_READ_FAILED,
            exchange_code=code if isinstance(code, int) else None,
        ) from None


async def verify_agent_with_client(
    client: SignedReadClient,
    account_id: str,
    signer_address: str,
    perm_config: DirectOnboardingConfig,
    *,
    checked_at_ms: int,
    context: str,
    not_found_code: OnboardingErrorCode = OnboardingErrorCode.AGENT_NOT_CONFIRMED,
) -> AgentValidationSnapshot:
    try:
        agent = await client.agent(account_id)
    except OnboardingError:
        raise
    except Exception as exc:
        code = getattr(exc, "code", None)
        log.warning("%s agent verify failed class=%s", context, type(exc).__name__)
        if code in {-2015, -2016}:
            raise OnboardingError(not_found_code, exchange_code=code) from None
        raise OnboardingError(
            OnboardingErrorCode.SIGNED_READ_FAILED,
            exchange_code=code if isinstance(code, int) else None,
        ) from None
    return validate_agent_permissions(
        agent,
        signer_address,
        perm_config,
        checked_at_ms=checked_at_ms,
    )


async def read_signed_bundle(
    client: SignedReadClient,
    account_id: str,
    *,
    context: str,
) -> SignedReadBundle:
    try:
        balances = tuple(await client.balance(account_id))
        positions = tuple(await client.position_risk(account_id))
        open_orders = tuple(await client.open_orders(account_id))
        dual_side_position = await client.get_position_mode(account_id)
        return SignedReadBundle(
            balances=balances,
            positions=positions,
            open_orders=open_orders,
            dual_side_position=bool(dual_side_position),
        )
    except OnboardingError:
        raise
    except Exception as exc:
        code = getattr(exc, "code", None)
        log.warning("%s signed read failed class=%s", context, type(exc).__name__)
        raise OnboardingError(
            OnboardingErrorCode.SIGNED_READ_FAILED,
            exchange_code=code if isinstance(code, int) else None,
        ) from None


def validate_signed_bundle(bundle: SignedReadBundle, *, expected_position_mode: str | None) -> None:
    if not bundle.is_flat:
        raise OnboardingError(OnboardingErrorCode.ACCOUNT_NOT_FLAT)
    if bundle.open_orders:
        raise OnboardingError(OnboardingErrorCode.OPEN_ORDERS_PRESENT)
    if expected_position_mode is not None and bundle.position_mode != expected_position_mode:
        raise OnboardingError(OnboardingErrorCode.POSITION_MODE_MISMATCH)


async def activate_account(
    activation: ActivationCallback | None,
    account_id: str,
    *,
    context: str,
) -> None:
    if activation is None:
        return
    try:
        activated = activation(account_id)
        if isawaitable(activated):
            await activated
    except Exception:
        # The atomic row remains paused and can be activated on retry
        # or during boot; never roll back a successful commit here.
        log.error("%s runtime activation failed", context)
        raise OnboardingError(OnboardingErrorCode.ACTIVATION_FAILED) from None


__all__ = [
    "activate_account",
    "attempt_matches_config",
    "build_approve_agent_params",
    "build_builder_prepare_result",
    "check_identity_conflict",
    "datetime_from_ms",
    "normalize_address",
    "permission_config_from_builder",
    "read_signed_bundle",
    "recover_approval_sent",
    "submit_approve_agent",
    "validate_agent_permissions",
    "validate_builder_config",
    "validate_builder_record",
    "validate_signed_bundle",
    "validate_telegram_user_id",
    "verify_agent_with_client",
    "verify_wallet_signature",
]
