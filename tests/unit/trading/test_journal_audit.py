"""Strict P8a healing acceptance: classification and intent match."""

import json

from tests.testnet.test_pre_mainnet_load_live import (
    _classified_deterministic,
    _failed_rows_healed,
)

T1, T2 = "2026-09-06T04:00:00+00:00", "2026-09-06T05:00:00+00:00"


def _row(account, kind, error, created, side="", position_side="", leverage=""):
    payload = {
        "symbol": "BTCUSDT",
        "side": side,
        "positionSide": position_side,
        "leverage": leverage,
    }
    return {
        "account_id": account,
        "kind": kind,
        "last_error": error,
        "created_at": created,
        "payload": json.dumps(payload),
    }


def _close(account, side, position_side, error, created):
    return _row(account, "MARKET_CLOSE", error, created, side, position_side)


def test_unclassified_errors_never_heal_even_with_successor():
    succ = [_close("copyc1", "SELL", "LONG", "", T2)]
    for bad in ("http:500 boom", "http:502 bad gateway", "RuntimeError: reset", ""):
        ok, msg = _failed_rows_healed([_close("copyc1", "SELL", "LONG", bad, T1)], succ)
        assert not ok, f"{bad!r} accepted as healed: {msg}"
        assert not _classified_deterministic(bad)


def test_opposite_hedge_leg_never_heals():
    ok, msg = _failed_rows_healed(
        [_close("copyc1", "SELL", "LONG", "-4226:aster:-4226", T1)],
        [_close("copyc1", "BUY", "SHORT", "", T2)],
    )
    assert not ok, f"cross-leg successor accepted: {msg}"


def test_classified_reject_with_same_intent_heals():
    ok, msg = _failed_rows_healed(
        [_close("copyc1", "SELL", "LONG", "-4226:aster:-4226", T1)],
        [_close("copyc1", "SELL", "LONG", "", T2)],
    )
    assert ok, msg


def test_boot_lifecycle_verdict_with_successor_heals():
    ok, msg = _failed_rows_healed(
        [_row("copyc3", "PLACE_STOP", "boot-proven-not-executed:current:EXPIRED:executed=0", T1)],
        [_row("copyc3", "PLACE_STOP", "", T2)],
    )
    assert ok, msg


def test_moot_only_for_classified_close_on_flat_account():
    ts, flat = "2026-09-06T05:06:39+00:00", frozenset({"copyc1"})
    ok, msg = _failed_rows_healed(
        [_close("copyc1", "SELL", "LONG", "-4226:aster:-4226", ts)], [], flat_moot_accounts=flat
    )
    assert ok and "1 moot-by-flat" in msg, msg
    assert not _failed_rows_healed(
        [_close("copyc1", "SELL", "LONG", "", ts)], [], flat_moot_accounts=flat
    )[0]
    open_row = _row(
        "copyc1", "MARKET_OPEN", "-4226:aster:-4226", ts, side="BUY", position_side="LONG"
    )
    assert not _failed_rows_healed([open_row], [], flat_moot_accounts=flat)[0]
