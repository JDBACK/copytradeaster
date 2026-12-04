from copytradeaster.credentials.service import SqliteCredentials
from copytradeaster.domain.models import RiskPolicy
from copytradeaster.storage.repositories import AccountRepo, SettingsRepo


async def test_shadow_account_does_not_require_credentials(db):
    await AccountRepo(db).upsert(
        "shadow-001", "follower", "shadow-001", "shadow://shadow-001", execution_mode="SHADOW"
    )
    await SettingsRepo(db).upsert_policy(RiskPolicy("0.01", 20, "0.01"), "shadow-001")
    creds = SqliteCredentials(db, bytes(range(32)))
    await creds.load()
    assert creds.account_ids() == []
    assert (await db.fetchone("SELECT execution_mode FROM accounts WHERE id='shadow-001'"))[
        "execution_mode"
    ] == "SHADOW"
