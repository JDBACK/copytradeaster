"""Concrete Stage 2 onboarding store and Direct/Builder adapters."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from copytradeaster.app import App
from copytradeaster.aster.trading_api import AsterClient
from copytradeaster.credentials.service import SqliteCredentials
from copytradeaster.credentials.store import upsert_agent_validation
from copytradeaster.onboarding import models as om
from copytradeaster.onboarding import providers as op
from copytradeaster.onboarding.builder import BuilderOnboardingService
from copytradeaster.onboarding.direct import DirectOnboardingService
from copytradeaster.onboarding.errors import OnboardingError, OnboardingErrorCode
from copytradeaster.storage import repositories as repos
from copytradeaster.storage.database import Database
from copytradeaster.trading.leverage import LeverageError

_ALLOWED_ROLES = frozenset({"USER", "ADMIN"})
_VERSION_SQL = (
    "SELECT c.updated_at, a.signer_address, ac.enabled FROM credentials c "
    "JOIN accounts ac ON ac.id=c.account_id "
    "LEFT JOIN agent_validations a ON a.account_id=c.account_id WHERE c.account_id=?"
)
_BUILDER_UPDATE_SQL = (
    "UPDATE accounts SET identity_source='builder', builder_address=?, builder_name=?, "
    "builder_max_fee_rate=?, builder_agent_expires_at_ms=?, builder_verified_at=? WHERE id=?"
)
_PAUSE_SQL = "UPDATE copy_settings SET allow_new_entries=0 WHERE account_id=?"
_BUILDER_FIELDS = (
    "identity_source",
    "builder_address",
    "builder_name",
    "builder_max_fee_rate",
    "builder_agent_expires_at_ms",
)
_ATTEMPT_METHODS = {
    "get_builder_attempt": "get_by_user_id",
    "get_builder_attempt_by_pending_id": "get_by_pending_id",
    "save_builder_attempt": "save",
    "update_builder_attempt_state": "update_state",
    "delete_builder_attempt": "delete",
    "delete_builder_attempt_by_pending_id": "delete_by_pending_id",
    "cleanup_expired_prepared_attempts": "cleanup_expired_prepared",
}
_BUILDER_SVC_METHODS = frozenset({"prepare", "submit", "reauthorize_prepare", "reauthorize_submit"})
_BUILDER_STORE_METHODS = frozenset(
    {"identity_for_recovery", "get_builder_attempt", "delete_builder_attempt"}
)


def _fmt_version(row: Any) -> str:
    return f"{row['updated_at']}:{row['signer_address'] or '-'}:{int(row['enabled'])}"


def _epoch_iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=UTC).isoformat()


def _valid_owner(owner: Any | None, aid: str | None = None) -> bool:
    if owner is None or str(owner["role"]) not in _ALLOWED_ROLES:
        return False
    return aid is None or (owner["account_id"] is not None and str(owner["account_id"]) == aid)


async def read_account_version(db: Database, account_id: str) -> str | None:
    row: Any = await db.fetchone(_VERSION_SQL, (account_id,))
    return None if row is None else _fmt_version(row)


async def prepare_follower_leverage(app: App, account_id: str) -> None:
    mgr, rt = getattr(app, "leverage", None), app.follower_registry.get(account_id)
    if mgr is None or rt is None or getattr(rt, "execution_mode", "REAL") != "REAL":
        return
    symbols = tuple(s for s in app.cfg.symbol_whitelist if s and s != "*")
    if not symbols:
        return
    rep = await mgr.prepare_account(account_id, symbols)
    if rep.failed:
        details = ", ".join(f"{s}:{c}" for s, c in sorted(rep.failed.items()))
        raise LeverageError(f"leverage prepare failed: {details}")


class SqliteOnboardingStore:
    def __init__(
        self,
        db: Database,
        credentials: SqliteCredentials,
        users: repos.TelegramUserRepo | None = None,
        *,
        permission_override: bool = False,
    ) -> None:
        self._db, self._credentials = db, credentials
        self._users = users or repos.TelegramUserRepo(db)
        self._permission_override = permission_override
        self._attempts_repo: repos.BuilderOnboardingAttemptsRepo | None = None

    def _attempts(self) -> repos.BuilderOnboardingAttemptsRepo:
        if self._attempts_repo is None:
            self._attempts_repo = repos.BuilderOnboardingAttemptsRepo(
                self._db, self._credentials.encryption_key
            )
        return self._attempts_repo

    def __getattr__(self, name: str) -> Any:
        if (target := _ATTEMPT_METHODS.get(name)) is not None:
            return getattr(self._attempts(), target)
        raise AttributeError(name)

    @property
    def permission_override(self) -> bool:
        return self._permission_override

    async def _one(self, sql: str, *params: Any) -> Any:
        return await self._db.fetchone(sql, params)

    async def _active_signer(self, aid: str, *, builder: bool = False) -> tuple[str, str] | None:
        sql = "SELECT user_address, role, enabled, identity_source FROM accounts WHERE id=?"
        if (acct := await self._one(sql, aid)) is None or not int(acct["enabled"]):
            return None
        if builder and (
            str(acct["role"]) != "follower" or str(acct["identity_source"] or "direct") != "builder"
        ):
            return None
        vsql = "SELECT signer_address FROM agent_validations WHERE account_id=?"
        if (val := await self._one(vsql, aid)) is None or (
            builder and not str(val["signer_address"] or "").strip()
        ):
            return None
        return str(acct["user_address"]), str(val["signer_address"])

    async def find_identity_conflict(self, telegram_user_id: int, user_address: str) -> str | None:
        if not _valid_owner(owner := await self._users.get(telegram_user_id)):
            return "owner"
        expected = om.stable_account_id(telegram_user_id)
        if (oid := owner["account_id"]) is not None:
            acct = await self._one("SELECT enabled FROM accounts WHERE id=?", oid)
            if str(oid) != expected or (acct is not None and int(acct["enabled"])):
                return "owner"
        sql = "SELECT id, role, enabled FROM accounts WHERE lower(user_address)=lower(?)"
        if (row := await self._one(sql, user_address)) is None:
            return None
        if str(row["role"]) == "master":
            return "master"
        if int(row["enabled"]):
            return "address"
        linked = await self._users.by_account(str(row["id"]))
        same = (
            str(row["id"]) == expected
            and _valid_owner(linked)
            and int(linked["telegram_user_id"]) == int(telegram_user_id)
        )
        return None if same else "address"

    async def owner_for(self, telegram_user_id: int) -> Any | None:
        return await self._users.get(telegram_user_id)

    async def identity_for_recovery(
        self, account_id: str, telegram_user_id: int
    ) -> tuple[str, str] | None:
        if not _valid_owner(await self._users.get(telegram_user_id), account_id):
            return None
        return await self._active_signer(account_id)

    def validation_record(self, payload: om.OnboardingCommit | Any) -> repos.AgentValidation:
        v = payload.validation
        st = "VALID_OVERRIDE" if self._permission_override else "VALID"
        f = (v.can_read, v.can_perp_trade, v.can_withdraw, v.expired_ms, v.ip_whitelist)
        return repos.AgentValidation(v.signer_address, *f, st, _epoch_iso(v.checked_at_ms))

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
        if not _valid_owner(owner, account_id):
            raise ValueError("Telegram user must own the follower account")
        head = (account_id, user_address, signer_private_key, "follower", account_id)
        await self._credentials.replace_identity(
            *head,
            self.validation_record(validation),
            owner_telegram_user_id=telegram_user_id,
            owner_chat_id=int(owner["chat_id"]),
        )

    async def commit_onboarding(self, payload: om.OnboardingCommit) -> None:
        p, owner = payload, await self._users.get(payload.telegram_user_id)
        if not _valid_owner(owner):
            raise ValueError("Telegram user must be pre-allowlisted")
        if owner["account_id"] not in (None, p.account_id):
            raise ValueError("Telegram user owns another account")
        if p.account_id != om.stable_account_id(p.telegram_user_id):
            raise ValueError("account ID is not the stable Telegram account ID")
        ver_at: str | None = None
        if p.identity_source == "builder":
            if not (p.builder_address and p.builder_max_fee_rate) or None in (
                p.builder_agent_expires_at_ms,
                p.builder_verified_at_ms,
            ):
                raise ValueError("builder attestation snapshot is required")
            ver_at = _epoch_iso(p.builder_verified_at_ms)
        head = (p.account_id, p.user_address, p.signer_private_key, "follower", p.label)
        meta = (p.telegram_user_id, int(owner["chat_id"]), self.validation_record(p))
        b_kw = {k: getattr(p, k) for k in _BUILDER_FIELDS}
        await self._credentials.commit_onboarding(*head, *meta, builder_verified_at=ver_at, **b_kw)

    async def get_reauthorize_context(self, telegram_user_id: int) -> om.ReauthorizeContext | None:
        owner: Any = await self._users.get(telegram_user_id)
        if not _valid_owner(owner) or not owner["account_id"]:
            return None
        aid = str(owner["account_id"])
        ident = await self._active_signer(aid, builder=True)
        return None if ident is None else om.ReauthorizeContext(aid, *ident)

    async def account_version(self, account_id: str) -> str | None:
        return await read_account_version(self._db, account_id)

    async def commit_reauthorization(
        self,
        *,
        account_id: str,
        telegram_user_id: int,
        validation: repos.AgentValidation,
        builder_address: str,
        builder_name: str,
        builder_max_fee_rate: str,
        builder_agent_expires_at_ms: int,
        builder_verified_at: str,
        expected_version: str,
    ) -> None:
        q, ex, aid = repos._conn_fetchone, repos._conn_execute, account_id
        async with self._db.transaction() as conn:
            u_sql = "SELECT account_id, role FROM telegram_users WHERE telegram_user_id=?"
            if not _valid_owner(await q(conn, u_sql, (int(telegram_user_id),)), aid):
                raise ValueError("Telegram user must own the follower account")
            acct = await q(conn, "SELECT role, enabled FROM accounts WHERE id=?", (aid,))
            if acct is None or str(acct["role"]) != "follower" or not int(acct["enabled"]):
                raise ValueError("builder account is not active")
            if (vrow := await q(conn, _VERSION_SQL, (aid,))) is None:
                raise ValueError("account identity is gone")
            if _fmt_version(vrow) != expected_version:
                raise ValueError("account identity changed during verification")
            signer = str(vrow["signer_address"] or "")
            if not signer.strip() or str(validation.signer_address).casefold() != signer.casefold():
                raise ValueError("attestation signer does not match current identity")
            await upsert_agent_validation(conn, aid, validation)
            b_head = (builder_address, builder_name, builder_max_fee_rate)
            b_tail = (int(builder_agent_expires_at_ms), builder_verified_at, aid)
            await ex(conn, _BUILDER_UPDATE_SQL, (*b_head, *b_tail))
            await ex(conn, _PAUSE_SQL, (aid,))


class _BaseAppOnboardingAdapter:
    def __init__(self, app: App, store: SqliteOnboardingStore) -> None:
        self._app, self._store = app, store

    def _base_config(self) -> dict[str, Any]:
        c = self._app.cfg
        override = bool(c.testnet_ip_whitelist_override and c.is_testnet)
        creds = self._app.credentials
        master = creds.identity("main").user if "main" in creds.account_ids(role="master") else None
        return {
            "base_url": c.rest_base_url,
            "trading_chain_id": c.network_profile.trading_chain_id,
            "expected_egress_ips": tuple(c.aster_egress_ips),
            "require_agent_ip_whitelist": c.require_agent_ip_whitelist and not override,
            "expected_position_mode": c.position_mode,
            "master_user_address": master,
        }

    def _client_factory(
        self, ids: op.EphemeralIdentityProvider, keys: op.EphemeralKeyProvider
    ) -> AsterClient:
        a = self._app
        return AsterClient(
            a.http, a.cfg.rest_base_url, a.limiter, ids, keys, a.nonces, dry_run=a.cfg.dry_run
        )

    async def _activate(self, account_id: str) -> None:
        if self._app.follower_registry.get(account_id) is None:
            await self._app.register_follower(account_id)
        await prepare_follower_leverage(self._app, account_id)


class DirectOnboardingAdapter(_BaseAppOnboardingAdapter):
    def __init__(self, app: App, store: SqliteOnboardingStore) -> None:
        super().__init__(app, store)
        cfg = om.DirectOnboardingConfig(expiry_safety_margin_ms=300_000, **self._base_config())
        self._service = DirectOnboardingService(
            self._client_factory, store, config=cfg, activation=self._activate
        )

    async def onboard(self, request: om.DirectOnboardingRequest) -> om.DirectOnboardingResult:
        return await self._service.onboard(request)

    async def replace(
        self, request: om.DirectOnboardingRequest, *, preflight: Any
    ) -> om.DirectOnboardingResult:
        req, pre = request, preflight
        try:
            if (
                not isinstance(req, om.DirectOnboardingRequest)
                or not isinstance(pre, om.DirectPreflightResult)
                or req.declared_signer_address.casefold()
                != pre.validation.signer_address.casefold()
            ):
                raise ValueError
            aid = om.stable_account_id(req.telegram_user_id)
        except ValueError:
            raise OnboardingError(OnboardingErrorCode.INVALID_INPUT) from None
        if not pre.read_bundle.is_flat or pre.read_bundle.open_orders:
            raise OnboardingError(OnboardingErrorCode.ACCOUNT_NOT_FLAT)
        sql = "SELECT id, role, user_address, enabled FROM accounts WHERE id=?"
        row = await self._app.db.fetchone(sql, (aid,))
        owner = await self._store.owner_for(req.telegram_user_id)
        row_ok = (
            row is not None
            and str(row["role"]) == "follower"
            and int(row["enabled"])
            and str(row["user_address"]).casefold() == req.user_address.casefold()
        )
        if not row_ok or not _valid_owner(owner, aid):
            raise OnboardingError(OnboardingErrorCode.USER_ADDRESS_CONFLICT)
        try:
            await self._store.replace_identity(
                account_id=aid,
                user_address=str(row["user_address"]),
                signer_private_key=req.signer_private_key,
                telegram_user_id=req.telegram_user_id,
                validation=pre,
            )
        except OnboardingError:
            raise
        except Exception:
            raise OnboardingError(OnboardingErrorCode.COMMIT_FAILED) from None
        b = pre.read_bundle
        assets = tuple(x.asset for x in b.balances)
        n_pos = sum(p.position_amt != Decimal(0) for p in b.positions)
        head = (aid, pre.masked_user_address, pre.masked_signer_address, pre.position_mode)
        return om.DirectOnboardingResult(*head, assets, n_pos, pre.available_usdt, True)


class BuilderOnboardingAdapter(_BaseAppOnboardingAdapter):
    def __init__(self, app: App, store: SqliteOnboardingStore) -> None:
        super().__init__(app, store)
        c = app.cfg
        extra = (
            {"aster_chain": ch}
            if "aster_chain" in om.BuilderOnboardingConfig.__dataclass_fields__
            and (ch := getattr(c.network_profile, "aster_chain", None)) is not None
            else {}
        )
        cfg = om.BuilderOnboardingConfig(
            registration_chain_id=c.registration_chain_id,
            builder_address=c.builder_address,
            builder_name=c.builder_name,
            max_fee_rate=c.max_fee_rate,
            agent_expiry_days=c.builder_agent_expiry_days,
            approval_ttl_s=c.builder_approval_ttl_s,
            **self._base_config(),
            **extra,
        )
        args, rt = (app.http, app.limiter, self._client_factory, store), self._runtime_client
        self._service = BuilderOnboardingService(
            *args, config=cfg, activation=self._activate, runtime_client_factory=rt
        )

    def _runtime_client(self, account_id: str) -> Any:
        if (rt := self._app.follower_registry.get(account_id)) is None:
            raise KeyError(f"follower runtime {account_id!r} not found")
        return rt.client

    def __getattr__(self, name: str) -> Any:
        if name in _BUILDER_SVC_METHODS:
            return getattr(self._service, name)
        if name in _BUILDER_STORE_METHODS:
            return getattr(self._store, name)
        raise AttributeError(name)
