"""ApproveAgent submission, APPROVAL_SENT recovery, and signed-read helpers."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import NoReturn

from copytradeaster.aster.management_api import (
    ManagementError,
    is_unknown_registration_outcome,
    post_signed_registration,
)
from copytradeaster.aster.models import BuilderDTO
from copytradeaster.domain.coercion import maybe_await
from copytradeaster.domain.models import TradingIdentity
from copytradeaster.logging_utils import get_logger
from copytradeaster.storage.repositories import BuilderOnboardingAttempt

from . import models as m
from . import providers as prov
from . import validation as val
from .errors import OnboardingError as _Err
from .errors import OnboardingErrorCode as _E

log = get_logger(__name__)


def _xcode(exc: BaseException) -> int | None:
    return exc.code if isinstance(getattr(exc, "code", None), int) else None


async def _fail_attempt(
    store: prov.OnboardingStore,
    a: BuilderOnboardingAttempt,
    state: str,
    last_err: str,
    code: _E,
    xcode: int | None = None,
) -> NoReturn:
    a.state = state
    await store.update_builder_attempt_state(a.pending_id, state, last_error_code=last_err)
    raise _Err(code, exchange_code=xcode) from None


async def _signed_call[T](
    coro: Awaitable[T], ctx: str, label: str, *, not_found: _E | None = None
) -> T:
    try:
        return await coro
    except _Err:
        raise
    except Exception as exc:
        code = getattr(exc, "code", None)
        log.warning("%s %s failed class=%s", ctx, label, type(exc).__name__)
        if not_found is not None and code in {-2015, -2016}:
            raise _Err(not_found, exchange_code=code) from None
        raise _Err(_E.SIGNED_READ_FAILED, exchange_code=_xcode(exc)) from None


async def open_ephemeral_client(
    factory: prov.OnboardingClientFactory,
    acct: str,
    user: str,
    signer: str,
    pk: str,
    chain_id: int,
    ctx: str,
) -> prov.SignedReadClient:
    ident = TradingIdentity(acct, user, signer, chain_id)
    try:
        id_p = prov.EphemeralIdentityProvider(acct, ident)
        return await maybe_await(factory(id_p, prov.EphemeralKeyProvider(acct, pk)))
    except Exception:
        log.warning("%s client construction failed", ctx)
        raise _Err(_E.SIGNED_READ_FAILED) from None


async def submit_approve_agent(
    http,
    limiter,
    store: prov.OnboardingStore,
    cfg: m.BuilderOnboardingConfig,
    a: BuilderOnboardingAttempt,
    sig: str,
    *,
    context: str,
) -> None:
    """Persist APPROVAL_SENT, POST /fapi/v3/approveAgent, and handle outcomes."""
    a.state = "APPROVAL_SENT"
    await store.update_builder_attempt_state(a.pending_id, "APPROVAL_SENT")
    payload = {
        **a.params,
        "signature": sig.removeprefix("0x"),
        "signatureChainId": str(cfg.registration_chain_id),
    }
    try:
        await post_signed_registration(
            http, cfg.base_url, limiter, "/fapi/v3/approveAgent", payload
        )
        a.state = "APPROVED"
        await store.update_builder_attempt_state(a.pending_id, "APPROVED")
    except Exception as exc:
        is_mgmt = isinstance(exc, ManagementError)
        code = _xcode(exc) if is_mgmt else None
        unk = (not is_mgmt) or is_unknown_registration_outcome(exc)
        lbl = "outcome unknown" if unk else "rejected"
        log.warning("%s %s class=%s code=%s", context, lbl, type(exc).__name__, code)
        st, err = (
            ("APPROVAL_SENT", _E.APPROVAL_STATUS_UNKNOWN)
            if unk
            else ("PREPARED", _E.AGENT_SUBMIT_FAILED)
        )
        await _fail_attempt(store, a, st, str(code or err.name), err, code)


async def recover_approval_sent(
    client: prov.SignedReadClient,
    store: prov.OnboardingStore,
    a: BuilderOnboardingAttempt,
    acct: str,
    *,
    now_ms: int,
    context: str,
) -> None:
    """Promote APPROVAL_SENT to APPROVED via signed /agent read."""
    nxt = "PREPARED" if now_ms > a.approval_deadline_ms else "APPROVAL_SENT"
    try:
        await _signed_call(
            client.agent(acct), context, "agent verify", not_found=_E.AGENT_NOT_CONFIRMED
        )
        a.state = "APPROVED"
        await store.update_builder_attempt_state(a.pending_id, "APPROVED")
    except _Err as exc:
        if exc.code == _E.AGENT_NOT_CONFIRMED:
            tag = str(exc.exchange_code) if exc.exchange_code is not None else exc.code.value
            await _fail_attempt(store, a, nxt, tag, _E.AGENT_NOT_CONFIRMED, exc.exchange_code)
        raise


async def verify_agent_with_client(
    client: prov.SignedReadClient,
    acct: str,
    signer: str,
    cfg: m.DirectOnboardingConfig,
    *,
    checked_at_ms: int,
    context: str,
    not_found_code: _E = _E.AGENT_NOT_CONFIRMED,
) -> m.AgentValidationSnapshot:
    agent = await _signed_call(
        client.agent(acct), context, "agent verify", not_found=not_found_code
    )
    return val.validate_agent_permissions(agent, signer, cfg, checked_at_ms=checked_at_ms)


async def read_signed_bundle(
    client: prov.SignedReadClient, acct: str, *, context: str
) -> m.SignedReadBundle:
    async def _fetch() -> m.SignedReadBundle:
        return m.SignedReadBundle(
            tuple(await client.balance(acct)),
            tuple(await client.position_risk(acct)),
            tuple(await client.open_orders(acct)),
            bool(await client.get_position_mode(acct)),
        )

    return await _signed_call(_fetch(), context, "signed read")


async def activate_account(act: prov.ActivationCallback | None, acct: str, *, context: str) -> None:
    if act is None:
        return
    try:
        await maybe_await(act(acct))
    except Exception:
        log.error("%s runtime activation failed", context)
        raise _Err(_E.ACTIVATION_FAILED) from None


async def advance_builder_attempt(
    svc: BuilderFlowBase,
    a: BuilderOnboardingAttempt,
    sig_raw: object,
    open_client: Callable[[], Awaitable[prov.SignedReadClient]],
    acct: str,
    submit_ctx: str,
    ctx: str,
    *,
    with_bundle: bool = False,
    record_errors: bool = False,
    before_client: Callable[[], Awaitable[None]] | None = None,
) -> tuple[m.AgentValidationSnapshot, m.SignedReadBundle | None, BuilderDTO, str, str]:
    """Advance PREPARED/APPROVAL_SENT attempt to APPROVED and verify agent/bundle/builder proof."""
    now_ms = svc._clock_ms()
    if a.state == "PREPARED":
        if now_ms > a.approval_deadline_ms:
            raise _Err(_E.APPROVAL_EXPIRED)
        sig = val.verify_wallet_signature(
            a,
            expected_user_address=a.user_address,
            signature_raw=sig_raw,
            registration_chain_id=svc._config.registration_chain_id,
        )
        await submit_approve_agent(
            svc._http, svc._limiter, svc._store, svc._config, a, sig, context=submit_ctx
        )
    if a.state == "APPROVAL_SENT":
        await recover_approval_sent(
            await open_client(), svc._store, a, acct, now_ms=now_ms, context=ctx
        )
    if a.state != "APPROVED":
        raise _Err(_E.AGENT_NOT_CONFIRMED)
    if before_client is not None:
        await before_client()
    client = await open_client()
    v = await verify_agent_with_client(
        client, acct, a.signer_address, svc._config, checked_at_ms=svc._clock_ms(), context=ctx
    )
    bundle = await read_signed_bundle(client, acct, context=ctx) if with_bundle else None
    try:
        if bundle is not None:
            val.validate_signed_bundle(
                bundle, expected_position_mode=svc._config.expected_position_mode
            )
        recs = await _signed_call(client.builder(acct), ctx, "builder verify")
        rec = val.validate_builder_record(
            recs,
            user_address=a.user_address,
            builder_address=svc._config.builder_address,
            max_fee_rate=svc._config.max_fee_rate,
        )
    except _Err as exc:
        if record_errors:
            await svc._store.update_builder_attempt_state(
                a.pending_id, "APPROVED", last_error_code=exc.code.value
            )
        raise
    raw_name = rec.builder_name.strip() if isinstance(rec.builder_name, str) else ""
    b_addr = val.normalize_address(str(rec.builder_address))
    return v, bundle, rec, b_addr, raw_name or svc._config.builder_name


class BuilderFlowBase:
    """Shared attempt lifecycle helpers for Builder onboarding and reauthorization."""

    _http: object
    _limiter: object
    _store: prov.OnboardingStore
    _config: m.BuilderOnboardingConfig
    _clock_ms: Callable[[], int]

    def _validate_submit_head(self, req: m.BuilderSubmitRequest) -> None:
        val.validate_builder_config(self._config)
        if not isinstance(req, m.BuilderSubmitRequest):
            raise _Err(_E.INVALID_INPUT)
        val.validate_telegram_user_id(req.telegram_user_id)

    async def _load_submit_attempt(
        self, req: m.BuilderSubmitRequest, prefix: str, expect_reauth: bool
    ) -> BuilderOnboardingAttempt:
        if not isinstance(req.pending_id, str) or not (pid := req.pending_id.strip()):
            raise _Err(_E.INVALID_INPUT)
        if pid.startswith(prefix) != expect_reauth:
            raise _Err(_E.APPROVAL_UNKNOWN)
        a = await self._store.get_builder_attempt_by_pending_id(pid)
        if a is None or a.telegram_user_id != req.telegram_user_id:
            raise _Err(_E.APPROVAL_UNKNOWN)
        return a

    async def _prepare_or_reuse(
        self,
        uid: int,
        acct: str,
        user: str,
        make_signer: Callable[[], tuple[str, str]],
        *,
        pid: str,
        now_ms: int,
        can_reuse: Callable[[BuilderOnboardingAttempt], bool],
        can_reuse_inflight: Callable[[BuilderOnboardingAttempt], bool] | None = None,
    ) -> m.BuilderPrepareResult:
        if (ex := await self._store.get_builder_attempt(uid)) is not None:
            if (
                ex.state in {"APPROVAL_SENT", "APPROVED"}
                and can_reuse_inflight is not None
                and can_reuse_inflight(ex)
            ):
                return val.build_builder_prepare_result(ex, self._config)
            if ex.state == "PREPARED" and now_ms <= ex.approval_deadline_ms and can_reuse(ex):
                return val.build_builder_prepare_result(ex, self._config)
            await self._store.delete_builder_attempt(uid)
        signer, pk = make_signer()
        params, exp_ms, dl_ms = val.build_approve_agent_params(
            self._config, user_address=user, signer_address=signer, now_ms=now_ms
        )
        a = BuilderOnboardingAttempt(
            pid, uid, acct, user, signer, pk, params, "PREPARED", dl_ms, exp_ms
        )
        await self._store.save_builder_attempt(a)
        return val.build_builder_prepare_result(a, self._config)

    @staticmethod
    async def _best_effort(coro: Awaitable[object], msg: str) -> None:
        try:
            await coro
        except Exception:
            log.warning(msg)
