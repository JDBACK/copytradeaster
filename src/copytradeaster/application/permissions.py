"""Network boundary guards, runtime registration, and Agent permission validation."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from copytradeaster.application import audit as _a
from copytradeaster.application import models as m
from copytradeaster.application.audit import _is_true, _maybe_await, _row_value
from copytradeaster.aster.trading_api import AsterError
from copytradeaster.onboarding.errors import OnboardingError
from copytradeaster.storage.repositories import AgentValidation

TESTNET_REST_URL = "https://fapi.asterdex-testnet.com"
TESTNET_WS_URL = "wss://fstream.asterdex-testnet.com/ws"
MAINNET_REST_URL = "https://fapi.asterdex.com"
MAINNET_WS_URL = "wss://fstream.asterdex.com/ws"
_OK_PERM_STATUSES = frozenset({"OK", "VALID", "CONFIRMED", "PASSED"})


def _is_official_urls(cfg: Any, rest_url: str, ws_url: str) -> bool:
    return (
        str(getattr(cfg, "rest_base_url", "")).rstrip("/") == rest_url
        and str(getattr(cfg, "ws_user_base", "")).rstrip("/") == ws_url
    )


def _is_official_mainnet_cfg(cfg: Any) -> bool:
    if not _is_true(getattr(cfg, "allow_mainnet", False)):
        return False
    prof = getattr(cfg, "network_profile", None)
    return bool(prof and getattr(prof, "is_mainnet", False)) or _is_official_urls(
        cfg, MAINNET_REST_URL, MAINNET_WS_URL
    )


class PermissionsMixin:
    async def _eval_testnet_check(self) -> bool | None:
        check = self._testnet_check
        if check is None:
            return None
        return _is_true(await _maybe_await(check() if callable(check) else check))

    def _runtime_testnet_flag(self) -> bool:
        marker = getattr(self._runtime, "testnet", _a._MISSING)
        return marker is not _a._MISSING and _is_true(marker)

    async def _environment_name(self) -> str:
        if (checked := await self._eval_testnet_check()) is not None:
            return "testnet" if checked else "mainnet"
        if (cfg := getattr(self._runtime, "cfg", None)) is not None:
            name = (
                str(getattr(getattr(cfg, "network_profile", None), "name", "") or "")
                .strip()
                .lower()
            )
            if name in {"testnet", "mainnet"}:
                return name
            if isinstance(is_t := getattr(cfg, "is_testnet", None), bool):
                return "testnet" if is_t else "mainnet"
            rest = str(getattr(cfg, "rest_base_url", "")).rstrip("/")
            return "testnet" if rest == TESTNET_REST_URL else "mainnet"
        return "testnet" if self._runtime_testnet_flag() else "mainnet"

    async def _assert_network(self, *, allow_mainnet: bool, message: str) -> None:
        checked = await self._eval_testnet_check()
        if checked is False:
            raise m.ServiceUnavailableError(message)
        if allow_mainnet and checked is True:
            return
        if (cfg := getattr(self._runtime, "cfg", None)) is not None:
            if allow_mainnet and _is_official_mainnet_cfg(cfg):
                return
            prof = getattr(cfg, "network_profile", None)
            blocked = not allow_mainnet and (
                bool(prof and getattr(prof, "is_mainnet", False))
                or getattr(cfg, "is_testnet", None) is False
            )
            if not blocked and _is_official_urls(cfg, TESTNET_REST_URL, TESTNET_WS_URL):
                return
            raise m.ServiceUnavailableError(message)
        if checked is not True and not self._runtime_testnet_flag():
            raise m.ServiceUnavailableError(message)

    async def _ensure_testnet(self) -> None:
        await self._assert_network(allow_mainnet=True, message="testnet runtime is required")

    async def _require_testnet_only_direct_onboarding(self) -> None:
        await self._assert_network(allow_mainnet=False, message="direct onboarding is testnet-only")

    async def _ensure_ready(self) -> None:
        ready = await self._flag("ready", _a._MISSING)
        marker = getattr(self._runtime, "ready", _a._MISSING)
        if (ready is not _a._MISSING and not _is_true(ready)) or (
            marker is not _a._MISSING and not _is_true(marker)
        ):
            raise m.ServiceUnavailableError("engine is not ready")

    async def _validation_row(self, account_id: str) -> Any | None:
        return await self._optional_lookup(self._validations, "get", account_id)

    async def _permission_state(
        self, account_id: str
    ) -> tuple[m.PermissionSummary, datetime | None, Any | None, int | None]:
        perm, checked_at = await self._permission(account_id)
        row = await self._validation_row(account_id)
        exp_ms = None if row is None else _a._int_or_none(_row_value(row, "expired_ms", 0))
        return perm, checked_at, row, exp_ms

    @staticmethod
    def _permission_triple_ok(
        perm: m.PermissionSummary, *, require_whitelist: bool = False
    ) -> bool:
        return (
            perm.can_read is True
            and perm.can_perp_trade is True
            and perm.can_withdraw is False
            and (not require_whitelist or perm.whitelist_ok is True)
        )

    def _permission_is_stale(self, checked_at: datetime | None, expiry_ms: int) -> bool:
        now = self._now()
        return (
            checked_at is None
            or (now - checked_at).total_seconds() > self._permission_ttl
            or expiry_ms <= int(now.timestamp() * 1000)
        )

    async def _override_allowed(self, account_id: str, *, required: bool = False) -> bool:
        if required:
            fn = self._require_method(self._runtime, "permission_override_allowed")
            return bool(await _maybe_await(fn(account_id)))
        raw = await self._call_optional(self._runtime, "permission_override_allowed", account_id)
        return raw is not _a._MISSING and bool(raw)

    async def _refresh_permission_snapshot(self, account_id: str) -> None:
        try:
            rec = await self._rt("refresh_agent_permission", account_id)
            if (
                not isinstance(rec, AgentValidation)
                or not isinstance(rec.signer_address, str)
                or not rec.signer_address.strip()
                or rec.can_read is not True
                or rec.can_perp_trade is not True
                or rec.can_withdraw is not False
                or (expiry := int(rec.expired_ms)) <= int(self._now().timestamp() * 1000)
            ):
                raise ValueError("invalid agent permission")
            persisted = AgentValidation(
                rec.signer_address.strip(),
                True,
                True,
                False,
                expiry,
                rec.ip_whitelist,
                str(rec.status),
                self._now().isoformat(),
                None,
            )
            await self._call_required(self._validations, "upsert", account_id, validation=persisted)
        except _a._SAFE_ERRORS:
            raise
        except Exception as exc:
            rejected = isinstance(exc, (OnboardingError, ValueError)) or (
                isinstance(exc, AsterError) and exc.code in {-2015, -2016}
            )
            if rejected:
                raise m.StaleOperationError("permission refresh was rejected") from None
            raise m.ServiceUnavailableError("signed Agent permission read is unavailable") from None

    async def _permission(
        self, account_id: str, *, refresh: bool = False
    ) -> tuple[m.PermissionSummary, datetime | None]:
        if refresh:
            await self._refresh_permission_snapshot(account_id)
        if (row := await self._validation_row(account_id)) is None:
            return m.PermissionSummary(warning="permission_check_unavailable"), None
        st = str(_row_value(row, "status", "")).upper()
        warn = (
            "permission_check_override"
            if st == "VALID_OVERRIDE"
            else None
            if st in _OK_PERM_STATUSES
            else "permission_check_pending"
        )
        checked_at = _a._as_datetime(_row_value(row, "checked_at"))
        wl = (
            True
            if warn == "permission_check_override"
            else None
            if not _row_value(row, "ip_whitelist")
            else warn is None
        )
        return (
            m.PermissionSummary(
                _a._row_bool(row, "can_read"),
                _a._row_bool(row, "can_perp_trade"),
                _a._row_bool(row, "can_withdraw"),
                wl,
                checked_at,
                warn,
            ),
            checked_at,
        )

    async def _runtime_registered(self, account_id: str) -> bool:
        res = await self._call_optional(self._runtime, "is_account_registered", account_id)
        if res is _a._MISSING:
            raise m.ServiceUnavailableError("required application operation is unavailable")
        return bool(res)

    async def _account_version(self, account_id: str) -> str:
        val = await self._rt("account_version", account_id)
        if not isinstance(val, str) or not val:
            raise m.ServiceUnavailableError("account credential version is unavailable")
        return val
