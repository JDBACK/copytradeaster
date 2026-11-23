"""Registration-context API: ApproveAgent / ApproveBuilder (chainId 56).

Signatures are produced by the account's MAIN wallet (KeyProvider.main_private_key);
business params + asterChain + user + nonce are signed with dynamically
inferred field types per the official aster-code-demo.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation

import httpx

from copytradeaster.aster.ports import IdentityProvider, KeyProvider, NonceSource
from copytradeaster.aster.rate_limits import RateLimits
from copytradeaster.aster.signing import (
    build_query_string,
    sign_registration,
    stringify_param_value,
)
from copytradeaster.config import Settings
from copytradeaster.logging_utils import get_logger

log = get_logger(__name__)

UNKNOWN_MUTATION_CODES = frozenset({-1000, -1006, -1007})
MAX_ABSOLUTE_BUILDER_FEE_RATE = Decimal("0.001")


def _validate_builder_fee_rate(raw: object) -> str:
    """Enforce finite 0 < rate <= 0.001 fail-closed before EIP-712 signing."""
    if isinstance(raw, (bool, float)) or raw is None:
        raise ValueError("max_fee_rate must be a valid decimal in (0, 0.001]")
    try:
        rate = raw if isinstance(raw, Decimal) else Decimal(str(raw).strip())
    except (InvalidOperation, ValueError, TypeError, AttributeError):
        raise ValueError("max_fee_rate must be a valid decimal in (0, 0.001]") from None
    if not rate.is_finite() or not Decimal(0) < rate <= MAX_ABSOLUTE_BUILDER_FEE_RATE:
        raise ValueError("max_fee_rate must be finite and in (0, 0.001]")
    return format(rate, "f")


async def post_signed_registration(
    http: httpx.AsyncClient,
    base_url: str,
    limiter: RateLimits,
    path: str,
    params: dict,
    weight: int = 50,
) -> dict:
    """Submit a registration request whose signature came from the user's wallet.

    The Builder flow never holds the user's main private key: the frontend
    wallet signs the EIP-712 payload and this helper only carries the prepared
    params plus ``signature``/``signatureChainId`` to the exchange.  Params
    order is preserved because the demo reference keeps business fields first
    and appends ``asterChain``, ``user``, ``nonce``, ``signature``,
    ``signatureChainId``.
    """
    if "signature" not in params or "signatureChainId" not in params:
        raise ManagementError("no-signature", "registration params miss user signature")
    await limiter.acquire_request(weight)
    # Booleans must serialize exactly like the official demo (URLSearchParams):
    # str(True) would produce "True", which the exchange does not parse as the
    # signed business value.
    qs = build_query_string(
        [(str(k), stringify_param_value(v)) for k, v in params.items()],
    )
    url = f"{base_url.rstrip('/')}{path}?{qs}"
    try:
        resp = await http.post(url, content=b"")
    except httpx.TransportError as exc:
        raise ManagementError(
            -1006,
            f"transport error: {type(exc).__name__}",
            outcome_unknown=True,
        ) from exc
    try:
        body = resp.json()
    except ValueError as exc:
        raise ManagementError(
            resp.status_code,
            resp.text[:200],
            outcome_unknown=resp.status_code >= 500 or 200 <= resp.status_code < 300,
        ) from exc
    if resp.status_code >= 400 or (
        isinstance(body, dict) and isinstance(body.get("code"), int) and body["code"] < 0
    ):
        code = int(body.get("code", 0) or 0) if isinstance(body, dict) else 0
        # Exchange uses "msg" for code-prefixed errors and "error" for plain
        # text rejections (for example the builder-registry check).
        message = ""
        if isinstance(body, dict):
            message = str(body.get("msg") or body.get("error") or "")[:160]
        error_code = code or resp.status_code
        raise ManagementError(
            error_code,
            message,
            outcome_unknown=resp.status_code >= 500 or error_code in UNKNOWN_MUTATION_CODES,
        )
    # Registration responses may contain exchange payloads and addresses;
    # only retain the action/status trace in application logs.
    log.info(
        "management user-signed request completed path=%s status=%s",
        path,
        resp.status_code,
    )
    return body


class ManagementError(Exception):
    def __init__(
        self,
        code: int | str,
        msg: str,
        *,
        outcome_unknown: bool = False,
    ) -> None:
        super().__init__(f"{code}: {msg}")
        self.code = code
        self.msg = msg
        self.outcome_unknown = bool(outcome_unknown)


def is_unknown_registration_outcome(exc: ManagementError) -> bool:
    """Return whether a user-signed mutation may have reached the exchange."""
    return exc.outcome_unknown or exc.code in UNKNOWN_MUTATION_CODES


class ManagementClient:
    def __init__(
        self,
        http: httpx.AsyncClient,
        base_url: str,
        limiter: RateLimits,
        identities: IdentityProvider,
        keys: KeyProvider,
        nonces: NonceSource,
        cfg: Settings,
    ) -> None:
        self._http = http
        self._base_url = base_url.rstrip("/")
        self._limiter = limiter
        self._identities = identities
        self._keys = keys
        self._nonces = nonces
        self._cfg = cfg

    async def _post_registration(
        self, account_id: str, path: str, params: dict, weight: int = 50
    ) -> dict:
        main_key = self._keys.main_private_key(account_id)
        if main_key is None:
            raise ManagementError("no-main-key", f"account {account_id} has no main private key")
        identity = self._identities.identity(account_id)
        outbound = dict(params)
        outbound.setdefault("asterChain", self._cfg.network_profile.aster_chain)
        outbound["user"] = identity.user
        if "nonce" not in outbound:
            # Registration signatures belong to the MAIN wallet, not the trading signer.
            outbound["nonce"] = await self._nonces.next_nonce(identity.user)
        primary_type = "ApproveBuilder" if path.endswith("approveBuilder") else "ApproveAgent"
        signed, _ = sign_registration(
            outbound, main_key, primary_type=primary_type, chain_id=self._cfg.registration_chain_id
        )
        body = await post_signed_registration(
            self._http,
            self._base_url,
            self._limiter,
            path,
            signed,
            weight=weight,
        )
        log.info("management request completed path=%s account_id=%s", path, account_id)
        return body

    async def approve_agent(
        self,
        account_id: str,
        *,
        agent_name: str,
        expired_ms: int,
        can_perp_trade: bool = True,
        can_spot_trade: bool = False,
        can_withdraw: bool = False,
        ip_whitelist: str = "",
        with_builder: bool = True,
    ) -> dict:
        identity = self._identities.identity(account_id)
        params: dict = {
            "agentName": agent_name,
            "agentAddress": identity.signer,
            "ipWhitelist": ip_whitelist,
            "expired": expired_ms,
            "canSpotTrade": can_spot_trade,
            "canPerpTrade": can_perp_trade,
            "canWithdraw": can_withdraw,
        }
        if with_builder and self._cfg.builder_address:
            params["builder"] = self._cfg.builder_address
            params["maxFeeRate"] = self._cfg.max_fee_rate
            params["builderName"] = self._cfg.builder_name
        return await self._post_registration(account_id, "/fapi/v3/approveAgent", params, weight=50)

    async def approve_builder(self, account_id: str, max_fee_rate: str | None = None) -> dict:
        rate = _validate_builder_fee_rate(
            self._cfg.max_fee_rate if max_fee_rate is None else max_fee_rate
        )
        builder_address = (self._cfg.builder_address or "").strip()
        builder_name = (self._cfg.builder_name or "").strip()
        if not builder_name:
            raise ValueError("builder_name must be non-empty for approve_builder")
        # Official Aster V3 ApproveBuilder EIP-712 field order:
        # builder, maxFeeRate, builderName (+ asterChain, user, nonce in _post_registration).
        params: dict = {}
        if builder_address:
            params["builder"] = builder_address
        params["maxFeeRate"] = rate
        params["builderName"] = builder_name
        return await self._post_registration(
            account_id, "/fapi/v3/approveBuilder", params, weight=50
        )
