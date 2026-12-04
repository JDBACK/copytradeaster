"""Narrow protocols and ephemeral providers used by onboarding services."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Protocol

from copytradeaster.aster.models import AgentDTO, BalanceDTO, BuilderDTO, OrderDTO, PositionDTO
from copytradeaster.domain.coercion import maybe_await as maybe_await
from copytradeaster.domain.models import TradingIdentity
from copytradeaster.storage.repositories import AgentValidation, BuilderOnboardingAttempt

from .models import OnboardingCommit, ReauthorizeContext


class _EphemeralBase:
    __slots__ = ("_account_id",)

    def __init__(self, account_id: str) -> None:
        self._account_id = account_id

    def _check(self, account_id: str) -> None:
        if account_id != self._account_id:
            raise KeyError("unknown ephemeral onboarding account")


class EphemeralIdentityProvider(_EphemeralBase):
    __slots__ = ("_identity",)

    def __init__(self, account_id: str, identity: TradingIdentity) -> None:
        super().__init__(account_id)
        self._identity = identity

    def identity(self, account_id: str) -> TradingIdentity:
        self._check(account_id)
        return self._identity

    def __repr__(self) -> str:
        s = self._identity.signer
        return (
            f"EphemeralIdentityProvider(account_id={self._account_id!r}, signer={s[:6]}…{s[-4:]})"
        )


class EphemeralKeyProvider(_EphemeralBase):
    __slots__ = ("_signer_private_key",)

    def __init__(self, account_id: str, signer_private_key: str) -> None:
        super().__init__(account_id)
        self._signer_private_key = signer_private_key

    def private_key(self, account_id: str) -> str:
        self._check(account_id)
        return self._signer_private_key

    def main_private_key(self, account_id: str) -> None:
        self._check(account_id)
        return None

    def __repr__(self) -> str:
        return f"EphemeralKeyProvider(account_id={self._account_id!r}, key='<redacted>')"


class SignedReadClient(Protocol):
    async def agent(self, account_id: str) -> AgentDTO: ...
    async def builder(self, account_id: str) -> list[BuilderDTO]: ...
    async def balance(self, account_id: str) -> list[BalanceDTO]: ...
    async def position_risk(self, account_id: str) -> list[PositionDTO]: ...
    async def open_orders(self, account_id: str, symbol: str | None = None) -> list[OrderDTO]: ...
    async def get_position_mode(self, account_id: str) -> bool: ...


class OnboardingClientFactory(Protocol):
    def __call__(
        self, identities: EphemeralIdentityProvider, keys: EphemeralKeyProvider
    ) -> SignedReadClient | Awaitable[SignedReadClient]: ...


class OnboardingStore(Protocol):
    async def find_identity_conflict(self, uid: int, user_address: str) -> str | None: ...
    async def commit_onboarding(self, payload: OnboardingCommit) -> None: ...
    async def get_reauthorize_context(self, uid: int) -> ReauthorizeContext | None: ...
    async def account_version(self, account_id: str) -> str | None: ...
    async def commit_reauthorization(
        self, *, account_id: str, telegram_user_id: int, validation: AgentValidation, **kw: object
    ) -> None: ...
    async def get_builder_attempt(self, uid: int) -> BuilderOnboardingAttempt | None: ...
    async def get_builder_attempt_by_pending_id(
        self, pid: str
    ) -> BuilderOnboardingAttempt | None: ...
    async def save_builder_attempt(self, attempt: BuilderOnboardingAttempt) -> None: ...
    async def update_builder_attempt_state(
        self, pid: str, state: str, *, last_error_code: str | None = None
    ) -> bool: ...
    async def delete_builder_attempt(self, uid: int) -> bool: ...
    async def delete_builder_attempt_by_pending_id(self, pid: str) -> bool: ...
    async def cleanup_expired_prepared_attempts(self, now_ms: int) -> int: ...


ActivationCallback = Callable[[str], Awaitable[None] | None]
