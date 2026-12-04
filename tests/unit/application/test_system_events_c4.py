from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal as D
from types import SimpleNamespace
from typing import Any

import pytest

from copytradeaster.application.models import RiskUpdateInput
from copytradeaster.aster.trading_api import AsterError
from copytradeaster.storage.database import Database
from copytradeaster.storage.events import EventRepository
from copytradeaster.storage.history import HistoryScope
from copytradeaster.storage.repositories import SettingsRepo
from tests.unit.application.test_history_contracts import init_history_env

ACCOUNT = "tg-7"
SCOPE = HistoryScope(ACCOUNT, "testnet")


def _raiser(exc: Exception):
    async def _fail(*_args: Any, **_kwargs: Any) -> Any:
        raise exc

    return _fail


@pytest.fixture
async def service(db: Database):
    rt = SimpleNamespace(db=db, testnet=True)
    return await init_history_env(
        db, ACCOUNT, include_other=False, runtime=rt, clock=None, testnet_check=None
    )


async def kinds(db: Database, *wanted: str) -> list[str]:
    rows = await EventRepository(db).list_owned(SCOPE, limit=200)
    return [row.event.kind for row in rows if not wanted or row.event.kind in wanted]


async def _skip(svc: Any, **ov: Any) -> None:
    kw = {"symbol": "BTCUSDT", "reason": "STALE_MASTER", "attempt_id": "trade-7"} | ov
    await svc._record_entry_skipped(ACCOUNT, **kw)


async def test_entry_skipped_twice_for_same_attempt_is_one_event(service):
    db, _, svc = service
    for _ in range(2):
        await _skip(svc, reason="ENTRY_DEVIATION", pos_side="LONG")
    assert await kinds(db, "ENTRY_SKIPPED") == ["ENTRY_SKIPPED"]
    (stored,) = await EventRepository(db).list_owned(SCOPE, kinds=["ENTRY_SKIPPED"])
    want = {"symbol": "BTCUSDT", "reason": "ENTRY_DEVIATION", "attempt_id": "trade-7"}
    assert stored.event.trade_ref is None and stored.event.facts == {**want, "pos_side": "LONG"}


async def test_entry_skipped_new_attempt_is_a_new_event(service):
    db, _, svc = service
    for attempt in ("trade-7", "trade-8"):
        await _skip(svc, attempt_id=attempt)
    assert await kinds(db, "ENTRY_SKIPPED") == ["ENTRY_SKIPPED", "ENTRY_SKIPPED"]


async def test_entry_skipped_rejects_unstable_identity(service):
    _, _, svc = service
    for match, ov in (("attempt identity", {"attempt_id": ""}), ("reason", {"reason": ""})):
        with pytest.raises(ValueError, match=match):
            await _skip(svc, **ov)


async def test_entry_skipped_write_failure_never_fails_caller(service, monkeypatch):
    db, _, svc = service
    monkeypatch.setattr(svc._user_events, "record", _raiser(RuntimeError("storage is down")))
    await _skip(svc)
    assert await kinds(db, "ENTRY_SKIPPED") == []


async def test_connectivity_transition_emits_once_per_state(service):
    db, rt, svc = service
    rt.refresh_snapshot = _raiser(AsterError(-1006, "timeout"))
    for _ in range(2):
        with pytest.raises(AsterError):
            await svc._snapshot(ACCOUNT, refresh=True)
    assert await kinds(db, "CONNECTIVITY_LOST") == ["CONNECTIVITY_LOST"]

    async def healthy(_aid: str):
        return ({"positions": {}}, datetime(2026, 9, 1, tzinfo=UTC))

    rt.refresh_snapshot = healthy
    for _ in range(2):
        await svc._snapshot(ACCOUNT, refresh=True)
    ev_kinds = ["CONNECTIVITY_LOST", "CONNECTIVITY_RESTORED"]
    assert await kinds(db) == ev_kinds
    lost, restored = await EventRepository(db).list_owned(SCOPE, kinds=ev_kinds)
    assert lost.event.facts == {"reachable": False} and restored.event.facts == {"reachable": True}


async def test_connectivity_ignores_non_transport_errors(service):
    db, rt, svc = service
    for exc in (ValueError("local bug, not an outage"), AsterError(-2015, "invalid API key", 401)):
        rt.refresh_snapshot = _raiser(exc)
        with pytest.raises(type(exc)):
            await svc._snapshot(ACCOUNT, refresh=True)
        assert await kinds(db) == []


async def test_update_risk_success_survives_writer_failure(service, monkeypatch):
    db, _, svc = service
    assert (await SettingsRepo(db).get_policy(ACCOUNT)).risk_percent == D("0.01")
    monkeypatch.setattr(svc._user_events, "record", _raiser(RuntimeError("storage is down")))
    result = await svc.update_risk(7, RiskUpdateInput(risk_percent=D("0.02")))
    assert result.risk_percent == D("0.02")
    assert (await SettingsRepo(db).get_policy(ACCOUNT)).risk_percent == D("0.02")
    assert await kinds(db, "RISK_CHANGED") == []


async def test_update_risk_records_previous_percent_after_commit(service):
    db, _, svc = service
    result = await svc.update_risk(7, RiskUpdateInput(risk_percent=D("0.02")))
    assert result.risk_percent == D("0.02")
    (stored,) = await EventRepository(db).list_owned(SCOPE, kinds=["RISK_CHANGED"])
    assert stored.event.facts["risk_percent"] == "0.02"
    assert stored.event.facts["previous_percent"] == "0.01"


async def test_record_connectivity_rejects_bad_input(service):
    _, _, svc = service
    with pytest.raises(ValueError, match="account"):
        await svc._record_connectivity("", reachable=True)
    bad_flag: Any = "yes"
    with pytest.raises(ValueError, match="boolean"):
        await svc._record_connectivity(ACCOUNT, reachable=bad_flag)
