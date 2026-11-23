"""Account + Builder attestation, proof verification, and same-signer reauthorization."""

from __future__ import annotations

import contextlib
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from copytradeaster.application.audit import (
    _MISSING,
    _SAFE_ERRORS,
    BUILDER_EXPIRY_WARNING_MS,
    _as_datetime,
    _int_or_none,
    _is_true,
    _row_bool,
    _row_value,
)
from copytradeaster.application.models import (
    AccountBuilderDTO,
    AccountBuilderReason,
    AccountBuilderRemediation,
    AccountBuilderState,
    BuilderPrepareDTO,
    BuilderReauthorizedDTO,
    OnboardingApplicationError,
    PermissionSummary,
    ServiceUnavailableError,
    StaleOperationError,
    UserContext,
    ValidationError,
)
from copytradeaster.aster.trading_api import AsterError
from copytradeaster.onboarding.builder import validate_builder_record
from copytradeaster.onboarding.errors import OnboardingError, OnboardingErrorCode
from copytradeaster.onboarding.models import BuilderSubmitRequest, mask_address, stable_account_id


class BuilderAttestationMixin:
    """Builder proof checks, locked signed refreshes, and same-signer reauthorization."""

    def _builder_expected(self) -> tuple[str, str, str] | None:
        """Configured Builder identity (address, name, fee cap), or None."""
        cfg = getattr(self._runtime, "cfg", None)
        if cfg is None:
            return None
        address = str(getattr(cfg, "builder_address", "") or "").strip()
        if not address:
            return None
        return (
            address,
            str(getattr(cfg, "builder_name", "") or ""),
            str(getattr(cfg, "max_fee_rate", "") or ""),
        )

    async def _current_signer(self, account_id: str) -> str | None:
        """Full current signer address for proof binding; never sent masked."""
        credentials = getattr(self._runtime, "credentials", None)
        try:
            result = await self._call_optional(credentials, "identity", account_id)
        except Exception:
            return None
        if result is _MISSING or result is None:
            return None
        signer = _row_value(result, "signer", _row_value(result, "signer_address"))
        if not isinstance(signer, str) or not signer.strip():
            return None
        return signer.strip()

    async def _builder_verified(self, account_id: str) -> bool:
        """Fresh shared Builder verdict for the trust rails (no network)."""
        if not await self._builder_proof_fresh(account_id):
            return False
        try:
            validation = await self._validation_row(account_id)
            agent_expires = _int_or_none(_row_value(validation, "expired_ms", None))
            if agent_expires is None:
                return False
            now_ms = int(self._now().timestamp() * 1000)
            return agent_expires - now_ms > BUILDER_EXPIRY_WARNING_MS
        except Exception:
            return False

    async def _builder_proof_fresh(self, account_id: str) -> bool:
        """Durable proof + TTL + current config, without the expiry window."""
        try:
            if not await self._durable_builder_proof_ok(account_id):
                return False
            row = await self._account_row(account_id)
            verified_at = _as_datetime(_row_value(row, "builder_verified_at", None))
            if verified_at is None:
                return False
            if (self._now() - verified_at).total_seconds() > self._permission_ttl:
                return False
            expected = self._builder_expected()
            if expected is None:
                return False
            expected_address, _, expected_fee = expected
            persisted_address = str(_row_value(row, "builder_address", "") or "")
            if persisted_address.strip().lower() != expected_address.strip().lower():
                return False
            try:
                persisted_fee = Decimal(str(_row_value(row, "builder_max_fee_rate", "")))
                configured_fee = Decimal(str(expected_fee))
            except (InvalidOperation, ValueError, TypeError, AttributeError):
                return False
            if not persisted_fee.is_finite() or not configured_fee.is_finite():
                return False
            return persisted_fee == configured_fee
        except Exception:
            return False

    async def _durable_builder_proof_ok(self, account_id: str) -> bool:
        """Structural proof check: complete snapshot bound to live identity."""
        try:
            row = await self._account_row(account_id)
            if row is None or str(_row_value(row, "role", "")) != "follower":
                return False
            if not _is_true(_row_value(row, "enabled", 0)):
                return False
            if str(_row_value(row, "identity_source", "direct") or "direct") != "builder":
                return False
            if not _row_value(row, "builder_address", None):
                return False
            if not _row_value(row, "builder_max_fee_rate", None):
                return False
            if not _row_value(row, "builder_verified_at", None):
                return False
            now_ms = int(self._now().timestamp() * 1000)
            try:
                snapshot_expiry = int(_row_value(row, "builder_agent_expires_at_ms", 0))
            except (TypeError, ValueError):
                return False
            if snapshot_expiry <= now_ms:
                return False
            validation = await self._validation_row(account_id)
            if validation is None:
                return False
            if (
                _row_bool(validation, "can_read") is not True
                or _row_bool(validation, "can_perp_trade") is not True
                or _row_bool(validation, "can_withdraw") is not False
            ):
                return False
            try:
                validation_expiry = int(_row_value(validation, "expired_ms", 0))
            except (TypeError, ValueError):
                return False
            if validation_expiry <= now_ms:
                return False
            current = await self._current_signer(account_id)
            stored = _row_value(validation, "signer_address", "")
            if not current or not isinstance(stored, str):
                return False
            return stored.strip().lower() == current.lower()
        except Exception:
            return False

    async def _invalidate_builder_proof(self, account_id: str) -> None:
        """Drop a disproven Builder snapshot; best-effort, never raises."""
        with contextlib.suppress(Exception):
            await self._call_optional(self._accounts, "clear_builder_snapshot", account_id)

    async def _repair_suspect_proof(self, account_id: str) -> None:
        """Drop validation/snapshot rows left by a replaced identity."""
        with contextlib.suppress(Exception):
            current = await self._current_signer(account_id)
            validation = await self._validation_row(account_id)
            stored = _row_value(validation, "signer_address", "") if validation is not None else ""
            if (
                not current
                or not isinstance(stored, str)
                or stored.strip().lower() != current.lower()
            ):
                await self._call_optional(self._validations, "delete", account_id)
                await self._call_optional(self._accounts, "clear_builder_snapshot", account_id)

    @staticmethod
    def _builder_reason_for(code: OnboardingErrorCode) -> AccountBuilderReason:
        if code == OnboardingErrorCode.BUILDER_NOT_CONFIRMED:
            return AccountBuilderReason.BUILDER_NOT_CONFIRMED
        if code == OnboardingErrorCode.BUILDER_FEE_MISMATCH:
            return AccountBuilderReason.FEE_MISMATCH
        return AccountBuilderReason.BUILDER_MISMATCH

    async def account_builder(self, user_id: int, refresh: bool = False) -> AccountBuilderDTO:
        """Authoritative Account + Builder attestation for the nested screen."""
        try:
            context, row, _ = await self._owned_account(user_id, allow_disabled=True)
            account_id = str(context.account_id)
            return await self._account_builder_for(context, row, account_id, refresh=refresh)
        except _SAFE_ERRORS:
            raise
        except Exception:
            raise ServiceUnavailableError("account builder attestation is unavailable") from None

    async def _account_builder_for(
        self, context: UserContext, row: Any, account_id: str, *, refresh: bool
    ) -> AccountBuilderDTO:
        now = self._now()
        account_masked = mask_address(str(_row_value(row, "user_address", "")))
        signer_masked = await self._identity(account_id)
        permission, permission_checked_at = await self._permission(account_id)
        source = str(_row_value(row, "identity_source", "direct") or "direct")
        if source not in {"direct", "builder"}:
            source = "direct"
        evidence_check_at = permission_checked_at
        evidence_check_age = (
            max(int((now - permission_checked_at).total_seconds()), 0)
            if permission_checked_at is not None
            else 0
        )
        if not _is_true(_row_value(row, "enabled", 0)):
            return AccountBuilderDTO(
                identity_source=source,
                state=AccountBuilderState.BLOCKED,
                reason=AccountBuilderReason.ACCOUNT_DISCONNECTED,
                remediation=None,
                account_masked=account_masked,
                signer_masked=signer_masked,
                permission=permission,
                last_check_at=evidence_check_at,
                age_seconds=evidence_check_age,
            )
        if source == "direct":
            return AccountBuilderDTO(
                identity_source="direct",
                state=AccountBuilderState.NOT_APPLICABLE,
                reason=AccountBuilderReason.DIRECT_ACCOUNT,
                remediation=None,
                account_masked=account_masked,
                signer_masked=signer_masked,
                permission=permission,
                agent_expires_at_ms=_int_or_none(
                    _row_value(await self._validation_row(account_id), "expired_ms", None)
                ),
                last_check_at=evidence_check_at,
                age_seconds=evidence_check_age,
            )
        if not refresh:
            return await self._cached_builder_dto(
                account_id, row, account_masked, signer_masked, permission, now
            )
        async with self._account_lock(account_id):
            return await self._locked_builder_refresh(context, account_id, signer_masked)

    async def _locked_builder_refresh(
        self,
        context: UserContext,
        account_id: str,
        signer_masked: str | None,
    ) -> AccountBuilderDTO:
        """Locked refresh core: a pre-lock row is never trusted (C4)."""
        fresh = await self._account_row(account_id)
        if (
            fresh is None
            or str(_row_value(fresh, "role", "")) != "follower"
            or not _is_true(_row_value(fresh, "enabled", 0))
            or str(_row_value(fresh, "identity_source", "direct") or "direct") != "builder"
        ):
            await self._repair_suspect_proof(account_id)
            return await self._account_builder_for(context, fresh, account_id, refresh=False)
        fresh_masked = mask_address(str(_row_value(fresh, "user_address", "")))
        live_signer = await self._identity(account_id)
        await self._permission(account_id)
        return await self._refresh_builder_dto(
            account_id, fresh, fresh_masked, live_signer or signer_masked
        )

    async def _cached_builder_dto(
        self,
        account_id: str,
        row: Any,
        account_masked: str | None,
        signer_masked: str | None,
        permission: PermissionSummary,
        now: datetime,
    ) -> AccountBuilderDTO:
        """Cheap cached read: durable evidence only, never a fresh verdict."""
        builder_address = _row_value(row, "builder_address", None)
        builder_name = _row_value(row, "builder_name", None)
        max_fee_rate = _row_value(row, "builder_max_fee_rate", None)
        verified_at = _as_datetime(_row_value(row, "builder_verified_at", None))
        validation = await self._validation_row(account_id)
        agent_expires = _int_or_none(_row_value(validation, "expired_ms", None))
        base = {
            "identity_source": "builder",
            "account_masked": account_masked,
            "signer_masked": signer_masked,
            "builder_address_masked": (
                mask_address(str(builder_address)) if builder_address else None
            ),
            "builder_name": str(builder_name) if builder_name else None,
            "max_fee_rate": str(max_fee_rate) if max_fee_rate else None,
            "permission": permission,
            "agent_expires_at_ms": agent_expires,
            "verified_at": verified_at,
        }
        if not builder_address or not max_fee_rate or verified_at is None:
            return AccountBuilderDTO(
                **base,  # type: ignore[arg-type]
                state=AccountBuilderState.UNAVAILABLE,
                reason=AccountBuilderReason.SNAPSHOT_MISSING,
                remediation=AccountBuilderRemediation.REFRESH,
                last_check_at=None,
                age_seconds=0,
            )
        evidence_at = verified_at
        evidence_age = max(int((now - verified_at).total_seconds()), 0)
        if await self._builder_verified(account_id):
            return AccountBuilderDTO(
                **base,  # type: ignore[arg-type]
                state=AccountBuilderState.VERIFIED,
                reason=AccountBuilderReason.NONE,
                remediation=None,
                last_check_at=evidence_at,
                age_seconds=evidence_age,
            )
        if (
            agent_expires is not None
            and agent_expires - int(now.timestamp() * 1000) <= BUILDER_EXPIRY_WARNING_MS
            and await self._builder_proof_fresh(account_id)
        ):
            return AccountBuilderDTO(
                **base,  # type: ignore[arg-type]
                state=AccountBuilderState.EXPIRING,
                reason=AccountBuilderReason.AGENT_EXPIRING,
                remediation=AccountBuilderRemediation.REAUTHORIZE,
                last_check_at=evidence_at,
                age_seconds=evidence_age,
            )
        if await self._durable_builder_proof_ok(account_id):
            return AccountBuilderDTO(
                **base,  # type: ignore[arg-type]
                state=AccountBuilderState.STALE,
                reason=AccountBuilderReason.TRANSIENT_UNAVAILABLE,
                remediation=AccountBuilderRemediation.REFRESH,
                last_check_at=evidence_at,
                age_seconds=evidence_age,
            )
        return AccountBuilderDTO(
            **base,  # type: ignore[arg-type]
            state=AccountBuilderState.BLOCKED,
            reason=AccountBuilderReason.AGENT_INVALID,
            remediation=AccountBuilderRemediation.REAUTHORIZE,
            last_check_at=evidence_at,
            age_seconds=evidence_age,
        )

    async def _stale_or_unavailable_dto(
        self,
        account_id: str,
        row: Any,
        account_masked: str | None,
        signer_masked: str | None,
        permission: PermissionSummary,
        now: datetime,
    ) -> AccountBuilderDTO:
        """Transient failure: keep a bound snapshot as stale, else unavailable."""
        builder_address = _row_value(row, "builder_address", None)
        builder_name = _row_value(row, "builder_name", None)
        max_fee_rate = _row_value(row, "builder_max_fee_rate", None)
        verified_at = _as_datetime(_row_value(row, "builder_verified_at", None))
        validation = await self._validation_row(account_id)
        agent_expires = _int_or_none(_row_value(validation, "expired_ms", None))
        current = await self._current_signer(account_id)
        stored = _row_value(validation, "signer_address", "") if validation is not None else ""
        bound = (
            bool(builder_address)
            and bool(max_fee_rate)
            and verified_at is not None
            and validation is not None
            and bool(current)
            and isinstance(stored, str)
            and stored.strip().lower() == current.lower()
        )
        if bound:
            age = max(int((now - verified_at).total_seconds()), 0) if verified_at is not None else 0
            return AccountBuilderDTO(
                identity_source="builder",
                state=AccountBuilderState.STALE,
                reason=AccountBuilderReason.TRANSIENT_UNAVAILABLE,
                remediation=AccountBuilderRemediation.REFRESH,
                account_masked=account_masked,
                signer_masked=signer_masked,
                builder_address_masked=mask_address(str(builder_address)),
                builder_name=str(builder_name) if builder_name else None,
                max_fee_rate=str(max_fee_rate),
                permission=permission,
                agent_expires_at_ms=agent_expires,
                verified_at=verified_at,
                last_check_at=verified_at,
                age_seconds=age,
            )
        return AccountBuilderDTO(
            identity_source="builder",
            state=AccountBuilderState.UNAVAILABLE,
            reason=AccountBuilderReason.SNAPSHOT_MISSING,
            remediation=AccountBuilderRemediation.REFRESH,
            account_masked=account_masked,
            signer_masked=signer_masked,
            permission=permission,
            agent_expires_at_ms=agent_expires,
            last_check_at=None,
            age_seconds=0,
        )

    async def _identity_changed_dto(
        self,
        account_masked: str | None,
        signer_masked: str | None,
        permission: PermissionSummary,
    ) -> AccountBuilderDTO:
        """Fail-closed verdict when the identity moved mid-read (C4)."""
        return AccountBuilderDTO(
            identity_source="builder",
            state=AccountBuilderState.STALE,
            reason=AccountBuilderReason.IDENTITY_CHANGED,
            remediation=AccountBuilderRemediation.REFRESH,
            account_masked=account_masked,
            signer_masked=signer_masked,
            permission=permission,
            last_check_at=None,
            age_seconds=0,
        )

    async def _refresh_builder_dto(
        self,
        account_id: str,
        row: Any,
        account_masked: str | None,
        signer_masked: str | None,
    ) -> AccountBuilderDTO:
        """Authoritative refresh: signed Agent + Builder reads, race-gated store."""
        version_before = await self._account_version(account_id)
        try:
            await self._refresh_permission_snapshot(account_id)
        except StaleOperationError:
            await self._invalidate_builder_proof(account_id)
            permission, _ = await self._permission(account_id)
            validation = await self._validation_row(account_id)
            return AccountBuilderDTO(
                identity_source="builder",
                state=AccountBuilderState.BLOCKED,
                reason=AccountBuilderReason.AGENT_INVALID,
                remediation=AccountBuilderRemediation.REAUTHORIZE,
                account_masked=account_masked,
                signer_masked=signer_masked,
                permission=permission,
                agent_expires_at_ms=_int_or_none(_row_value(validation, "expired_ms", None)),
                last_check_at=None,
                age_seconds=0,
            )
        except ServiceUnavailableError:
            permission, _ = await self._permission(account_id)
            return await self._stale_or_unavailable_dto(
                account_id, row, account_masked, signer_masked, permission, self._now()
            )
        expected = self._builder_expected()
        if expected is None:
            raise ServiceUnavailableError("builder attestation is not configured")
        expected_address, _, expected_fee = expected
        try:
            records = await self._call_required(self._runtime, "refresh_builder_record", account_id)
        except (ServiceUnavailableError, AsterError):
            permission, _ = await self._permission(account_id)
            return await self._stale_or_unavailable_dto(
                account_id, row, account_masked, signer_masked, permission, self._now()
            )
        try:
            record = validate_builder_record(
                records if isinstance(records, list) else [],
                user_address=str(_row_value(row, "user_address", "")),
                builder_address=expected_address,
                max_fee_rate=expected_fee,
            )
        except OnboardingError as exc:
            await self._invalidate_builder_proof(account_id)
            permission, _ = await self._permission(account_id)
            validation = await self._validation_row(account_id)
            return AccountBuilderDTO(
                identity_source="builder",
                state=AccountBuilderState.BLOCKED,
                reason=self._builder_reason_for(exc.code),
                remediation=AccountBuilderRemediation.REAUTHORIZE,
                account_masked=account_masked,
                signer_masked=signer_masked,
                permission=permission,
                agent_expires_at_ms=_int_or_none(_row_value(validation, "expired_ms", None)),
                last_check_at=None,
                age_seconds=0,
            )
        try:
            version_after = await self._account_version(account_id)
        except ServiceUnavailableError:
            permission, _ = await self._permission(account_id)
            return AccountBuilderDTO(
                identity_source="builder",
                state=AccountBuilderState.BLOCKED,
                reason=AccountBuilderReason.ACCOUNT_DISCONNECTED,
                remediation=None,
                account_masked=account_masked,
                signer_masked=signer_masked,
                permission=permission,
                last_check_at=None,
                age_seconds=0,
            )
        if version_after != version_before:
            await self._repair_suspect_proof(account_id)
            permission, _ = await self._permission(account_id)
            return await self._identity_changed_dto(account_masked, signer_masked, permission)
        commit_row = await self._account_row(account_id)
        if (
            commit_row is None
            or str(_row_value(commit_row, "role", "")) != "follower"
            or not _is_true(_row_value(commit_row, "enabled", 0))
            or str(_row_value(commit_row, "identity_source", "direct") or "direct") != "builder"
            or str(_row_value(commit_row, "user_address", ""))
            != str(_row_value(row, "user_address", ""))
        ):
            await self._repair_suspect_proof(account_id)
            permission, _ = await self._permission(account_id)
            return await self._identity_changed_dto(account_masked, signer_masked, permission)
        moment = self._now()
        moment_ms = int(moment.timestamp() * 1000)
        validation = await self._validation_row(account_id)
        agent_expiry_ms = int(_row_value(validation, "expired_ms", 0) or 0)
        record_builder = _row_value(record, "builder_address", expected_address)
        record_name = _row_value(record, "builder_name", None)
        record_fee = _row_value(record, "max_fee_rate", expected_fee)
        fresh_signer = await self._identity(account_id)
        if fresh_signer is not None:
            signer_masked = fresh_signer
        resolved_name = str(record_name) if record_name else expected[1]
        await self._call_required(
            self._accounts,
            "set_builder_snapshot",
            account_id,
            builder_address=str(record_builder),
            builder_name=resolved_name,
            builder_max_fee_rate=str(record_fee),
            builder_agent_expires_at_ms=agent_expiry_ms,
            builder_verified_at=moment.isoformat(),
        )
        permission, _ = await self._permission(account_id)
        expiring = agent_expiry_ms - moment_ms <= BUILDER_EXPIRY_WARNING_MS
        return AccountBuilderDTO(
            identity_source="builder",
            state=AccountBuilderState.EXPIRING if expiring else AccountBuilderState.VERIFIED,
            reason=AccountBuilderReason.AGENT_EXPIRING if expiring else AccountBuilderReason.NONE,
            remediation=AccountBuilderRemediation.REAUTHORIZE if expiring else None,
            account_masked=account_masked,
            signer_masked=signer_masked,
            builder_address_masked=mask_address(str(record_builder)),
            builder_name=resolved_name,
            max_fee_rate=str(record_fee),
            permission=permission,
            agent_expires_at_ms=agent_expiry_ms,
            verified_at=moment,
            last_check_at=moment,
            age_seconds=0,
        )

    async def builder_reauthorize_prepare(self, user_id: int) -> BuilderPrepareDTO:
        """Start a same-signer re-approval; allowed only from a typed state."""
        try:
            await self._ensure_testnet()
            if self._builder_onboarding is None:
                raise ServiceUnavailableError("builder onboarding is unavailable")
            context, row, _ = await self._owned_account(user_id, allow_disabled=True)
            account_id = str(context.account_id)
            if not _is_true(_row_value(row, "enabled", 0)):
                raise ValidationError("account is disconnected")
            if str(_row_value(row, "identity_source", "direct") or "direct") != "builder":
                raise ValidationError("reauthorization requires a builder account")
            self._require_method(self._runtime, "pause_account")
            async with self._account_lock(account_id):
                signer_masked = await self._identity(account_id)
                current = await self._locked_builder_refresh(context, account_id, signer_masked)
                if current.state is AccountBuilderState.BLOCKED and (
                    current.reason is AccountBuilderReason.ACCOUNT_DISCONNECTED
                ):
                    raise ValidationError("account is disconnected")
                if current.state not in {
                    AccountBuilderState.EXPIRING,
                    AccountBuilderState.BLOCKED,
                }:
                    raise ValidationError("reauthorization is not required")
                await self._call_required(
                    self._settings, "patch_policy", account_id, allow_new_entries=False
                )
                await self._call_required(self._runtime, "pause_account", account_id)
                try:
                    result = await self._call_required(
                        self._builder_onboarding, "reauthorize_prepare", context.user_id
                    )
                except OnboardingError as exc:
                    raise OnboardingApplicationError(exc.code) from None
            return BuilderPrepareDTO(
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
        except _SAFE_ERRORS:
            raise
        except Exception:
            raise ServiceUnavailableError("builder reauthorization is unavailable") from None

    async def builder_reauthorize_submit(
        self, user_id: int, pending_id: str, signature: str
    ) -> BuilderReauthorizedDTO:
        """Complete a same-signer re-approval; the account stays paused."""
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
            try:
                result = await self._call_required(
                    self._builder_onboarding,
                    "reauthorize_submit",
                    BuilderSubmitRequest(
                        telegram_user_id=context.user_id,
                        pending_id=pending_id.strip(),
                        signature=signature.strip(),
                    ),
                )
            except OnboardingError as exc:
                raise OnboardingApplicationError(exc.code) from None
            if str(result.account_id) != stable_account_id(context.user_id) or not result.paused:
                raise ValidationError("reauthorization result is invalid")
            return BuilderReauthorizedDTO(
                account_id=str(result.account_id),
                account_masked=str(result.account_masked),
                signer_masked=str(result.signer_masked),
                builder_name=str(result.builder_name),
                max_fee_rate=str(result.max_fee_rate),
                agent_expires_at_ms=int(result.agent_expires_at_ms),
                paused=True,
                message="builder authorization renewed paused",
            )
        except _SAFE_ERRORS:
            raise
        except Exception:
            raise ServiceUnavailableError("builder reauthorization is unavailable") from None
