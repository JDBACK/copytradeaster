"""Regression tests for SEC-04, SEC-11, and S1 config guards."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from copytradeaster.config import MAINNET_MAX_INIT_DATA_TTL_S, Settings

VALID_KEY = "11" * 32


def _base_testnet(**overrides) -> dict:
    data = {
        "_env_file": None,
        "encryption_key": VALID_KEY,
        "rest_base_url": "https://fapi.asterdex-testnet.com",
        "ws_user_base": "wss://fstream.asterdex-testnet.com/ws",
        "trading_chain_id": 714,
        "allow_mainnet": False,
    }
    data.update(overrides)
    return data


def _base_mainnet(**overrides) -> dict:
    data = {
        "_env_file": None,
        "encryption_key": VALID_KEY,
        "rest_base_url": "https://fapi.asterdex.com",
        "ws_user_base": "wss://fstream.asterdex.com/ws",
        "trading_chain_id": 1666,
        "allow_mainnet": True,
    }
    data.update(overrides)
    return data


class TestSec04MiniAppDevUnsignedGuard:
    def test_allowed_only_on_testnet_loopback_without_public_url(self):
        cfg = Settings(
            **_base_testnet(
                miniapp_dev_unsigned=True,
                miniapp_dev_user_id=101,
                miniapp_bind_host="127.0.0.1",
                miniapp_public_url="",
            )
        )
        assert cfg.miniapp_dev_unsigned is True

    @pytest.mark.parametrize(
        "kwargs",
        [
            _base_testnet(miniapp_dev_unsigned=True, miniapp_dev_user_id=None),
            _base_mainnet(miniapp_dev_unsigned=True, miniapp_dev_user_id=101),
            _base_testnet(miniapp_dev_unsigned=True, miniapp_dev_user_id=101, allow_mainnet=True),
            _base_testnet(
                miniapp_dev_unsigned=True,
                miniapp_dev_user_id=101,
                miniapp_public_url="https://example.trycloudflare.com",
            ),
            _base_testnet(
                miniapp_dev_unsigned=True,
                miniapp_dev_user_id=101,
                miniapp_bind_host="0.0.0.0",
            ),
        ],
    )
    def test_rejected_fail_closed_for_unsafe_combinations(self, kwargs):
        with pytest.raises(ValidationError, match="CT_MINIAPP_DEV_UNSIGNED"):
            Settings(**kwargs)


class TestSec11MainnetInitDataTtl:
    def test_mainnet_clamps_unset_default_to_3600(self):
        cfg = Settings(**_base_mainnet())
        assert cfg.miniapp_init_data_ttl_s == MAINNET_MAX_INIT_DATA_TTL_S == 3600

    def test_mainnet_accepts_explicit_ttl_up_to_3600(self):
        cfg = Settings(**_base_mainnet(miniapp_init_data_ttl_s=1800))
        assert cfg.miniapp_init_data_ttl_s == 1800

    def test_mainnet_rejects_explicit_ttl_above_3600(self):
        with pytest.raises(ValidationError, match="CT_MINIAPP_INIT_DATA_TTL_S"):
            Settings(**_base_mainnet(miniapp_init_data_ttl_s=3601))

    def test_testnet_retains_24h_default(self):
        cfg = Settings(**_base_testnet())
        assert cfg.miniapp_init_data_ttl_s == 86400


class TestS1ResnapshotConfig:
    def test_master_resnapshot_every_sweeps_default_and_validation(self):
        cfg = Settings(**_base_testnet())
        assert cfg.master_resnapshot_every_sweeps == 4
        with pytest.raises(ValidationError):
            Settings(**_base_testnet(master_resnapshot_every_sweeps=0))
