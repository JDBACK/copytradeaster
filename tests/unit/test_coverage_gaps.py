"""Targeted tests closing coverage gaps: logging, config, DB guards, stream, startup, CLI."""

import asyncio
import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path
from types import SimpleNamespace

import pytest

import copytradeaster.app as app_module
import copytradeaster.cli.main as cli_main
from copytradeaster.app import App
from copytradeaster.config import Settings
from copytradeaster.logging_utils import (
    log_control_audit,
    log_onboarding_audit,
    redact,
    setup_logging,
)
from copytradeaster.storage.database import Database
from copytradeaster.trading.reconciler import ReconcileReport
from tests.conftest import make_settings
from tests.unit.aster.test_user_stream_protocol import FakeClient, FakeWS, make_stream


def _flush_rotating() -> None:
    for h in logging.getLogger().handlers:
        if isinstance(h, RotatingFileHandler):
            h.flush()


async def _ret(val=None):
    return val


class TestLoggingUtils:
    def test_redact_0x(self):
        assert redact("0x1234567890abcdef") == "0x***cdef" and redact("0xab") == "0x***"

    def test_redact_plain_and_empty(self):
        assert redact("deadbeef00") == "de***ef00" and redact("") == ""

    def test_setup_logging(self, tmp_path: Path):
        path = tmp_path / "logs" / "copytradeaster.log"
        setup_logging("INFO", log_path=path, max_bytes=128, backup_count=2)
        assert logging.getLogger("httpx").level == logging.WARNING
        assert logging.getLogger("httpcore").level == logging.WARNING
        root = logging.getLogger()

        def managed():
            return [
                h
                for h in root.handlers
                if isinstance(h, RotatingFileHandler) and Path(h.baseFilename) == path.resolve()
            ]

        first = managed()
        assert len(first) == 1
        setup_logging("INFO", log_path=path, max_bytes=128, backup_count=2)
        assert managed() == first
        logging.getLogger("copytradeaster.test").info("persistent event")
        _flush_rotating()
        assert path.exists() and "persistent event" in path.read_text(encoding="utf-8")
        if os.name == "posix":
            assert path.stat().st_mode & 0o777 == 0o600
        root.setLevel(logging.WARNING)
        setup_logging("WARNING", log_path=None)

    def test_setup_logging_rotation_and_secret_safe_file(self, tmp_path: Path):
        path = tmp_path / "logs" / "copytradeaster.log"
        setup_logging("INFO", log_path=path, max_bytes=100, backup_count=1)
        log = logging.getLogger("copytradeaster.secret-test")
        for i in range(5):
            log.info(
                "signed URL https://fapi.asterdex-testnet.com/fapi/v3/order?"
                "signature=signature-secret-%s&apiKey=api-secret-%s private_key=private-secret-%s",
                i,
                i,
                i,
            )
        _flush_rotating()
        files = sorted(path.parent.glob("copytradeaster.log*"))
        assert path.exists() and len(files) >= 2
        if os.name == "posix":
            assert all(item.stat().st_mode & 0o777 == 0o600 for item in files)
        text = "\n".join(item.read_text(encoding="utf-8") for item in files)
        assert all(s not in text for s in ("signature-secret", "api-secret", "private-secret"))
        setup_logging("WARNING", log_path=None)

    def test_handler_filter_accepts_formatted_records_and_audit_levels(
        self, tmp_path: Path, caplog
    ):
        path = tmp_path / "logs" / "copytradeaster.log"
        setup_logging("INFO", log_path=path, max_bytes=4096, backup_count=1)
        log = logging.getLogger("copytradeaster.audit-test")
        base = {"mode": "connect", "user_id": 7, "account_id": "tg-7", "paused": None}
        with caplog.at_level(logging.INFO):
            log.info("third-party event=%s", "plain")
            log.info("wallet=%s private_key=%s", "0x" + "a" * 40, "0x" + "b" * 64)
            log_onboarding_audit(log, event="attempt", result="started", **base)
            log_onboarding_audit(
                log,
                event="rejected",
                result="rejected",
                category="unexpected",
                exception_type="RuntimeError",
                **base,
            )
        _flush_rotating()
        text = path.read_text(encoding="utf-8")
        assert "third-party event=plain" in text
        assert ("0x" + "a" * 40) not in text and ("0x" + "b" * 64) not in text
        recs = [(r.levelno, r.getMessage()) for r in caplog.records]
        assert any(
            lv == logging.INFO and "event=attempt" in m and "paused=unknown" in m for lv, m in recs
        )
        assert any(
            lv == logging.WARNING and "event=rejected" in m and "paused=unknown" in m
            for lv, m in recs
        )
        setup_logging("WARNING", log_path=None)

    def test_control_audit_is_bounded_fixed_and_address_safe(self, caplog):
        log = logging.getLogger("copytradeaster.control-audit-test")
        addr, big_code = "0x" + "a" * 40, "safe-code-" + "x" * 500
        with caplog.at_level(logging.INFO):
            log_control_audit(
                log,
                action="update_risk",
                result="attempt",
                user_id=7,
                account_id=addr,
                changed_fields=("risk_percent", "risk_percent", "private_key_should_be_ignored"),
                state="x" * 500,
                category="unexpected",
                code=big_code,
                exception_type="RuntimeError",
            )
            log_control_audit(
                log,
                action="update_risk",
                result="rejected",
                user_id=7,
                account_id="tg-7",
                category="unexpected",
                exception_type="RuntimeError",
            )
        attempt, rejected = [r for r in caplog.records if "control_audit" in r.getMessage()]
        assert attempt.levelno == logging.INFO and rejected.levelno == logging.WARNING
        msg = attempt.getMessage()
        assert "control_audit action=update_risk result=attempt user_id=7" in msg
        assert (
            "account_id=redacted" in msg and "changed_fields=risk_percent" in msg and len(msg) < 500
        )
        assert all(bad not in msg for bad in ("private_key_should_be_ignored", addr, big_code))

    def test_control_audit_logging_failure_is_best_effort(self):
        def boom(_m):
            raise RuntimeError("logger failed")

        log_control_audit(
            SimpleNamespace(info=boom, warning=boom),
            action="pause",
            result="success",
            user_id=7,
            account_id="tg-7",
            state="paused",
        )


