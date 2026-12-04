from __future__ import annotations

from typing import Any

from eth_account import Account
from eth_account.messages import encode_typed_data

from copytradeaster.onboarding.builder import BuilderOnboardingService
from copytradeaster.onboarding.models import BuilderOnboardingConfig, ReauthorizeContext
from tests.support.factories import (
    TEST_CONFIG_FEE,
    TEST_KEY,
    TEST_MAIN_KEY,
    TEST_NOW_MS,
    TEST_SIGNER_ADDR,
    make_builder_dto,
)
from tests.support.fakes import FakeBuilderClient, FakeBuilderStore, FakeHTTP, FakeLimiter

BASE = "https://fapi.asterdex-testnet.com"
BUILDER = "0x2576e9E40A9280721CC15c57BA2F2E1C1c536EF8"
USER_WALLET = Account.from_key(TEST_MAIN_KEY)
USER_ADDRESS = USER_WALLET.address
OTHER_WALLET = Account.from_key("0x" + "55" * 32)
ACCOUNT_ID = "tg-7"


class CountingBuilderStore(FakeBuilderStore):
    def __init__(
        self, conflict: str | None = None, *, forbid_commit_onboarding: bool = False, **kw: Any
    ) -> None:
        super().__init__(conflict, **kw)
        self.deleted = 0
        self._forbid_commit_onboarding = forbid_commit_onboarding

    async def commit_onboarding(self, payload: Any) -> None:
        if self._forbid_commit_onboarding:
            raise AssertionError("reauthorization must not rotate credentials")
        await super().commit_onboarding(payload)

    async def delete_builder_attempt(self, uid: int) -> bool:
        self.deleted += 1
        return await super().delete_builder_attempt(uid)


def make_builder_config(**changes: Any) -> BuilderOnboardingConfig:
    base: dict[str, Any] = {
        "base_url": BASE,
        "builder_address": BUILDER,
        "builder_name": "copytradeaster",
        "max_fee_rate": TEST_CONFIG_FEE,
        "agent_expiry_days": 30,
        "approval_ttl_s": 600,
        "expected_egress_ips": ("203.0.113.7",),
    }
    return BuilderOnboardingConfig(**{**base, **changes})


def sign_approve_agent(eip712: dict[str, Any], wallet: Account) -> str:
    typed = encode_typed_data(
        domain_data=eip712["domain"],
        message_types={"ApproveAgent": eip712["types"]["ApproveAgent"]},
        message_data=eip712["message"],
    )
    return Account.sign_message(typed, wallet.key).signature.hex()


def make_builder_service(
    *,
    config: BuilderOnboardingConfig | None = None,
    store: CountingBuilderStore | None = None,
    client: FakeBuilderClient | None = None,
    http: FakeHTTP | None = None,
    clock: dict[str, int] | None = None,
    activation: Any = None,
    signer_factory: Any = None,
    require_ephemeral_prefix: bool = True,
    with_runtime_client: bool = False,
) -> tuple[
    BuilderOnboardingService, CountingBuilderStore, FakeBuilderClient, FakeHTTP, dict[str, int]
]:
    store = store if store is not None else CountingBuilderStore()
    if client is None:
        client = FakeBuilderClient(require_ephemeral_prefix=require_ephemeral_prefix)
        client.builder_records = [
            make_builder_dto(userAddress=USER_ADDRESS, builderAddress=BUILDER)
        ]
    http = http if http is not None else FakeHTTP()
    clock = clock if clock is not None else {"ms": TEST_NOW_MS}
    kw: dict[str, Any] = {
        "config": config or make_builder_config(),
        "activation": activation,
        "clock_ms": lambda: clock["ms"],
        "signer_factory": signer_factory or (lambda: (TEST_SIGNER_ADDR, TEST_KEY)),
    }
    if with_runtime_client:
        kw["runtime_client_factory"] = lambda _aid: client
    svc = BuilderOnboardingService(http, FakeLimiter(), lambda _i, _k: client, store, **kw)
    return svc, store, client, http, clock


def make_reauth_ctx(*, signer: str = TEST_SIGNER_ADDR) -> ReauthorizeContext:
    return ReauthorizeContext(
        account_id=ACCOUNT_ID, user_address=USER_ADDRESS, signer_address=signer
    )
