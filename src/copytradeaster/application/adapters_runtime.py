"""Concrete Stage 2 runtime, emergency state adapters, and composition builder."""

from __future__ import annotations

import json
import time
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from copytradeaster.app import App
from copytradeaster.application import adapters_onboarding as ao
from copytradeaster.application import service as svc
from copytradeaster.application.control import EmergencyController, EmergencyReport
from copytradeaster.application.models import ServiceUnavailableError
from copytradeaster.aster.models import AgentDTO, BuilderDTO
from copytradeaster.aster.trading_api import UNKNOWN_CODES, AsterError
from copytradeaster.domain.coercion import decimal_or_none
from copytradeaster.domain.models import AccountState, PositionKey, PosSide
from copytradeaster.logging_utils import get_logger
from copytradeaster.onboarding.direct import validate_agent_permissions
from copytradeaster.onboarding.errors import OnboardingError, OnboardingErrorCode
from copytradeaster.onboarding.models import DirectOnboardingConfig, DirectOnboardingRequest
from copytradeaster.storage.repositories import AgentValidation
from copytradeaster.trading.leverage import LeverageError
from copytradeaster.trading.snapshots import FollowerSnapshotStore

log = get_logger(__name__)


def _within_target(pos_side: PosSide, qty: Decimal, target: Decimal) -> bool:
    if pos_side is PosSide.BOTH:
        return target != 0 and qty * target >= 0 and abs(qty) <= abs(target)
    if pos_side is PosSide.LONG:
        return 0 < qty <= target
    return target <= qty < 0 if pos_side is PosSide.SHORT else False