class TestConfig:
    @pytest.mark.parametrize(
        ("overrides", "match"),
        [
            ({"encryption_key": "zz" * 32}, "hex"),
            ({"encryption_key": "ab" * 16}, "32 bytes"),
            ({"log_level": "TRACE"}, "CT_LOG_LEVEL"),
            ({"symbol_whitelist": []}, "must not be empty"),
            (
                {
                    "rest_base_url": "https://fapi.asterdex.com",
                    "ws_user_base": "wss://fstream.asterdex.com/ws",
                    "testnet_ip_whitelist_override": False,
                },
                "refuses non-testnet",
            ),
            ({"position_mode": "invalid"}, None),
            ({"working_type": "last_price"}, None),
            ({"reconcile_interval_s": 0}, None),
            ({"orders_limit_per_min": -1}, None),
        ],
        ids=[
            "invalid-hex",
            "wrong-len",
            "bad-log-level",
            "empty-symbols",
            "mainnet-guard",
            "position-mode",
            "working-type",
            "reconcile-0",
            "orders-neg",
        ],
    )
    def test_invalid_settings_rejected(self, overrides, match):
        with pytest.raises(ValueError, match=match):
            make_settings(**overrides)

    def test_decimal_and_extra_env_parsed(self, monkeypatch):
        monkeypatch.setenv("CT_ENCRYPTION_KEY", "ab" * 32)
        monkeypatch.setenv("CT_FEE_BUFFER_PCT", "0.002")
        monkeypatch.setenv("CT_UNRELATED", "x")
        assert str(Settings().fee_buffer_pct) == "0.002"

    def test_normalization_and_redacted_dump(self):
        s = make_settings(
            encryption_key="ab" * 32,
            log_level="warning",
            telegram_bot_token="123456:secret-token",
            symbol_whitelist=[" btcusdt ", "BTCUSDT", "ethusdt"],
        )
        assert s.log_level == "WARNING" and s.symbol_whitelist == ["BTCUSDT", "ETHUSDT"]
        dumped = repr(s.redacted_dump())
        assert ("ab" * 32) not in dumped and "secret-token" not in dumped


