from __future__ import annotations

import logging
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import pytest

from copytradeaster.aster.trading_api import AsterError
from copytradeaster.onboarding.direct import (
    EPHEMERAL_ACCOUNT_ID,
    DirectOnboardingService,
    validate_agent_permissions,
)
from copytradeaster.onboarding.errors import OnboardingError
from copytradeaster.onboarding.errors import OnboardingErrorCode as Code
from copytradeaster.onboarding.models import (
    DirectOnboardingConfig,
    DirectOnboardingRequest,
    OnboardingCommit,
)
from copytradeaster.onboarding.providers import EphemeralIdentityProvider, EphemeralKeyProvider
from tests.support.factories import (
    TEST_KEY,
    TEST_NOW_MS,
    TEST_SIGNER_ADDR,
    TEST_USER_ADDR,
    make_agent_dto,
    make_position,
)
from tests.support.fakes import FakeBuilderClient
from tests.unit.onboarding.conftest import BASE


def _req(**changes: Any) -> DirectOnboardingRequest:
    base: dict[str, Any] = {
        "telegram_user_id": 101,
        "user_address": TEST_USER_ADDR,
        "declared_signer_address": TEST_SIGNER_ADDR,
        "signer_private_key": TEST_KEY,
    }
    return DirectOnboardingRequest(**{**base, **changes})


def _cfg(**changes: Any) -> DirectOnboardingConfig:
    return DirectOnboardingConfig(base_url=BASE, expected_egress_ips=("203.0.113.7",), **changes)


class _DirectClient(FakeBuilderClient):
    def __init__(self) -> None:
        super().__init__(require_ephemeral_prefix=False)
        self.bound: tuple[EphemeralIdentityProvider, EphemeralKeyProvider] | None = None

    def bind(self, ids: EphemeralIdentityProvider, keys: EphemeralKeyProvider) -> None:
        assert ids.identity(EPHEMERAL_ACCOUNT_ID).signer == TEST_SIGNER_ADDR
        assert keys.private_key(EPHEMERAL_ACCOUNT_ID) == TEST_KEY
        self.bound = (ids, keys)

    def _read(self, aid: str, val: Any) -> Any:
        assert aid == EPHEMERAL_ACCOUNT_ID
        return super()._read(aid, val)

    async def balance(self, aid: str) -> list[Any]:
        assert aid == EPHEMERAL_ACCOUNT_ID
        return await super().balance(aid)

    async def position_risk(self, aid: str) -> list[Any]:
        assert aid == EPHEMERAL_ACCOUNT_ID
        return await super().position_risk(aid)

    async def open_orders(self, aid: str) -> list[Any]:
        assert aid == EPHEMERAL_ACCOUNT_ID
        return await super().open_orders(aid)

    async def get_position_mode(self, aid: str) -> bool:
        assert aid == EPHEMERAL_ACCOUNT_ID
        return await super().get_position_mode(aid)


class _DirectStore:
    def __init__(self, conflict: str | None = None, account_id: str | None = None) -> None:
        self.conflict, self.account_id = conflict, account_id
        self.payload: OnboardingCommit | None = None
        self.calls: list[str] = []

    async def find_identity_conflict(self, _uid: int, _addr: str) -> str | None:
        self.calls.append("conflict")
        return self.conflict

    async def commit_onboarding(self, payload: OnboardingCommit) -> None:
        self.calls.append("commit")
        self.payload = payload
        if self.account_id is not None and self.account_id != payload.account_id:
            raise AssertionError("store must receive the stable account id")


@pytest.fixture
def service_factory():
    def make(
        *,
        store: _DirectStore | None = None,
        config: DirectOnboardingConfig | None = None,
        activation: Callable[[str], object] | None = None,
    ) -> tuple[DirectOnboardingService, _DirectStore, _DirectClient]:
        store, client = store or _DirectStore(), _DirectClient()

        def factory(ids: EphemeralIdentityProvider, keys: EphemeralKeyProvider):
            client.bind(ids, keys)
            return client

        svc = DirectOnboardingService(
            factory, store, config or _cfg(), activation=activation, clock_ms=lambda: TEST_NOW_MS
        )
        return svc, store, client

    return make


