"""Single source of truth for official Aster TESTNET and MAINNET endpoints and chain ids."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit

TESTNET_REST_HOST, TESTNET_WS_HOST = "fapi.asterdex-testnet.com", "fstream.asterdex-testnet.com"
MAINNET_REST_HOST, MAINNET_WS_HOST = "fapi.asterdex.com", "fstream.asterdex.com"
TRADING_CHAIN_ID_TESTNET, TRADING_CHAIN_ID_MAINNET, REGISTRATION_CHAIN_ID = 714, 1666, 56

_PROFILES = {
    "TESTNET": (TESTNET_REST_HOST, TESTNET_WS_HOST, TRADING_CHAIN_ID_TESTNET),
    "MAINNET": (MAINNET_REST_HOST, MAINNET_WS_HOST, TRADING_CHAIN_ID_MAINNET),
}
_REST_TO_NAME = {rest: name for name, (rest, _, _) in _PROFILES.items()}
_WS_HOSTS = frozenset(ws for _, ws, _ in _PROFILES.values())
_BAN = "dev overrides and lookalike hosts are banned"


def _host(value: str) -> str:
    return (urlsplit(value).hostname or "").lower().rstrip(".")


@dataclass(frozen=True, slots=True)
class AsterNetworkProfile:
    """Immutable Aster network identity: official hosts plus trading/registration chain ids."""

    name: str
    rest_base_url: str
    ws_user_base: str
    trading_chain_id: int
    registration_chain_id: int = REGISTRATION_CHAIN_ID

    def __post_init__(self) -> None:
        name = self.name.upper()
        if name not in _PROFILES:
            raise ValueError(f"unknown Aster network {self.name!r}; want TESTNET or MAINNET")
        object.__setattr__(self, "name", name)
        rest_host, ws_host = _host(self.rest_base_url), _host(self.ws_user_base)
        if urlsplit(self.rest_base_url).scheme.lower() != "https" or rest_host not in _REST_TO_NAME:
            raise ValueError(f"refusing unofficial Aster REST base {self.rest_base_url!r}: {_BAN}")
        if urlsplit(self.ws_user_base).scheme.lower() != "wss" or ws_host not in _WS_HOSTS:
            raise ValueError(f"refusing unofficial Aster WS base {self.ws_user_base!r}: {_BAN}")
        if self.registration_chain_id != REGISTRATION_CHAIN_ID:
            msg = f"refusing registration chain {self.registration_chain_id}: must be 56"
            raise ValueError(msg)
        exp_rest, exp_ws, exp_chain = _PROFILES[name]
        if rest_host != exp_rest or ws_host != exp_ws:
            raise ValueError(f"refusing mixed {name} profile: hosts must be {exp_rest}/{exp_ws}")
        if self.trading_chain_id != exp_chain:
            raise ValueError(f"refusing mixed {name} profile: trading chain must be {exp_chain}")

    @property
    def is_testnet(self) -> bool:
        return self.name == "TESTNET"

    @property
    def is_mainnet(self) -> bool:
        return self.name == "MAINNET"

    @property
    def aster_chain(self) -> Literal["Mainnet", "Testnet"]:
        return "Mainnet" if self.is_mainnet else "Testnet"

    def require_mainnet(self) -> AsterNetworkProfile:
        if not self.is_mainnet:
            raise ValueError(f"mainnet-only operation on {self.name} profile")
        return self

    def require_testnet(self) -> AsterNetworkProfile:
        if not self.is_testnet:
            raise ValueError(f"testnet-only operation on {self.name} profile")
        return self

    @classmethod
    def testnet(cls) -> AsterNetworkProfile:
        return cls("TESTNET", f"https://{TESTNET_REST_HOST}", f"wss://{TESTNET_WS_HOST}/ws", 714)

    @classmethod
    def mainnet(cls) -> AsterNetworkProfile:
        return cls("MAINNET", f"https://{MAINNET_REST_HOST}", f"wss://{MAINNET_WS_HOST}/ws", 1666)

    @classmethod
    def resolve(
        cls,
        rest_base_url: str,
        ws_user_base: str,
        trading_chain_id: int,
        registration_chain_id: int = 56,
    ) -> AsterNetworkProfile:
        if (name := _REST_TO_NAME.get(_host(rest_base_url))) is None:
            raise ValueError(f"refusing unofficial Aster REST base {rest_base_url!r}: {_BAN}")
        return cls(name, rest_base_url, ws_user_base, trading_chain_id, registration_chain_id)


def is_official_combination(base_url: str, trading_chain_id: int) -> bool:
    name = _REST_TO_NAME.get(_host(base_url))
    return name is not None and _PROFILES[name][2] == trading_chain_id
