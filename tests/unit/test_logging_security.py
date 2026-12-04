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


def _fmt(msg: str, *args, exc_info=None, stack_info: str | None = None) -> str:
    rec = logging.LogRecord("copytradeaster.test", logging.ERROR, __file__, 1, msg, args, exc_info)
    rec.stack_info = stack_info
    assert _SecretSafeHandlerFilter().filter(rec) is True
    return _SecretSafeFormatter(fmt="%(levelname)s %(message)s").format(rec)


class TestSec01SecretRedaction:
    def test_redacts_ws_listen_key_bot_token_signatures_hex_keys_and_miniapp_secrets(self):
        lk = "AbCdEf0123456789ListenKeyTokenXYZ987654321"
        bot = "123456789:AAHfakeTelegramBotTokenSecret_0123456789"
        sig, key, init_d, tkt = (
            "0x" + "ab" * 65,
            "cd" * 32,
            "query_id=AAH123&user=bob&hash=deadbeef1234",
            "tkt_secret_abc123",
        )
        out = _fmt(
            "ws=wss://fstream.asterdex.com/ws/%s tg=https://api.telegram.org/bot%s/sendMessage "
            "raw_bot=%s sig=%s key=%s x-telegram-init-data=%s ticket=%s",
            lk,
            bot,
            bot,
            sig,
            key,
            init_d,
            tkt,
        )
        assert all(s not in out for s in (lk, bot, sig, key, "deadbeef1234", tkt))
        assert "<redacted" in out

    def test_formatter_redacts_exc_text_and_stack_info(self):
        lk, raw_key = "LiveListenKey_0123456789ABCDEFGH", "0x" + "ef" * 32
        try:
            raise ValueError(f"failed url=wss://stream.aster.test/ws/{lk} key={raw_key}")
        except ValueError as exc:
            out = _fmt(
                "caught error",
                exc_info=(type(exc), exc, exc.__traceback__),
                stack_info=f"frame signature={'12' * 65} ticket=tok_999",
            )
        assert all(s not in out for s in (lk, raw_key, "12" * 65, "tok_999")) and "<redacted" in out

    def test_handler_filter_strips_exc_info_for_network_exceptions(self):
        req = httpx.Request(
            "POST", "https://fapi.asterdex.com/fapi/v3/order?symbol=BTCUSDT&signature=" + "aa" * 65
        )
        try:
            raise httpx.ReadTimeout("timeout on signed url", request=req)
        except httpx.ReadTimeout as exc:
            out = _fmt("transport failure", exc_info=(type(exc), exc, exc.__traceback__))
        assert all(s not in out for s in ("aa" * 65, "Traceback", "ReadTimeout"))


class TestSeamFHelpers:
    def test_safe_fragment_bounds_and_sanitizes(self):
        assert safe_fragment("acct/1?sig=abc") == "acct_1_sig_abc"
        assert safe_fragment("   ", fallback="empty") == "empty"
        assert len(safe_fragment("x" * 120)) == 80

    def test_error_category_supports_underscore_and_colon_separators(self):
        err = AsterError(-2019, "Margin is insufficient", http_status=400)
        assert (
            error_category(err) == "aster_-2019"
            and error_category(err, separator=":") == "aster:-2019"
        )
        assert error_category(TimeoutError("secret")) == "TimeoutError"

    def test_format_money_and_parse_bool_flag(self):
        assert (
            format_money(Decimal("12.3400")),
            format_money(Decimal("0.000")),
            format_money(Decimal("-0.00")),
            format_money(Decimal("1E-5")),
            format_money(Decimal("12.30"), strip_zeros=False),
        ) == ("12.34", "0", "0", "0.00001", "12.30")
        with pytest.raises(ValueError):
            format_money(Decimal("NaN"))
        pairs = (
            (True, True),
            (False, False),
            (1, True),
            (0, False),
            ("true", True),
            ("YES", True),
            ("false", False),
            ("0", False),
            (None, False),
        )
        assert all(parse_bool_flag(raw) is exp for raw, exp in pairs)
