"""Concrete Stage 2 onboarding store and Direct/Builder adapters."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from copytradeaster.app import App
from copytradeaster.aster.trading_api import AsterClient
from copytradeaster.credentials.service import SqliteCredentials
from copytradeaster.onboarding.builder import BuilderOnboardingService
from copytradeaster.onboarding.direct import DirectOnboardingService
from copytradeaster.onboarding.errors import OnboardingError, OnboardingErrorCode
from copytradeaster.onboarding.models import (
    BuilderOnboardingConfig,
    BuilderOnboardingResult,
    BuilderPrepareRequest,
    BuilderPrepareResult,
    BuilderReauthorizeResult,
    BuilderSubmitRequest,
    DirectOnboardingConfig,
    DirectOnboardingRequest,
    DirectOnboardingResult,
    DirectPreflightResult,
    OnboardingCommit,
    ReauthorizeContext,
    stable_account_id,
)
from copytradeaster.onboarding.providers import (
    EphemeralIdentityProvider,
    EphemeralKeyProvider,
    OnboardingStore,
)
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import (
    AgentValidation,
    BuilderOnboardingAttempt,
    BuilderOnboardingAttemptsRepo,
    TelegramUserRepo,
    _conn_execute,
    _conn_fetchone,
)
from copytradeaster.trading.leverage import LeverageError


async def read_account_version(db: Database, account_id: str) -> str | None:
    """Credential/validation version marker shared by store and runtime adapter."""
    row: Any = await db.fetchone(
        "SELECT c.updated_at, a.signer_address, ac.enabled "
        "FROM credentials c "
        "JOIN accounts ac ON ac.id=c.account_id "
        "LEFT JOIN agent_validations a ON a.account_id=c.account_id "
        "WHERE c.account_id=?",
        (account_id,),
    )
    if row is None:
        return None
    return f"{row['updated_at']}:{row['signer_address'] or '-'}:{int(row['enabled'])}"


async def prepare_follower_leverage(app: App, account_id: str) -> None:
    """Provision leverage for a published follower before entries are allowed.

    Runs in the adapter seam - never inside the transport-neutral onboarding
    service. REAL accounts only; SHADOW runtimes have no exchange leverage.
    """
    manager = getattr(app, "leverage", None)
    if manager is None:
        return
    runtime = app.follower_registry.get(account_id)
    if runtime is None or getattr(runtime, "execution_mode", "REAL") != "REAL":
        return
    symbols = tuple(s for s in app.cfg.symbol_whitelist if s and s != "*")
    if not symbols:
        return
    report = await manager.prepare_account(account_id, symbols)
    if report.failed:
        details = ", ".join(
            f"{symbol}:{category}" for symbol, category in sorted(report.failed.items())
        )
        raise LeverageError(f"leverage prepare failed: {details}")


class SqliteOnboardingStore(OnboardingStore):
    """Persist direct/builder onboarding through the encrypted credentials boundary."""

    def __init__(
        self,
        db: Database,
        credentials: SqliteCredentials,
        users: TelegramUserRepo | None = None,
        *,
        permission_override: bool = False,
    ) -> None:
        self._db = db
        self._credentials = credentials
        self._users = users or TelegramUserRepo(db)
        self._permission_override = permission_override
        self._attempts_repo: BuilderOnboardingAttemptsRepo | None = None

    def _attempts(self) -> BuilderOnboardingAttemptsRepo:
        if self._attempts_repo is None:
            self._attempts_repo = BuilderOnboardingAttemptsRepo(
                self._db, self._credentials.encryption_key
            )
        return self._attempts_repo

    @property
    def permission_override(self) -> bool:
        return self._permission_override

    async def find_identity_conflict(self, telegram_user_id: int, user_address: str) -> str | None:
        owner = await self._users.get(telegram_user_id)
        if owner is None or str(owner["role"]) not in {"USER", "ADMIN"}:
            return "owner"
        expected_account_id = stable_account_id(telegram_user_id)
        if owner["account_id"] is not None:
            if str(owner["account_id"]) != expected_account_id:
                return "owner"
            account = await self._db.fetchone(
                "SELECT enabled FROM accounts WHERE id=?", (owner["account_id"],)
            )
            if account is not None and int(account["enabled"]):
                return "owner"

        row = await self._db.fetchone(
            "SELECT id, role, enabled FROM accounts WHERE lower(user_address)=lower(?)",
            (user_address,),
        )
        if row is None:
            return None
        if str(row["role"]) == "master":
            return "master"
        if int(row["enabled"]):
            return "address"
        linked_owner = await self._users.by_account(str(row["id"]))
        if (
            str(row["id"]) == expected_account_id
            and linked_owner is not None
            and int(linked_owner["telegram_user_id"]) == int(telegram_user_id)
            and str(linked_owner["role"]) in {"USER", "ADMIN"}
        ):
            return None
        return "address"

    async def owner_for(self, telegram_user_id: int) -> Any | None:
        """Return the pre-allowlisted row used by onboarding/replacement."""
        return await self._users.get(telegram_user_id)

    async def identity_for_recovery(
        self, account_id: str, telegram_user_id: int
    ) -> tuple[str, str] | None:
        """Return (user_address, signer_address) when this user durably owns the account."""
        owner = await self._users.get(telegram_user_id)
        if owner is None or str(owner["role"]) not in {"USER", "ADMIN"}:
            return None
        if str(owner["account_id"] or "") != account_id:
            return None
        account = await self._db.fetchone(
            "SELECT user_address, enabled FROM accounts WHERE id=?", (account_id,)
        )
        if account is None or not int(account["enabled"]):
            return None
        validation = await self._db.fetchone(
            "SELECT signer_address FROM agent_validations WHERE account_id=?", (account_id,)
        )
        if validation is None:
            return None
        return str(account["user_address"]), str(validation["signer_address"])

    def validation_record(self, payload: OnboardingCommit | Any) -> AgentValidation:
        validation = payload.validation
        checked_at = datetime.fromtimestamp(
            validation.checked_at_ms / 1000,
            tz=UTC,
        ).isoformat()
        return AgentValidation(
            signer_address=validation.signer_address,
            can_read=validation.can_read,
            can_perp_trade=validation.can_perp_trade,
            can_withdraw=validation.can_withdraw,
            expired_ms=validation.expired_ms,
            ip_whitelist=validation.ip_whitelist,
            status="VALID_OVERRIDE" if self._permission_override else "VALID",
            checked_at=checked_at,
        )

    async def replace_identity(
        self,
        *,
        account_id: str,
        user_address: str,
        signer_private_key: str,
        telegram_user_id: int,
        validation: Any,
    ) -> None:
        owner = await self.owner_for(telegram_user_id)
        if (
            owner is None
            or str(owner["role"]) not in {"USER", "ADMIN"}
            or str(owner["account_id"]) != account_id
        ):
            raise ValueError("Telegram user must own the follower account")
        await self._credentials.replace_identity(
            account_id=account_id,
            user=user_address,
            signer_private_key_hex=signer_private_key,
            role="follower",
            label=account_id,
            validation=self.validation_record(validation),
            owner_telegram_user_id=telegram_user_id,
            owner_chat_id=int(owner["chat_id"]),
        )

    async def commit_onboarding(self, payload: OnboardingCommit) -> None:
        owner = await self._users.get(payload.telegram_user_id)
        if owner is None or str(owner["role"]) not in {"USER", "ADMIN"}:
            raise ValueError("Telegram user must be pre-allowlisted")
        if owner["account_id"] not in (None, payload.account_id):
            raise ValueError("Telegram user owns another account")
        if payload.account_id != stable_account_id(payload.telegram_user_id):
            raise ValueError("account ID is not the stable Telegram account ID")
        validation = self.validation_record(payload)
        builder_verified_at: str | None = None
        if payload.identity_source == "builder":
            if (
                not payload.builder_address
                or not payload.builder_max_fee_rate
                or payload.builder_agent_expires_at_ms is None
                or payload.builder_verified_at_ms is None
            ):
                raise ValueError("builder attestation snapshot is required")
            builder_verified_at = datetime.fromtimestamp(
                payload.builder_verified_at_ms / 1000, tz=UTC
            ).isoformat()
        await self._credentials.commit_onboarding(
            account_id=payload.account_id,
            user=payload.user_address,
            signer_private_key_hex=payload.signer_private_key,
            role="follower",
            label=payload.label,
            owner_telegram_user_id=payload.telegram_user_id,
            owner_chat_id=int(owner["chat_id"]),
            validation=validation,
            identity_source=payload.identity_source,
            builder_address=payload.builder_address,
            builder_name=payload.builder_name,
            builder_max_fee_rate=payload.builder_max_fee_rate,
            builder_agent_expires_at_ms=payload.builder_agent_expires_at_ms,
            builder_verified_at=builder_verified_at,
        )

    async def get_reauthorize_context(self, telegram_user_id: int) -> ReauthorizeContext | None:
        """Return the current builder identity when same-signer re-approval applies."""
        owner: Any = await self._users.get(telegram_user_id)
        if owner is None or str(owner["role"]) not in {"USER", "ADMIN"}:
            return None
        account_id = owner["account_id"]
        if not account_id:
            return None
        account: Any = await self._db.fetchone(
            "SELECT user_address, role, enabled, identity_source FROM accounts WHERE id=?",
            (str(account_id),),
        )
        if (
            account is None
            or str(account["role"]) != "follower"
            or not int(account["enabled"])
            or str(account["identity_source"] or "direct") != "builder"
        ):
            return None
        validation: Any = await self._db.fetchone(
            "SELECT signer_address FROM agent_validations WHERE account_id=?",
            (str(account_id),),
        )
        if validation is None or not str(validation["signer_address"] or "").strip():
            return None
        return ReauthorizeContext(
            account_id=str(account_id),
            user_address=str(account["user_address"]),
            signer_address=str(validation["signer_address"]),
        )

    async def account_version(self, account_id: str) -> str | None:
        """Credential/validation version marker for attestation race checks."""
        return await read_account_version(self._db, account_id)

    async def commit_reauthorization(
        self,
        *,
        account_id: str,
        telegram_user_id: int,
        validation: AgentValidation,
        builder_address: str,
        builder_name: str,
        builder_max_fee_rate: str,
        builder_agent_expires_at_ms: int,
        builder_verified_at: str,
        expected_version: str,
    ) -> None:
        """Atomically repair the Builder proof for the current identity."""
        async with self._db.transaction() as conn:
            owner = await _conn_fetchone(
                conn,
                "SELECT account_id, role FROM telegram_users WHERE telegram_user_id=?",
                (int(telegram_user_id),),
            )
            if (
                owner is None
                or str(owner["account_id"]) != account_id
                or str(owner["role"]) not in {"USER", "ADMIN"}
            ):
                raise ValueError("Telegram user must own the follower account")
            account = await _conn_fetchone(
                conn,
                "SELECT role, enabled, identity_source FROM accounts WHERE id=?",
                (account_id,),
            )
            if account is None or str(account["role"]) != "follower" or not int(account["enabled"]):
                raise ValueError("builder account is not active")
            version_row = await _conn_fetchone(
                conn,
                "SELECT c.updated_at, a.signer_address, ac.enabled "
                "FROM credentials c "
                "JOIN accounts ac ON ac.id=c.account_id "
                "LEFT JOIN agent_validations a ON a.account_id=c.account_id "
                "WHERE c.account_id=?",
                (account_id,),
            )
            if version_row is None:
                raise ValueError("account identity is gone")
            current_version = (
                f"{version_row['updated_at']}:"
                f"{version_row['signer_address'] or '-'}:"
                f"{int(version_row['enabled'])}"
            )
            if current_version != expected_version:
                raise ValueError("account identity changed during verification")
            if (
                str(validation.signer_address).casefold()
                != str(version_row["signer_address"] or "").casefold()
                or not str(version_row["signer_address"] or "").strip()
            ):
                raise ValueError("attestation signer does not match current identity")
            await _conn_execute(
                conn,
                "INSERT INTO agent_validations(account_id, signer_address, can_read, "
                "can_perp_trade, can_withdraw, expired_ms, ip_whitelist, status, "
                "checked_at, last_error_code) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(account_id) DO UPDATE SET signer_address=excluded.signer_address, "
                "can_read=excluded.can_read, can_perp_trade=excluded.can_perp_trade, "
                "can_withdraw=excluded.can_withdraw, expired_ms=excluded.expired_ms, "
                "ip_whitelist=excluded.ip_whitelist, status=excluded.status, "
                "checked_at=excluded.checked_at, last_error_code=excluded.last_error_code",
                (
                    account_id,
                    validation.signer_address,
                    int(validation.can_read),
                    int(validation.can_perp_trade),
                    int(validation.can_withdraw),
                    validation.expired_ms,
                    validation.ip_whitelist,
                    validation.status,
                    validation.checked_at,
                    validation.last_error_code,
                ),
            )
            await _conn_execute(
                conn,
                "UPDATE accounts SET identity_source='builder', builder_address=?, "
                "builder_name=?, builder_max_fee_rate=?, builder_agent_expires_at_ms=?, "
                "builder_verified_at=? WHERE id=?",
                (
                    builder_address,
                    builder_name,
                    builder_max_fee_rate,
                    int(builder_agent_expires_at_ms),
                    builder_verified_at,
                    account_id,
                ),
            )
            await _conn_execute(
                conn,
                "UPDATE copy_settings SET allow_new_entries=0 WHERE account_id=?",
                (account_id,),
            )

    async def get_builder_attempt(self, telegram_user_id: int) -> BuilderOnboardingAttempt | None:
        return await self._attempts().get_by_user_id(telegram_user_id)

    async def get_builder_attempt_by_pending_id(
        self, pending_id: str
    ) -> BuilderOnboardingAttempt | None:
        return await self._attempts().get_by_pending_id(pending_id)

    async def save_builder_attempt(self, attempt: BuilderOnboardingAttempt) -> None:
        await self._attempts().save(attempt)

    async def update_builder_attempt_state(
        self, pending_id: str, state: str, *, last_error_code: str | None = None
    ) -> bool:
        return await self._attempts().update_state(
            pending_id, state, last_error_code=last_error_code
        )

    async def delete_builder_attempt(self, telegram_user_id: int) -> bool:
        return await self._attempts().delete(telegram_user_id)

    async def delete_builder_attempt_by_pending_id(self, pending_id: str) -> bool:
        return await self._attempts().delete_by_pending_id(pending_id)

    async def cleanup_expired_prepared_attempts(self, now_ms: int) -> int:
        return await self._attempts().cleanup_expired_prepared(now_ms)


class _BaseAppOnboardingAdapter:
    """Shared App-scoped Aster client factory and paused follower activation."""

    def __init__(self, app: App, store: SqliteOnboardingStore) -> None:
        self._app = app
        self._store = store

    def _master_user_address(self) -> str | None:
        if "main" in self._app.credentials.account_ids(role="master"):
            return self._app.credentials.identity("main").user
        return None

    def _require_ip_whitelist(self) -> bool:
        override = bool(self._app.cfg.testnet_ip_whitelist_override and self._app.cfg.is_testnet)
        return self._app.cfg.require_agent_ip_whitelist and not override

    def _client_factory(
        self,
        identities: EphemeralIdentityProvider,
        keys: EphemeralKeyProvider,
    ) -> AsterClient:
        return AsterClient(
            http=self._app.http,
            base_url=self._app.cfg.rest_base_url,
            limiter=self._app.limiter,
            identities=identities,
            keys=keys,
            nonces=self._app.nonces,
            dry_run=self._app.cfg.dry_run,
        )

    async def _activate(self, account_id: str) -> None:
        if self._app.follower_registry.get(account_id) is None:
            await self._app.register_follower(account_id)
        # The account is committed paused; leverage must be confirmed per
        # symbol BEFORE the user is allowed to resume entries.
        await prepare_follower_leverage(self._app, account_id)


class DirectOnboardingAdapter(_BaseAppOnboardingAdapter):
    """Aster V3 signed preflight/commit adapter for direct Telegram onboarding."""

    def __init__(self, app: App, store: SqliteOnboardingStore) -> None:
        super().__init__(app, store)
        config = DirectOnboardingConfig(
            base_url=app.cfg.rest_base_url,
            trading_chain_id=app.cfg.network_profile.trading_chain_id,
            expected_egress_ips=tuple(app.cfg.aster_egress_ips),
            require_agent_ip_whitelist=self._require_ip_whitelist(),
            expiry_safety_margin_ms=5 * 60 * 1000,
            expected_position_mode=app.cfg.position_mode,
            master_user_address=self._master_user_address(),
        )
        self._service = DirectOnboardingService(
            self._client_factory,
            store,
            config=config,
            activation=self._activate,
        )

    async def onboard(self, request: DirectOnboardingRequest) -> DirectOnboardingResult:
        return await self._service.onboard(request)

    async def replace(
        self, request: DirectOnboardingRequest, *, preflight: Any
    ) -> DirectOnboardingResult:
        if not isinstance(request, DirectOnboardingRequest) or not isinstance(
            preflight, DirectPreflightResult
        ):
            raise OnboardingError(OnboardingErrorCode.INVALID_INPUT)
        try:
            account_id = stable_account_id(request.telegram_user_id)
        except ValueError:
            raise OnboardingError(OnboardingErrorCode.INVALID_INPUT) from None
        if request.declared_signer_address.casefold() != (
            preflight.validation.signer_address.casefold()
        ):
            raise OnboardingError(OnboardingErrorCode.INVALID_INPUT)
        if not preflight.read_bundle.is_flat or preflight.read_bundle.open_orders:
            raise OnboardingError(OnboardingErrorCode.ACCOUNT_NOT_FLAT)
        row = await self._app.db.fetchone(
            "SELECT id, role, user_address, enabled FROM accounts WHERE id=?",
            (account_id,),
        )
        owner = await self._store.owner_for(request.telegram_user_id)
        if (
            row is None
            or str(row["role"]) != "follower"
            or not int(row["enabled"])
            or str(row["user_address"]).casefold() != request.user_address.casefold()
            or owner is None
            or str(owner["role"]) not in {"USER", "ADMIN"}
            or str(owner["account_id"]) != account_id
        ):
            raise OnboardingError(OnboardingErrorCode.USER_ADDRESS_CONFLICT)
        try:
            await self._store.replace_identity(
                account_id=account_id,
                user_address=str(row["user_address"]),
                signer_private_key=request.signer_private_key,
                telegram_user_id=request.telegram_user_id,
                validation=preflight,
            )
        except OnboardingError:
            raise
        except Exception:
            raise OnboardingError(OnboardingErrorCode.COMMIT_FAILED) from None
        return DirectOnboardingResult(
            account_id=account_id,
            masked_user_address=preflight.masked_user_address,
            masked_signer_address=preflight.masked_signer_address,
            position_mode=preflight.position_mode,
            balance_assets=tuple(balance.asset for balance in preflight.read_bundle.balances),
            position_count=sum(
                position.position_amt != Decimal(0) for position in preflight.read_bundle.positions
            ),
            available_usdt=preflight.available_usdt,
            paused=True,
        )


class BuilderOnboardingAdapter(_BaseAppOnboardingAdapter):
    """Aster V3 Builder-flow onboarding adapter for Mini App onboarding/reauth."""

    def __init__(self, app: App, store: SqliteOnboardingStore) -> None:
        super().__init__(app, store)
        extra: dict[str, Any] = {}
        if "aster_chain" in BuilderOnboardingConfig.__dataclass_fields__:
            aster_chain = getattr(app.cfg.network_profile, "aster_chain", None)
            if aster_chain is not None:
                extra["aster_chain"] = aster_chain
        config = BuilderOnboardingConfig(
            base_url=app.cfg.rest_base_url,
            trading_chain_id=app.cfg.network_profile.trading_chain_id,
            registration_chain_id=app.cfg.registration_chain_id,
            builder_address=app.cfg.builder_address,
            builder_name=app.cfg.builder_name,
            max_fee_rate=app.cfg.max_fee_rate,
            agent_expiry_days=app.cfg.builder_agent_expiry_days,
            approval_ttl_s=app.cfg.builder_approval_ttl_s,
            expected_egress_ips=tuple(app.cfg.aster_egress_ips),
            require_agent_ip_whitelist=self._require_ip_whitelist(),
            expected_position_mode=app.cfg.position_mode,
            master_user_address=self._master_user_address(),
            **extra,
        )
        self._service = BuilderOnboardingService(
            app.http,
            app.limiter,
            self._client_factory,
            store,
            config=config,
            activation=self._activate,
            runtime_client_factory=self._runtime_client,
        )

    def _runtime_client(self, account_id: str) -> Any:
        """Live signed-read client for the current identity (reauthorization only)."""
        runtime = self._app.follower_registry.get(account_id)
        if runtime is None:
            raise KeyError(f"follower runtime {account_id!r} not found")
        return runtime.client

    async def prepare(self, request: BuilderPrepareRequest) -> BuilderPrepareResult:
        return await self._service.prepare(request)

    async def submit(self, request: BuilderSubmitRequest) -> BuilderOnboardingResult:
        return await self._service.submit(request)

    async def reauthorize_prepare(self, telegram_user_id: int) -> BuilderPrepareResult:
        return await self._service.reauthorize_prepare(telegram_user_id)

    async def reauthorize_submit(self, request: BuilderSubmitRequest) -> BuilderReauthorizeResult:
        return await self._service.reauthorize_submit(request)

    async def identity_for_recovery(
        self, account_id: str, telegram_user_id: int
    ) -> tuple[str, str] | None:
        return await self._store.identity_for_recovery(account_id, telegram_user_id)

    async def get_builder_attempt(self, telegram_user_id: int) -> Any:
        return await self._store.get_builder_attempt(telegram_user_id)

    async def delete_builder_attempt(self, telegram_user_id: int) -> bool:
        return await self._store.delete_builder_attempt(telegram_user_id)


__all__ = [
    "BuilderOnboardingAdapter",
    "DirectOnboardingAdapter",
    "SqliteOnboardingStore",
    "prepare_follower_leverage",
    "read_account_version",
]
