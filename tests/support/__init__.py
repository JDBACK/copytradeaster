"""Shared offline test fakes and builders."""

from __future__ import annotations

from tests.support import factories as _fac
from tests.support import fakes as _fak

FakeAccounts, FakeApplication = _fak.FakeAccounts, _fak.FakeApplication
FakeBuilderClient, FakeBuilderStore = _fak.FakeBuilderClient, _fak.FakeBuilderStore
FakeCredentials, FakeCreds = _fak.FakeCredentials, _fak.FakeCreds
FakeEmergencyController, FakeHistoryRuntime = _fak.FakeEmergencyController, _fak.FakeHistoryRuntime
FakeHTTP, FakeLifecycle, FakeLimiter = _fak.FakeHTTP, _fak.FakeLifecycle, _fak.FakeLimiter
FakeOnboarding, FakeRegistry = _fak.FakeOnboarding, _fak.FakeRegistry
FakeResponse, FakeRuntime = _fak.FakeResponse, _fak.FakeRuntime
FakeValidations, StubSession = _fak.FakeValidations, _fak.StubSession

make_account_row, make_action = _fac.make_account_row, _fac.make_action
make_agent_dto, make_agent_validation = _fac.make_agent_dto, _fac.make_agent_validation
make_aster_client, make_balance_dto = _fac.make_aster_client, _fac.make_balance_dto
make_builder_dto, make_close_action = _fac.make_builder_dto, _fac.make_close_action
make_fill, make_income_flow = _fac.make_fill, _fac.make_income_flow
make_open_action, make_position = _fac.make_open_action, _fac.make_position
make_position_state, make_stop_action = _fac.make_position_state, _fac.make_stop_action
make_tp_action = _fac.make_tp_action
