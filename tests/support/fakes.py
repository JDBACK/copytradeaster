"""Unified runtime, onboarding, storage, HTTP, and app doubles for offline unit tests."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from copytradeaster.onboarding.builder import EPHEMERAL_PREFIX
from copytradeaster.onboarding.models import DirectOnboardingResult
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import BuilderOnboardingAttempt, SettingsRepo
from tests.support import factories as _fac
from tests.support.app_fakes import FakeApplication as FakeApplication
from tests.support.app_fakes import StubSession as StubSession

_SIGNER = "0x2222222222222222222222222222222222222222"
_HIST_NOW = datetime(2026, 9, 6, 12, 0, tzinfo=UTC)
_SNAP_FIELDS = ["address", "name", "max_fee_rate", "agent_expires_at_ms", "verified_at"]
_SNAP_KEYS = tuple(f"builder_{k}" for k in _SNAP_FIELDS)
_RT_SNAP = {"snapshot_follower": "snapshot", "cached_snapshot": "cached_snapshot"}
_RT_SNAP["refresh_snapshot"] = "refresh_snapshot"
_RT_REC = {"reconcile_follower": "reconcile", "pause_account": "pause"}
_RT_REC |= {"reconcile_account": "reconcile_account", "reconcile_all": "reconcile_all"}
_RT_REC |= {"emergency_account": "emergency", "emergency_all": "global_emergency"}
_RT_REC |= {"pause_entries": "pause_entries", "resume_entries": "resume_entries"}
_RT_REC["reopen_entries_while_paused"] = "reopen_entries_while_paused"
_RT_G1 = ("is_account_registered", "account_version", "permission_override_allowed")
_RT_GET = frozenset((*_RT_G1, "build_replacement_runtime", "refresh_builder_record"))
_RT_F1 = ("master_has_open_positions", "disconnect_called", "fail_resume")
_RT_F = dict.fromkeys((*_RT_F1, "permission_override", "recover_runtime"), False)
_RT_T = dict.fromkeys(("testnet", "ready", "admission_open", "control_report_success"), True)


class FakeRegistry:
    def __init__(self, account_ids: set[str] | tuple[str, ...] = ()) -> None:
        self.account_ids = set(account_ids)

    def get(self, aid: str) -> object | None:
        return object() if aid in self.account_ids else None


class FakeCredentials:
    def __init__(
        self,
        signers: Mapping[str, str] | None = None,
        *,
        default_signer: str = _SIGNER,
        strict: bool = False,
    ) -> None:
        self._signers, self._default, self._strict = dict(signers or {}), default_signer, strict

    def identity(self, aid: str) -> SimpleNamespace:
        if aid in self._signers:
            return SimpleNamespace(signer=self._signers[aid])
        if self._strict:
            raise KeyError(aid)
        return SimpleNamespace(signer=self._default)


class FakeCreds(FakeCredentials):
    def __init__(self, signers: Mapping[str, str]) -> None:
        super().__init__(signers, strict=True)


class FakeAccounts:
    def __init__(self, rows: dict[str, dict[str, Any]]) -> None:
        self._rows = rows

    async def get(self, aid: str) -> dict[str, Any] | None:
        return self._rows.get(aid)

    async def clear_builder_snapshot(self, aid: str) -> None:
        if (row := self._rows.get(aid)) is not None:
            for k in _SNAP_KEYS:
                row[k] = None


class FakeValidations:
    def __init__(self, rows: dict[str, Any]) -> None:
        self._rows = rows

    async def get(self, aid: str) -> Any | None:
        return self._rows.get(aid)


class FakeOnboarding:
    def __init__(self) -> None:
        self.connected, self.replaced, self.events, self.fail_replace = [], [], [], False

    def _res(self, req: Any) -> DirectOnboardingResult:
        h = (f"tg-{req.telegram_user_id}", "0x1111…1111", "0x2222…2222", "ONE_WAY")
        return DirectOnboardingResult(*h, (), 0, Decimal(0), True)

    async def onboard(self, req: Any) -> DirectOnboardingResult:
        self.connected.append(req)
        return self._res(req)

    async def preflight(self, req: Any) -> SimpleNamespace:
        self.events.append("preflight")
        return SimpleNamespace(request=req)

    async def replace(self, req: Any, *, preflight: Any) -> DirectOnboardingResult:
        self.events.append("replace")
        self.replaced.append(req)
        if self.fail_replace:
            raise RuntimeError("replace failed")
        return self._res(req)


class FakeLifecycle:
    def __init__(self, runtime: Any) -> None:
        self.runtime, self.safe, self.published, self.unpublished = runtime, True, [], False

    async def assert_safe_to_remove(self) -> None:
        self.runtime.events.append("safe")
        if not self.safe:
            raise RuntimeError("account is not safe")

    async def publish_replacement(self, repl: Any) -> None:
        self.runtime.events.append("publish")
        self.published.append(repl)

    async def unpublish_after_commit(self) -> None:
        self.runtime.events.append("unpublish")
        self.unpublished = True


class FakeEmergencyController:
    def __init__(self) -> None:
        self.account_calls, self.global_calls, self.success = [], [], True

    async def emergency_account(self, aid: str, *, operation_id: str | None = None) -> Any:
        self.account_calls.append((aid, operation_id))
        return SimpleNamespace(success=self.success)

    async def emergency_global(self, aids: Any, *, operation_id: str | None = None) -> Any:
        self.global_calls.append((tuple(aids), operation_id))
        return SimpleNamespace(success=self.success)


class FakeRuntime:
    """Configurable Stage2RuntimeAdapter double for application service unit tests."""

    def __init__(self, db: Database, *, registered: set[str] | None = None) -> None:
        reg = FakeRegistry({"tg-7"} if registered is None else registered)
        a = {"db": db, "settings": SettingsRepo(db), "follower_registry": reg}
        b = {"credentials": FakeCredentials(), "actions": [], "events": []}
        c = {"lifecycle": FakeLifecycle(self), "emergency_controller": FakeEmergencyController()}
        d = {"fail_resume_safety": None, "permission_refresh_calls": 0}
        e = {"permission_refresh_error": None, "account_version_value": "credentials-v1"}
        self.__dict__.update({**_RT_T, **_RT_F, **a, **b, **c, **d, **e})

    def __getattr__(self, name: str) -> Any:
        if name in _RT_SNAP:

            async def _snap(aid: str) -> dict[str, Any]:
                self.actions.append((_RT_SNAP[name], aid))
                return {"positions": {}, "open_orders": []}

            return _snap
        if name in _RT_REC:

            async def _rec(*args: Any, **kw: Any) -> None:
                rec_args = () if name == "pause_entries" else (*args, *kw.values())
                self.actions.append((_RT_REC[name], *rec_args))
                if "entries" in name:
                    self.admission_open = True

            return _rec
        if name in _RT_GET:

            async def _get(*args: Any) -> Any:
                if name == "is_account_registered":
                    return self.follower_registry.get(args[0]) is not None
                if name == "account_version":
                    return self.account_version_value
                if name == "permission_override_allowed":
                    return self.permission_override
                if name == "refresh_builder_record":
                    return [_fac.make_builder_dto()]
                return object()

            return _get
        raise AttributeError(name)

    async def recover_account_runtime(self, aid: str, uaddr: str, saddr: str) -> bool:
        self.actions.append(("recover_runtime", aid, uaddr, saddr))
        if not self.recover_runtime:
            return False
        self.follower_registry.account_ids.add(aid)
        return True

    async def validate_resume_safety(self, aid: str, snapshot: Any) -> None:
        self.actions.append(("resume_safety", aid))
        if self.fail_resume_safety is not None:
            raise self.fail_resume_safety

    async def refresh_agent_permission(self, aid: str) -> Any:
        self.permission_refresh_calls += 1
        if self.permission_refresh_error is not None:
            raise self.permission_refresh_error
        kw = {"signer": _SIGNER, "expired_ms": 2_000_000_000_000, "ip_whitelist": "127.0.0.1/32"}
        return _fac.make_agent_validation(**kw)

    async def resume_account(self, aid: str) -> None:
        self.actions.append(("resume", aid))
        if self.fail_resume:
            raise RuntimeError("resume failed")

    async def disconnect_account(self, aid: str) -> None:
        self.disconnect_called = True
        self.actions.append(("disconnect", aid))
        await self.db.execute_write("UPDATE accounts SET enabled=0 WHERE id=?", (aid,))

    def follower_lifecycle(self, aid: str) -> Any:
        @asynccontextmanager
        async def _ctx() -> AsyncIterator[FakeLifecycle]:
            yield self.lifecycle

        return _ctx()

    async def commit_disconnect(self, aid: str) -> None:
        await self.disconnect_account(aid)
        sql = "UPDATE copy_settings SET enabled=0, allow_new_entries=0 WHERE account_id=?"
        await self.db.execute_write(sql, (aid,))


class FakeHistoryRuntime:
    def __init__(self, db: Database, *, now: datetime = _HIST_NOW) -> None:
        self.db, self.testnet = db, True
        self.cfg = SimpleNamespace(reconcile_interval_s=15, fee_buffer_pct="0.001")
        self.snapshot: dict[str, Any] | None = {"positions": {}, "available_usdt": "1240"}
        self.snapshot_at, self.refresh_calls, self.assets = now, 0, {"BTCUSDT": "BTC"}
        self.release = asyncio.Event()
        self.release.set()

    async def cached_snapshot(self, aid: str) -> Any:
        return None if self.snapshot is None else (self.snapshot, self.snapshot_at)

    async def refresh_snapshot(self, aid: str) -> Any:
        self.refresh_calls += 1
        await self.release.wait()
        return None if self.snapshot is None else (self.snapshot, self.snapshot_at)

    async def symbol_assets(self, aid: str, symbols: list[str]) -> dict[str, str | None]:
        return {s: self.assets.get(s) for s in symbols}


class FakeResponse:
    def __init__(self, status: int = 200, body: Any = None, text: str = "raw-body") -> None:
        self.status_code = status
        self._body = {"msg": "success"} if body is None else body
        self.text = text

    def json(self) -> object:
        return self._body


class FakeHTTP:
    def __init__(self, response: FakeResponse | None = None, *, error: Any = None) -> None:
        self.response, self.error, self.posted_urls = response or FakeResponse(), error, []

    async def post(self, url: str, content: bytes = b"") -> FakeResponse:
        self.posted_urls.append(url)
        if self.error is not None:
            raise self.error
        return self.response


class FakeLimiter:
    async def acquire_request(self, weight: int) -> None: ...

    async def acquire_order(self, account_id: str) -> None: ...


class FakeBuilderStore:
    def __init__(self, conflict: str | None = None, **kw: Any) -> None:
        self.conflict, self.commit_error = conflict, kw.get("commit_error", False)
        self.ctx, self.version = kw.get("reauth_ctx"), kw.get("version", "v1")
        self.commits: list[Any] = []
        self.attempts: dict[int, BuilderOnboardingAttempt] = {}

    async def find_identity_conflict(self, uid: int, addr: str) -> str | None:
        return self.conflict

    async def commit_onboarding(self, payload: Any) -> None:
        if self.commit_error:
            raise RuntimeError("store down")
        self.commits.append(payload)

    async def get_reauthorize_context(self, uid: int) -> Any:
        return self.ctx

    async def account_version(self, aid: str) -> str:
        return self.version

    async def commit_reauthorization(self, **kw: Any) -> None:
        if kw.get("expected_version") != self.version:
            raise ValueError("stale version")
        self.commits.append(kw)

    async def get_builder_attempt(self, uid: int) -> BuilderOnboardingAttempt | None:
        return self.attempts.get(uid)

    async def get_builder_attempt_by_pending_id(self, pid: str) -> BuilderOnboardingAttempt | None:
        return next((a for a in self.attempts.values() if a.pending_id == pid), None)

    async def save_builder_attempt(self, att: BuilderOnboardingAttempt) -> None:
        self.attempts[att.telegram_user_id] = att

    async def update_builder_attempt_state(
        self, pid: str, state: str, *, last_error_code: str | None = None
    ) -> bool:
        if (att := await self.get_builder_attempt_by_pending_id(pid)) is None:
            return False
        att.state, att.last_error_code = state, last_error_code
        return True

    async def delete_builder_attempt(self, uid: int) -> bool:
        return self.attempts.pop(uid, None) is not None

    async def delete_builder_attempt_by_pending_id(self, pid: str) -> bool:
        att = await self.get_builder_attempt_by_pending_id(pid)
        return att is not None and self.attempts.pop(att.telegram_user_id, None) is not None

    async def cleanup_expired_prepared_attempts(self, now_ms: int) -> int:
        n = len(self.attempts)
        for u, a in list(self.attempts.items()):
            if a.state == "PREPARED" and a.approval_deadline_ms < now_ms:
                del self.attempts[u]
        return n - len(self.attempts)


class FakeBuilderClient:
    def __init__(self, *, require_ephemeral_prefix: bool = False) -> None:
        self.require_ephemeral_prefix = require_ephemeral_prefix
        self.agent_record: Any = _fac.make_agent_dto()
        self.builder_records: Any = [_fac.make_builder_dto()]
        self.balances, self.positions = [_fac.make_balance_dto()], [_fac.make_position()]
        self.open_orders_result, self.dual_side_position, self.seen_ids = [], False, []

    def _read(self, aid: str, val: Any) -> Any:
        self.seen_ids.append(aid)
        if self.require_ephemeral_prefix:
            assert aid.startswith(EPHEMERAL_PREFIX)
        if isinstance(val, Exception):
            raise val
        return val

    async def agent(self, aid: str) -> Any:
        return self._read(aid, self.agent_record)

    async def builder(self, aid: str) -> Any:
        return self._read(aid, self.builder_records)

    async def balance(self, aid: str) -> list[Any]:
        return list(self.balances)

    async def position_risk(self, aid: str) -> list[Any]:
        return list(self.positions)

    async def open_orders(self, aid: str) -> list[Any]:
        return list(self.open_orders_result)

    async def get_position_mode(self, aid: str) -> bool:
        return self.dual_side_position
