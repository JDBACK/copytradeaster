"""Same-signer Builder reauthorization lifecycle (prepare and submit)."""

from __future__ import annotations

import secrets
from functools import partial
from typing import Any

from copytradeaster.logging_utils import get_logger
from copytradeaster.storage.repositories import AgentValidation

from . import models as m
from . import providers as prov
from . import submission as sub
from . import validation as val
from .errors import OnboardingError as _Err
from .errors import OnboardingErrorCode as _E

log = get_logger(__name__)

REAUTH_PENDING_PREFIX = "reauth-"


async def _open_runtime_client(svc: Any, account_id: str) -> prov.SignedReadClient:
    if svc._runtime_client_factory is None:
        raise _Err(_E.SIGNED_READ_FAILED)
    try:
        return await prov.maybe_await(svc._runtime_client_factory(account_id))
    except _Err:
        raise
    except Exception:
        log.warning("builder reauthorization client construction failed")
        raise _Err(_E.SIGNED_READ_FAILED) from None


async def prepare_reauth(svc: Any, telegram_user_id: int) -> m.BuilderPrepareResult:
    """Build a same-signer re-approval payload for the current identity."""
    val.validate_builder_config(svc._config)
    val.validate_telegram_user_id(telegram_user_id)
    if (ctx := await svc._store.get_reauthorize_context(telegram_user_id)) is None:
        raise _Err(_E.REAUTHORIZE_UNAVAILABLE)
    target = (ctx.account_id, ctx.user_address.lower(), ctx.signer_address.lower())
    async with svc._user_lock(telegram_user_id):
        res = await svc._prepare_or_reuse(
            telegram_user_id,
            ctx.account_id,
            ctx.user_address,
            lambda: (ctx.signer_address, ""),
            pid=f"{REAUTH_PENDING_PREFIX}{secrets.token_hex(16)}",
            now_ms=svc._clock_ms(),
            can_reuse=lambda ex: (
                ex.pending_id.startswith(REAUTH_PENDING_PREFIX)
                and (ex.account_id, ex.user_address.lower(), ex.signer_address.lower()) == target
                and val.attempt_matches_config(ex, svc._config)
            ),
        )
    log.info("builder reauthorization prepared account_id=%s", ctx.account_id)
    return res


async def submit_reauth(svc: Any, request: m.BuilderSubmitRequest) -> m.BuilderReauthorizeResult:
    """Verify same-signer re-approval and repair durable proof (keeps account paused)."""
    svc._validate_submit_head(request)
    async with svc._user_lock(request.telegram_user_id):
        a = await svc._load_submit_attempt(request, REAUTH_PENDING_PREFIX, expect_reauth=True)
        if (ctx := await svc._store.get_reauthorize_context(request.telegram_user_id)) is None:
            raise _Err(_E.REAUTHORIZE_UNAVAILABLE)
        if (a.account_id, a.user_address.lower(), a.signer_address.lower()) != (
            ctx.account_id,
            ctx.user_address.lower(),
            ctx.signer_address.lower(),
        ):
            raise _Err(_E.IDENTITY_CHANGED)
        ver_box: list[str] = []

        async def _check_version() -> None:
            if not (ver := await svc._store.account_version(ctx.account_id)):
                raise _Err(_E.IDENTITY_CHANGED)
            ver_box.append(ver)

        open_client = partial(_open_runtime_client, svc, ctx.account_id)
        v, _, rec, b_addr, b_name = await sub.advance_builder_attempt(
            svc,
            a,
            request.signature,
            open_client,
            ctx.account_id,
            "builder reapproval",
            "builder reauthorization",
            before_client=_check_version,
        )
        ts = val.datetime_from_ms(svc._clock_ms())
        validation = AgentValidation(
            v.signer_address,
            v.can_read,
            v.can_perp_trade,
            v.can_withdraw,
            v.expired_ms,
            v.ip_whitelist,
            "VALID",
            ts,
            None,
        )
        try:
            await svc._store.commit_reauthorization(
                account_id=ctx.account_id,
                telegram_user_id=request.telegram_user_id,
                validation=validation,
                builder_address=b_addr,
                builder_name=b_name,
                builder_max_fee_rate=str(rec.max_fee_rate),
                builder_agent_expires_at_ms=v.expired_ms,
                builder_verified_at=ts,
                expected_version=ver_box[0],
            )
        except ValueError:
            raise _Err(_E.IDENTITY_CHANGED) from None
        await svc._best_effort(
            svc._store.delete_builder_attempt_by_pending_id(a.pending_id),
            "builder reauthorization attempt cleanup failed",
        )
        log.info("builder reauthorization committed account_id=%s paused=True", ctx.account_id)
        return m.BuilderReauthorizeResult(
            ctx.account_id,
            m.mask_address(ctx.user_address),
            m.mask_address(ctx.signer_address),
            b_name,
            str(rec.max_fee_rate),
            v.expired_ms,
            True,
        )