class TestDatabaseGuards:
    @pytest.mark.parametrize("method", ["migrate", "execute"])
    async def test_unconnected_db_raises(self, tmp_path: Path, method: str):
        db = Database(tmp_path / "x.sqlite3")
        with pytest.raises(RuntimeError, match="connect"):
            await (db.migrate() if method == "migrate" else db.execute("SELECT 1"))

    async def test_busy_timeout_pragmas_and_double_close(self, tmp_path: Path):
        db = Database(tmp_path / "x.sqlite3")
        await db.connect()
        assert list(await db.fetchone("PRAGMA busy_timeout"))[0] == 30_000
        assert db.conn.isolation_level is None
        await db.close()
        await db.close()


class TestUserStreamRobustness:
    async def test_non_json_frame_dropped(self):
        ws = FakeWS([b"not-json{{{", '{"e":"MARGIN_CALL","E":2,"cw":"1","p":[]}'])
        collected, stop = [], asyncio.Event()
        stream = make_stream(
            FakeClient(["lk1"]),
            lambda _u: ws,
            lambda e: _ret(collected.append(e)),
            ws_base="wss://s/ws",
            backoff_max_s=0.1,
        )
        task = asyncio.create_task(stream.run(stop))
        for _ in range(200):
            if collected:
                break
            await asyncio.sleep(0.01)
        stop.set()
        await asyncio.wait_for(task, timeout=2)
        assert [e.raw["e"] for e in collected] == ["MARGIN_CALL"]


def _gap_app(*, on_rebuild=None, on_reconcile=None, in_flight=(), on_clear_degraded=None):
    calls, notifs = [], []

    class Projector:
        state = object()

        def __init__(self):
            self.generation, self.dirty_symbols = 0, frozenset()

        def mark_dirty(self, *symbols):
            self.dirty_symbols = frozenset(symbols)

        async def rebuild_full(self, client, aid):
            self.generation += 1
            self.dirty_symbols = frozenset()
            on_rebuild(app, self, client, aid, calls) if on_rebuild else calls.append("rebuild")

    async def reconcile(state, reason):
        if on_reconcile:
            return on_reconcile(app, state, reason, calls)
        calls.append(reason)
        return ReconcileReport(per_account={"copyc1": 0})

    flags = []

    async def clear_deg():
        if on_clear_degraded:
            on_clear_degraded()
        flags.append(("degraded", "clear"))

    app = App.__new__(App)
    app.master_client, app.projector = object(), Projector()
    app.reconciler = SimpleNamespace(reconcile=reconcile)
    app.commands = SimpleNamespace(in_flight=lambda: _ret(list(in_flight)))
    app.settings = SimpleNamespace(
        flags=flags, set_flag=lambda k, v: _ret(flags.append((k, v))), clear_degraded=clear_deg
    )
    app._stream_connected, app._stream_epoch, app._master_event_seq = True, 1, 0
    app._stream_ready, app._stream_connect_count = asyncio.Event(), 0
    app._entry_admission_ready, app._ready, app._notification_token = False, False, "gap-test"
    app._emit_notification = lambda **kw: _ret(notifs.append(kw["kind"]))
    return app, calls, notifs


