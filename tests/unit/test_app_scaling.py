"""Regression tests for SEC-10, SEC-18, S2 DeltaDispatcher/Seam E, and S5 App boot."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from copytradeaster.app import (
    BOOT_CONCURRENCY,
    HTTP_MAX_CONNECTIONS,
    HTTP_MAX_KEEPALIVE_CONNECTIONS,
    App,
    DeltaDispatcher,
)
from copytradeaster.config import Settings
from copytradeaster.master.projector import MasterDelta, MasterState
from copytradeaster.trading.coordinator import FollowerRuntime
from copytradeaster.trading.follower_lifecycle import (
    check_mainnet_file_hygiene,
    disable_core_dumps,
)
from copytradeaster.trading.registry import FollowerRegistry


class TestSec10AndSec18Hardening:
    @pytest.mark.skipif(os.name != "posix", reason="POSIX file permission bits")
    def test_mainnet_file_hygiene_rejects_group_world_readable_and_plaintext_wallet(
        self, tmp_path: Path, monkeypatch
    ):
        monkeypatch.chdir(tmp_path)
        db = tmp_path / "prod.sqlite3"
        db.write_bytes(b"sqlite")
        os.chmod(db, 0o644)
        cfg = Settings(
            _env_file=None,
            db_path=str(db),
            encryption_key="11" * 32,
            rest_base_url="https://fapi.asterdex.com",
            ws_user_base="wss://fstream.asterdex.com/ws",
            trading_chain_id=1666,
            allow_mainnet=True,
        )
        with pytest.raises(RuntimeError, match="insecure-mode:prod.sqlite3"):
            check_mainnet_file_hygiene(cfg)

        os.chmod(db, 0o600)
        wallet = tmp_path / "wallet_backup.txt"
        wallet.write_text("0xsecret", encoding="utf-8")
        os.chmod(wallet, 0o600)
        with pytest.raises(RuntimeError, match="plaintext-wallet:wallet_backup.txt"):
            check_mainnet_file_hygiene(cfg)

        wallet.unlink()
        check_mainnet_file_hygiene(cfg)

    def test_disable_core_dumps_sets_rlimit_zero(self, monkeypatch):
        import resource

        calls: list[tuple[int, tuple[int, int]]] = []
        monkeypatch.setattr(resource, "setrlimit", lambda kind, lim: calls.append((kind, lim)))
        disable_core_dumps()
        assert calls == [(resource.RLIMIT_CORE, (0, 0))]


class TestS2DeltaDispatcherAndSeamE:
    async def test_coalesces_same_generation_and_drops_stale_generations(self):
        gate = asyncio.Event()
        second_done = asyncio.Event()
        seen: list[tuple[int, frozenset[str]]] = []

        async def handler(delta: MasterDelta) -> None:
            seen.append((delta.state.generation, delta.changed_symbols))
            if len(seen) == 1:
                await gate.wait()
            else:
                second_done.set()

        dispatcher = DeltaDispatcher(handler)
        dispatcher.enqueue(MasterDelta(frozenset({"BTCUSDT"}), MasterState(generation=2)))
        await asyncio.sleep(0)
        # While first delta is running, coalesce two gen-2 updates and ignore gen-1.
        dispatcher.enqueue(MasterDelta(frozenset({"ETHUSDT"}), MasterState(generation=2)))
        dispatcher.enqueue(MasterDelta(frozenset({"SOLUSDT"}), MasterState(generation=2)))
        dispatcher.enqueue(MasterDelta(frozenset({"DOGEUSDT"}), MasterState(generation=1)))

        gate.set()
        await asyncio.wait_for(second_done.wait(), timeout=2)
        await dispatcher.drain_and_fence()
        assert seen == [
            (2, frozenset({"BTCUSDT"})),
            (2, frozenset({"ETHUSDT", "SOLUSDT"})),
        ]

    async def test_app_drain_master_deltas_fences_and_drains(self):
        started = asyncio.Event()
        release = asyncio.Event()
        finished = False

        async def handler(_delta: MasterDelta) -> None:
            nonlocal finished
            started.set()
            await release.wait()
            finished = True

        app = App.__new__(App)
        app._delta_dispatcher = DeltaDispatcher(handler)
        app._delta_dispatcher.enqueue(
            MasterDelta(frozenset({"BTCUSDT"}), MasterState(generation=1))
        )
        await started.wait()
        drain_task = asyncio.create_task(app.drain_master_deltas())
        await asyncio.sleep(0)
        assert not drain_task.done()
        release.set()
        await drain_task
        assert finished is True


class TestS5HttpLimitsAndParallelBoot:
    async def test_app_configures_30_follower_http_pool_limits(self, tmp_path: Path):
        cfg = Settings(
            _env_file=None, db_path=str(tmp_path / "pool.sqlite3"), encryption_key="11" * 32
        )
        app = App(cfg)
        try:
            pool = app.http._transport._pool  # noqa: SLF001
            assert pool._max_connections == HTTP_MAX_CONNECTIONS == 150  # noqa: SLF001
            assert (
                pool._max_keepalive_connections == HTTP_MAX_KEEPALIVE_CONNECTIONS == 64  # noqa: SLF001
            )
        finally:
            await app.http.aclose()

    async def test_bootstrap_position_modes_runs_bounded_parallel_across_real_followers(self):
        in_flight = 0
        max_in_flight = 0

        class SlowModeClient:
            async def get_position_mode(self, _account_id: str) -> bool:
                nonlocal in_flight, max_in_flight
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
                await asyncio.sleep(0.02)
                in_flight -= 1
                return False

        client = SlowModeClient()
        followers = [
            FollowerRuntime(
                account_id=f"f{i}",
                client=client,  # type: ignore[arg-type]
                identity=None,
                execution_mode="REAL",
            )
            for i in range(18)
        ]
        app = App.__new__(App)
        app.cfg = SimpleNamespace(
            position_mode="ONE_WAY",
            network_profile=SimpleNamespace(is_mainnet=False),
        )
        app.master_client = client
        app.follower_registry = FollowerRegistry(followers, max_real_followers=30)
        app._notification_token = "tok"

        await app._bootstrap_position_modes()
        assert 2 <= max_in_flight <= BOOT_CONCURRENCY
