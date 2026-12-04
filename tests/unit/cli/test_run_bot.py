from __future__ import annotations

from copytradeaster.application import engine
from copytradeaster.cli import main as cli
from tests.unit.cli.conftest import run_cli


def test_parser_exposes_run_bot() -> None:
    assert cli.build_parser().parse_args(["run-bot"]).command == "run-bot"


async def test_dispatch_run_bot_builds_and_runs_process(monkeypatch) -> None:
    calls: list[object] = []

    class FakeProcess:
        async def run(self) -> None:
            calls.append("run")

    sentinel = object()
    monkeypatch.setattr(cli, "_load_settings", lambda: sentinel)
    monkeypatch.setattr(
        engine, "build_stage2_process", lambda s: (calls.append(s), FakeProcess())[1]
    )
    assert await run_cli("run-bot") == 0
    assert calls == [sentinel, "run"]
