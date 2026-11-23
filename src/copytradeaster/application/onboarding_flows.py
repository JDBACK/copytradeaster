"""Direct onboarding, Mini App session resolution, and Builder onboarding flows."""

from __future__ import annotations

from typing import Any

from copytradeaster.application.audit import (
    _MISSING,
    _SAFE_ERRORS,
    _is_true,
    _row_value,
    log,
)
from copytradeaster.application.models import (
    AccessRequestStatus,
    AuthorizationError,
    BuilderOnboardedDTO,
    BuilderPrepareDTO,
    CopyState,
    DirectCredentialsInput,
    MiniAppAccessState,
    MiniAppConnectionState,
    MiniAppSessionDTO,
    OnboardingApplicationError,
    OnboardingResult,
    ServiceUnavailableError,
    UserContext,
    ValidationError,
)
from copytradeaster.logging_utils import log_onboarding_audit
from copytradeaster.onboarding.errors import OnboardingError, OnboardingErrorCode
from copytradeaster.onboarding.models import (
    BuilderPrepareRequest,
    BuilderSubmitRequest,
    DirectOnboardingRequest,
    DirectOnboardingResult,
    mask_address,
    stable_account_id,
)


class OnboardingFlowsMixin:
    """Direct (testnet-only) and Builder (EIP-712) onboarding + Mini App session."""

    @staticmethod
    def _validate_credentials(credentials: DirectCredentialsInput) -> None:
        if not isinstance(credentials, DirectCredentialsInput):
            raise ValidationError("credential input is invalid")
        if not all(
            isinstance(value, str) and bool(value.strip())
            for value in (
                credentials.user_address,
                credentials.signer_address,
                credentials.signer_private_key,
            )
        ):
            raise ValidationError("credential input is invalid")

    async def _onboard(self, request: DirectOnboardingRequest, *, replace: bool) -> Any:
        service = self._onboarding
        if service is None:
            raise ServiceUnavailableError("direct onboarding adapter is unavailable")
        if replace:
            preflight = await self._call_required(service, "preflight", request)
            return await self._call_required(service, "replace", request, preflight=preflight)
        return await self._call_required(service, "onboard", request)

    @staticmethod
    def _onboarding_result(
        result: Any,
        request: DirectOnboardingRequest,
    ) -> OnboardingResult:
        if isinstance(result, OnboardingResult):
            if (
                result.account_id != stable_account_id(request.telegram_user_id)
                or not result.paused
            ):
                raise ValidationError("onboarding must remain paused")
            return result
        if isinstance(result, DirectOnboardingResult):
            account_id = result.account_id
            account_masked = result.masked_user_address
            signer_masked = result.masked_signer_address
            paused = result.paused
        else:
            raise ValidationError("onboarding result is invalid")
        if str(account_id) != stable_account_id(request.telegram_user_id) or not paused:
            raise ValidationError("onboarding result is invalid")
        return OnboardingResult(
            account_id=str(account_id),
            account_masked=str(account_masked or mask_address(request.user_address)),
            signer_masked=str(signer_masked or mask_address(request.signer_address)),
            paused=True,
            message="account saved paused",
        )

    async def connect_direct(
        self, user_id: int, credentials: DirectCredentialsInput
    ) -> OnboardingResult:
        mode = "connect"
        account_id: Any = self._audit_account_id(user_id)
        log_onboarding_audit(
            log,
            event="attempt",
            mode=mode,
            user_id=user_id,
            account_id=account_id,
            result="started",
            paused=None,
        )
        try:
            # SEC-13: permanent mainnet lock-out for Telegram-chat Agent key entry.
            await self._require_testnet_only_direct_onboarding()
            self._validate_credentials(credentials)
            context = await self._context(user_id)
            if context.account_id:
                account_id = str(context.account_id)
                current = await self._account_row(account_id)
                if current is not None and _is_true(_row_value(current, "enabled", 0)):
                    if await self._runtime_registered(account_id):
                        raise ValidationError("connected account requires replacement")
                    self._require_method(self._runtime, "recover_account_runtime")
                    async with self._account_lock(account_id):
                        recovered = await self._call_required(
                            self._runtime,
                            "recover_account_runtime",
                            account_id,
                            credentials.user_address,
                            credentials.signer_address,
                        )
                    if not recovered:
                        raise ServiceUnavailableError("account runtime recovery was rejected")
                    result = OnboardingResult(
                        account_id=account_id,
                        account_masked=mask_address(credentials.user_address),
                        signer_masked=mask_address(credentials.signer_address),
                        paused=True,
                        message="account runtime recovered paused",
                    )
                    log_onboarding_audit(
                        log,
                        event="recovered",
                        mode=mode,
                        user_id=context.user_id,
                        account_id=account_id,
                        result="recovered",
                        paused=result.paused,
                    )
                    return result
            request = DirectOnboardingRequest(
                telegram_user_id=context.user_id,
                user_address=credentials.user_address,
                declared_signer_address=credentials.signer_address,
                signer_private_key=credentials.signer_private_key,
            )
            try:
                result = await self._onboard(request, replace=False)
            except OnboardingError as exc:
                raise OnboardingApplicationError(exc.code) from None
            safe_result = self._onboarding_result(result, request)
            log_onboarding_audit(
                log,
                event="success",
                mode=mode,
                user_id=context.user_id,
                account_id=safe_result.account_id,
                result="success",
                paused=safe_result.paused,
            )
            return safe_result
        except _SAFE_ERRORS as exc:
            self._audit_rejected(mode=mode, user_id=user_id, account_id=account_id, exc=exc)
            raise
        except Exception as exc:
            self._audit_rejected(mode=mode, user_id=user_id, account_id=account_id, exc=exc)
            raise ServiceUnavailableError("direct onboarding is unavailable") from None

    async def replace_direct(
        self, user_id: int, credentials: DirectCredentialsInput
    ) -> OnboardingResult:
        mode = "replace"
        account_id: Any = self._audit_account_id(user_id)
        log_onboarding_audit(
            log,
            event="attempt",
            mode=mode,
            user_id=user_id,
            account_id=account_id,
            result="started",
            paused=None,
        )
        try:
            # SEC-13: permanent mainnet lock-out for Telegram-chat Agent key entry.
            await self._require_testnet_only_direct_onboarding()
            self._validate_credentials(credentials)
            context, account_row, _ = await self._owned_account(user_id)
            account_id = str(context.account_id)
            if (
                credentials.user_address.strip().casefold()
                != str(_row_value(account_row, "user_address", "")).strip().casefold()
            ):
                raise ValidationError("replacement user address must match the account")
            request = DirectOnboardingRequest(
                telegram_user_id=context.user_id,
                user_address=credentials.user_address,
                declared_signer_address=credentials.signer_address,
                signer_private_key=credentials.signer_private_key,
            )
            lifecycle_factory = self._require_method(self._runtime, "follower_lifecycle")
            self._require_method(self._runtime, "build_replacement_runtime")
            self._require_method(self._onboarding, "preflight")
            self._require_method(self._onboarding, "replace")
            try:
                preflight = await self._call_required(self._onboarding, "preflight", request)
            except OnboardingError as exc:
                raise OnboardingApplicationError(exc.code) from None
            candidate = await self._call_required(
                self._runtime,
                "build_replacement_runtime",
                account_id,
                request,
                preflight,
            )
            async with self._account_lock(account_id), lifecycle_factory(account_id) as lifecycle:
                self._require_method(lifecycle, "assert_safe_to_remove")
                self._require_method(lifecycle, "publish_replacement")
                await self._call_required(
                    self._settings,
                    "patch_policy",
                    account_id,
                    allow_new_entries=False,
                )
                await self._call_required(lifecycle, "assert_safe_to_remove")
                try:
                    result = await self._call_required(
                        self._onboarding,
                        "replace",
                        request,
                        preflight=preflight,
                    )
                except OnboardingError as exc:
                    raise OnboardingApplicationError(exc.code) from None
                safe_result = self._onboarding_result(result, request)
                await self._call_required(lifecycle, "publish_replacement", candidate)
                await self._snapshot(account_id, refresh=True)
                log_onboarding_audit(
                    log,
                    event="success",
                    mode=mode,
                    user_id=context.user_id,
                    account_id=safe_result.account_id,
                    result="success",
                    paused=safe_result.paused,
                )
                return safe_result
        except _SAFE_ERRORS as exc:
            self._audit_rejected(mode=mode, user_id=user_id, account_id=account_id, exc=exc)
            raise
        except Exception as exc:
            self._audit_rejected(mode=mode, user_id=user_id, account_id=account_id, exc=exc)
            raise ServiceUnavailableError("credential replacement is unavailable") from None

    async def miniapp_session(self, user_id: int) -> MiniAppSessionDTO:
        """Server-derived Mini App session: access state plus connected account."""
        normalized = self._numeric_id(user_id)
        if normalized is None:
            raise ValidationError("Telegram user ID is invalid")
        try:
            await self._ensure_testnet()
            env = await self._environment_name()
            try:
                context = await self._context(normalized)
            except AuthorizationError:
                return await self._miniapp_denied_session(normalized, environment=env)

            is_admin = context.is_admin
            if context.account_id:
                candidate = str(context.account_id)
                row = await self._account_row(candidate)
                if row is not None and _is_true(_row_value(row, "enabled", 0)):
                    registered = await self._runtime_registered(candidate)
                    if not registered:
                        user_address = mask_address(str(row["user_address"]))
                        return MiniAppSessionDTO(
                            user_id=normalized,
                            access_state=MiniAppAccessState.APPROVED,
                            environment=env,
                            connection_state=MiniAppConnectionState.RECOVERY_REQUIRED,
                            account_connected=False,
                            account_masked=user_address,
                            copy_state=CopyState.PAUSED,
                            is_admin=is_admin,
                            recovery_reason="Runtime activation is pending",
                        )
                    await self._cleanup_builder_attempt(normalized)
                    dash = await self.dashboard(normalized)
                    return MiniAppSessionDTO(
                        user_id=normalized,
                        access_state=MiniAppAccessState.APPROVED,
                        environment=env,
                        connection_state=MiniAppConnectionState.CONNECTED,
                        account_connected=True,
                        account_masked=dash.account_masked,
                        copy_state=dash.copy_state,
                        is_admin=is_admin,
                    )

            if self._builder_onboarding is not None:
                attempt = await self._call_optional(
                    self._builder_onboarding, "get_builder_attempt", normalized
                )
                if (
                    attempt is not None
                    and attempt is not _MISSING
                    and getattr(attempt, "state", None) in {"PREPARED", "APPROVAL_SENT", "APPROVED"}
                ):
                    return MiniAppSessionDTO(
                        user_id=normalized,
                        access_state=MiniAppAccessState.APPROVED,
                        environment=env,
                        connection_state=MiniAppConnectionState.ONBOARDING,
                        account_connected=False,
                        account_masked=mask_address(getattr(attempt, "user_address", "")),
                        copy_state=CopyState.EMPTY,
                        is_admin=is_admin,
                        onboarding_state=str(getattr(attempt, "state", "")) or None,
                    )

            return MiniAppSessionDTO(
                user_id=normalized,
                access_state=MiniAppAccessState.APPROVED,
                environment=env,
                connection_state=MiniAppConnectionState.EMPTY,
                account_connected=False,
                account_masked=None,
                copy_state=CopyState.EMPTY,
                is_admin=is_admin,
            )
        except _SAFE_ERRORS:
            raise
        except Exception as exc:
            log.error("miniapp_session failed class=%s", type(exc).__name__)
            raise ServiceUnavailableError("mini app session is unavailable") from None

    async def miniapp_recover_runtime(self, user_id: int) -> MiniAppSessionDTO:
        """Recover a committed account whose runtime activation failed."""
        mode = "miniapp_recover_runtime"
        account_id: Any = self._audit_account_id(user_id)
        log_onboarding_audit(
            log,
            event="attempt",
            mode=mode,
            user_id=user_id,
            account_id=account_id,
            result="started",
            paused=True,
        )
        try:
            await self._ensure_testnet()
            context = await self._context(user_id)
            if not context.account_id:
                raise ValidationError("no committed account found for recovery")
            candidate = str(context.account_id)
            row = await self._account_row(candidate)
            if row is None or not _is_true(_row_value(row, "enabled", 0)):
                raise ValidationError("no enabled committed account found for recovery")

            if await self._runtime_registered(candidate):
                await self._cleanup_builder_attempt(context.user_id)
                log_onboarding_audit(
                    log,
                    event="recovered",
                    mode=mode,
                    user_id=context.user_id,
                    account_id=candidate,
                    result="already_registered",
                    paused=True,
                )
                return await self.miniapp_session(context.user_id)

            await self._recover_builder_runtime(candidate, context)
            log_onboarding_audit(
                log,
                event="recovered",
                mode=mode,
                user_id=context.user_id,
                account_id=candidate,
                result="recovered",
                paused=True,
            )
            return await self.miniapp_session(context.user_id)
        except _SAFE_ERRORS as exc:
            self._audit_rejected(mode=mode, user_id=user_id, account_id=account_id, exc=exc)
            raise
        except Exception as exc:
            self._audit_rejected(mode=mode, user_id=user_id, account_id=account_id, exc=exc)
            raise ServiceUnavailableError("account runtime recovery is unavailable") from None

    async def _miniapp_denied_session(
        self, user_id: int, *, environment: str | None = None
    ) -> MiniAppSessionDTO:
        """Map a denied authorization to its durable access-request state."""
        try:
            request = await self.access_request(user_id)
        except _SAFE_ERRORS:
            raise
        except Exception:
            raise ServiceUnavailableError("mini app session is unavailable") from None
        state = MiniAppAccessState.UNKNOWN
        if request is not None:
            if request.status is AccessRequestStatus.PENDING:
                state = MiniAppAccessState.PENDING
            elif request.status in {AccessRequestStatus.REJECTED, AccessRequestStatus.APPROVED}:
                state = MiniAppAccessState.REJECTED
        env = environment if environment is not None else await self._environment_name()
        return MiniAppSessionDTO(user_id=user_id, access_state=state, environment=env)

    async def builder_prepare(self, user_id: int, user_address: str) -> BuilderPrepareDTO:
        mode = "builder_prepare"
        account_id: Any = self._audit_account_id(user_id)
        log_onboarding_audit(
            log,
            event="attempt",
            mode=mode,
            user_id=user_id,
            account_id=account_id,
            result="started",
            paused=None,
        )
        try:
            await self._ensure_testnet()
            if self._builder_onboarding is None:
                raise ServiceUnavailableError("builder onboarding is unavailable")
            if not isinstance(user_address, str) or not user_address.strip():
                raise ValidationError("wallet address is required")
            context = await self._context(user_id)
            if context.account_id:
                candidate = str(context.account_id)
                row = await self._account_row(candidate)
                if row is not None and _is_true(_row_value(row, "enabled", 0)):
                    if await self._runtime_registered(candidate):
                        raise OnboardingApplicationError(OnboardingErrorCode.OWNER_CONFLICT)
                    recovered_dto = await self._recover_builder_runtime(candidate, context)
                    log_onboarding_audit(
                        log,
                        event="recovered",
                        mode=mode,
                        user_id=context.user_id,
                        account_id=candidate,
                        result="recovered",
                        paused=True,
                    )
                    return recovered_dto
            try:
                result = await self._builder_onboarding.prepare(
                    BuilderPrepareRequest(
                        telegram_user_id=context.user_id,
                        user_address=user_address.strip(),
                    )
                )
            except OnboardingError as exc:
                raise OnboardingApplicationError(exc.code) from None
            safe_result = BuilderPrepareDTO(
                pending_id=result.pending_id,
                user_masked=result.masked_user_address,
                agent_masked=result.masked_signer_address,
                builder_masked=result.builder_masked,
                builder_name=result.builder_name,
                max_fee_rate=result.max_fee_rate,
                signature_plan=result.signature_plan,
                can_perp_trade=result.can_perp_trade,
                can_withdraw=result.can_withdraw,
                agent_expires_at_ms=result.agent_expires_at_ms,
                approval_expires_at_ms=result.approval_expires_at_ms,
                eip712=result.eip712,
            )
            log_onboarding_audit(
                log,
                event="success",
                mode=mode,
                user_id=context.user_id,
                account_id=account_id,
                result="prepared",
                paused=None,
            )
            return safe_result
        except _SAFE_ERRORS as exc:
            self._audit_rejected(mode=mode, user_id=user_id, account_id=account_id, exc=exc)
            raise
        except Exception as exc:
            self._audit_rejected(mode=mode, user_id=user_id, account_id=account_id, exc=exc)
            raise ServiceUnavailableError("builder onboarding is unavailable") from None

    async def builder_submit(
        self, user_id: int, pending_id: str, signature: str
    ) -> BuilderOnboardedDTO:
        mode = "builder_submit"
        account_id: Any = self._audit_account_id(user_id)
        log_onboarding_audit(
            log,
            event="attempt",
            mode=mode,
            user_id=user_id,
            account_id=account_id,
            result="started",
            paused=None,
        )
        try:
            await self._ensure_testnet()
            if self._builder_onboarding is None:
                raise ServiceUnavailableError("builder onboarding is unavailable")
            if (
                not isinstance(pending_id, str)
                or not pending_id.strip()
                or not isinstance(signature, str)
                or not signature.strip()
            ):
                raise ValidationError("builder approval is invalid")
            context = await self._context(user_id)
            safe_result = await self._submit_builder_attempt(
                context,
                pending_id.strip(),
                signature.strip(),
            )
            log_onboarding_audit(
                log,
                event="success",
                mode=mode,
                user_id=context.user_id,
                account_id=safe_result.account_id,
                result="success",
                paused=safe_result.paused,
            )
            return safe_result
        except _SAFE_ERRORS as exc:
            self._audit_rejected(mode=mode, user_id=user_id, account_id=account_id, exc=exc)
            raise
        except Exception as exc:
            self._audit_rejected(mode=mode, user_id=user_id, account_id=account_id, exc=exc)
            raise ServiceUnavailableError("builder onboarding is unavailable") from None

    async def builder_resume_attempt(self, user_id: int) -> BuilderOnboardedDTO:
        """Continue an exchange-submitted attempt without asking the wallet to sign again."""
        mode = "builder_resume_attempt"
        account_id: Any = self._audit_account_id(user_id)
        log_onboarding_audit(
            log,
            event="attempt",
            mode=mode,
            user_id=user_id,
            account_id=account_id,
            result="started",
            paused=None,
        )
        try:
            await self._ensure_testnet()
            if self._builder_onboarding is None:
                raise ServiceUnavailableError("builder onboarding is unavailable")
            context = await self._context(user_id)
            attempt = await self._call_required(
                self._builder_onboarding,
                "get_builder_attempt",
                context.user_id,
            )
            if attempt is None:
                raise OnboardingApplicationError(OnboardingErrorCode.APPROVAL_UNKNOWN)
            state = str(getattr(attempt, "state", ""))
            if state not in {"APPROVAL_SENT", "APPROVED"}:
                raise OnboardingApplicationError(OnboardingErrorCode.APPROVAL_SIGNATURE_REQUIRED)
            safe_result = await self._submit_builder_attempt(
                context,
                str(getattr(attempt, "pending_id", "")),
                "",
            )
            log_onboarding_audit(
                log,
                event="success",
                mode=mode,
                user_id=context.user_id,
                account_id=safe_result.account_id,
                result="success",
                paused=True,
            )
            return safe_result
        except _SAFE_ERRORS as exc:
            self._audit_rejected(mode=mode, user_id=user_id, account_id=account_id, exc=exc)
            raise
        except Exception as exc:
            self._audit_rejected(mode=mode, user_id=user_id, account_id=account_id, exc=exc)
            raise ServiceUnavailableError("builder onboarding is unavailable") from None

    async def _submit_builder_attempt(
        self,
        context: UserContext,
        pending_id: str,
        signature: str,
    ) -> BuilderOnboardedDTO:
        try:
            result = await self._builder_onboarding.submit(
                BuilderSubmitRequest(
                    telegram_user_id=context.user_id,
                    pending_id=pending_id,
                    signature=signature,
                )
            )
        except OnboardingError as exc:
            raise OnboardingApplicationError(exc.code) from None
        if str(result.account_id) != stable_account_id(context.user_id) or not result.paused:
            raise ValidationError("onboarding result is invalid")
        return BuilderOnboardedDTO(
            account_id=str(result.account_id),
            account_masked=str(result.account_masked),
            signer_masked=str(result.signer_masked),
            builder_name=str(result.builder_name),
            max_fee_rate=str(result.max_fee_rate),
            position_mode=str(result.position_mode),
            available_usdt=result.available_usdt,
            agent_expires_at_ms=int(result.agent_expires_at_ms),
            paused=True,
            message="account connected paused",
        )

    async def _recover_builder_runtime(
        self, account_id: str, context: UserContext
    ) -> BuilderPrepareDTO:
        """Re-publish a committed-but-unpublished Builder account runtime."""
        self._require_method(self._runtime, "recover_account_runtime")
        self._require_method(self._builder_onboarding, "identity_for_recovery")
        identity = await self._call_required(
            self._builder_onboarding,
            "identity_for_recovery",
            account_id,
            context.user_id,
        )
        if identity is None:
            raise OnboardingApplicationError(OnboardingErrorCode.OWNER_CONFLICT)
        user_address, signer_address = identity
        async with self._account_lock(account_id):
            recovered = await self._call_required(
                self._runtime,
                "recover_account_runtime",
                account_id,
                user_address,
                signer_address,
            )
        if not recovered:
            raise ServiceUnavailableError("account runtime recovery was rejected")
        await self._cleanup_builder_attempt(context.user_id)
        return BuilderPrepareDTO(
            pending_id=None,
            already_connected=True,
            user_masked=mask_address(str(user_address)),
        )

    async def _cleanup_builder_attempt(self, user_id: int) -> None:
        if self._builder_onboarding is None:
            return
        try:
            await self._call_optional(
                self._builder_onboarding,
                "delete_builder_attempt",
                user_id,
            )
        except Exception:
            log.warning("builder committed attempt cleanup failed")
