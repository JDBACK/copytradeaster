"""Secret-safe DTOs shared by Direct and Builder onboarding services."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, ClassVar, Literal, Self

from copytradeaster.aster.models import BalanceDTO, OrderDTO, PositionDTO
from copytradeaster.aster.network_profile import AsterNetworkProfile


def mask_address(address: str) -> str:
    """Return a short masked display address for UI and logs."""
    return (
        "<empty>"
        if not address
        else ("0x***" if len(address) <= 12 else f"{address[:6]}…{address[-4:]}")
    )


def stable_account_id(telegram_user_id: int) -> str:
    """Derive the canonical follower account ID from a positive Telegram user ID."""
    if (
        isinstance(telegram_user_id, bool)
        or not isinstance(telegram_user_id, int)
        or telegram_user_id <= 0
    ):
        raise ValueError("telegram_user_id must be a positive integer")
    return f"tg-{telegram_user_id}"


class _MaskedAddressesMixin:
    masked_user_address: str
    masked_signer_address: str

    @property
    def account_masked(self) -> str:
        return self.masked_user_address

    @property
    def signer_masked(self) -> str:
        return self.masked_signer_address


class _RedactedMixin:
    _REPR: ClassVar[tuple[str, ...]] = ()

    def __repr__(self) -> str:
        parts = [
            f"{s[1:]}='<redacted>'"
            if s[0] == "!"
            else f"{s[1:]}={mask_address(getattr(self, s[1:]))!r}"
            if s[0] == "~"
            else f"{s}={getattr(self, s)!r}"
            for s in self._REPR
        ]
        return f"{type(self).__name__}({', '.join(parts)})"


@dataclass(frozen=True, slots=True, repr=False)
class DirectOnboardingRequest(_RedactedMixin):
    telegram_user_id: int
    user_address: str
    declared_signer_address: str
    signer_private_key: str
    _REPR = ("telegram_user_id", "~user_address", "~declared_signer_address", "!signer_private_key")


@dataclass(frozen=True, slots=True)
class DirectOnboardingConfig:
    base_url: str = "https://fapi.asterdex-testnet.com"
    trading_chain_id: int = 714
    expected_egress_ips: tuple[str, ...] = ()
    require_agent_ip_whitelist: bool = True
    expiry_safety_margin_ms: int = 5 * 60 * 1000
    expected_position_mode: str | None = None
    master_user_address: str | None = None
    _PROFILE_ATTRS: ClassVar[tuple[tuple[str, str], ...]] = (
        ("base_url", "rest_base_url"),
        ("trading_chain_id", "trading_chain_id"),
    )

    @classmethod
    def from_profile(cls, profile: AsterNetworkProfile, **overrides: Any) -> Self:
        base = {dst: getattr(profile, src) for dst, src in cls._PROFILE_ATTRS}
        return cls(**(base | overrides))


@dataclass(frozen=True, slots=True)
class BuilderOnboardingConfig(DirectOnboardingConfig):
    registration_chain_id: int = 56
    aster_chain: Literal["Mainnet", "Testnet"] = "Testnet"
    builder_address: str = ""
    builder_name: str = "copytradeaster"
    max_fee_rate: str = "0.0001"
    agent_name: str = "copytradeaster"
    agent_expiry_days: int = 30
    approval_ttl_s: int = 10 * 60
    _PROFILE_ATTRS = DirectOnboardingConfig._PROFILE_ATTRS + (
        ("registration_chain_id", "registration_chain_id"),
        ("aster_chain", "aster_chain"),
    )


@dataclass(frozen=True, slots=True)
class AgentValidationSnapshot:
    signer_address: str
    can_read: bool
    can_perp_trade: bool
    can_withdraw: bool
    expired_ms: int
    ip_whitelist: str
    checked_at_ms: int


@dataclass(frozen=True, slots=True)
class SignedReadBundle:
    balances: tuple[BalanceDTO, ...]
    positions: tuple[PositionDTO, ...]
    open_orders: tuple[OrderDTO, ...]
    dual_side_position: bool

    @property
    def position_mode(self) -> str:
        return "HEDGE" if self.dual_side_position else "ONE_WAY"

    @property
    def available_usdt(self) -> Decimal:
        return sum(
            (b.available_balance for b in self.balances if b.asset.upper() == "USDT"), Decimal(0)
        )

    @property
    def is_flat(self) -> bool:
        return all(p.position_amt == Decimal(0) for p in self.positions)


@dataclass(frozen=True, slots=True, repr=False)
class DirectPreflightResult(_MaskedAddressesMixin, _RedactedMixin):
    masked_user_address: str
    masked_signer_address: str
    validation: AgentValidationSnapshot
    read_bundle: SignedReadBundle
    paused: bool = True
    _REPR = ("masked_user_address", "masked_signer_address", "position_mode", "paused")

    @property
    def position_mode(self) -> str:
        return self.read_bundle.position_mode

    @property
    def available_usdt(self) -> Decimal:
        return self.read_bundle.available_usdt


@dataclass(frozen=True, slots=True, repr=False)
class OnboardingCommit(_RedactedMixin):
    account_id: str
    telegram_user_id: int
    user_address: str
    signer_address: str
    signer_private_key: str
    validation: AgentValidationSnapshot
    read_bundle: SignedReadBundle
    allow_new_entries: bool = False
    identity_source: str = "direct"
    builder_address: str | None = None
    builder_name: str | None = None
    builder_max_fee_rate: str | None = None
    builder_agent_expires_at_ms: int | None = None
    builder_verified_at_ms: int | None = None
    _REPR = (
        "account_id",
        "telegram_user_id",
        "~user_address",
        "~signer_address",
        "!signer_private_key",
        "allow_new_entries",
    )

    @property
    def label(self) -> str:
        return self.account_id


@dataclass(frozen=True, slots=True)
class _AccountResult(_MaskedAddressesMixin):
    account_id: str
    masked_user_address: str
    masked_signer_address: str


@dataclass(frozen=True, slots=True)
class DirectOnboardingResult(_AccountResult):
    position_mode: str
    balance_assets: tuple[str, ...]
    position_count: int
    available_usdt: Decimal
    paused: bool = True


@dataclass(frozen=True, slots=True, repr=False)
class BuilderPrepareRequest(_RedactedMixin):
    telegram_user_id: int
    user_address: str
    _REPR = ("telegram_user_id", "~user_address")


@dataclass(frozen=True, slots=True, repr=False)
class BuilderPrepareResult(_RedactedMixin):
    pending_id: str
    masked_user_address: str
    masked_signer_address: str
    builder_masked: str
    builder_name: str
    max_fee_rate: str
    signature_plan: str
    can_perp_trade: bool
    can_withdraw: bool
    agent_expires_at_ms: int
    approval_expires_at_ms: int
    eip712: dict
    _REPR = (
        "pending_id",
        "masked_user_address",
        "masked_signer_address",
        "builder_masked",
        "max_fee_rate",
    )


@dataclass(frozen=True, slots=True, repr=False)
class BuilderSubmitRequest(_RedactedMixin):
    telegram_user_id: int
    pending_id: str
    signature: str = field(repr=False)
    _REPR = ("telegram_user_id", "pending_id", "!signature")


@dataclass(frozen=True, slots=True)
class ReauthorizeContext:
    account_id: str
    user_address: str
    signer_address: str


@dataclass(frozen=True, slots=True)
class BuilderReauthorizeResult(_AccountResult):
    builder_name: str
    max_fee_rate: str
    agent_expires_at_ms: int
    paused: bool = True


@dataclass(frozen=True, slots=True)
class BuilderOnboardingResult(_AccountResult):
    builder_name: str
    max_fee_rate: str
    position_mode: str
    available_usdt: Decimal
    agent_expires_at_ms: int
    paused: bool = True
