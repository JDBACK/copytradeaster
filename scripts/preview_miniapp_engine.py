from __future__ import annotations

import argparse
import asyncio
import contextlib
import sys
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import _common as _cm  # noqa: E402

from copytradeaster.app import App  # noqa: E402
from copytradeaster.application.adapters import build_stage2_composition  # noqa: E402
from copytradeaster.config import Settings  # noqa: E402
from copytradeaster.logging_utils import get_logger  # noqa: E402
from copytradeaster.miniapp.server import MiniAppServer  # noqa: E402
from copytradeaster.storage.database import Database  # noqa: E402
from copytradeaster.storage.repositories import TelegramUserRepo  # noqa: E402

log = get_logger("preview")
UID = 900_000_001
PREVIEW_DB, PROD_DB = Path("data/miniapp-preview.sqlite3"), Path("data/copytrade.sqlite3")


async def main(aid: str, port: int) -> None:
    cfg = _cm.require_testnet(
        Settings(
            db_path=PREVIEW_DB,
            log_path=Path("data/logs/miniapp-preview.log"),
            miniapp_enabled=True,
            miniapp_bind_host="127.0.0.1",
            miniapp_port=port,
            miniapp_public_url="",
            miniapp_static_dir=Path("miniapp/dist"),
            miniapp_dev_unsigned=True,
            miniapp_dev_user_id=UID,
            telegram_bot_token=None,
            telegram_notifications_enabled=False,
        ),
        "preview_miniapp_engine.py",
        use_system_exit=True,
    )
    if PROD_DB.exists():
        _cm.backup_sqlite(PROD_DB, PREVIEW_DB, private=True)
        log.info("consistent database backup created at %s", PREVIEW_DB)

    db = Database(cfg.db_path)
    await db.connect()
    await db.migrate()
    _cm.chmod_db_private(cfg.db_path)
    app = App(cfg, db=db)
    comp = build_stage2_composition(app, admin_ids=[])
    owner = await db.fetchone(
        "SELECT telegram_user_id FROM telegram_users WHERE account_id=?", (aid,)
    )
    for u in {UID, *([owner["telegram_user_id"]] if owner else [])}:
        await db.execute("DELETE FROM notification_outbox WHERE telegram_user_id=?", (u,))
    await db.execute(
        "DELETE FROM telegram_users WHERE account_id=? OR telegram_user_id=?", (aid, UID)
    )
    await TelegramUserRepo(db).upsert(UID, UID, role="USER", account_id=aid)

    server = MiniAppServer(cfg, comp.application)
    await app.start()
    await server.start()
    print(
        f"\n=== ASTER COPY Engine Preview ===\n"
        f"http://127.0.0.1:{port}/miniapp/ (uid={UID}, acct={aid}, Ctrl+C to stop)"
    )
    try:
        await asyncio.Event().wait()
    finally:
        await server.stop()
        await app.stop()
        await db.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Engine preview for connected testnet account.")
    p.add_argument("--account", required=True)
    p.add_argument("--port", type=int, default=8085)
    p.add_argument("--confirm-engine-preview", action="store_true", required=True)
    a = p.parse_args()
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main(a.account, a.port))
