"""System status, readiness/heartbeat evaluation, and copy-state verdict rules."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from copytradeaster.application import audit as _a
from copytradeaster.application import models as m
from copytradeaster.application.audit import _is_false, _is_true, _row_value, safe_boundary
from copytradeaster.application.permissions import PermissionsMixin
from copytradeaster.onboarding.models import mask_address

ROUTINE_MAINTENANCE_REASONS = frozenset(
    {
        "periodic-snapshot",
        "master-dirty",
        "stream-connected",
        "stream-disconnected",
        "stream-reconnecting",
        "stream-startup-timeout",
        "master-changed-before-ready",
        "master-boundary-not-quiescent",
    }
)
ROUTINE_MAINTENANCE_PREFIXES = ("master-recovery:",)
ROUTINE_DEGRADED_GRACE_MS = 20_000


@dataclass(frozen=True, slots=True)
class _StatusFacts:
    usable: bool
    rejected: bool
    copy_state: m.CopyState
    system_state: m.SystemState
    snapshot_present: bool
    refresh_failed: bool
    cache_expired: bool
    captured_at_present: bool
    permissions_state: m.PermissionsState
    signed_refresh_failed: bool


@dataclass(frozen=True, slots=True)
class StatusRule:
    predicate: Callable[[_StatusFacts], bool]
    state: m.StatusState
    reason: m.StatusReason
    remediation: m.StatusRemediation | None


_SR = StatusRule
_BLK, _DEG, _STL = m.StatusState.BLOCKED, m.StatusState.DEGRADED, m.StatusState.STALE
_BOT, _REF = m.StatusRemediation.OPEN_BOT, m.StatusRemediation.REFRESH
_R, _CS, _SS, _PS = m.StatusReason, m.CopyState, m.SystemState, m.PermissionsState
STATUS_RULES: tuple[StatusRule, ...] = (
    _SR(lambda f: not f.usable, _BLK, _R.ACCOUNT_DISCONNECTED, _BOT),
    _SR(lambda f: f.rejected, _BLK, _R.PERMISSION_INVALID, _BOT),
    _SR(lambda f: f.copy_state is _CS.BLOCKED, _BLK, _R.COPY_BLOCKED, _BOT),
    _SR(lambda f: f.system_state is _SS.DEGRADED, _DEG, _R.SYSTEM_DEGRADED, _REF),
    _SR(lambda f: f.copy_state is _CS.DEGRADED, _DEG, _R.COPY_DEGRADED, _REF),
    _SR(lambda f: f.system_state is _SS.STALE, _STL, _R.SYSTEM_STALE, _REF),
    _SR(lambda f: f.system_state is not _SS.READY, _STL, _R.SYSTEM_NOT_READY, _REF),
    _SR(lambda f: not f.snapshot_present, _STL, _R.SNAPSHOT_MISSING, _REF),
    _SR(lambda f: f.refresh_failed, _STL, _R.ASTER_UNAVAILABLE, _REF),
    _SR(lambda f: f.cache_expired or not f.captured_at_present, _STL, _R.SNAPSHOT_STALE, _REF),
    _SR(lambda f: f.permissions_state is _PS.UNAVAILABLE, _STL, _R.PERMISSION_UNAVAILABLE, _REF),
    _SR(
        lambda f: f.permissions_state is _PS.STALE and f.signed_refresh_failed,
        _STL,
        _R.PERMISSION_STALE,
        _REF,
    ),
    _SR(lambda f: f.copy_state not in (_CS.ACTIVE, _CS.PAUSED), _BLK, _R.COPY_BLOCKED, _BOT),
)


def _evaluate_status(
    facts: _StatusFacts,
) -> tuple[m.StatusState, m.StatusReason, m.StatusRemediation | None]:
    for rule in STATUS_RULES:
        if rule.predicate(facts):
            return rule.state, rule.reason, rule.remediation
    return m.StatusState.READY, m.StatusReason.NONE, None


class StatusMixin(PermissionsMixin):
    async def _flag(self, key: str, default: Any = None) -> Any:
        res = await self._call_optional(self._settings, "get_flag", key)
        return default if res is _a._MISSING else res

    async def _set_flag(self, key: str, value: str) -> None:
        await self._call_required(self._settings, "set_flag", key, value)

    async def _system_state(self) -> m.SystemState:
        try:
            if _is_true(await self._flag("degraded_active")):
                return _SS.DEGRADED
            return await self._readiness_state()
        except Exception:
            return _SS.UNKNOWN

    async def _readiness_state(self, *, honour_not_ready: bool = True) -> m.SystemState:
        ready = await self._flag("ready")
        if _is_true(ready) or not honour_not_ready:
            return await self._heartbeat_state()
        if _is_false(ready):
            return _SS.UNKNOWN
        return _SS.READY if getattr(self._runtime, "ready", _a._MISSING) is True else _SS.UNKNOWN

    async def _heartbeat_state(self) -> m.SystemState:
        if hb := await self._flag("heartbeat_at"):
            try:
                age_ms = max(int(time.time() * 1000) - int(hb), 0)
                iv = int(getattr(getattr(self._runtime, "cfg", None), "reconcile_interval_s", 15))
                if age_ms > max(2 * iv, 30) * 1000:
                    return _SS.STALE
            except (TypeError, ValueError):
                return _SS.STALE
        return _SS.READY

    async def _presentation_state(self) -> m.SystemState:
        if (state := await self._system_state()) is not _SS.DEGRADED:
            return state
        try:
            reason = str(await self._flag("degraded_reason") or "").strip().lower()
            routine = reason in ROUTINE_MAINTENANCE_REASONS or reason.startswith(
                ROUTINE_MAINTENANCE_PREFIXES
            )
            if not routine or await self._degraded_episode_exceeded_grace():
                return state
            return await self._readiness_state(honour_not_ready=False)
        except Exception:
            return state

    async def _degraded_episode_exceeded_grace(self) -> bool:
        ms = _a._int_or_none(await self._flag("degraded_since"))
        return bool(ms and int(time.time() * 1000) - ms > ROUTINE_DEGRADED_GRACE_MS)

    async def _copy_state_and_message(
        self, account_id: str, account_row: Any, system_state: m.SystemState
    ) -> tuple[m.CopyState, str | None]:
        pol = await self._call_optional(self._settings, "get_policy", account_id)
        pol_ok = pol not in (_a._MISSING, None) and _is_true(_row_value(pol, "enabled", 0))
        disc = not _is_true(_row_value(account_row, "enabled", 0)) or (
            str(_row_value(account_row, "execution_mode", "REAL") or "REAL") != "REAL"
        )
        emerg = _is_true(await self._flag("emergency_active"))
        gpaused = _is_false(await self._flag("allow_new_entries", "true"))
        paused = not _is_true(_row_value(pol, "allow_new_entries", 0))
        for matched, cstate, msg in (
            (disc, _CS.EMPTY, "account is disconnected; connect credentials to continue"),
            (not pol_ok, _CS.BLOCKED, "account policy is unavailable"),
            (system_state is _SS.DEGRADED, _CS.DEGRADED, "runtime requires attention"),
            (emerg, _CS.PAUSED, "global emergency is active"),
            (gpaused, _CS.PAUSED, "global pause is active"),
            (paused, _CS.PAUSED, "new entries are paused"),
        ):
            if matched:
                return cstate, msg
        return _CS.ACTIVE, None

    async def _status_permission(
        self, account_id: str, *, refresh: bool
    ) -> tuple[m.PermissionSummary, datetime | None, bool, bool]:
        rejected = False
        if refresh:
            try:
                return *(await self._permission(account_id, refresh=True)), True, False
            except m.StaleOperationError:
                rejected = True
            except m.ServiceUnavailableError:
                pass
        return *(await self._permission(account_id)), False, rejected

    @safe_boundary("status is unavailable")
    async def status(self, user_id: int, refresh: bool = False) -> m.StatusDTO:
        _, aid, row, sys_st = await self._account_view_context(user_id)
        if aid is None:
            return m.StatusDTO(
                _BLK,
                sys_st,
                _CS.EMPTY,
                m.AsterState.BLOCKED,
                _PS.UNAVAILABLE,
                reason=_R.ACCOUNT_NOT_CONNECTED,
                remediation=_BOT,
            )
        usable = (
            _is_true(_row_value(row, "enabled", 0))
            and await self._runtime_registered(aid)
            and str(_row_value(row, "execution_mode", "REAL") or "REAL") == "REAL"
        )
        cstate, _ = await self._copy_state_and_message(aid, row, sys_st)
        snap, ts, failed = await self._snapshot_with_fallback(aid, refresh=refresh)
        expired = self._snapshot_cache_expired(ts)
        fresh = self._snapshot_freshness(snap, ts) is m.SnapshotFreshness.FRESH and not failed
        aster = (
            m.AsterState.BLOCKED
            if not usable
            else m.AsterState.UNKNOWN
            if snap is None
            else m.AsterState.STALE
            if not fresh
            else m.AsterState.OK
        )
        perm, checked_at, fresh_signed, rejected = await self._status_permission(
            aid, refresh=refresh
        )
        val_row = await self._validation_row(aid)
        exp_ms = _a._int_or_none(_row_value(val_row, "expired_ms", 0)) or 0
        now = self._now()
        warn_ok = perm.warning is None or (
            perm.warning == "permission_check_override" and await self._override_allowed(aid)
        )
        base_ok = val_row is not None and self._permission_triple_ok(perm) and warn_ok
        signed_failed = refresh and not fresh_signed and not rejected
        chk_fresh = checked_at is not None and (
            fresh_signed or (now - checked_at).total_seconds() <= self._permission_ttl
        )
        valid_perm = (
            base_ok and exp_ms > int(now.timestamp() * 1000) and chk_fresh and not signed_failed
        )
        pstate = (
            _PS.BLOCKED
            if rejected
            else _PS.VALID
            if valid_perm
            else _PS.STALE
            if base_ok
            else _PS.UNAVAILABLE
        )
        ev = [t for t in (ts, checked_at) if t is not None]
        last_chk = min(ev) if ev else None
        age_s = None if last_chk is None else max(int((now - last_chk).total_seconds()), 0)
        facts = _StatusFacts(
            usable,
            rejected,
            cstate,
            sys_st,
            snap is not None,
            failed,
            expired,
            ts is not None,
            pstate,
            signed_failed,
        )
        state, reason, rem = _evaluate_status(facts)
        return m.StatusDTO(
            state,
            sys_st,
            cstate,
            aster,
            pstate,
            mask_address(str(_row_value(row, "user_address", ""))),
            await self._identity(aid),
            self._position_count(snap),
            perm,
            ts,
            last_chk,
            age_s,
            reason,
            rem,
            await self._builder_verified(aid),
        )
