"""EIP-712 signing for Aster V3 trading (Message) and registration (ApproveAgent/ApproveBuilder)."""

from __future__ import annotations

import time
from collections.abc import Sequence
from typing import Any
from urllib.parse import urlencode

from eth_account import Account
from eth_account.messages import encode_typed_data

from copytradeaster.aster import network_profile as _np

TRADING_CHAIN_ID_MAINNET = _np.TRADING_CHAIN_ID_MAINNET
TRADING_CHAIN_ID_TESTNET = _np.TRADING_CHAIN_ID_TESTNET

EIP712_DOMAIN_BASE = {
    "name": "AsterSignTransaction",
    "version": "1",
    "verifyingContract": "0x0000000000000000000000000000000000000000",
}
_DOMAIN_TYPES = [
    {"name": n, "type": t}
    for n, t in (
        ("name", "string"),
        ("version", "string"),
        ("chainId", "uint256"),
        ("verifyingContract", "address"),
    )
]


def next_nonce() -> int:
    """In-memory monotonic microsecond nonce fallback for scripts/tests."""
    c = getattr(next_nonce, "_counter", 0) + 1
    next_nonce._counter = c
    res = max(int(time.time()) * 1_000_000 + c - 1, getattr(next_nonce, "_last", 0) + 1)
    next_nonce._last = res
    return res


def build_query_string(params: Sequence[tuple[str, str]]) -> str:
    return urlencode(list(params))


def sign_trading(qs: str, private_key_hex: str, chain_id: int) -> str:
    """Sign a trading query string with the signer key; returns hex without 0x."""
    typed = encode_typed_data(
        domain_data={**EIP712_DOMAIN_BASE, "chainId": chain_id},
        message_types={"Message": [{"name": "msg", "type": "string"}]},
        message_data={"msg": qs},
    )
    return Account.sign_message(typed, private_key_hex).signature.hex()


def prepare_signed_request(
    params: dict[str, str], identity: Any, private_key_hex: str, nonce: int
) -> tuple[str, str]:
    pairs = [(str(k), str(v)) for k, v in params.items()]
    pairs += [("user", identity.user), ("signer", identity.signer), ("nonce", str(nonce))]
    qs = build_query_string(pairs)
    return qs, f"{qs}&signature={sign_trading(qs, private_key_hex, identity.chain_id)}"


def _eip_type(v: Any) -> str:
    return "bool" if isinstance(v, bool) else ("uint256" if isinstance(v, int) else "string")


def _cap_and_fields(params: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, str]]]:
    cap = {k[0].upper() + k[1:]: v for k, v in params.items()}
    return cap, [{"name": n, "type": _eip_type(v)} for n, v in cap.items()]


def stringify_param_value(value: Any) -> str:
    return ("true" if value else "false") if isinstance(value, bool) else str(value)


def registration_typed_data(params: dict[str, Any], primary_type: str, chain_id: int = 56):
    cap, fields = _cap_and_fields(params)
    dom = {**EIP712_DOMAIN_BASE, "chainId": chain_id}
    return encode_typed_data(
        domain_data=dom, message_types={primary_type: fields}, message_data=dict(cap)
    )


def recover_registration(
    params: dict[str, Any], signature_hex: str, primary_type: str, chain_id: int = 56
) -> str:
    sig = signature_hex if signature_hex.startswith("0x") else f"0x{signature_hex}"
    td = registration_typed_data(params, primary_type, chain_id)
    return Account.recover_message(td, signature=sig)


def eip712_json_payload(
    params: dict[str, Any], primary_type: str, chain_id: int = 56
) -> dict[str, Any]:
    cap, fields = _cap_and_fields(params)
    dom = {**EIP712_DOMAIN_BASE, "chainId": chain_id}
    types = {"EIP712Domain": _DOMAIN_TYPES, primary_type: fields}
    return {"types": types, "primaryType": primary_type, "domain": dom, "message": cap}


def sign_registration(
    params: dict[str, Any], main_private_key_hex: str, primary_type: str, chain_id: int = 56
) -> tuple[dict[str, str], str]:
    """Sign registration params with main wallet; HTTP query retains camelCase field order."""
    # Aster V3 requires capitalized keys in EIP-712 typed data but camelCase keys on the HTTP wire.
    typed = registration_typed_data(params, primary_type, chain_id)
    sig = Account.sign_message(typed, main_private_key_hex).signature.hex()
    out = {str(k): stringify_param_value(v) for k, v in params.items()}
    out["signature"], out["signatureChainId"] = sig, str(chain_id)
    return out, build_query_string(list(out.items()))
