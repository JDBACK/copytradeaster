"""Regression tests for SEC-04, SEC-11, and S1 config guards."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from copytradeaster.config import MAINNET_MAX_INIT_DATA_TTL_S
from tests.conftest import make_settings

_MAINNET = {
    "rest_base_url": "https://fapi.asterdex.com",
    "ws_user_base": "wss://fstream.asterdex.com/ws",
    "trading_chain_id": 1666,
    "allow_mainnet": True,
}


class TestSec04MiniAppDevUnsignedGuard:
    def test_allowed_only_on_testnet_loopback_without_public_url(self):
        cfg = make_settings(
            miniapp_dev_unsigned=True,
            miniapp_dev_user_id=101,
            miniapp_bind_host="127.0.0.1",
            miniapp_public_url="",
        )
        assert cfg.miniapp_dev_unsigned is True

    @pytest.mark.parametrize(
        "overrides",
        [
            {"miniapp_dev_unsigned": True, "miniapp_dev_user_id": None},
            {**_MAINNET, "miniapp_dev_unsigned": True, "miniapp_dev_user_id": 101},
            {"miniapp_dev_unsigned": True, "miniapp_dev_user_id": 101, "allow_mainnet": True},
            {
                "miniapp_dev_unsigned": True,
                "miniapp_dev_user_id": 101,
                "miniapp_public_url": "https://example.trycloudflare.com",
            },
            {
                "miniapp_dev_unsigned": True,
                "miniapp_dev_user_id": 101,
                "miniapp_bind_host": "0.0.0.0",
            },
        ],
    )
    def test_rejected_fail_closed_for_unsafe_combinations(self, overrides):
        with pytest.raises(ValidationError, match="CT_MINIAPP_DEV_UNSIGNED"):
            make_settings(**overrides)


class TestSec11MainnetInitDataTtl:
    def test_mainnet_clamps_unset_default_to_3600(self):
        assert (
            make_settings(**_MAINNET).miniapp_init_data_ttl_s == MAINNET_MAX_INIT_DATA_TTL_S == 3600
        )

    def test_mainnet_accepts_explicit_ttl_up_to_3600(self):
        assert (
            make_settings(**_MAINNET, miniapp_init_data_ttl_s=1800).miniapp_init_data_ttl_s == 1800
        )

    def test_mainnet_rejects_explicit_ttl_above_3600(self):
        with pytest.raises(ValidationError, match="CT_MINIAPP_INIT_DATA_TTL_S"):
            make_settings(**_MAINNET, miniapp_init_data_ttl_s=3601)

    def test_testnet_retains_24h_default(self):
        assert make_settings().miniapp_init_data_ttl_s == 86400


class TestS1ResnapshotConfig:
    def test_master_resnapshot_every_sweeps_default_and_validation(self):
        assert make_settings().master_resnapshot_every_sweeps == 4
        with pytest.raises(ValidationError):
            make_settings(master_resnapshot_every_sweeps=0)
