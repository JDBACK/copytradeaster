"""Account-specific Aster Builder attribution and authoritative -5026 rejection check."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import Any, Protocol

from copytradeaster.domain.coercion import (
    MAX_BUILDER_FEE_RATE,
    parse_strict_decimal,
    validate_evm_address,
)
from copytradeaster.domain.models import parse_bool_flag
from copytradeaster.logging_utils import get_logger

log = get_logger(__name__)
BUILDER_FEE_ABSOLUTE_CAP = MAX_BUILDER_FEE_RATE
# Aster V3 -5026 is the sole authoritative proof that stored feeRate exceeds approved maxFeeRate.
BUILDER_ATTRIBUTION_REJECTION_CODES = frozenset({-5026})


def is_builder_attribution_rejection(exc: BaseException) -> bool:
    """Return True only for deterministic proof that stored Builder attribution is stale."""
    return getattr(exc, "code", None) in BUILDER_ATTRIBUTION_REJECTION_CODES


class AttributionKind(StrEnum):
    DIRECT = "DIRECT"
    BUILDER_VALID = "BUILDER_VALID"
    BUILDER_UNAVAILABLE = "BUILDER_UNAVAILABLE"


@dataclass(frozen=True, slots=True)
class BuilderAttribution:
    """Immutable outbound Builder snapshot: EVM address + Decimal fee rate."""

    builder: str
    fee_rate: Decimal

    def __post_init__(self) -> None:
        if not isinstance(self.builder, str) or not self.builder.strip():
            raise ValueError("builder address is required")
        if isinstance(self.fee_rate, (float, bool)) or not isinstance(self.fee_rate, Decimal):
            raise TypeError("fee_rate must be Decimal")


@dataclass(frozen=True, slots=True)
class AttributionDecision:
    kind: AttributionKind
    attribution: BuilderAttribution | None = None
    reason: str | None = None


class _AccountsPort(Protocol):
    async def get(self, account_id: str) -> Any | None: ...


class _ValidationsPort(Protocol):
    async def get(self, account_id: str) -> Any | None: ...


class _CredentialsPort(Protocol):
    def identity(self, account_id: str) -> Any: ...


def _unavail(reason: str) -> AttributionDecision:
    return AttributionDecision(kind=AttributionKind.BUILDER_UNAVAILABLE, reason=reason)


def _val(row: Any, key: str, default: Any = None) -> Any:
    if row is None:
        return default
    try:
        val = row[key]
    except Exception:
        val = getattr(row, key, default)
    return default if val is None else val


def _parse_perm(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str) and (low := value.strip().lower()) in {"0", "1", "true", "false"}:
        return low in {"1", "true"}
    return None


def _parse_fee(raw: Any) -> Decimal | None:
    try:
        return parse_strict_decimal(raw, min_value=Decimal(0))
    except (TypeError, ValueError):
        return None


def _valid_address(raw: Any) -> str | None:
    try:
        return validate_evm_address(raw)
    except ValueError:
        return None


class BuilderAttributionProvider:
    """Resolve outbound Builder attribution from durable backend account and validation state."""

    def __init__(
        self,
        *,
        accounts: _AccountsPort,
        validations: _ValidationsPort,
        credentials: _CredentialsPort,
        builder_address: str,
        builder_name: str,
        max_fee_rate: str,
        clock_ms: Callable[[], int] | None = None,
    ) -> None:
        self._accounts, self._validations, self._credentials = accounts, validations, credentials
        self._builder_address = str(builder_address or "").strip()
        self._builder_name = str(builder_name or "").strip()
        self._max_fee_rate = str(max_fee_rate or "").strip()
        self._clock_ms = clock_ms or (lambda: time.time_ns() // 1_000_000)

    async def resolve(self, account_id: str) -> AttributionDecision:
        try:
            return await self._resolve_inner(account_id)
        except Exception:
            log.warning("builder attribution lookup failed account_id=%s", account_id)
            return _unavail("lookup-failed")

    async def _resolve_inner(self, account_id: str) -> AttributionDecision:
        if (row := await self._accounts.get(account_id)) is None:
            return _unavail("account-unknown")
        source = str(_val(row, "identity_source", "direct") or "direct").strip().lower()
        if source in ("direct", ""):
            return AttributionDecision(kind=AttributionKind.DIRECT)
        if source != "builder":
            return _unavail("identity-unknown")
        if str(_val(row, "role", "") or "") != "follower" or not parse_bool_flag(
            _val(row, "enabled", 0)
        ):
            return _unavail("account-inactive")
        addr = _val(row, "builder_address")
        fee_raw = _val(row, "builder_max_fee_rate")
        exp_raw = _val(row, "builder_agent_expires_at_ms")
        verified_at = _val(row, "builder_verified_at")
        if (
            not isinstance(addr, str)
            or not addr.strip()
            or fee_raw is None
            or not str(fee_raw).strip()
            or exp_raw is None
            or verified_at is None
            or not str(verified_at).strip()
        ):
            return _unavail("snapshot-incomplete")
        try:
            snap_exp = int(exp_raw)
        except (TypeError, ValueError):
            return _unavail("snapshot-incomplete")
        now_ms = int(self._clock_ms())
        if snap_exp <= now_ms:
            return _unavail("agent-expired")
        if (validation := await self._validations.get(account_id)) is None:
            return _unavail("validation-missing")
        if (
            _parse_perm(_val(validation, "can_read")) is not True
            or _parse_perm(_val(validation, "can_perp_trade")) is not True
            or _parse_perm(_val(validation, "can_withdraw")) is not False
        ):
            return _unavail("permissions-invalid")
        try:
            val_exp = int(_val(validation, "expired_ms", 0))
        except (TypeError, ValueError):
            return _unavail("validation-missing")
        if val_exp <= now_ms:
            return _unavail("agent-expired")
        try:
            cur_signer = getattr(self._credentials.identity(account_id), "signer", None)
        except Exception:
            return _unavail("signer-mismatch")
        stored_signer = _val(validation, "signer_address", "")
        if (
            not isinstance(cur_signer, str)
            or not cur_signer.strip()
            or not isinstance(stored_signer, str)
            or not stored_signer.strip()
            or stored_signer.strip().lower() != cur_signer.strip().lower()
        ):
            return _unavail("signer-mismatch")
        if not self._builder_address:
            return _unavail("config-missing")
        norm_addr, norm_cfg = _valid_address(addr), _valid_address(self._builder_address)
        if norm_addr is None or norm_cfg is None or norm_addr.lower() != norm_cfg.lower():
            return _unavail("builder-address-mismatch")
        persisted_fee, configured_fee = _parse_fee(fee_raw), _parse_fee(self._max_fee_rate)
        if persisted_fee is None or configured_fee is None:
            return _unavail("fee-invalid")
        if persisted_fee > BUILDER_FEE_ABSOLUTE_CAP or configured_fee > BUILDER_FEE_ABSOLUTE_CAP:
            return _unavail("fee-above-cap")
        if persisted_fee != configured_fee:
            return _unavail("fee-mismatch")
        return AttributionDecision(
            kind=AttributionKind.BUILDER_VALID,
            attribution=BuilderAttribution(builder=norm_addr, fee_rate=persisted_fee),
        )

    async def invalidate(self, account_id: str) -> None:
        """Drop persisted verified Builder snapshot after authoritative rejection (best-effort)."""
        try:
            clear = getattr(self._accounts, "clear_builder_snapshot", None)
            if callable(clear):
                await clear(account_id)
            else:
                log.warning("builder proof invalidation unavailable account_id=%s", account_id)
        except Exception:
            log.warning("builder proof invalidation failed account_id=%s", account_id)
