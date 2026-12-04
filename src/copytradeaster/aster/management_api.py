"""Registration-context API: ApproveAgent and ApproveBuilder (chainId 56)."""

from __future__ import annotations

import httpx

from copytradeaster.aster import signing
from copytradeaster.aster.ports import IdentityProvider, KeyProvider, NonceSource
from copytradeaster.aster.rate_limits import RateLimits
from copytradeaster.aster.requests import UNKNOWN_ASTER_CODES
from copytradeaster.config import Settings
from copytradeaster.domain.coercion import MAX_BUILDER_FEE_RATE, validate_builder_fee_rate
from copytradeaster.logging_utils import get_logger

log = get_logger(__name__)
UNKNOWN_MUTATION_CODES = UNKNOWN_ASTER_CODES
MAX_ABSOLUTE_BUILDER_FEE_RATE = MAX_BUILDER_FEE_RATE


class ManagementError(Exception):
    """Error raised by registration endpoints, flagging unknown exchange outcomes."""

    def __init__(self, code: int | str, msg: str, *, outcome_unknown: bool = False) -> None:
        super().__init__(f"{code}: {msg}")
        self.code, self.msg, self.outcome_unknown = code, msg, bool(outcome_unknown)


def is_unknown_registration_outcome(exc: ManagementError) -> bool:
    """Return whether a user-signed registration mutation may have reached the exchange."""
    return exc.outcome_unknown or exc.code in UNKNOWN_MUTATION_CODES


def _validate_builder_fee_rate(raw: object) -> str:
    try:
        return format(validate_builder_fee_rate(raw, allow_zero=False), "f")
    except (TypeError, ValueError):
        raise ValueError("max_fee_rate must be a valid decimal in (0, 0.001]") from None


async def post_signed_registration(
    http: httpx.AsyncClient,
    base_url: str,
    limiter: RateLimits,
    path: str,
    params: dict,
    weight: int = 50,
) -> dict:
    """POST user-signed ApproveAgent/ApproveBuilder params preserving field order."""
    if "signature" not in params or "signatureChainId" not in params:
        raise ManagementError("no-signature", "registration params miss user signature")
    await limiter.acquire_request(weight)
    qs = signing.build_query_string(
        [(str(k), signing.stringify_param_value(v)) for k, v in params.items()]
    )
    try:
        resp = await http.post(f"{base_url.rstrip('/')}{path}?{qs}", content=b"")
    except httpx.TransportError as exc:
        msg = f"transport error: {type(exc).__name__}"
        raise ManagementError(-1006, msg, outcome_unknown=True) from exc
    try:
        body = resp.json()
    except ValueError as exc:
        unk = resp.status_code >= 500 or 200 <= resp.status_code < 300
        raise ManagementError(resp.status_code, resp.text[:200], outcome_unknown=unk) from exc
    is_d = isinstance(body, dict)
    if resp.status_code >= 400 or (is_d and isinstance(body.get("code"), int) and body["code"] < 0):
        code = int(body.get("code", 0) or 0) if is_d else 0
        # Aster uses "msg" for coded errors and "error" for plain-text registry rejections.
        msg = str(body.get("msg") or body.get("error") or "")[:160] if is_d else ""
        err = code or resp.status_code
        unk = resp.status_code >= 500 or err in UNKNOWN_MUTATION_CODES
        raise ManagementError(err, msg, outcome_unknown=unk)
    log.info("management user-signed request completed path=%s status=%s", path, resp.status_code)
    return body


class ManagementClient:
    """Main-wallet-signed client for Aster V3 ApproveAgent and ApproveBuilder."""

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
        self._http, self._base_url, self._cfg = http, base_url.rstrip("/"), cfg
        self._limiter, self._identities = limiter, identities
        self._keys, self._nonces = keys, nonces

    async def _post_registration(
        self, account_id: str, path: str, params: dict, weight: int = 50
    ) -> dict:
        if (main_key := self._keys.main_private_key(account_id)) is None:
            raise ManagementError("no-main-key", f"account {account_id} has no main private key")
        ident = self._identities.identity(account_id)
        out = {**params}
        out.setdefault("asterChain", self._cfg.network_profile.aster_chain)
        out["user"] = ident.user
        if "nonce" not in out:
            # Registration nonces belong to the main wallet address, not the trading signer.
            out["nonce"] = await self._nonces.next_nonce(ident.user)
        ptype = "ApproveBuilder" if path.endswith("approveBuilder") else "ApproveAgent"
        cid = self._cfg.registration_chain_id
        signed, _ = signing.sign_registration(out, main_key, primary_type=ptype, chain_id=cid)
        body = await post_signed_registration(
            self._http, self._base_url, self._limiter, path, signed, weight=weight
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
        signer = self._identities.identity(account_id).signer
        p: dict = {"agentName": agent_name, "agentAddress": signer, "ipWhitelist": ip_whitelist}
        p |= {"expired": expired_ms, "canSpotTrade": can_spot_trade}
        p |= {"canPerpTrade": can_perp_trade, "canWithdraw": can_withdraw}
        if with_builder and self._cfg.builder_address:
            p["builder"] = self._cfg.builder_address
            p["maxFeeRate"], p["builderName"] = self._cfg.max_fee_rate, self._cfg.builder_name
        return await self._post_registration(account_id, "/fapi/v3/approveAgent", p, 50)

    async def approve_builder(self, account_id: str, max_fee_rate: str | None = None) -> dict:
        raw = self._cfg.max_fee_rate if max_fee_rate is None else max_fee_rate
        rate = _validate_builder_fee_rate(raw)
        addr = (self._cfg.builder_address or "").strip()
        name = (self._cfg.builder_name or "").strip()
        if not name:
            raise ValueError("builder_name must be non-empty for approve_builder")
        # Aster V3 ApproveBuilder order: builder, maxFeeRate, builderName (+ asterChain/user/nonce).
        p: dict = {"builder": addr} if addr else {}
        p["maxFeeRate"], p["builderName"] = rate, name
        return await self._post_registration(account_id, "/fapi/v3/approveBuilder", p, 50)
