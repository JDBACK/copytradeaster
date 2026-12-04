import asyncio

import pytest

from copytradeaster.trading.coordinator import Coordinator, FollowerRuntime
from copytradeaster.trading.executor import Executor
from copytradeaster.trading.registry import FollowerRegistry


def _rt(account_id: str) -> FollowerRuntime:
    return FollowerRuntime(account_id=account_id, client=object(), identity=None)


def test_registry_rejects_duplicate_boot_ids():
    with pytest.raises(ValueError, match="duplicate"):
        FollowerRegistry([_rt("copyc1"), _rt("copyc1")])


async def test_registry_publish_and_remove_are_copy_on_write():
    first, second, repl = _rt("copyc1"), _rt("copyc2"), _rt("copyc1")
    registry = FollowerRegistry([first])
    gen = registry.snapshot()
    await registry.publish_new(second)
    await registry.publish_replacement(repl, expected=first)
    assert (
        gen == (first,) and registry.snapshot() == (repl, second) and registry.get("copyc1") is repl
    )
    with pytest.raises(KeyError):
        await registry.unpublish("missing", expected=repl)
    assert await registry.unpublish("copyc1", expected=repl) is repl
    assert registry.snapshot() == (second,)


async def test_legacy_add_or_replace_name_is_new_only():
    with pytest.raises(ValueError, match="already registered"):
        await FollowerRegistry([_rt("copyc1")]).add_or_replace(_rt("copyc1"))


async def test_registry_snapshot_never_changes_during_concurrent_publication():
    registry = FollowerRegistry([_rt("copyc1")])
    captured, entered, release = registry.snapshot(), asyncio.Event(), asyncio.Event()

    async def reader() -> tuple[str, ...]:
        entered.set()
        await release.wait()
        return tuple(item.account_id for item in captured)

    task = asyncio.create_task(reader())
    await entered.wait()
    await registry.add_or_replace(_rt("copyc2"))
    release.set()
    assert await task == ("copyc1",)
    assert tuple(item.account_id for item in registry.snapshot()) == ("copyc1", "copyc2")


async def test_load_at_boot_replaces_previous_contents():
    registry = FollowerRegistry([_rt("old")])
    await registry.load_at_boot([_rt("copyc2"), _rt("copyc1")])
    assert tuple(item.account_id for item in registry.snapshot()) == ("copyc1", "copyc2")


async def test_executor_mutation_context_is_a_real_idle_barrier():
    ex = Executor(lambda _: object(), object(), object(), {})
    entered, release, idle = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def mutation() -> None:
        async with ex.mutation_context("copyc1"):
            entered.set()
            await release.wait()

    async def waiter() -> None:
        await ex.wait_until_idle("copyc1")
        idle.set()

    m_task = asyncio.create_task(mutation())
    await entered.wait()
    w_task = asyncio.create_task(waiter())
    await asyncio.sleep(0)
    assert not idle.is_set()
    release.set()
    await m_task
    await w_task
    assert idle.is_set()


async def test_coordinator_postfill_drain_cancels_after_bound():
    coord, started = Coordinator.__new__(Coordinator), asyncio.Event()

    async def stuck() -> None:
        started.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(stuck())
    coord._postfill_tasks = {task}
    task.add_done_callback(coord._postfill_tasks.discard)
    await started.wait()
    await coord.drain_postfill_tasks(timeout_s=0.01)
    assert task.cancelled() and coord._postfill_tasks == set()