class TestAppStartupGap:
    async def test_connected_callback_opens_entries_only_after_close_only_sweep(self):
        def on_reb(app, _p, client, aid, calls):
            assert client is app.master_client and aid == "main" and not app._stream_ready.is_set()
            calls.append("rebuild")

        def on_rec(app, state, reason, calls):
            assert state is app.projector.state and not app._stream_ready.is_set()
            assert (
                app._entry_admission_ready
                is {"post-stream-close-only": False, "post-stream-entry": True}[reason]
            )
            calls.append(reason)
            return ReconcileReport(per_account={"copyc1": 0})

        app, calls, notifs = _gap_app(on_rebuild=on_reb, on_reconcile=on_rec)
        await app._on_stream_connected()
        cycle = ["rebuild", "post-stream-close-only", "rebuild", "post-stream-entry"]
        assert calls == cycle and app._entry_admission_ready and app._ready
        assert app._stream_ready.is_set() and app._stream_connect_count == 1
        await app._on_stream_connected()
        assert calls == cycle * 2 and app._stream_connect_count == 2 and notifs == ["engine.ready"]

    async def test_boundary_repeats_snapshot_before_entry_when_stream_was_not_quiescent(self):
        def on_reb(app, proj, _c, _a, calls):
            calls.append(f"rebuild-{proj.generation}")
            if proj.generation == 1:
                app._enqueue(
                    {"e": "ORDER_TRADE_UPDATE", "E": 10, "o": {"s": "BTCUSDT", "x": "TRADE"}}
                )

        app, calls, _ = _gap_app(on_rebuild=on_reb)
        app._ingest_queue, app._ingest_dropped = asyncio.Queue(maxsize=4), 0
        app._master_recovery_requested, app._master_recovery_task = asyncio.Event(), None
        app.stop_event = asyncio.Event()
        assert await app._establish_master_boundary("test") is True
        assert calls == [
            "rebuild-1",
            "post-stream-close-only",
            "rebuild-2",
            "post-stream-close-only",
            "rebuild-3",
            "post-stream-entry",
        ]
        assert app._entry_admission_ready and app._ready
        assert app._master_recovery_task is None and not app._master_recovery_requested.is_set()

    async def test_disconnect_during_close_only_boundary_never_runs_entry_phase(self):
        def on_rec(app, _s, reason, calls):
            calls.append(reason)
            if reason == "post-stream-close-only":
                app._stream_connected = False
                app._stream_epoch += 1
            return ReconcileReport(per_account={"copyc1": 0})

        def forbid():
            raise AssertionError("disconnected boundary cannot clear degraded")

        app, calls, _ = _gap_app(on_reconcile=on_rec, on_clear_degraded=forbid)
        assert await app._establish_master_boundary("test") is False
        assert calls == ["rebuild", "post-stream-close-only"]
        assert not app._entry_admission_ready and not app._ready and not app._stream_ready.is_set()

    async def test_inflight_after_close_only_boundary_blocks_entry_admission(self):
        app, calls, _ = _gap_app(
            on_reconcile=lambda _a, _s, r, c: (
                c.append(r),
                ReconcileReport(per_account={"copyc1": 1}),
            )[1],
            in_flight=[{"account_id": "copyc1", "status": "SENDING"}],
        )
        with pytest.raises(RuntimeError, match="close-only follower reconciliation incomplete"):
            await app._establish_master_boundary("test")
        assert calls == ["rebuild", "post-stream-close-only"]
        assert not app._entry_admission_ready and not app._ready

    async def test_boundary_pass_limit_stays_fail_closed_under_continuous_events(self, monkeypatch):
        def on_reb(app, _p, _c, _a, calls):
            calls.append("rebuild")
            app._master_event_seq += 1

        monkeypatch.setattr(app_module, "MASTER_BOUNDARY_MAX_PASSES", 2)
        app, calls, _ = _gap_app(on_rebuild=on_reb)
        assert await app._establish_master_boundary("test") is False
        assert calls == ["rebuild", "post-stream-close-only", "rebuild", "post-stream-close-only"]
        assert app.projector.dirty_symbols == frozenset({"*"})
        assert not app._entry_admission_ready and not app._ready


class TestCliDispatch:
    def test_main_status_dispatch(self, tmp_path: Path, monkeypatch, capsys):
        monkeypatch.setenv("CT_DB_PATH", str(tmp_path / "d.sqlite3"))
        monkeypatch.setenv("CT_ENCRYPTION_KEY", "ab" * 32)
        monkeypatch.setattr(sys, "argv", ["copytradeaster", "status"])
        assert cli_main.main() == 0 and "ready=" in capsys.readouterr().out

    def test_main_error_returns_nonzero(self, monkeypatch):
        monkeypatch.setenv("CT_DB_PATH", "/proc/nonexistent/dir/x.sqlite3")
        monkeypatch.setenv("CT_ENCRYPTION_KEY", "ab" * 32)
        monkeypatch.setattr(sys, "argv", ["copytradeaster", "init-db"])
        assert cli_main.main() == 1

    async def test_run_until_stopped_invokes_app(self, monkeypatch, tmp_path):
        monkeypatch.setenv("CT_DB_PATH", str(tmp_path / "d.sqlite3"))
        monkeypatch.setenv("CT_ENCRYPTION_KEY", "ab" * 32)
        called = {"start": False}
        monkeypatch.setattr(
            app_module,
            "App",
            lambda _cfg: SimpleNamespace(
                run_until_stopped=lambda: _ret(called.__setitem__("start", True) or 0)
            ),
        )
        assert await cli_main._run() == 0 and called["start"]
