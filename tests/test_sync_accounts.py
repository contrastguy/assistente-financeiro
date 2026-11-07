from fin.health import Health
from fin.sync_accounts import sync_accounts, sync_bills, upsert_item

NOW = "2026-11-07T10:00:00"
OK = Health("OK", "Inter: conexão OK")


def _sync(conn, client):
    upsert_item(conn, client.item, OK, NOW)
    return sync_accounts(conn, client, client.item, NOW)


def test_upsert_item(conn, fake_client):
    upsert_item(conn, fake_client.item, OK, NOW)
    row = conn.execute("select * from items").fetchone()
    assert row["connector_id"] == 823 and row["connector_name"] == "Inter"
    assert row["health_level"] == "OK" and row["error_code"] is None
    assert row["consent_expires_at"] == "2027-03-01T12:00:00.000Z"


def test_accounts_upsert_by_key(conn, fake_client):
    ids = _sync(conn, fake_client)
    assert len(ids) == 2
    fake_client.accounts[0]["balance"] = 50.25
    assert _sync(conn, fake_client) == ids
    assert conn.execute("select count(*) from accounts").fetchone()[0] == 2
    row = conn.execute("select * from accounts where id=?", (ids[0],)).fetchone()
    assert row["balance_cents"] == 5025
    assert row["account_key"] == "823:CHECKING_ACCOUNT:3450"
    assert row["number_tail"] == "3450"


def test_accounts_survive_item_renewal(conn, fake_client):
    ids = _sync(conn, fake_client)
    new_item = dict(fake_client.item, id="22222222-2222-4222-8222-222222222222")
    fake_client.item = new_item
    fake_client.accounts = [
        dict(a, id="cccccccc-" + a["id"][9:], itemId=new_item["id"]) for a in fake_client.accounts
    ]
    assert _sync(conn, fake_client) == ids
    rows = conn.execute("select pluggy_account_id, item_id from accounts order by id").fetchall()
    assert all(r["item_id"] == new_item["id"] for r in rows)
    assert all(r["pluggy_account_id"].startswith("cccccccc-") for r in rows)


def test_credit_card_limits(conn, fake_client):
    ids = _sync(conn, fake_client)
    card = conn.execute("select * from accounts where id=?", (ids[1],)).fetchone()
    assert card["credit_limit_cents"] == 300000
    assert card["available_limit_cents"] == 200025
    bank = conn.execute("select * from accounts where id=?", (ids[0],)).fetchone()
    assert bank["credit_limit_cents"] is None and bank["available_limit_cents"] is None


def test_bills_upsert(conn, fake_client):
    ids = _sync(conn, fake_client)
    pid = fake_client.accounts[1]["id"]
    assert sync_bills(conn, fake_client, ids[1], pid) == 1
    assert sync_bills(conn, fake_client, ids[1], pid) == 1
    rows = conn.execute("select * from bills").fetchall()
    assert len(rows) == 1
    assert rows[0]["due_date"] == "2026-11-20" and rows[0]["total_cents"] == 120950
    assert rows[0]["minimum_cents"] == 16190


def test_sync_accounts_rolls_back_to_savepoint(conn, fake_client):
    upsert_item(conn, fake_client.item, OK, NOW)
    conn.execute("SAVEPOINT s")
    sync_accounts(conn, fake_client, fake_client.item, NOW)
    assert conn.execute("select count(*) from accounts").fetchone()[0] == 2
    conn.execute("ROLLBACK TO s")
    assert conn.execute("select count(*) from accounts").fetchone()[0] == 0