def test_public_agent_validator_matches_onboarding_policy_without_bundle_reads():
    cfg = _cfg()
    snap = validate_agent_permissions(
        make_agent_dto(), TEST_SIGNER_ADDR, cfg, checked_at_ms=TEST_NOW_MS
    )
    assert (
        snap.signer_address,
        snap.can_read,
        snap.can_perp_trade,
        snap.can_withdraw,
        snap.checked_at_ms,
    ) == (
        TEST_SIGNER_ADDR,
        True,
        True,
        False,
        TEST_NOW_MS,
    )
    with pytest.raises(OnboardingError) as exc:
        validate_agent_permissions(
            make_agent_dto(canWithdraw=True), TEST_SIGNER_ADDR, cfg, checked_at_ms=TEST_NOW_MS
        )
    assert exc.value.code is Code.AGENT_WITHDRAW_PERMISSION


async def test_valid_preflight_commit_and_activation_are_ordered(service_factory):
    events: list[str] = []

    async def activate(aid: str) -> None:
        events.append(f"activate:{aid}")

    service, store, _ = service_factory(activation=activate)
    res = await service.onboard(_req())
    assert (res.account_id, res.paused, res.position_mode, res.position_count) == (
        "tg-101",
        True,
        "ONE_WAY",
        0,
    )
    assert res.available_usdt == Decimal("1000") and res.masked_signer_address != TEST_KEY
    assert store.calls == ["conflict", "commit"] and events == ["activate:tg-101"]
    assert store.payload is not None and store.payload.allow_new_entries is False
    assert store.payload.signer_private_key == TEST_KEY


@pytest.mark.parametrize(
    ("field", "value", "expected"),
    [
        ("canRead", False, Code.AGENT_READ_PERMISSION),
        ("canRead", None, Code.AGENT_READ_PERMISSION),
        ("canPerpTrade", False, Code.AGENT_PERP_PERMISSION),
        ("canPerpTrade", None, Code.AGENT_PERP_PERMISSION),
        ("canWithdraw", True, Code.AGENT_WITHDRAW_PERMISSION),
        ("canWithdraw", None, Code.AGENT_WITHDRAW_PERMISSION),
        ("expired", TEST_NOW_MS + 1_000, Code.AGENT_EXPIRED),
        ("ipWhitelist", "198.51.100.0/24", Code.AGENT_IP_WHITELIST),
        ("ipWhitelist", "not-an-ip-network", Code.AGENT_IP_WHITELIST),
        ("agentAddress", "0x" + "11" * 20, Code.AGENT_SIGNER_MISMATCH),
        ("agentAddress", None, Code.AGENT_INVALID),
        ("agentAddress", "not-an-address", Code.AGENT_INVALID),
    ],
)
async def test_agent_policy_is_fail_closed(service_factory, field, value, expected):
    service, store, client = service_factory()
    client.agent_record = make_agent_dto(**{field: value})
    with pytest.raises(OnboardingError) as exc:
        await service.preflight(_req())
    assert exc.value.code is expected and store.payload is None


async def test_nonflat_or_open_orders_never_reach_store(service_factory):
    service, store, client = service_factory()
    client.positions = [make_position(qty="0.01")]
    with pytest.raises(OnboardingError) as exc:
        await service.preflight(_req())
    assert exc.value.code is Code.ACCOUNT_NOT_FLAT

    client.positions, client.open_orders_result = [make_position()], [object()]
    with pytest.raises(OnboardingError) as exc:
        await service.preflight(_req())
    assert exc.value.code is Code.OPEN_ORDERS_PRESENT and store.payload is None


async def test_position_mode_policy_is_checked(service_factory):
    service, store, client = service_factory(config=_cfg(expected_position_mode="HEDGE"))
    with pytest.raises(OnboardingError) as exc:
        await service.preflight(_req())
    assert exc.value.code is Code.POSITION_MODE_MISMATCH and store.payload is None
    client.dual_side_position = True
    assert (await service.preflight(_req())).position_mode == "HEDGE"


async def test_ip_whitelist_accepts_list_and_cidr_coverage(service_factory):
    cfg = DirectOnboardingConfig(base_url=BASE, expected_egress_ips=("203.0.113.7", "2001:db8::7"))
    service, _, client = service_factory(config=cfg)
    client.agent_record = make_agent_dto(ipWhitelist=["203.0.113.0/24", "2001:db8::/64"])
    assert (
        await service.preflight(_req())
    ).validation.ip_whitelist == "203.0.113.0/24 2001:db8::/64"


