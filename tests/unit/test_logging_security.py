"""Regression tests for SEC-01 secret-safe logging & Seam F shared helpers."""

from __future__ import annotations

import logging
from decimal import Decimal

import httpx
import pytest

from copytradeaster.aster.trading_api import AsterError
from copytradeaster.domain.models import format_money, parse_bool_flag
from copytradeaster.logging_utils import (
    _SecretSafeFormatter,
    _SecretSafeHandlerFilter,
    error_category,
    safe_fragment,
)


def _format_record(
    msg: str,
    *args,
    exc_info=None,
    stack_info: str | None = None,
) -> str:
    formatter = _SecretSafeFormatter(fmt="%(levelname)s %(message)s")
    filt = _SecretSafeHandlerFilter()
    record = logging.LogRecord(
        name="copytradeaster.test",
        level=logging.ERROR,
        pathname=__file__,
        lineno=1,
        msg=msg,
        args=args,
        exc_info=exc_info,
    )
    record.stack_info = stack_info
    assert filt.filter(record) is True
    return formatter.format(record)


class TestSec01SecretRedaction:
    def test_redacts_ws_listen_key_bot_token_signatures_hex_keys_and_miniapp_secrets(self):
        listen_key = "AbCdEf0123456789ListenKeyTokenXYZ987654321"
        bot_token = "123456789:AAHfakeTelegramBotTokenSecret_0123456789"
        sig_130 = "0x" + "ab" * 65
        bare_key_64 = "cd" * 32
        init_data = "query_id=AAH123&user=bob&hash=deadbeef1234"
        ticket = "tkt_secret_abc123"
        rendered = _format_record(
            "ws=wss://fstream.asterdex.com/ws/%s "
            "tg=https://api.telegram.org/bot%s/sendMessage "
            "raw_bot=%s sig=%s key=%s x-telegram-init-data=%s ticket=%s",
            listen_key,
            bot_token,
            bot_token,
            sig_130,
            bare_key_64,
            init_data,
            ticket,
        )
        for secret in (listen_key, bot_token, sig_130, bare_key_64, "deadbeef1234", ticket):
            assert secret not in rendered
        assert "<redacted" in rendered

    def test_formatter_redacts_exc_text_and_stack_info(self):
        listen_key = "LiveListenKey_0123456789ABCDEFGH"
        raw_key = "0x" + "ef" * 32
        try:
            raise ValueError(f"failed url=wss://stream.aster.test/ws/{listen_key} key={raw_key}")
        except ValueError as exc:
            rendered = _format_record(
                "caught error",
                exc_info=(type(exc), exc, exc.__traceback__),
                stack_info=f"frame signature={'12' * 65} ticket=tok_999",
            )
        assert listen_key not in rendered
        assert raw_key not in rendered
        assert ("12" * 65) not in rendered
        assert "tok_999" not in rendered
        assert "<redacted" in rendered

    def test_handler_filter_strips_exc_info_for_network_exceptions(self):
        req = httpx.Request(
            "POST",
            "https://fapi.asterdex.com/fapi/v3/order?symbol=BTCUSDT&signature=" + "aa" * 65,
        )
        try:
            raise httpx.ReadTimeout("timeout on signed url", request=req)
        except httpx.ReadTimeout as exc:
            rendered = _format_record(
                "transport failure",
                exc_info=(type(exc), exc, exc.__traceback__),
            )
        assert ("aa" * 65) not in rendered
        assert "Traceback" not in rendered
        assert "ReadTimeout" not in rendered


class TestSeamFHelpers:
    def test_safe_fragment_bounds_and_sanitizes(self):
        assert safe_fragment("acct/1?sig=abc") == "acct_1_sig_abc"
        assert safe_fragment("   ", fallback="empty") == "empty"
        assert len(safe_fragment("x" * 120)) == 80

    def test_error_category_supports_underscore_and_colon_separators(self):
        err = AsterError(-2019, "Margin is insufficient", http_status=400)
        assert error_category(err) == "aster_-2019"
        assert error_category(err, separator=":") == "aster:-2019"
        assert error_category(TimeoutError("secret")) == "TimeoutError"

    def test_format_money_and_parse_bool_flag(self):
        assert format_money(Decimal("12.3400")) == "12.34"
        assert format_money(Decimal("0.000")) == "0"
        assert format_money(Decimal("-0.00")) == "0"
        assert format_money(Decimal("1E-5")) == "0.00001"
        assert format_money(Decimal("12.30"), strip_zeros=False) == "12.30"
        with pytest.raises(ValueError):
            format_money(Decimal("NaN"))

        assert parse_bool_flag(True) is True
        assert parse_bool_flag(False) is False
        assert parse_bool_flag(1) is True
        assert parse_bool_flag(0) is False
        assert parse_bool_flag("true") is True
        assert parse_bool_flag("YES") is True
        assert parse_bool_flag("false") is False
        assert parse_bool_flag("0") is False
        assert parse_bool_flag(None) is False
