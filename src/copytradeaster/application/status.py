"""System status, readiness/heartbeat evaluation, permissions, and network guards."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from copytradeaster.application.audit import (
    _MISSING,
    _SAFE_ERRORS,
    MAINNET_REST_URL,
    MAINNET_WS_URL,
    ROUTINE_DEGRADED_GRACE_MS,
    TESTNET_REST_URL,
    TESTNET_WS_URL,
    _as_datetime,
    _is_false,
    _is_routine_maintenance,
    _is_true,
    _maybe_await,
    _row_bool,
    _row_value,
)
from copytradeaster.application.models import (
    AsterState,
    CopyState,
    PermissionsState,
    PermissionSummary,
    ServiceUnavailableError,
    StaleOperationError,
    StatusDTO,
    StatusReason,
    StatusRemediation,
    StatusState,
    SystemState,
)
from copytradeaster.aster.trading_api import AsterError
from copytradeaster.onboarding.errors import OnboardingError
from copytradeaster.onboarding.models import mask_address
from copytradeaster.storage.repositories import AgentValidation


@dataclass(frozen=True, slots=True)
class _CopyStateFacts:
    account_enabled: bool
    execution_mode: str
    policy_enabled: bool
    degraded: bool
    global_emergency: bool
    global_pause: bool
    policy_allow_entries: bool


@dataclass(frozen=True, slots=True)
class _CopyStateRule:
    predicate: Callable[[_CopyStateFacts], bool]
    copy_state: CopyState
    message: str | None


_COPY_STATE_RULES: tuple[_CopyStateRule, ...] = (
    _CopyStateRule(
        lambda f: not f.account_enabled or f.execution_mode != "REAL",
        CopyState.EMPTY,
        "account is disconnected; connect credentials to continue",
    ),
    _CopyStateRule(
        lambda f: not f.policy_enabled,
        CopyState.BLOCKED,
        "account policy is unavailable",
    ),
    _CopyStateRule(
        lambda f: f.degraded,
        CopyState.DEGRADED,
        "runtime requires attention",
    ),
    _CopyStateRule(
        lambda f: f.global_emergency,
        CopyState.PAUSED,
        "global emergency is active",
    ),
    _CopyStateRule(
        lambda f: f.global_pause,
        CopyState.PAUSED,
        "global pause is active",
    ),
    _CopyStateRule(
        lambda f: not f.policy_allow_entries,
        CopyState.PAUSED,
        "new entries are paused",
    ),
)


@dataclass(frozen=True, slots=True)
class _StatusFacts:
    usable: bool
    rejected: bool
    copy_state: CopyState
    system_state: SystemState
    snapshot_present: bool
    refresh_failed: bool
    cache_expired: bool
    captured_at_present: bool
    permissions_state: PermissionsState
    signed_refresh_failed: bool


@dataclass(frozen=True, slots=True)
class StatusRule:
    """Ordered verdict rule for System Status (blocked -> degraded -> stale -> ready)."""

    predicate: Callable[[_StatusFacts], bool]
    state: StatusState
    reason: StatusReason
    remediation: StatusRemediation | None


# Ordered precedence: blocked -> degraded -> stale -> ready.
# Note: a redundant ``permissions_state is PermissionsState.BLOCKED`` rule is
# deliberately absent because ``rejected`` already maps to PERMISSION_INVALID.
STATUS_RULES: tuple[StatusRule, ...] = (
    StatusRule(
        lambda f: not f.usable,
        StatusState.BLOCKED,
        StatusReason.ACCOUNT_DISCONNECTED,
        StatusRemediation.OPEN_BOT,
    ),
    StatusRule(
        lambda f: f.rejected,
        StatusState.BLOCKED,
        StatusReason.PERMISSION_INVALID,
        StatusRemediation.OPEN_BOT,
    ),
    StatusRule(
        lambda f: f.copy_state is CopyState.BLOCKED,
        StatusState.BLOCKED,
        StatusReason.COPY_BLOCKED,
        StatusRemediation.OPEN_BOT,
    ),
    StatusRule(
        lambda f: f.system_state is SystemState.DEGRADED,
        StatusState.DEGRADED,
        StatusReason.SYSTEM_DEGRADED,
        StatusRemediation.REFRESH,
    ),
    StatusRule(
        lambda f: f.copy_state is CopyState.DEGRADED,
        StatusState.DEGRADED,
        StatusReason.COPY_DEGRADED,
        StatusRemediation.REFRESH,
    ),
    StatusRule(
        lambda f: f.system_state is SystemState.STALE,
        StatusState.STALE,
        StatusReason.SYSTEM_STALE,
        StatusRemediation.REFRESH,
    ),
    StatusRule(
        lambda f: f.system_state is not SystemState.READY,
        StatusState.STALE,
        StatusReason.SYSTEM_NOT_READY,
        StatusRemediation.REFRESH,
    ),
    StatusRule(
        lambda f: not f.snapshot_present,
        StatusState.STALE,
        StatusReason.SNAPSHOT_MISSING,
        StatusRemediation.REFRESH,
    ),
    StatusRule(
        lambda f: f.refresh_failed,
        StatusState.STALE,
        StatusReason.ASTER_UNAVAILABLE,
        StatusRemediation.REFRESH,
    ),
    StatusRule(
        lambda f: f.cache_expired or not f.captured_at_present,
        StatusState.STALE,
        StatusReason.SNAPSHOT_STALE,
        StatusRemediation.REFRESH,
    ),
    StatusRule(
        lambda f: f.permissions_state is PermissionsState.UNAVAILABLE,
        StatusState.STALE,
        StatusReason.PERMISSION_UNAVAILABLE,
        StatusRemediation.REFRESH,
    ),
    # A verification that was just attempted and failed is a real answer; merely
    # aged evidence is not, because the cached triple stays valid on screen
    # while carrying its age and re-verifying on open.
    StatusRule(
        lambda f: f.permissions_state is PermissionsState.STALE and f.signed_refresh_failed,
        StatusState.STALE,
        StatusReason.PERMISSION_STALE,
        StatusRemediation.REFRESH,
    ),
    StatusRule(
        lambda f: f.copy_state not in (CopyState.ACTIVE, CopyState.PAUSED),
        StatusState.BLOCKED,
        StatusReason.COPY_BLOCKED,
        StatusRemediation.OPEN_BOT,
    ),
)


def _evaluate_status(
    facts: _StatusFacts,
) -> tuple[StatusState, StatusReason, StatusRemediation | None]:
    for rule in STATUS_RULES:
        if rule.predicate(facts):
            return rule.state, rule.reason, rule.remediation
    return StatusState.READY, StatusReason.NONE, None


def _is_official_mainnet_cfg(cfg: Any) -> bool:
    if not _is_true(getattr(cfg, "allow_mainnet", False)):
        return False
    profile = getattr(cfg, "network_profile", None)
    if profile is not None and bool(getattr(profile, "is_mainnet", False)):
        return True
    rest = str(getattr(cfg, "rest_base_url", "")).rstrip("/")
    ws = str(getattr(cfg, "ws_user_base", "")).rstrip("/")
    return rest == MAINNET_REST_URL and ws == MAINNET_WS_URL


class StatusMixin:
    """Readiness, heartbeat, permissions, network guards, and System Status."""

    async def _flag(self, key: str, default: Any = None) -> Any:
        result = await self._call_optional(self._settings, "get_flag", key)
        return default if result is _MISSING else result

    async def _set_flag(self, key: str, value: str) -> None:
        await self._call_required(self._settings, "set_flag", key, value)

    async def _system_state(self) -> SystemState:
        try:
            degraded = await self._flag("degraded_active")
            if _is_true(degraded):
                return SystemState.DEGRADED
            return await self._readiness_state()
        except Exception:
            return SystemState.UNKNOWN

    async def _readiness_state(self, *, honour_not_ready: bool = True) -> SystemState:
        """READY/STALE/UNKNOWN ladder, ignoring the degraded latch."""
        ready = await self._flag("ready")
        if _is_true(ready):
            return await self._heartbeat_state()
        if honour_not_ready and _is_false(ready):
            return SystemState.UNKNOWN
        if not honour_not_ready:
            return await self._heartbeat_state()
        marker = getattr(self._runtime, "ready", _MISSING)
        if marker is True:
            return SystemState.READY
        return SystemState.UNKNOWN

    async def _heartbeat_state(self) -> SystemState:
        """Alive-and-publishing verdict; a dead heartbeat is real staleness."""
        heartbeat = await self._flag("heartbeat_at")
        if heartbeat:
            try:
                age_ms = max(int(time.time() * 1000) - int(heartbeat), 0)
                interval = int(
                    getattr(getattr(self._runtime, "cfg", None), "reconcile_interval_s", 15)
                )
                if age_ms > max(2 * interval, 30) * 1000:
                    return SystemState.STALE
            except (TypeError, ValueError):
                return SystemState.STALE
        return SystemState.READY

    async def _presentation_state(self) -> SystemState:
        """System state as a user should read it."""
        state = await self._system_state()
        if state is not SystemState.DEGRADED:
            return state
        try:
            reason = str(await self._flag("degraded_reason") or "").strip().lower()
            if not _is_routine_maintenance(reason):
                return state
            if await self._degraded_episode_exceeded_grace():
                return state
            return await self._readiness_state(honour_not_ready=False)
        except Exception:  # noqa: BLE001 - presentation never fails a read
            return state

    async def _degraded_episode_exceeded_grace(self) -> bool:
        """Has this degraded episode lasted longer than routine churn can?"""
        since = await self._flag("degraded_since")
        if not since:
            return False
        try:
            started_ms = int(since)
        except (TypeError, ValueError):
            return False
        return int(time.time() * 1000) - started_ms > ROUTINE_DEGRADED_GRACE_MS

    async def _environment_name(self) -> str:
        """Active Aster network environment ('testnet' or 'mainnet', SEC-03)."""
        check = self._testnet_check
        if check is not None:
            result = check() if callable(check) else check
            return "testnet" if _is_true(await _maybe_await(result)) else "mainnet"
        cfg = getattr(self._runtime, "cfg", None)
        if cfg is not None:
            profile = getattr(cfg, "network_profile", None)
            if profile is not None:
                name = str(getattr(profile, "name", "") or "").strip().lower()
                if name in {"testnet", "mainnet"}:
                    return name
            is_testnet = getattr(cfg, "is_testnet", None)
            if isinstance(is_testnet, bool):
                return "testnet" if is_testnet else "mainnet"
            rest = str(getattr(cfg, "rest_base_url", "")).rstrip("/")
            return "testnet" if rest == TESTNET_REST_URL else "mainnet"
        marker = getattr(self._runtime, "testnet", _MISSING)
        return "testnet" if marker is not _MISSING and _is_true(marker) else "mainnet"

    async def _ensure_testnet(self) -> None:
        """Validate official network runtime boundary (SEC-03 fail-closed)."""
        check = self._testnet_check
        if check is not None:
            result = check() if callable(check) else check
            if not _is_true(await _maybe_await(result)):
                raise ServiceUnavailableError("testnet runtime is required")
            return
        cfg = getattr(self._runtime, "cfg", None)
        if cfg is not None:
            if _is_official_mainnet_cfg(cfg):
                return
            rest = str(getattr(cfg, "rest_base_url", "")).rstrip("/")
            ws = str(getattr(cfg, "ws_user_base", "")).rstrip("/")
            if rest == TESTNET_REST_URL and ws == TESTNET_WS_URL:
                return
            raise ServiceUnavailableError("testnet runtime is required")
        marker = getattr(self._runtime, "testnet", _MISSING)
        if marker is not _MISSING and _is_true(marker):
            return
        raise ServiceUnavailableError("testnet runtime is required")

    async def _require_testnet_only_direct_onboarding(self) -> None:
        """Permanent mainnet lock-out for Direct Agent key chat onboarding (SEC-13).

        Unlike ``_ensure_testnet``, this guard NEVER permits mainnet even when
        ``CT_ALLOW_MAINNET=true`` is explicitly enabled: mainnet onboarding must
        use the Mini App EIP-712 ApproveAgent flow so raw Agent private keys
        never transit Telegram chat.
        """
        check = self._testnet_check
        if check is not None:
            result = check() if callable(check) else check
            if not _is_true(await _maybe_await(result)):
                raise ServiceUnavailableError("direct onboarding is testnet-only")
        cfg = getattr(self._runtime, "cfg", None)
        if cfg is not None:
            profile = getattr(cfg, "network_profile", None)
            if profile is not None and bool(getattr(profile, "is_mainnet", False)):
                raise ServiceUnavailableError("direct onboarding is testnet-only")
            if getattr(cfg, "is_testnet", None) is False:
                raise ServiceUnavailableError("direct onboarding is testnet-only")
            rest = str(getattr(cfg, "rest_base_url", "")).rstrip("/")
            ws = str(getattr(cfg, "ws_user_base", "")).rstrip("/")
            if rest == TESTNET_REST_URL and ws == TESTNET_WS_URL:
                return
            raise ServiceUnavailableError("direct onboarding is testnet-only")
        if check is not None:
            return
        marker = getattr(self._runtime, "testnet", _MISSING)
        if marker is not _MISSING and _is_true(marker):
            return
        raise ServiceUnavailableError("direct onboarding is testnet-only")

    async def _ensure_ready(self) -> None:
        ready = await self._flag("ready", _MISSING)
        if ready is not _MISSING and not _is_true(ready):
            raise ServiceUnavailableError("engine is not ready")
        marker = getattr(self._runtime, "ready", _MISSING)
        if marker is not _MISSING and not _is_true(marker):
            raise ServiceUnavailableError("engine is not ready")

    async def _validation_row(self, account_id: str) -> Any | None:
        result = await self._call_optional(self._validations, "get", account_id)
        return None if result is _MISSING else result

    async def _refresh_permission_snapshot(self, account_id: str) -> None:
        """Refresh and persist one signed Agent permission snapshot."""
        try:
            record = await self._call_required(
                self._runtime, "refresh_agent_permission", account_id
            )
            if not isinstance(record, AgentValidation):
                raise ValueError("signed permission adapter returned an invalid record")
            signer = record.signer_address
            if not isinstance(signer, str) or not signer.strip():
                raise ValueError("missing signer")
            if record.can_read is not True or record.can_perp_trade is not True:
                raise ValueError("insufficient agent permissions")
            if record.can_withdraw is not False:
                raise ValueError("withdraw permission must be denied")
            expiry = int(record.expired_ms)
            now_ms = int(self._now().timestamp() * 1000)
            if expiry <= now_ms:
                raise ValueError("agent permission is expired")
            persisted = AgentValidation(
                signer_address=signer.strip(),
                can_read=True,
                can_perp_trade=True,
                can_withdraw=False,
                expired_ms=expiry,
                ip_whitelist=record.ip_whitelist,
                status=str(record.status),
                checked_at=self._now().isoformat(),
                last_error_code=None,
            )
            await self._call_required(self._validations, "upsert", account_id, validation=persisted)
        except _SAFE_ERRORS:
            raise
        except AsterError as exc:
            if exc.code in {-2015, -2016}:
                raise StaleOperationError("permission refresh was rejected") from None
            raise ServiceUnavailableError("signed Agent permission read is unavailable") from None
        except (OnboardingError, ValueError):
            raise StaleOperationError("permission refresh was rejected") from None
        except Exception:
            raise ServiceUnavailableError("signed Agent permission read is unavailable") from None

    async def _permission(
        self, account_id: str, *, refresh: bool = False
    ) -> tuple[PermissionSummary, datetime | None]:
        if refresh:
            await self._refresh_permission_snapshot(account_id)
        row = await self._validation_row(account_id)
        if row is None:
            return PermissionSummary(warning="permission_check_unavailable"), None
        status = str(_row_value(row, "status", "")).upper()
        warning = (
            "permission_check_override"
            if status == "VALID_OVERRIDE"
            else None
            if status in {"OK", "VALID", "CONFIRMED", "PASSED"}
            else "permission_check_pending"
        )
        checked_at = _as_datetime(_row_value(row, "checked_at"))
        return (
            PermissionSummary(
                can_read=_row_bool(row, "can_read"),
                can_perp_trade=_row_bool(row, "can_perp_trade"),
                can_withdraw=_row_bool(row, "can_withdraw"),
                whitelist_ok=(
                    True
                    if warning == "permission_check_override"
                    else None
                    if not _row_value(row, "ip_whitelist")
                    else warning is None
                ),
                checked_at=checked_at,
                warning=warning,
            ),
            checked_at,
        )

    async def _runtime_registered(self, account_id: str) -> bool:
        result = await self._call_optional(self._runtime, "is_account_registered", account_id)
        if result is _MISSING:
            raise ServiceUnavailableError("required application operation is unavailable")
        return bool(result)

    async def _account_version(self, account_id: str) -> str:
        value = await self._call_required(self._runtime, "account_version", account_id)
        if not isinstance(value, str) or not value:
            raise ServiceUnavailableError("account credential version is unavailable")
        return value

    async def _copy_state_and_message(
        self,
        account_id: str,
        account_row: Any,
        system_state: SystemState,
    ) -> tuple[CopyState, str | None]:
        """Shared Dashboard/Status copy-state semantics (single authority)."""
        policy = await self._call_optional(self._settings, "get_policy", account_id)
        policy_enabled = (
            policy is not _MISSING
            and policy is not None
            and _is_true(_row_value(policy, "enabled", 0))
        )
        facts = _CopyStateFacts(
            account_enabled=_is_true(_row_value(account_row, "enabled", 0)),
            execution_mode=str(_row_value(account_row, "execution_mode", "REAL") or "REAL"),
            policy_enabled=policy_enabled,
            degraded=system_state is SystemState.DEGRADED,
            global_emergency=_is_true(await self._flag("emergency_active")),
            global_pause=_is_false(await self._flag("allow_new_entries", "true")),
            policy_allow_entries=policy_enabled
            and _is_true(_row_value(policy, "allow_new_entries", 0)),
        )
        for rule in _COPY_STATE_RULES:
            if rule.predicate(facts):
                return rule.copy_state, rule.message
        return CopyState.ACTIVE, None

    async def _status_permission(
        self, account_id: str, *, refresh: bool
    ) -> tuple[PermissionSummary, datetime | None, bool, bool]:
        """Signed permission evidence for System Status."""
        if refresh:
            try:
                summary, checked_at = await self._permission(account_id, refresh=True)
            except StaleOperationError:
                summary, checked_at = await self._permission(account_id)
                return summary, checked_at, False, True
            except ServiceUnavailableError:
                summary, checked_at = await self._permission(account_id)
                return summary, checked_at, False, False
            return summary, checked_at, True, False
        summary, checked_at = await self._permission(account_id)
        return summary, checked_at, False, False

    async def status(self, user_id: int, refresh: bool = False) -> StatusDTO:
        """Authoritative read-only System Status (P2.5 control-plane slice)."""
        try:
            context = await self._context(user_id)
            account_id = str(context.account_id) if context.account_id else None
            system_state = await self._presentation_state()
            if account_id is None:
                return StatusDTO(
                    state=StatusState.BLOCKED,
                    system_state=system_state,
                    copy_state=CopyState.EMPTY,
                    aster_state=AsterState.BLOCKED,
                    permissions_state=PermissionsState.UNAVAILABLE,
                    reason=StatusReason.ACCOUNT_NOT_CONNECTED,
                    remediation=StatusRemediation.OPEN_BOT,
                )
            context, row, _ = await self._owned_account(
                user_id,
                account_id,
                allow_disabled=True,
            )
            account_masked = mask_address(str(_row_value(row, "user_address", "")))
            signer_masked = await self._identity(account_id)
            registered = await self._runtime_registered(account_id)
            execution_mode = str(_row_value(row, "execution_mode", "REAL") or "REAL")
            usable = (
                _is_true(_row_value(row, "enabled", 0)) and registered and execution_mode == "REAL"
            )
            copy_state, _ = await self._copy_state_and_message(account_id, row, system_state)

            snapshot: Any = None
            captured_at: datetime | None = None
            refresh_failed = False
            if refresh:
                try:
                    snapshot, captured_at = await self._snapshot(account_id, refresh=True)
                except _SAFE_ERRORS:
                    raise
                except Exception:
                    refresh_failed = True
                    snapshot, captured_at = await self._snapshot(account_id, refresh=False)
            else:
                snapshot, captured_at = await self._snapshot(account_id, refresh=False)

            snapshot_ttl_s = self._snapshot_ttl_seconds()
            cache_expired = captured_at is not None and (
                (self._now() - captured_at).total_seconds() > snapshot_ttl_s
            )
            snapshot_fresh = (
                snapshot is not None
                and captured_at is not None
                and not cache_expired
                and not refresh_failed
            )
            if not usable:
                aster_state = AsterState.BLOCKED
            elif snapshot is None:
                aster_state = AsterState.UNKNOWN
            elif not snapshot_fresh:
                aster_state = AsterState.STALE
            else:
                aster_state = AsterState.OK

            permission, checked_at, fresh_signed, rejected = await self._status_permission(
                account_id, refresh=refresh
            )
            validation_row = await self._validation_row(account_id)
            try:
                permission_expiry_ms = int(_row_value(validation_row, "expired_ms", 0))
            except (TypeError, ValueError):
                permission_expiry_ms = 0
            now = self._now()
            now_ms = int(now.timestamp() * 1000)
            override_raw = await self._call_optional(
                self._runtime, "permission_override_allowed", account_id
            )
            override_allowed = override_raw is not _MISSING and bool(override_raw)
            triple_ok = (
                permission.can_read is True
                and permission.can_perp_trade is True
                and permission.can_withdraw is False
            )
            warning_ok = permission.warning is None or (
                permission.warning == "permission_check_override" and override_allowed
            )
            evidence_ok = (
                validation_row is not None
                and triple_ok
                and permission_expiry_ms > now_ms
                and warning_ok
            )
            checked_fresh = checked_at is not None and (
                fresh_signed or (now - checked_at).total_seconds() <= self._permission_ttl
            )
            signed_refresh_failed = refresh and not fresh_signed and not rejected
            expired_only = (
                validation_row is not None
                and triple_ok
                and warning_ok
                and permission_expiry_ms <= now_ms
            )
            if rejected:
                permissions_state = PermissionsState.BLOCKED
            elif evidence_ok and checked_fresh and not signed_refresh_failed:
                permissions_state = PermissionsState.VALID
            elif evidence_ok or expired_only:
                permissions_state = PermissionsState.STALE
            else:
                permissions_state = PermissionsState.UNAVAILABLE

            evidences = [moment for moment in (captured_at, checked_at) if moment is not None]
            last_check_at = min(evidences) if evidences else None
            age_seconds = (
                None
                if last_check_at is None
                else max(int((now - last_check_at).total_seconds()), 0)
            )
            state, reason, remediation = _evaluate_status(
                _StatusFacts(
                    usable=usable,
                    rejected=rejected,
                    copy_state=copy_state,
                    system_state=system_state,
                    snapshot_present=snapshot is not None,
                    refresh_failed=refresh_failed,
                    cache_expired=cache_expired,
                    captured_at_present=captured_at is not None,
                    permissions_state=permissions_state,
                    signed_refresh_failed=signed_refresh_failed,
                )
            )
            return StatusDTO(
                state=state,
                system_state=system_state,
                copy_state=copy_state,
                aster_state=aster_state,
                permissions_state=permissions_state,
                account_masked=account_masked,
                signer_masked=signer_masked,
                positions_count=self._position_count(snapshot),
                permissions=permission,
                snapshot_captured_at=captured_at,
                last_check_at=last_check_at,
                age_seconds=age_seconds,
                reason=reason,
                remediation=remediation,
                builder_verified=await self._builder_verified(account_id),
            )
        except _SAFE_ERRORS:
            raise
        except Exception:
            raise ServiceUnavailableError("status is unavailable") from None
