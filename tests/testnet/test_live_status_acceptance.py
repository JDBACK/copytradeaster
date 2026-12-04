"""Signed read-only live acceptance gate for Stage 3 Part 2 System Status."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from aiohttp.test_utils import TestClient

from copytradeaster.application.models import StatusState
from copytradeaster.application.service import UserApplicationService
from tests.testnet.support.live_acceptance import TEST_USER_ID
from tests.testnet.test_live_account_builder_acceptance import _readonly_stack

pytestmark = pytest.mark.testnet

FOLLOWER_ACCOUNT_ID = "copyc1"
_FORBIDDEN = (
    "message",
    "aster_connected",
    "last_refresh_at",
    "account_id",
    "command_key",
    "client_order_id",
    "private_key",
    "signature",
    "nonce",
    "payload",
    "traceback",
)


@pytest.fixture
async def live_status_stack(tmp_path):
    async with _readonly_stack(
        tmp_path, "live-status", FOLLOWER_ACCOUNT_ID, default_uid=TEST_USER_ID
    ) as stack:
        yield stack


async def test_live_production_status_acceptance_gate(live_status_stack):
    service: UserApplicationService = live_status_stack["service"]
    http_client: TestClient = live_status_stack["http_client"]
    user_address: str = live_status_stack["user_address"]
    signer_address: str = live_status_stack["signer_address"]
    headers = {"X-Dev-User-Id": str(TEST_USER_ID), "Content-Type": "application/json"}

    dto = await service.status(TEST_USER_ID, refresh=True)
    assert dto.state is StatusState.READY and dto.system_state.value == "ready"
    assert dto.copy_state.value in {"active", "paused"}
    assert dto.aster_state.value == "ok" and dto.permissions_state.value == "valid"
    assert dto.reason.value == "none" and dto.remediation is None
    assert isinstance(dto.positions_count, int)

    assert dto.snapshot_captured_at is not None and dto.last_check_at is not None
    assert 0 <= (datetime.now(UTC) - dto.last_check_at).total_seconds() < 180
    assert dto.last_check_at <= dto.snapshot_captured_at
    assert dto.account_masked and user_address not in dto.account_masked
    assert dto.signer_masked and signer_address not in dto.signer_masked

    resp = await http_client.post("/miniapp/api/status", headers=headers, json={"refresh": True})
    assert resp.status == 200
    body = await resp.json()
    assert body["state"] == "ready" and body["reason"] == "none" and body["remediation"] is None
    assert body["positions_count"] == dto.positions_count
    assert body["account_masked"] == dto.account_masked
    for forbidden in _FORBIDDEN:
        assert forbidden not in body
    fp = str(body)
    assert user_address not in fp and signer_address not in fp

    bad = await http_client.post("/miniapp/api/status", headers=headers, json={"refresh": "true"})
    assert bad.status == 400 and (await bad.json())["error"] == "invalid_input"