class AppStage2RuntimeAdapter(svc.Stage2RuntimeAdapter):
    def __init__(self, app: App, *, clock: Callable[[], datetime] | None = None) -> None:
        self.app, self.db, self.cfg, self.credentials = app, app.db, app.cfg, app.credentials
        self.basis = getattr(app, "basis", None)
        self.trades = getattr(app, "trades", None)
        self.reentry_prompts = getattr(app, "reentry_prompts", None)
        self._clock = clock or (lambda: datetime.now(UTC))
        self._snapshot_store = getattr(app, "follower_snapshots", None) or FollowerSnapshotStore(
            clock=self._clock
        )

    @property
    def testnet(self) -> bool:
        return self.cfg.is_testnet

    @property
    def ready(self) -> bool:
        return self.app.ready

    async def is_entry_admitted(self) -> bool:
        if not self.app.ready:
            return False
        fn = getattr(self.app, "_master_entry_admitted", None)
        return bool(fn()) if callable(fn) else True

    async def _signed_read(self, account_id: str, method: str, unavailable_msg: str) -> Any:
        if (runtime := self.app.follower_registry.get(account_id)) is None:
            raise KeyError(f"follower runtime {account_id!r} not found")
        try:
            return await getattr(runtime.client, method)(account_id)
        except AsterError as exc:
            if exc.code in UNKNOWN_CODES:
                raise ServiceUnavailableError(unavailable_msg) from None
            raise

    async def is_account_registered(self, account_id: str) -> bool:
        return self.app.follower_registry.get(account_id) is not None

    async def account_version(self, account_id: str) -> str | None:
        return await ao.read_account_version(self.db, account_id)

    async def recover_account_runtime(
        self, account_id: str, user_address: str, signer_address: str
    ) -> bool:
        if self.app.follower_registry.get(account_id) is not None:
            return False
        row = await self.db.fetchone(
            "SELECT role, enabled, execution_mode FROM accounts WHERE id=?", (account_id,)
        )
        policy = await self.app.settings.get_policy(account_id)
        ident = self.credentials.identity(account_id)
        if (
            row is None
            or str(row["role"]) != "follower"
            or not int(row["enabled"])
            or str(row["execution_mode"] or "REAL") != "REAL"
            or policy is None
            or policy.allow_new_entries
            or ident.user.casefold() != user_address.strip().casefold()
            or ident.signer.casefold() != signer_address.strip().casefold()
        ):
            return False
        await self.app.register_follower(account_id)
        try:
            await ao.prepare_follower_leverage(self.app, account_id)
        except LeverageError as exc:
            log.warning("leverage prepare deferred for %s: %s", account_id, exc)
        return True

    async def cached_snapshot(
        self, account_id: str
    ) -> AccountState | tuple[AccountState, datetime] | None:
        entry = self._snapshot_store.get(account_id)
        return None if entry is None else (entry.state, entry.captured_at)

    async def refresh_snapshot(
        self, account_id: str
    ) -> AccountState | tuple[AccountState, datetime]:
        snapshot = await self.app.snapshot_follower(account_id)
        entry = self._snapshot_store.get(account_id)
        if entry is None or entry.state is not snapshot:
            entry = self._snapshot_store.publish(snapshot, captured_at=self._clock())
        return entry.state, entry.captured_at

    async def symbol_assets(self, account_id: str, symbols: list[str]) -> dict[str, str | None]:
        uniq = list(dict.fromkeys(symbols))
        rt = self.app.follower_registry.get(account_id) if uniq else None
        if not uniq or rt is None:
            return dict.fromkeys(uniq)
        try:
            info = await rt.client.exchange_info()
        except Exception:
            return dict.fromkeys(uniq)
        assets = {
            i.symbol: i.baseAsset
            for i in info.symbols
            if i.status == "TRADING" and i.contractType == "PERPETUAL"
        }
        return {sym: assets.get(sym) for sym in uniq}

    async def pause_account(self, account_id: str) -> None:
        await self.app.coordinator.close_generation_admission()
        await self.app.drain_master_deltas()
        await self.app.coordinator.open_generation_admission()
        await self.app.reconcile_follower(account_id, reason="account_pause")

    async def pause_global(self, timeout_s: float = 5.0) -> None:
        await self.app.coordinator.close_generation_admission()
        await self.app.drain_master_deltas()
        await self.app.pause_entries(timeout_s=timeout_s)

    async def resume_account(self, account_id: str) -> None:
        await ao.prepare_follower_leverage(self.app, account_id)
        await self.app.coordinator.open_generation_admission()

    def _current_master_state(self) -> Any | None:
        if callable(is_br := getattr(self.app, "_is_signal_bridge_mode", None)) and is_br():
            src = getattr(self.app, "bridge_source", None)
            return None if src is None or not src.has_initial_state else src.state
        fn = getattr(self.app, "_master_state", None)
        return fn() if callable(fn) else self.app.projector.state

    async def reconcile_account(self, account_id: str) -> None:
        await self.app.reconcile_follower(account_id, reason="application")

    async def reconcile_all(self) -> None:
        if (state := self._current_master_state()) is None:
            return
        copy_fn = getattr(state, "snapshot_copy", None)
        await self.app.reconciler.reconcile(
            copy_fn() if callable(copy_fn) else state, reason="application"
        )

    async def pause_entries(self, timeout_s: float = 5.0) -> None:
        await self.app.pause_entries(timeout_s=timeout_s)
        await self.app.drain_master_deltas()

    async def resume_entries(self) -> None:
        await self.app.resume_entries()

    async def reopen_entries_while_paused(self) -> None:
        await self.app.reopen_entries_while_paused()

    def _permission_config(self, *, require_whitelist: bool) -> DirectOnboardingConfig:
        c = self.cfg
        return DirectOnboardingConfig(
            c.rest_base_url,
            c.network_profile.trading_chain_id,
            tuple(c.aster_egress_ips),
            require_whitelist,
            300_000,
            c.position_mode,
        )

    async def refresh_agent_permission(self, account_id: str) -> AgentValidation:
        agent: AgentDTO = await self._signed_read(
            account_id, "agent", "signed Agent permission read is unavailable"
        )
        signer = self.credentials.identity(account_id).signer
        checked_ms, status = int(time.time() * 1000), "VALID"

        def _val(wl: bool) -> Any:
            return validate_agent_permissions(
                agent,
                signer,
                self._permission_config(require_whitelist=wl),
                checked_at_ms=checked_ms,
            )

        try:
            snap = _val(self.cfg.require_agent_ip_whitelist)
        except OnboardingError as exc:
            if exc.code is not OnboardingErrorCode.AGENT_IP_WHITELIST or not (
                await self.permission_override_allowed(account_id)
            ):
                raise
            snap, status = _val(False), "VALID_OVERRIDE"
        ts = datetime.fromtimestamp(checked_ms / 1000, tz=UTC).isoformat()
        return AgentValidation(
            snap.signer_address,
            snap.can_read,
            snap.can_perp_trade,
            snap.can_withdraw,
            snap.expired_ms,
            snap.ip_whitelist,
            status,
            ts,
        )

    async def permission_override_allowed(self, account_id: str) -> bool:
        return bool(
            self.cfg.testnet_ip_whitelist_override
            and self.cfg.is_testnet
            and await self.is_account_registered(account_id)
        )

    async def refresh_builder_record(self, account_id: str) -> list[BuilderDTO]:
        recs = await self._signed_read(
            account_id, "builder", "signed Builder attestation read is unavailable"
        )
        if not isinstance(recs, list):
            raise ServiceUnavailableError("signed Builder attestation read is unavailable")
        return recs

    async def validate_resume_safety(self, account_id: str, snapshot: AccountState) -> None:
        if not isinstance(snapshot, AccountState) or snapshot.account_id != account_id:
            raise ValueError("resume snapshot is invalid")
        if any(not str(o["client_order_id"]).startswith("ct") for o in snapshot.open_orders):
            raise RuntimeError("manual open order blocks resume")
        rows = await self.db.fetchall(
            "SELECT symbol, pos_side, issued_target FROM sync_basis WHERE account_id=?",
            (account_id,),
        )
        issued: dict[tuple[str, str], Decimal] = {}
        for row in rows:
            if (raw := row["issued_target"]) is None:
                continue
            try:
                target = json.loads(str(raw))
                if not isinstance(target, dict) or "qty" not in target:
                    raise ValueError
                qty = Decimal(str(target["qty"]))
                if not qty.is_finite():
                    raise ValueError
                issued[(str(row["symbol"]), str(row["pos_side"]))] = qty
            except (InvalidOperation, TypeError, ValueError, json.JSONDecodeError):
                raise RuntimeError("sync basis issued target is invalid") from None
        for key, pos in snapshot.positions.items():
            if pos.qty == 0:
                continue
            if (target_qty := issued.get((key.symbol, key.pos_side.value))) is None:
                raise RuntimeError("manual position blocks resume")
            if not _within_target(key.pos_side, pos.qty, target_qty):
                raise RuntimeError("position exceeds issued target")

    def follower_lifecycle(
        self, account_id: str
    ) -> AbstractAsyncContextManager[svc.Stage2AccountLifecycle]:
        return self.app.follower_lifecycle(account_id)

    async def commit_disconnect(self, account_id: str) -> None:
        if not await self.credentials.remove_identity(account_id):
            raise KeyError(f"account {account_id!r} is not registered")
        self._snapshot_store.discard(account_id)

    async def build_replacement_runtime(
        self, account_id: str, request: DirectOnboardingRequest, preflight: Any
    ) -> Any:
        del request, preflight
        return self.app.new_real_follower_runtime(account_id)

    async def master_has_open_positions(self) -> bool:
        state = self._current_master_state()
        return state is not None and any(p.qty != 0 for p in state.positions.values())

    async def is_master_position_open(self, symbol: str, pos_side: str) -> bool:
        if (state := self._current_master_state()) is None:
            return False
        try:
            key = PositionKey(symbol.strip().upper(), PosSide(pos_side.strip().upper()))
        except ValueError:
            return False
        pos = state.positions.get(key)
        return pos is not None and pos.qty != 0

    async def current_master_state(self) -> Any | None:
        if (state := self._current_master_state()) is None:
            return None
        copy_fn = getattr(state, "snapshot_copy", None)
        return copy_fn() if callable(copy_fn) else state

    async def follower_mark_price(self, account_id: str, symbol: str) -> Decimal | None:
        rt = self.app.follower_registry.get(account_id)
        if rt is None or not callable(fn := getattr(rt.client, "mark_prices", None)):
            return None
        try:
            marks = await fn([symbol])
            val = decimal_or_none(marks.get(symbol)) if isinstance(marks, dict) else None
            return val if val is not None and val > 0 else None
        except Exception:
            return None


