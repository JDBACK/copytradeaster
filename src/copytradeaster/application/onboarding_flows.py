"""Direct onboarding, Mini App session resolution, and Builder onboarding flows."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from copytradeaster.application import audit as a
from copytradeaster.application import models as m
from copytradeaster.application.builder_attestation import builder_prepare_dto
from copytradeaster.onboarding import models as om
from copytradeaster.onboarding.errors import OnboardingError, OnboardingErrorCode

_Conn, _Acc = m.MiniAppConnectionState, m.MiniAppAccessState
_ACTIVE_ATTEMPT_STATES = frozenset({"PREPARED", "APPROVAL_SENT", "APPROVED"})
_DENIED_ACCESS_STATE = {
    m.AccessRequestStatus.PENDING: _Acc.PENDING,
    m.AccessRequestStatus.REJECTED: _Acc.REJECTED,
    m.AccessRequestStatus.APPROVED: _Acc.REJECTED,
}


class OnboardingFlowsMixin:
    @staticmethod
    def _validate_credentials(creds: m.DirectCredentialsInput) -> None:
        if not isinstance(creds, m.DirectCredentialsInput) or not all(
            isinstance(v, str) and bool(v.strip())
            for v in (creds.user_address, creds.signer_address, creds.signer_private_key)
        ):
            raise m.ValidationError("credential input is invalid")

    @staticmethod
    def _direct_request(uid: int, creds: m.DirectCredentialsInput) -> om.DirectOnboardingRequest:
        return om.DirectOnboardingRequest(
            uid, creds.user_address, creds.signer_address, creds.signer_private_key
        )

    def _audit_flow(
        self, event: str, mode: str, uid: Any, aid: Any, result: str, paused: bool | None = None
    ) -> None:
        self._audit_onboarding(
            event=event, mode=mode, user_id=uid, account_id=aid, result=result, paused=paused
        )

    def _require_builder_ob(self) -> Any:
        if self._builder_onboarding is None:
            raise m.ServiceUnavailableError("builder onboarding is unavailable")
        return self._builder_onboarding

    async def _active_owned_account(self, ctx: m.UserContext) -> tuple[str, Any] | None:
        if not ctx.account_id:
            return None
        aid = str(ctx.account_id)
        row = await self._account_row(aid)
        return (
            (aid, row) if row is not None and a._is_true(a._row_value(row, "enabled", 0)) else None
        )

    async def _onboard(self, req: om.DirectOnboardingRequest, *, replace: bool) -> Any:
        if self._onboarding is None:
            raise m.ServiceUnavailableError("direct onboarding adapter is unavailable")
        if replace:
            pre = await self._call_required(self._onboarding, "preflight", req)
            return await self._call_required(self._onboarding, "replace", req, preflight=pre)
        return await self._call_required(self._onboarding, "onboard", req)

    @staticmethod
    def _onboarding_result(res: Any, req: om.DirectOnboardingRequest) -> m.OnboardingResult:
        expected = om.stable_account_id(req.telegram_user_id)
        if isinstance(res, m.OnboardingResult):
            if res.account_id != expected or not res.paused:
                raise m.ValidationError("onboarding must remain paused")
            return res
        if (
            not isinstance(res, om.DirectOnboardingResult)
            or str(res.account_id) != expected
            or not res.paused
        ):
            raise m.ValidationError("onboarding result is invalid")
        return m.OnboardingResult(
            str(res.account_id),
            str(res.masked_user_address or om.mask_address(req.user_address)),
            str(res.masked_signer_address or om.mask_address(req.signer_address)),
            True,
            "account saved paused",
        )

    async def _run_direct_flow(
        self,
        mode: str,
        user_id: int,
        creds: m.DirectCredentialsInput,
        unavailable_msg: str,
        body: Callable[[dict[str, Any]], Awaitable[tuple[m.OnboardingResult, str, int]]],
    ) -> m.OnboardingResult:
        state: dict[str, Any] = {"account_id": self._audit_account_id(user_id)}
        self._audit_flow("attempt", mode, user_id, state["account_id"], "started")
        try:
            await self._require_testnet_only_direct_onboarding()
            self._validate_credentials(creds)
            res, outcome, ctx_uid = await body(state)
            self._audit_flow(outcome, mode, ctx_uid, res.account_id, outcome, res.paused)
            return res
        except OnboardingError as exc:
            err = m.OnboardingApplicationError(exc.code)
            self._audit_rejected(
                mode=mode, user_id=user_id, account_id=state["account_id"], exc=err
            )
            raise err from None
        except a._SAFE_ERRORS as exc:
            self._audit_rejected(
                mode=mode, user_id=user_id, account_id=state["account_id"], exc=exc
            )
            raise
        except Exception as exc:
            self._audit_rejected(
                mode=mode, user_id=user_id, account_id=state["account_id"], exc=exc
            )
            raise m.ServiceUnavailableError(unavailable_msg) from None

    async def connect_direct(
        self, user_id: int, credentials: m.DirectCredentialsInput
    ) -> m.OnboardingResult:
        c = credentials

        async def _body(state: dict[str, Any]) -> tuple[m.OnboardingResult, str, int]:
            ctx = await self._context(user_id)
            if ctx.account_id:
                state["account_id"] = str(ctx.account_id)
            if (active := await self._active_owned_account(ctx)) is not None:
                aid = active[0]
                if await self._runtime_registered(aid):
                    raise m.ValidationError("connected account requires replacement")
                self._require_method(self._runtime, "recover_account_runtime")
                async with self._account_lock(aid):
                    ok = await self._rt(
                        "recover_account_runtime", aid, c.user_address, c.signer_address
                    )
                if not ok:
                    raise m.ServiceUnavailableError("account runtime recovery was rejected")
                u_m, s_m = om.mask_address(c.user_address), om.mask_address(c.signer_address)
                res = m.OnboardingResult(aid, u_m, s_m, True, "account runtime recovered paused")
                return res, "recovered", ctx.user_id
            req = self._direct_request(ctx.user_id, c)
            res = self._onboarding_result(await self._onboard(req, replace=False), req)
            return res, "success", ctx.user_id

        return await self._run_direct_flow(
            "connect", user_id, c, "direct onboarding is unavailable", _body
        )

    async def replace_direct(
        self, user_id: int, credentials: m.DirectCredentialsInput
    ) -> m.OnboardingResult:
        c = credentials

        async def _body(state: dict[str, Any]) -> tuple[m.OnboardingResult, str, int]:
            ctx, row, _ = await self._owned_account(user_id)
            aid = str(ctx.account_id)
            state["account_id"] = aid
            addr = str(a._row_value(row, "user_address", "")).strip().casefold()
            if c.user_address.strip().casefold() != addr:
                raise m.ValidationError("replacement user address must match the account")
            req = self._direct_request(ctx.user_id, c)
            lc_factory = self._require_method(self._runtime, "follower_lifecycle")
            self._require_method(self._runtime, "build_replacement_runtime")
            self._require_method(self._onboarding, "preflight")
            self._require_method(self._onboarding, "replace")
            pre = await self._call_required(self._onboarding, "preflight", req)
            cand = await self._rt("build_replacement_runtime", aid, req, pre)
            async with self._account_lock(aid), lc_factory(aid) as lc:
                self._require_method(lc, "assert_safe_to_remove")
                self._require_method(lc, "publish_replacement")
                await self._patch_policy(aid, allow_new_entries=False)
                await self._call_required(lc, "assert_safe_to_remove")
                res = await self._call_required(self._onboarding, "replace", req, preflight=pre)
                safe = self._onboarding_result(res, req)
                await self._call_required(lc, "publish_replacement", cand)
                await self._snapshot(aid, refresh=True)
                return safe, "success", ctx.user_id

        return await self._run_direct_flow(
            "replace", user_id, c, "credential replacement is unavailable", _body
        )

    async def miniapp_session(self, user_id: int) -> m.MiniAppSessionDTO:
        if (uid := self._numeric_id(user_id)) is None:
            raise m.ValidationError("Telegram user ID is invalid")
        try:
            await self._ensure_testnet()
            env = await self._environment_name()
            try:
                ctx = await self._context(uid)
            except m.AuthorizationError:
                return await self._miniapp_denied_session(uid, environment=env)

            def _ok(conn: m.MiniAppConnectionState, **kw: Any) -> m.MiniAppSessionDTO:
                return m.MiniAppSessionDTO(
                    uid, _Acc.APPROVED, env, conn, is_admin=ctx.is_admin, **kw
                )

            if (active := await self._active_owned_account(ctx)) is not None:
                aid, row = active
                if not await self._runtime_registered(aid):
                    return _ok(
                        _Conn.RECOVERY_REQUIRED,
                        account_masked=om.mask_address(str(row["user_address"])),
                        copy_state=m.CopyState.PAUSED,
                        recovery_reason="Runtime activation is pending",
                    )
                await self._cleanup_builder_attempt(uid)
                dash = await self.dashboard(uid)
                return _ok(
                    _Conn.CONNECTED,
                    account_connected=True,
                    account_masked=dash.account_masked,
                    copy_state=dash.copy_state,
                )
            if self._builder_onboarding is not None:
                att = await self._call_optional(
                    self._builder_onboarding, "get_builder_attempt", uid
                )
                if (
                    att not in (None, a._MISSING)
                    and getattr(att, "state", None) in _ACTIVE_ATTEMPT_STATES
                ):
                    return _ok(
                        _Conn.ONBOARDING,
                        account_masked=om.mask_address(getattr(att, "user_address", "")),
                        onboarding_state=str(getattr(att, "state", "")) or None,
                    )
            return _ok(_Conn.EMPTY)
        except a._SAFE_ERRORS:
            raise
        except Exception as exc:
            a.log.error("miniapp_session failed class=%s", type(exc).__name__)
            raise m.ServiceUnavailableError("mini app session is unavailable") from None

    @a.onboarding_boundary(
        "miniapp_recover_runtime",
        "account runtime recovery is unavailable",
        success_result=None,
        attempt_paused=True,
    )
    async def miniapp_recover_runtime(self, user_id: int) -> m.MiniAppSessionDTO:
        await self._ensure_testnet()
        ctx = await self._context(user_id)
        if not ctx.account_id:
            raise m.ValidationError("no committed account found for recovery")
        if (active := await self._active_owned_account(ctx)) is None:
            raise m.ValidationError("no enabled committed account found for recovery")
        aid = active[0]
        if await self._runtime_registered(aid):
            await self._cleanup_builder_attempt(ctx.user_id)
            outcome = "already_registered"
        else:
            await self._recover_builder_runtime(aid, ctx)
            outcome = "recovered"
        self._audit_flow("recovered", "miniapp_recover_runtime", ctx.user_id, aid, outcome, True)
        return await self.miniapp_session(ctx.user_id)

    async def _miniapp_denied_session(
        self, user_id: int, *, environment: str | None = None
    ) -> m.MiniAppSessionDTO:
        try:
            req = await self.access_request(user_id)
        except a._SAFE_ERRORS:
            raise
        except Exception:
            raise m.ServiceUnavailableError("mini app session is unavailable") from None
        state = (
            _DENIED_ACCESS_STATE.get(req.status, _Acc.UNKNOWN) if req is not None else _Acc.UNKNOWN
        )
        env = environment if environment is not None else await self._environment_name()
        return m.MiniAppSessionDTO(user_id=user_id, access_state=state, environment=env)

    @a.onboarding_boundary(
        "builder_prepare", "builder onboarding is unavailable", success_result=None
    )
    async def builder_prepare(self, user_id: int, user_address: str) -> m.BuilderPrepareDTO:
        await self._ensure_testnet()
        ob = self._require_builder_ob()
        if not isinstance(user_address, str) or not user_address.strip():
            raise m.ValidationError("wallet address is required")
        ctx = await self._context(user_id)
        if (active := await self._active_owned_account(ctx)) is not None:
            aid = active[0]
            if await self._runtime_registered(aid):
                raise m.OnboardingApplicationError(OnboardingErrorCode.OWNER_CONFLICT)
            rec = await self._recover_builder_runtime(aid, ctx)
            self._audit_flow("recovered", "builder_prepare", ctx.user_id, aid, "recovered", True)
            return rec
        res = await ob.prepare(om.BuilderPrepareRequest(ctx.user_id, user_address.strip()))
        self._audit_flow(
            "success", "builder_prepare", ctx.user_id, self._audit_account_id(user_id), "prepared"
        )
        return builder_prepare_dto(res)

    @a.onboarding_boundary("builder_submit", "builder onboarding is unavailable")
    async def builder_submit(
        self, user_id: int, pending_id: str, signature: str
    ) -> m.BuilderOnboardedDTO:
        await self._ensure_testnet()
        self._require_builder_ob()
        if not all(isinstance(v, str) and v.strip() for v in (pending_id, signature)):
            raise m.ValidationError("builder approval is invalid")
        return await self._submit_builder_attempt(
            await self._context(user_id), pending_id.strip(), signature.strip()
        )

    @a.onboarding_boundary("builder_resume_attempt", "builder onboarding is unavailable")
    async def builder_resume_attempt(self, user_id: int) -> m.BuilderOnboardedDTO:
        await self._ensure_testnet()
        ob = self._require_builder_ob()
        ctx = await self._context(user_id)
        att = await self._call_required(ob, "get_builder_attempt", ctx.user_id)
        if att is None:
            raise m.OnboardingApplicationError(OnboardingErrorCode.APPROVAL_UNKNOWN)
        if str(getattr(att, "state", "")) not in {"APPROVAL_SENT", "APPROVED"}:
            raise m.OnboardingApplicationError(OnboardingErrorCode.APPROVAL_SIGNATURE_REQUIRED)
        return await self._submit_builder_attempt(ctx, str(getattr(att, "pending_id", "")), "")

    async def _submit_builder_attempt(
        self, ctx: m.UserContext, pending_id: str, signature: str
    ) -> m.BuilderOnboardedDTO:
        req = om.BuilderSubmitRequest(ctx.user_id, pending_id, signature)
        r = await self._builder_onboarding.submit(req)
        if str(r.account_id) != om.stable_account_id(ctx.user_id) or not r.paused:
            raise m.ValidationError("onboarding result is invalid")
        head = (str(r.account_id), str(r.account_masked), str(r.signer_masked), str(r.builder_name))
        tail = (
            str(r.max_fee_rate),
            str(r.position_mode),
            r.available_usdt,
            int(r.agent_expires_at_ms),
        )
        return m.BuilderOnboardedDTO(*head, *tail, True, "account connected paused")

    async def _recover_builder_runtime(self, aid: str, ctx: m.UserContext) -> m.BuilderPrepareDTO:
        self._require_method(self._runtime, "recover_account_runtime")
        self._require_method(self._builder_onboarding, "identity_for_recovery")
        ident = await self._call_required(
            self._builder_onboarding, "identity_for_recovery", aid, ctx.user_id
        )
        if ident is None:
            raise m.OnboardingApplicationError(OnboardingErrorCode.OWNER_CONFLICT)
        async with self._account_lock(aid):
            ok = await self._rt("recover_account_runtime", aid, ident[0], ident[1])
        if not ok:
            raise m.ServiceUnavailableError("account runtime recovery was rejected")
        await self._cleanup_builder_attempt(ctx.user_id)
        return m.BuilderPrepareDTO(
            pending_id=None, already_connected=True, user_masked=om.mask_address(str(ident[0]))
        )

    async def _cleanup_builder_attempt(self, user_id: int) -> None:
        if self._builder_onboarding is None:
            return
        try:
            await self._call_optional(self._builder_onboarding, "delete_builder_attempt", user_id)
        except Exception:
            a.log.warning("builder committed attempt cleanup failed")