async def test_whitelist_override_is_allowed_only_on_exact_testnet(service_factory):
    service, _, client = service_factory(
        config=DirectOnboardingConfig(base_url=BASE, require_agent_ip_whitelist=False)
    )
    client.agent_record = make_agent_dto(ipWhitelist=None)
    assert (await service.preflight(_req())).validation.ip_whitelist == ""


@pytest.mark.parametrize(
    "cfg",
    [
        pytest.param(
            DirectOnboardingConfig(
                base_url="https://fapi.asterdex.com", require_agent_ip_whitelist=False
            ),
            id="override_mainnet",
        ),
        pytest.param(
            DirectOnboardingConfig(
                base_url="https://fapi.asterdex-testnet.com.evil.example",
                require_agent_ip_whitelist=False,
            ),
            id="override_lookalike",
        ),
        pytest.param(
            DirectOnboardingConfig(
                base_url="http://fapi.asterdex-testnet.com", require_agent_ip_whitelist=False
            ),
            id="override_http",
        ),
        pytest.param(
            DirectOnboardingConfig(
                base_url=BASE, trading_chain_id=1666, require_agent_ip_whitelist=False
            ),
            id="chain_override",
        ),
        pytest.param(
            DirectOnboardingConfig(base_url="https://fapi.asterdex.com"), id="hard_mainnet"
        ),
        pytest.param(
            DirectOnboardingConfig(base_url="https://fapi.asterdex-testnet.com.evil.example"),
            id="hard_lookalike",
        ),
    ],
)
async def test_testnet_guards_reject_non_testnet(service_factory, cfg):
    service, store, _ = service_factory(config=cfg)
    with pytest.raises(OnboardingError) as exc:
        await service.onboard(_req())
    assert exc.value.code is Code.TESTNET_REQUIRED and store.calls == []


def test_direct_config_and_request_reject_disallowed_kwargs():
    with pytest.raises(TypeError):
        DirectOnboardingConfig(**{"testnet_only": False})
    with pytest.raises(TypeError):
        DirectOnboardingRequest(
            **{
                "telegram_user_id": 101,
                "user_address": TEST_USER_ADDR,
                "declared_signer_address": TEST_SIGNER_ADDR,
                "signer_private_key": TEST_KEY,
                "label": "follower",
            }
        )


async def test_bool_telegram_id_is_rejected(service_factory):
    service, store, _ = service_factory()
    with pytest.raises(OnboardingError) as exc:
        await service.onboard(_req(telegram_user_id=True))
    assert exc.value.code is Code.INVALID_INPUT and store.calls == []


async def test_multi_user_ids_produce_distinct_stable_account_ids(service_factory):
    service, store, _ = service_factory()
    first = await service.onboard(_req(telegram_user_id=101))
    second = await service.onboard(_req(telegram_user_id=202))
    assert (first.account_id, second.account_id) == ("tg-101", "tg-202")
    assert store.payload is not None and (store.payload.account_id, store.payload.label) == (
        "tg-202",
        "tg-202",
    )


async def test_activation_failure_happens_after_paused_commit(service_factory):
    async def fail(_aid: str) -> None:
        raise RuntimeError("registry unavailable")

    service, store, _ = service_factory(activation=fail)
    with pytest.raises(OnboardingError) as exc:
        await service.onboard(_req())
    assert exc.value.code is Code.ACTIVATION_FAILED and store.payload is not None
    assert store.payload.account_id == "tg-101" and store.payload.allow_new_entries is False


async def test_local_invalid_key_and_signer_do_not_construct_client(service_factory):
    service, store, client = service_factory()
    with pytest.raises(OnboardingError) as exc:
        await service.onboard(_req(signer_private_key="0x" + "55" * 32))
    assert exc.value.code is Code.INVALID_INPUT and store.calls == [] and client.bound is None


async def test_duplicate_owner_is_rejected_before_remote_preflight(service_factory):
    service, store, client = service_factory(store=_DirectStore(conflict="owner"))
    with pytest.raises(OnboardingError) as exc:
        await service.onboard(_req())
    assert (
        exc.value.code is Code.OWNER_CONFLICT
        and store.calls == ["conflict"]
        and client.bound is None
    )


