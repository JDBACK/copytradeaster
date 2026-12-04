"""Regression tests for SEC-10, SEC-18, S2 DeltaDispatcher/Seam E, and S5 App boot."""

from __future__ import annotations

import asyncio
import os
import resource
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
from copytradeaster.master.projector import MasterDelta, MasterState
from copytradeaster.trading.coordinator import FollowerRuntime
from copytradeaster.trading.follower_lifecycle import (
    check_mainnet_file_hygiene,
    disable_core_dumps,
)
from copytradeaster.trading.registry import FollowerRegistry
from tests.conftest import make_settings


class TestSec10AndSec18Hardening:
    @pytest.mark.skipif(os.name != "posix", reason="POSIX file permission bits")
    def test_mainnet_file_hygiene_rejects_group_world_readable_and_plaintext_wallet(
        self, tmp_path: Path, monkeypatch
    ):
        monkeypatch.chdir(tmp_path)
        db = tmp_path / "prod.sqlite3"
        db.write_bytes(b"sqlite")
        os.chmod(db, 0o644)
        cfg = make_settings(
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
        calls: list[tuple[int, tuple[int, int]]] = []
        monkeypatch.setattr(resource, "setrlimit", lambda k, lim: calls.append((k, lim)))
        disable_core_dumps()
        assert calls == [(resource.RLIMIT_CORE, (0, 0))]


class TestS2DeltaDispatcherAndSeamE:
    async def test_coalesces_same_generation_and_drops_stale_generations(self):
        gate, done, seen = asyncio.Event(), asyncio.Event(), []

        async def handler(delta: MasterDelta) -> None:
            seen.append((delta.state.generation, delta.changed_symbols))
            await gate.wait() if len(seen) == 1 else done.set()

        d = DeltaDispatcher(handler)
        d.enqueue(MasterDelta(frozenset({"BTCUSDT"}), MasterState(generation=2)))
        await asyncio.sleep(0)
        for sym, gen in (("ETHUSDT", 2), ("SOLUSDT", 2), ("DOGEUSDT", 1)):
            d.enqueue(MasterDelta(frozenset({sym}), MasterState(generation=gen)))
        gate.set()
        await asyncio.wait_for(done.wait(), timeout=2)
        await d.drain_and_fence()
        assert seen == [(2, frozenset({"BTCUSDT"})), (2, frozenset({"ETHUSDT", "SOLUSDT"}))]

    async def test_app_drain_master_deltas_fences_and_drains(self):
        started, release, finished = asyncio.Event(), asyncio.Event(), False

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
        drain = asyncio.create_task(app.drain_master_deltas())
        await asyncio.sleep(0)
        assert not drain.done()
        release.set()
        await drain
        assert finished


class TestS5HttpLimitsAndParallelBoot:
    async def test_app_configures_30_follower_http_pool_limits(self, tmp_path: Path):
        app = App(make_settings(tmp_path, name="pool", encryption_key="11" * 32))
        try:
            pool = app.http._transport._pool
            assert pool._max_connections == HTTP_MAX_CONNECTIONS == 150
            assert pool._max_keepalive_connections == HTTP_MAX_KEEPALIVE_CONNECTIONS == 64
        finally:
            await app.http.aclose()

    async def test_bootstrap_position_modes_runs_bounded_parallel_across_real_followers(self):
        in_flight = max_in_flight = 0

        async def get_mode(_aid: str) -> bool:
            nonlocal in_flight, max_in_flight
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            await asyncio.sleep(0.02)
            in_flight -= 1
            return False

        client = SimpleNamespace(get_position_mode=get_mode)
        app = App.__new__(App)
        app.cfg = SimpleNamespace(
            position_mode="ONE_WAY", network_profile=SimpleNamespace(is_mainnet=False)
        )
        app.master_client, app._notification_token = client, "tok"
        app.follower_registry = FollowerRegistry(
            [FollowerRuntime(f"f{i}", client, None, execution_mode="REAL") for i in range(18)],
            max_real_followers=30,
        )
        await app._bootstrap_position_modes()
        assert 2 <= max_in_flight <= BOOT_CONCURRENCY
