from __future__ import annotations

from decimal import Decimal as D

import pytest

from copytradeaster.history.builder_fee_proof import (
    BuilderFeeProof,
    BuilderFeeProofError,
    policy_stamp,
)
from copytradeaster.storage.database import Database
from copytradeaster.storage.history import HistoryRepository, HistoryScope
from copytradeaster.storage.repositories import AccountRepo
from tests.unit.history.conftest import seed_accounts


async def _policy(db: Database, env: str = "testnet") -> str:
    return await HistoryRepository(db).builder_policy(HistoryScope("f1", env))


async def _setup_builder(db: Database) -> AccountRepo:
    await seed_accounts(db, "f1")
    repo = AccountRepo(db)
    await repo.set_builder_snapshot(
        "f1",
        builder_address="0x" + "1" * 40,
        builder_name="copytradeaster",
        builder_max_fee_rate="0.0001",
        builder_agent_expires_at_ms=2_000_000_000_000,
        builder_verified_at="2026-09-13T00:00:00Z",
    )
    return repo


class TestBuilderFeePolicy:
    async def test_direct_account_is_proven_without_a_stamp(self, db: Database) -> None:
        await seed_accounts(db, "f1")
        assert await _policy(db) == "included_in_commission"

    async def test_builder_account_without_a_stamp_stays_unknown(self, db: Database) -> None:
        await _setup_builder(db)
        assert await _policy(db) == "unknown"

    async def test_builder_account_with_matching_stamp_claims_the_policy(
        self, db: Database
    ) -> None:
        repo = await _setup_builder(db)
        await repo.set_builder_fee_policy("f1", "included_in_commission:testnet:1789270000")
        assert (
            await _policy(db) == "included_in_commission"
            and await _policy(db, "mainnet") == "unknown"
        )

    async def test_malformed_or_unknown_stamp_is_never_trusted(self, db: Database) -> None:
        repo = await _setup_builder(db)
        bad_stamps = (
            "included_in_commission",
            "included_in_commission:testnet",
            "separate:testnet:1789270000",
            "unknown:testnet:1789270000",
            "included_in_commission:testnet:extra:parts",
        )
        for stamp in bad_stamps:
            await repo.set_builder_fee_policy("f1", stamp)
            assert await _policy(db) == "unknown", stamp

    async def test_going_direct_drops_a_builder_stamp(self, db: Database) -> None:
        repo = await _setup_builder(db)
        await repo.set_builder_fee_policy("f1", "included_in_commission:testnet:1789270000")
        await repo.set_identity_direct("f1")
        row = await db.fetchone("SELECT builder_fee_policy FROM accounts WHERE id='f1'")
        assert row is not None and row["builder_fee_policy"] is None
        assert await _policy(db) == "included_in_commission"

    def test_stamp_carries_policy_environment_and_time(self) -> None:
        proof = BuilderFeeProof(
            "included_in_commission",
            D("0.0005"),
            D("0.0004"),
            D("0.0001"),
            2,
            2,
            ("COMMISSION", "REALIZED_PNL"),
            "measured",
        )
        policy, env, measured_at = policy_stamp(proof, "testnet").split(":")
        assert (policy, env) == ("included_in_commission", "testnet")
        assert measured_at.isdigit() and len(measured_at) == 10

    def test_an_unknown_policy_is_never_stamped(self) -> None:
        proof = BuilderFeeProof(
            "unknown", D("0.0004"), D("0.0004"), D("0.0001"), 2, 2, ("COMMISSION",), "no delta"
        )
        with pytest.raises(BuilderFeeProofError):
            policy_stamp(proof, "testnet")