@pytest.mark.parametrize(
    ("code", "expected"), [(-2015, Code.AGENT_NOT_FOUND), (-1000, Code.SIGNED_READ_FAILED)]
)
async def test_agent_aster_errors_are_normalized_without_raw_messages(
    service_factory, code, expected
):
    service, store, client = service_factory()
    client.agent_record = AsterError(code, f"secret-like {TEST_KEY}")
    with pytest.raises(OnboardingError) as exc:
        await service.preflight(_req())
    assert exc.value.code is expected and TEST_KEY not in str(exc.value) and store.payload is None


@pytest.mark.parametrize(
    ("method", "err"),
    [
        pytest.param("agent", RuntimeError("transport"), id="agent_runtime"),
        pytest.param("balance", AsterError(-1006, "transport"), id="balance_aster"),
        pytest.param("balance", RuntimeError("transport"), id="balance_runtime"),
    ],
)
async def test_agent_and_bundle_transport_errors_are_fail_closed(service_factory, method, err):
    service, _, client = service_factory()

    async def fail(_aid: str):
        raise err

    setattr(client, method, fail)
    with pytest.raises(OnboardingError) as exc:
        await service.preflight(_req())
    assert exc.value.code is Code.SIGNED_READ_FAILED


async def test_client_factory_failure_is_normalized():
    def broken(_ids, _keys):
        raise RuntimeError(f"do not expose {TEST_KEY}")

    svc = DirectOnboardingService(broken, _DirectStore(), _cfg(), clock_ms=lambda: TEST_NOW_MS)
    with pytest.raises(OnboardingError) as exc:
        await svc.preflight(_req())
    assert exc.value.code is Code.SIGNED_READ_FAILED and TEST_KEY not in str(exc.value)


async def test_conflict_store_failure_and_unknown_marker_fail_closed(service_factory):
    class BrokenStore(_DirectStore):
        async def find_identity_conflict(self, _uid: int, _addr: str):
            raise RuntimeError("database unavailable")

    service, _, client = service_factory(store=BrokenStore())
    with pytest.raises(OnboardingError) as exc:
        await service.onboard(_req())
    assert exc.value.code is Code.COMMIT_FAILED and client.bound is None

    service, store, client = service_factory(store=_DirectStore(conflict="future-marker"))
    with pytest.raises(OnboardingError) as exc:
        await service.onboard(_req())
    assert exc.value.code is Code.USER_ADDRESS_CONFLICT and client.bound is None
    assert store.calls == ["conflict"]


@pytest.mark.parametrize(
    "overrides",
    [
        {"expiry_safety_margin_ms": -1},
        {"expected_position_mode": "INVALID"},
        {"master_user_address": "not-an-address"},
    ],
)
async def test_local_configuration_errors_are_typed(service_factory, overrides):
    service, store, _ = service_factory(config=_cfg(**overrides))
    with pytest.raises(OnboardingError) as exc:
        await service.preflight(_req())
    assert exc.value.code is Code.INVALID_CONFIG and store.calls == []


async def test_master_address_and_bad_request_shapes_are_rejected(service_factory):
    service, store, _ = service_factory(config=_cfg(master_user_address=TEST_USER_ADDR))
    with pytest.raises(OnboardingError) as exc:
        await service.preflight(_req())
    assert exc.value.code is Code.MASTER_ADDRESS

    with pytest.raises(OnboardingError) as exc:
        await service.preflight(object())
    assert exc.value.code is Code.INVALID_INPUT and store.calls == []


async def test_commit_failure_does_not_activate_or_log_secret(service_factory, caplog):
    class BrokenStore(_DirectStore):
        async def commit_onboarding(self, payload: OnboardingCommit) -> None:
            self.calls.append("commit")
            raise RuntimeError(f"do not expose {TEST_KEY}")

    events: list[str] = []
    service, _, _ = service_factory(store=BrokenStore(), activation=events.append)
    with caplog.at_level(logging.INFO), pytest.raises(OnboardingError) as exc:
        await service.onboard(_req())
    assert exc.value.code is Code.COMMIT_FAILED and events == []
    assert TEST_KEY not in str(exc.value) and TEST_KEY not in repr(_req())
    assert TEST_KEY not in caplog.text


def test_ephemeral_key_provider_repr_is_redacted():
    provider = EphemeralKeyProvider(EPHEMERAL_ACCOUNT_ID, TEST_KEY)
    assert TEST_KEY not in repr(provider)
    assert provider.private_key(EPHEMERAL_ACCOUNT_ID) == TEST_KEY
    assert provider.main_private_key(EPHEMERAL_ACCOUNT_ID) is None
