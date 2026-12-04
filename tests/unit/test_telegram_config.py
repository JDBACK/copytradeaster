from pathlib import Path

import pytest
from pydantic import ValidationError

from tests.conftest import make_settings


def _cfg(**overrides: object):
    return make_settings(**{"encryption_key": "ab" * 32, "telegram_bot_token": "", **overrides})


@pytest.mark.parametrize("assignment", ["BOT_KEY=", "BOT_KEY = "])
def test_botkey_compatibility_loader_and_redaction(tmp_path: Path, assignment: str) -> None:
    botkey = tmp_path / ".botkey"
    botkey.write_text(f"# local only\n{assignment}123456:dummy-secret\n", encoding="utf-8")
    settings = _cfg(telegram_bot_key_file=botkey)
    assert settings.telegram_token_value() == "123456:dummy-secret"
    redacted = settings.redacted_dump()
    assert redacted["telegram_bot_token"] == "***" and "dummy-secret" not in repr(redacted)


def test_explicit_token_wins_over_compatibility_file(tmp_path: Path) -> None:
    botkey = tmp_path / ".botkey"
    botkey.write_text("BOT_KEY=file-token\n", encoding="utf-8")
    assert (
        _cfg(telegram_bot_token="env-token", telegram_bot_key_file=botkey).telegram_token_value()
        == "env-token"
    )


def test_admin_ids_and_egress_ips_are_normalized() -> None:
    s = _cfg(telegram_admin_ids="[100, 100, 200]", aster_egress_ips="10.0.0.1, 10.0.0.1 10.0.0.2")
    assert s.telegram_admin_ids == [100, 200] and s.aster_egress_ips == ["10.0.0.1", "10.0.0.2"]


def test_egress_ip_validation_rejects_non_network_values() -> None:
    with pytest.raises(ValidationError, match="CT_ASTER_EGRESS_IPS"):
        _cfg(aster_egress_ips="definitely-not-an-ip")


def test_testnet_ip_whitelist_override_is_fail_closed() -> None:
    for pattern, overrides in (
        (
            "only for testnet",
            {
                "rest_base_url": "https://fapi.asterdex.com",
                "ws_user_base": "wss://fstream.asterdex.com/ws",
                "allow_mainnet": True,
                "testnet_ip_whitelist_override": True,
            },
        ),
        (
            "only for testnet",
            {
                "rest_base_url": "https://fapi.asterdex-testnet.com.attacker.example",
                "ws_user_base": "wss://fstream.asterdex-testnet.com.attacker.example/ws",
                "testnet_ip_whitelist_override": True,
            },
        ),
        (
            "refuses non-testnet",
            {
                "rest_base_url": "https://fapi.asterdex-testnet.com.attacker.example",
                "ws_user_base": "wss://fstream.asterdex-testnet.com.attacker.example/ws",
            },
        ),
    ):
        with pytest.raises(ValidationError, match=pattern):
            _cfg(**overrides)
    assert _cfg(testnet_ip_whitelist_override=True).testnet_ip_whitelist_override is True


def test_telegram_limits_must_be_positive() -> None:
    for field in ("telegram_polling_timeout_s", "telegram_tasks_concurrency_limit"):
        with pytest.raises(ValidationError, match=field):
            _cfg(**{field: 0})


def test_missing_token_error_is_safe(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="CT_TELEGRAM_BOT_TOKEN"):
        _cfg(telegram_bot_key_file=tmp_path / "missing").telegram_token_value()
