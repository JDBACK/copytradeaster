"""Account + Builder attestation, proof verification, and same-signer reauthorization."""

from __future__ import annotations

import contextlib
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from copytradeaster.application import audit as a
from copytradeaster.application import models as m
from copytradeaster.aster.trading_api import AsterError
from copytradeaster.onboarding.builder import validate_builder_record
from copytradeaster.onboarding.errors import OnboardingError, OnboardingErrorCode
from copytradeaster.onboarding.models import BuilderSubmitRequest, mask_address, stable_account_id

_S, _R, _M = m.AccountBuilderState, m.AccountBuilderReason, m.AccountBuilderRemediation
_rv, _int, _rbool = a._row_value, a._int_or_none, a._row_bool
_BUILDER_REASONS = {
    OnboardingErrorCode.BUILDER_NOT_CONFIRMED: _R.BUILDER_NOT_CONFIRMED,
    OnboardingErrorCode.BUILDER_FEE_MISMATCH: _R.FEE_MISMATCH,
}


def builder_prepare_dto(r: Any) -> m.BuilderPrepareDTO:
    meta = (r.masked_user_address, r.masked_signer_address, r.builder_masked, r.builder_name)
    perms = (r.max_fee_rate, r.signature_plan, r.can_perp_trade, r.can_withdraw)
    exp = (r.agent_expires_at_ms, r.approval_expires_at_ms, r.eip712)
    return m.BuilderPrepareDTO(r.pending_id, False, *meta, *perms, *exp)


def _active_builder(row: Any) -> bool:
    return (
        row is not None
        and str(_rv(row, "role", "")) == "follower"
        and a._is_true(_rv(row, "enabled", 0))
        and str(_rv(row, "identity_source", "direct") or "direct") == "builder"
    )


def _age_s(now: datetime, moment: datetime | None) -> int:
    return max(int((now - moment).total_seconds()), 0) if moment is not None else 0


def _dto(st: m.AccountBuilderState, rsn: m.AccountBuilderReason, **kw: Any) -> m.AccountBuilderDTO:
    kw.setdefault("identity_source", "builder")
    kw.setdefault("remediation", None)
    kw.setdefault("age_seconds", 0)
    return m.AccountBuilderDTO(state=st, reason=rsn, **kw)


