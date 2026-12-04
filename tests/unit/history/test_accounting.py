from __future__ import annotations

from decimal import Decimal as D

from copytradeaster.history.accounting import AccountingProof, account_episode, account_episodes
from tests.support.factories import make_income_flow
from tests.unit.history.conftest import PROOF, fill, project


def flow(id, kind="COMMISSION", amount="-0.1", trade="1", asset="USDT"):
    return make_income_flow(id, trade, amount, 1, kind=kind, asset=asset)


class TestAccounting:
    def test_signed_income_counted_once_and_realized_income_not_duplicated(self):
        fills = [fill(1, "BUY", "1"), fill(2, "SELL", "1", "110", "10")]
        (ep,) = project(fills)
        costs = [flow(1), flow(2, trade="2"), flow(3, "REALIZED_PNL", "10")]
        res = account_episode(ep, fills, costs + costs, proof=PROOF)
        assert res.gross == D(10) and res.commission == D("-0.2")
        assert res.net == D("9.8") and not res.issues

    def test_rebate_retains_positive_income_sign(self):
        fills = [fill(1, "BUY", "1")]
        res = account_episode(project(fills)[0], fills, [flow(1, amount="0.1")], proof=PROOF)
        assert res.commission == D("0.1") and res.net == D("0.1")

    def test_missing_commission_and_unknown_builder_do_not_become_zero_cost_net(self):
        fills = [fill(1, "BUY", "1")]
        res = account_episode(project(fills)[0], fills, [], proof=AccountingProof())
        assert res.net is None
        assert set(res.issues) == {"income_incomplete", "builder_unknown", "commission_missing"}

    def test_hedge_funding_requires_explicit_attribution(self):
        fills = [fill(1, "BUY", "1")]
        ep = project(fills)[0]
        flows = [flow(1), flow(2, "FUNDING_FEE", "-2", trade="")]
        res = account_episode(ep, fills, flows, proof=PROOF)
        assert res.net is None and res.funding == 0 and "funding_unattributed" in res.issues
        attr = {("FUNDING_FEE", "2"): ep.public_ref}
        assert account_episode(ep, fills, flows, proof=PROOF, attributed_flows=attr).net == D(
            "-2.1"
        )

    def test_foreign_asset_never_converted_with_current_fx(self):
        fills = [fill(1, "BUY", "1")]
        res = account_episode(project(fills)[0], fills, [flow(1, asset="BNB")], proof=PROOF)
        assert res.net is None and "non_usdt_cost" in res.issues

    def test_flip_shared_fill_commission_not_guessed(self):
        fills = [fill(1, "BUY", "1"), fill(2, "SELL", "2", "110", "10")]
        for ep in project(fills):
            res = account_episode(ep, fills, [flow(1), flow(2, trade="2")], proof=PROOF)
            assert res.net is None and "shared_fill_commission" in res.issues

    def test_separate_builder_only_once_with_explicit_proof(self):
        fills = [fill(1, "BUY", "1")]
        ep = project(fills)[0]
        res = account_episode(
            ep,
            fills,
            [flow(1), flow(2, "BUILDER_FEE", "-1", trade="")],
            proof=AccountingProof(True, "separate", True),
            attributed_flows={("BUILDER_FEE", "2"): ep.public_ref},
            builder_income_types=frozenset({"BUILDER_FEE"}),
        )
        assert res.net == D("-1.1")

    def test_flip_commission_splits_pro_rata_preserving_total(self):
        fills = [fill(1, "BUY", "1"), fill(2, "SELL", "2", "110", "10")]
        long, short = project(fills)
        money = account_episodes([long, short], fills, [flow(1), flow(2, trade="2")], proof=PROOF)
        ml, ms = money[long.public_ref], money[short.public_ref]
        assert ml.issues == () and ms.issues == () and ml.commission + ms.commission == D("-0.2")
        assert ml.commission == D("-0.15") and ms.commission == D("-0.05")
        assert ml.net == D("9.85") and ms.net == D("-0.05")

    def test_uneven_split_preserves_signed_total_exactly(self):
        fills = [fill(1, "BUY", "1"), fill(2, "SELL", "3", "110", "10")]
        long, short = project(fills)
        money = account_episodes([long, short], fills, [flow(1), flow(2, trade="2")], proof=PROOF)
        ml, ms = money[long.public_ref], money[short.public_ref]
        assert ml.issues == () and ms.issues == () and ml.commission + ms.commission == D("-0.2")
        assert ml.net is not None and ms.net is not None

    def test_partial_batch_view_keeps_shared_issue(self):
        fills = [fill(1, "BUY", "1"), fill(2, "SELL", "2", "110", "10")]
        long, short = project(fills)
        money = account_episodes([long], fills, [flow(1), flow(2, trade="2")], proof=PROOF)
        assert money[long.public_ref].net is None and short.public_ref not in money
        assert "shared_fill_commission" in money[long.public_ref].issues
