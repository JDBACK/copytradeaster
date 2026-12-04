from __future__ import annotations

from decimal import Decimal as D

from copytradeaster.history.accounting import account_episodes
from tests.support.factories import make_income_flow
from tests.unit.history.conftest import PROOF, fill, project


def test_same_trade_id_on_different_symbols_does_not_merge() -> None:
    btc_fills = [fill(1, "BUY", "1", t=1000), fill(2, "SELL", "1", "110", "10", t=2000)]
    eth_fills = [
        fill(1, "BUY", "2", t=1000, sym="ETHUSDT"),
        fill(2, "SELL", "2", "110", "20", t=2000, sym="ETHUSDT"),
    ]
    btc = project(btc_fills, symbol="BTCUSDT", prefix="btc")
    eth = project(eth_fills, symbol="ETHUSDT", prefix="eth")
    episodes = [*btc, *eth]
    flows = [
        make_income_flow(1, "1", t=1000),
        make_income_flow(2, "2", t=2000),
        make_income_flow(3, "1", sym="ETHUSDT", t=1000),
        make_income_flow(4, "2", sym="ETHUSDT", t=2000),
    ]
    money = account_episodes(episodes, [*btc_fills, *eth_fills], flows, proof=PROOF)
    assert set(money) == {e.public_ref for e in episodes}
    assert all(v.net is not None and v.issues == () for v in money.values())
    assert sum((money[e.public_ref].commission for e in btc), D(0)) == D("-0.2")
    assert sum((money[e.public_ref].commission for e in eth), D(0)) == D("-0.2")


def test_shared_flip_commission_counted_once_with_exact_total() -> None:
    rows = [
        fill(1, "BUY", "1", t=1000),
        fill(2, "SELL", "2", "110", "10", t=2000),
        fill(3, "BUY", "1", "100", "5", t=3000),
    ]
    long, short = project(rows)
    flows = [make_income_flow(i, str(i), t=i * 1000) for i in (1, 2, 3)]
    money = account_episodes([long, short], rows, flows, proof=PROOF)
    assert money[long.public_ref].commission + money[short.public_ref].commission == D("-0.3")
    assert money[long.public_ref].commission == D("-0.15")
    assert money[short.public_ref].commission == D("-0.15")
    assert money[long.public_ref].net == D("9.85") and money[short.public_ref].net == D("4.85")


def test_uneven_shared_split_preserves_signed_total_exactly() -> None:
    rows = [
        fill(1, "BUY", "2", t=1000),
        fill(2, "SELL", "3", "110", "20", t=2000),
        fill(3, "BUY", "1", "100", "10", t=3000),
    ]
    long, short = project(rows)
    flows = [make_income_flow(i, str(i), t=i * 1000) for i in (1, 2, 3)]
    money = account_episodes([long, short], rows, flows, proof=PROOF)
    assert money[long.public_ref].commission + money[short.public_ref].commission == D("-0.3")
    assert all(v.net is not None and v.issues == () for v in money.values())
