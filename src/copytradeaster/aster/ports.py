"""Protocols for Aster adapter dependencies (identities, keys, nonces)."""

from __future__ import annotations

from typing import Protocol

from copytradeaster.domain.models import TradingIdentity


class IdentityProvider(Protocol):
    def identity(self, account_id: str) -> TradingIdentity: ...


class KeyProvider(Protocol):
    def private_key(self, account_id: str) -> str: ...
    def main_private_key(self, account_id: str) -> str | None: ...


class NonceSource(Protocol):
    async def next_nonce(self, signer: str) -> int:
        """Persist/commit nonce before returning (persist-before-send contract)."""