class AppEmergencyStateAdapter:
    def __init__(self, app: App) -> None:
        self._settings = app.settings

    async def pause_account(self, account_id: str) -> None:
        await self._settings.patch_policy(account_id, allow_new_entries=False)

    async def begin_global(self, operation_id: str) -> None:
        for k, v in (
            ("emergency_active", "true"),
            ("allow_new_entries", "false"),
            ("emergency_operation_id", operation_id),
        ):
            await self._settings.set_flag(k, v)

    async def record_result(self, report: EmergencyReport) -> None:
        st = "CONFIRMED" if report.success else "FAILED"
        await self._settings.set_flag("emergency_last_result", f"{st}:{report.operation_id}")


@dataclass(frozen=True, slots=True)
class Stage2Composition:
    runtime: AppStage2RuntimeAdapter
    onboarding: ao.DirectOnboardingAdapter
    builder_onboarding: ao.BuilderOnboardingAdapter
    emergency_state: AppEmergencyStateAdapter
    emergency: EmergencyController
    application: svc.UserApplicationService


def build_stage2_composition(
    app: App,
    *,
    admin_ids: list[int] | str | None = None,
    on_access_revoked: Callable[[int], Awaitable[Any]] | None = None,
    on_account_disconnected: Callable[[str], Awaitable[Any]] | None = None,
) -> Stage2Composition:
    rt = AppStage2RuntimeAdapter(app)
    store = ao.SqliteOnboardingStore(
        app.db,
        app.credentials,
        permission_override=bool(app.cfg.testnet_ip_whitelist_override and app.cfg.is_testnet),
    )
    direct, builder = (
        ao.DirectOnboardingAdapter(app, store),
        ao.BuilderOnboardingAdapter(app, store),
    )
    em_state = AppEmergencyStateAdapter(app)
    emergency = EmergencyController(
        lifecycle_factory=app.follower_lifecycle, executor=app.executor, state=em_state
    )
    hooks = {
        k: v
        for k, v in (
            ("on_access_revoked", on_access_revoked),
            ("on_account_disconnected", on_account_disconnected),
        )
        if v is not None
    }
    application = svc.UserApplicationService(
        rt,
        admin_ids=app.cfg.telegram_admin_ids if admin_ids is None else admin_ids,
        onboarding=direct,
        builder_onboarding=builder,
        emergency_controller=emergency,
        **hooks,
    )

    async def _skip(aid: str, sym: str, rsn: str, att: str, ps: str) -> None:
        await application._record_entry_skipped(
            aid, symbol=sym, reason=rsn, attempt_id=att, pos_side=ps
        )

    app.coordinator.set_entry_skipped_hook(_skip)
    return Stage2Composition(rt, direct, builder, em_state, emergency, application)