class BuilderAttestationMixin:
    def _builder_expected(self) -> tuple[str, str, str] | None:
        cfg = getattr(self._runtime, "cfg", None)
        addr = str(getattr(cfg, "builder_address", "") or "").strip() if cfg is not None else ""
        if not addr:
            return None
        return (
            addr,
            str(getattr(cfg, "builder_name", "") or ""),
            str(getattr(cfg, "max_fee_rate", "") or ""),
        )

    async def _current_signer(self, account_id: str) -> str | None:
        try:
            res = await self._call_optional(
                getattr(self._runtime, "credentials", None), "identity", account_id
            )
        except Exception:
            return None
        if res in (a._MISSING, None):
            return None
        signer = _rv(res, "signer", _rv(res, "signer_address"))
        return signer.strip() if isinstance(signer, str) and signer.strip() else None

    async def _signer_bound(self, account_id: str, val: Any | None) -> bool:
        cur = await self._current_signer(account_id)
        stored = _rv(val, "signer_address", "") if val is not None else ""
        return bool(cur and isinstance(stored, str) and stored.strip().lower() == cur.lower())

    async def _proof_state(self, account_id: str) -> tuple[bool, bool, int | None]:
        try:
            row = await self._account_row(account_id)
            req = ("builder_address", "builder_max_fee_rate", "builder_verified_at")
            if not _active_builder(row) or not all(_rv(row, k) for k in req):
                return False, False, None
            now, val = self._now(), await self._validation_row(account_id)
            now_ms = int(now.timestamp() * 1000)
            snap_exp = _int(_rv(row, "builder_agent_expires_at_ms", 0)) or 0
            val_exp = _int(_rv(val, "expired_ms", 0)) if val is not None else None
            perms = (
                _rbool(val, "can_read"),
                _rbool(val, "can_perp_trade"),
                _rbool(val, "can_withdraw"),
            )
            if (
                val is None
                or perms != (True, True, False)
                or snap_exp <= now_ms
                or (val_exp or 0) <= now_ms
            ):
                return False, False, None
            if not await self._signer_bound(account_id, val):
                return False, False, None
            ver_at, exp = a._as_datetime(_rv(row, "builder_verified_at")), self._builder_expected()
            persisted = str(_rv(row, "builder_address", "") or "").strip().lower()
            if (
                ver_at is None
                or exp is None
                or (now - ver_at).total_seconds() > self._permission_ttl
            ):
                return True, False, val_exp
            if persisted != exp[0].strip().lower():
                return True, False, val_exp
            try:
                pf, cf = Decimal(str(_rv(row, "builder_max_fee_rate", ""))), Decimal(str(exp[2]))
            except (InvalidOperation, ValueError, TypeError, AttributeError):
                return True, False, val_exp
            return True, pf.is_finite() and cf.is_finite() and pf == cf, val_exp
        except Exception:
            return False, False, None

    async def _builder_proof_fresh(self, account_id: str) -> bool:
        return (await self._proof_state(account_id))[1]

    async def _builder_verified(self, account_id: str) -> bool:
        _, fresh, exp = await self._proof_state(account_id)
        return (
            fresh
            and exp is not None
            and exp - int(self._now().timestamp() * 1000) > a.BUILDER_EXPIRY_WARNING_MS
        )

    async def _invalidate_builder_proof(self, account_id: str) -> None:
        with contextlib.suppress(Exception):
            await self._call_optional(self._accounts, "clear_builder_snapshot", account_id)

    async def _repair_suspect_proof(self, account_id: str) -> None:
        with contextlib.suppress(Exception):
            if not await self._signer_bound(account_id, await self._validation_row(account_id)):
                await self._call_optional(self._validations, "delete", account_id)
                await self._call_optional(self._accounts, "clear_builder_snapshot", account_id)

    @staticmethod
    def _builder_reason_for(code: OnboardingErrorCode) -> m.AccountBuilderReason:
        return _BUILDER_REASONS.get(code, _R.BUILDER_MISMATCH)

    @a.safe_boundary("account builder attestation is unavailable")
    async def account_builder(self, user_id: int, refresh: bool = False) -> m.AccountBuilderDTO:
        ctx, row, _ = await self._owned_account(user_id, allow_disabled=True)
        return await self._account_builder_for(ctx, row, str(ctx.account_id), refresh=refresh)

    async def _account_builder_for(
        self, ctx: m.UserContext, row: Any, aid: str, *, refresh: bool
    ) -> m.AccountBuilderDTO:
        now, acct_m = self._now(), mask_address(str(_rv(row, "user_address", "")))
        signer_m, (perm, checked_at) = await self._identity(aid), await self._permission(aid)
        src = "builder" if str(_rv(row, "identity_source", "")) == "builder" else "direct"
        ident = {"account_masked": acct_m, "signer_masked": signer_m, "permission": perm}
        ev = {**ident, "last_check_at": checked_at, "age_seconds": _age_s(now, checked_at)}
        if not a._is_true(_rv(row, "enabled", 0)):
            return _dto(_S.BLOCKED, _R.ACCOUNT_DISCONNECTED, identity_source=src, **ev)
        if src == "direct":
            exp = _int(_rv(await self._validation_row(aid), "expired_ms"))
            return _dto(
                _S.NOT_APPLICABLE,
                _R.DIRECT_ACCOUNT,
                identity_source="direct",
                agent_expires_at_ms=exp,
                **ev,
            )
        if not refresh:
            return await self._cached_builder_dto(aid, row, ident, now)
        async with self._account_lock(aid):
            return await self._locked_builder_refresh(ctx, aid, signer_m)

    async def _locked_builder_refresh(
        self, ctx: m.UserContext, aid: str, signer_m: str | None
    ) -> m.AccountBuilderDTO:
        fresh = await self._account_row(aid)
        if not _active_builder(fresh):
            await self._repair_suspect_proof(aid)
            return await self._account_builder_for(ctx, fresh, aid, refresh=False)
        fresh_m, live = mask_address(str(_rv(fresh, "user_address", ""))), await self._identity(aid)
        await self._permission(aid)
        return await self._refresh_builder_dto(aid, fresh, fresh_m, live or signer_m)

    async def _snapshot_fields(
        self, aid: str, row: Any
    ) -> tuple[dict[str, Any], int | None, Any | None, datetime | None]:
        addr, name, fee = (
            _rv(row, k) for k in ("builder_address", "builder_name", "builder_max_fee_rate")
        )
        ver_at, val = (
            a._as_datetime(_rv(row, "builder_verified_at")),
            await self._validation_row(aid),
        )
        exp = _int(_rv(val, "expired_ms"))
        meta = {
            "builder_address_masked": mask_address(str(addr)) if addr else None,
            "builder_name": str(name) if name else None,
            "max_fee_rate": str(fee) if fee else None,
            "agent_expires_at_ms": exp,
            "verified_at": ver_at,
        }
        return meta, exp, val, ver_at

    async def _perm_dto(
        self,
        aid: str,
        st: m.AccountBuilderState,
        rsn: m.AccountBuilderReason,
        acct_m: str | None,
        signer_m: str | None,
        **kw: Any,
    ) -> m.AccountBuilderDTO:
        perm, _ = await self._permission(aid)
        return _dto(st, rsn, account_masked=acct_m, signer_masked=signer_m, permission=perm, **kw)

    async def _cached_builder_dto(
        self, aid: str, row: Any, ident: dict[str, Any], now: datetime
    ) -> m.AccountBuilderDTO:
        meta, exp, _, ver_at = await self._snapshot_fields(aid, row)
        base = {**ident, **meta}
        if not meta["builder_address_masked"] or not meta["max_fee_rate"] or ver_at is None:
            return _dto(_S.UNAVAILABLE, _R.SNAPSHOT_MISSING, remediation=_M.REFRESH, **base)
        durable, fresh, p_exp = await self._proof_state(aid)
        now_ms = int(now.timestamp() * 1000)
        if fresh and p_exp is not None and p_exp - now_ms > a.BUILDER_EXPIRY_WARNING_MS:
            st, rsn, rem = _S.VERIFIED, _R.NONE, None
        elif exp is not None and exp - now_ms <= a.BUILDER_EXPIRY_WARNING_MS and fresh:
            st, rsn, rem = _S.EXPIRING, _R.AGENT_EXPIRING, _M.REAUTHORIZE
        elif durable:
            st, rsn, rem = _S.STALE, _R.TRANSIENT_UNAVAILABLE, _M.REFRESH
        else:
            st, rsn, rem = _S.BLOCKED, _R.AGENT_INVALID, _M.REAUTHORIZE
        return _dto(
            st, rsn, remediation=rem, last_check_at=ver_at, age_seconds=_age_s(now, ver_at), **base
        )

    async def _stale_dto(
        self, aid: str, row: Any, acct_m: str | None, signer_m: str | None
    ) -> m.AccountBuilderDTO:
        meta, exp, val, ver_at = await self._snapshot_fields(aid, row)
        bound = bool(meta["builder_address_masked"] and meta["max_fee_rate"] and ver_at and val)
        if bound and await self._signer_bound(aid, val):
            age = _age_s(self._now(), ver_at)
            kw = {"remediation": _M.REFRESH, "last_check_at": ver_at, "age_seconds": age, **meta}
            return await self._perm_dto(
                aid, _S.STALE, _R.TRANSIENT_UNAVAILABLE, acct_m, signer_m, **kw
            )
        kw = {"remediation": _M.REFRESH, "agent_expires_at_ms": exp}
        return await self._perm_dto(
            aid, _S.UNAVAILABLE, _R.SNAPSHOT_MISSING, acct_m, signer_m, **kw
        )

    async def _blocked_dto(
        self, aid: str, rsn: m.AccountBuilderReason, acct_m: str | None, signer_m: str | None
    ) -> m.AccountBuilderDTO:
        await self._invalidate_builder_proof(aid)
        exp = _int(_rv(await self._validation_row(aid), "expired_ms"))
        kw = {"remediation": _M.REAUTHORIZE, "agent_expires_at_ms": exp}
        return await self._perm_dto(aid, _S.BLOCKED, rsn, acct_m, signer_m, **kw)

    async def _refresh_builder_dto(
        self, aid: str, row: Any, acct_m: str | None, signer_m: str | None
    ) -> m.AccountBuilderDTO:
        ver_before = await self._account_version(aid)
        try:
            await self._refresh_permission_snapshot(aid)
        except m.StaleOperationError:
            return await self._blocked_dto(aid, _R.AGENT_INVALID, acct_m, signer_m)
        except m.ServiceUnavailableError:
            return await self._stale_dto(aid, row, acct_m, signer_m)
        if (expected := self._builder_expected()) is None:
            raise m.ServiceUnavailableError("builder attestation is not configured")
        exp_addr, exp_name, exp_fee = expected
        try:
            records = await self._rt("refresh_builder_record", aid)
        except (m.ServiceUnavailableError, AsterError):
            return await self._stale_dto(aid, row, acct_m, signer_m)
        try:
            rec = validate_builder_record(
                records if isinstance(records, list) else [],
                user_address=str(_rv(row, "user_address", "")),
                builder_address=exp_addr,
                max_fee_rate=exp_fee,
            )
        except OnboardingError as exc:
            return await self._blocked_dto(
                aid, self._builder_reason_for(exc.code), acct_m, signer_m
            )
        try:
            ver_after = await self._account_version(aid)
        except m.ServiceUnavailableError:
            return await self._perm_dto(aid, _S.BLOCKED, _R.ACCOUNT_DISCONNECTED, acct_m, signer_m)
        commit = await self._account_row(aid) if ver_after == ver_before else None
        same_addr = str(_rv(commit, "user_address", "")) == str(_rv(row, "user_address", ""))
        if ver_after != ver_before or not _active_builder(commit) or not same_addr:
            await self._repair_suspect_proof(aid)
            return await self._perm_dto(
                aid, _S.STALE, _R.IDENTITY_CHANGED, acct_m, signer_m, remediation=_M.REFRESH
            )
        moment = self._now()
        agent_exp = int(_rv(await self._validation_row(aid), "expired_ms", 0) or 0)
        rec_addr = str(_rv(rec, "builder_address", exp_addr))
        rec_name = str(raw) if (raw := _rv(rec, "builder_name")) else exp_name
        rec_fee = str(_rv(rec, "max_fee_rate", exp_fee))
        signer_m = (await self._identity(aid)) or signer_m
        snap = {
            "builder_address": rec_addr,
            "builder_name": rec_name,
            "builder_max_fee_rate": rec_fee,
            "builder_agent_expires_at_ms": agent_exp,
            "builder_verified_at": moment.isoformat(),
        }
        await self._call_required(self._accounts, "set_builder_snapshot", aid, **snap)
        expiring = agent_exp - int(moment.timestamp() * 1000) <= a.BUILDER_EXPIRY_WARNING_MS
        st, rsn, rem = (
            (_S.EXPIRING, _R.AGENT_EXPIRING, _M.REAUTHORIZE)
            if expiring
            else (_S.VERIFIED, _R.NONE, None)
        )
        extra = {
            "remediation": rem,
            "builder_address_masked": mask_address(rec_addr),
            "builder_name": rec_name,
            "max_fee_rate": rec_fee,
            "agent_expires_at_ms": agent_exp,
            "verified_at": moment,
            "last_check_at": moment,
        }
        return await self._perm_dto(aid, st, rsn, acct_m, signer_m, **extra)

    async def _call_reauth(self, method: str, arg: Any) -> Any:
        try:
            return await self._call_required(self._require_builder_ob(), method, arg)
        except OnboardingError as exc:
            raise m.OnboardingApplicationError(exc.code) from None

    @a.safe_boundary("builder reauthorization is unavailable")
    async def builder_reauthorize_prepare(self, user_id: int) -> m.BuilderPrepareDTO:
        await self._ensure_testnet()
        self._require_builder_ob()
        ctx, row, _ = await self._owned_account(user_id, allow_disabled=True)
        aid = str(ctx.account_id)
        if not a._is_true(_rv(row, "enabled", 0)):
            raise m.ValidationError("account is disconnected")
        if str(_rv(row, "identity_source", "direct") or "direct") != "builder":
            raise m.ValidationError("reauthorization requires a builder account")
        self._require_method(self._runtime, "pause_account")
        async with self._account_lock(aid):
            cur = await self._locked_builder_refresh(ctx, aid, await self._identity(aid))
            if cur.state is _S.BLOCKED and cur.reason is _R.ACCOUNT_DISCONNECTED:
                raise m.ValidationError("account is disconnected")
            if cur.state not in {_S.EXPIRING, _S.BLOCKED}:
                raise m.ValidationError("reauthorization is not required")
            await self._patch_policy(aid, allow_new_entries=False)
            await self._rt("pause_account", aid)
            return builder_prepare_dto(await self._call_reauth("reauthorize_prepare", ctx.user_id))

    @a.safe_boundary("builder reauthorization is unavailable")
    async def builder_reauthorize_submit(
        self, user_id: int, pending_id: str, signature: str
    ) -> m.BuilderReauthorizedDTO:
        await self._ensure_testnet()
        self._require_builder_ob()
        if not all(isinstance(v, str) and v.strip() for v in (pending_id, signature)):
            raise m.ValidationError("builder approval is invalid")
        ctx = await self._context(user_id)
        req = BuilderSubmitRequest(ctx.user_id, pending_id.strip(), signature.strip())
        res = await self._call_reauth("reauthorize_submit", req)
        if str(res.account_id) != stable_account_id(ctx.user_id) or not res.paused:
            raise m.ValidationError("reauthorization result is invalid")
        ident = (str(res.account_id), str(res.account_masked), str(res.signer_masked))
        meta = (str(res.builder_name), str(res.max_fee_rate), int(res.agent_expires_at_ms))
        return m.BuilderReauthorizedDTO(*ident, *meta, True, "builder authorization renewed paused")
