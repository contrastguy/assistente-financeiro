from datetime import date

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
    conn.execute("update items set active=0")  # run_sync: item antigo saiu de PLUGGY_ITEM_IDS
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


def _card(pid, name, number="xxxx8670"):
    return {"id": pid, "type": "CREDIT", "subtype": "CREDIT_CARD", "number": number,
            "name": name, "balance": 1.0}


def test_key_collision_distinct_names(conn, fake_client):
    fake_client.accounts = [_card("p1", "Gold"), _card("p2", "Black")]
    ids = _sync(conn, fake_client)
    assert len(set(ids)) == 2
    assert _sync(conn, fake_client) == ids
    assert conn.execute("select count(*) from accounts").fetchone()[0] == 2


def test_key_collision_same_name(conn, fake_client):
    fake_client.accounts = [_card("p1", "Gold"), _card("p2", "Gold")]
    ids = _sync(conn, fake_client)
    assert len(set(ids)) == 2
    keys = {r[0] for r in conn.execute("select account_key from accounts")}
    assert any(k.endswith(":p1") for k in keys) and any(k.endswith(":p2") for k in keys)


def test_pluggy_id_held_by_other_row(conn, fake_client):
    fake_client.accounts = [_card("p1", "Gold"), _card("p2", "Black")]
    _sync(conn, fake_client)
    fake_client.accounts = [_card("p2", "Gold")]  # p2 now belongs to the Gold key
    ids = _sync(conn, fake_client)
    row = conn.execute("select pluggy_account_id from accounts where id=?", (ids[0],)).fetchone()
    assert row[0] == "p2"
    other = conn.execute("select pluggy_account_id from accounts where id<>?", (ids[0],)).fetchone()
    assert other[0] is None or other[0] != "p2"


def test_null_number_stable_key(conn, fake_client):
    fake_client.accounts = [_card("p1", "Gold", None)]
    ids = _sync(conn, fake_client)
    key = conn.execute("select account_key from accounts").fetchone()[0]
    assert "None" not in key
    assert _sync(conn, fake_client) == ids


def test_null_number_two_accounts_not_merged(conn, fake_client):
    fake_client.accounts = [_card("p1", "Gold", None), _card("p2", "Gold", None)]
    assert len(set(_sync(conn, fake_client))) == 2


def test_bill_due_date_midnight_utc_kept(conn, fake_client):
    ids = _sync(conn, fake_client)
    fake_client.bills = [{**fake_client.bills[0], "dueDate": "2026-11-20T00:00:00.000Z"}]
    sync_bills(conn, fake_client, ids[1], fake_client.accounts[1]["id"])
    assert conn.execute("select due_date from bills").fetchone()[0] == "2026-11-20"


ITEM_B = "22222222-2222-4222-8222-222222222222"


def _two_items(conn, fake_client):
    """Dois items ativos do mesmo conector (MeuPluggy), contas com mesmo subtipo e final."""
    item_b = {**fake_client.item, "id": ITEM_B}
    upsert_item(conn, fake_client.item, OK, NOW)
    upsert_item(conn, item_b, OK, NOW)
    return item_b


def test_cross_item_key_clash_keeps_both_accounts(conn, fake_client):
    # R44: mesmo connector.id, mesmo subtipo+final em dois items ativos -> 2 linhas
    item_b = _two_items(conn, fake_client)
    acc_a = {**fake_client.accounts[0], "bankData": {"transferNumber": "0001/12345-0"}}
    acc_b = {**acc_a, "id": "acc-b", "bankData": {"transferNumber": "0237/99345-0"}}
    card_b = {**fake_client.accounts[1], "id": "card-b"}
    fake_client.accounts = [acc_a, fake_client.accounts[1]]
    ids_a = sync_accounts(conn, fake_client, fake_client.item, NOW)
    fake_client.accounts = [acc_b, card_b]
    ids_b = sync_accounts(conn, fake_client, item_b, NOW)
    assert len(set(ids_a) | set(ids_b)) == 4
    keys = dict(conn.execute("select pluggy_account_id, account_key from accounts").fetchall())
    assert keys[acc_a["id"]] == "823:CHECKING_ACCOUNT:3450"
    assert keys["acc-b"] == "823:CHECKING_ACCOUNT:3450:0237/99345-0"  # bankData.transferNumber
    assert keys["card-b"] == f"823:CREDIT_CARD:8670:{ITEM_B}"  # sem campo de banco: item id
    # rodadas seguintes são estáveis (nenhuma conta nova, nenhuma troca de dono)
    fake_client.accounts = [acc_a, fake_client.accounts[1]]
    assert sync_accounts(conn, fake_client, fake_client.item, NOW) == ids_a
    fake_client.accounts = [acc_b, card_b]
    assert sync_accounts(conn, fake_client, item_b, NOW) == ids_b
    assert conn.execute("select count(*) from accounts").fetchone()[0] == 4


def test_key_of_inactive_item_is_taken_over(conn, fake_client):
    # renovação: o dono antigo da chave está inativo -> a conta é reaproveitada, sem sufixo
    ids = _sync(conn, fake_client)
    conn.execute("update items set active=0")
    new_item = {**fake_client.item, "id": ITEM_B}
    upsert_item(conn, new_item, OK, NOW)
    fake_client.accounts = [dict(a, id="n-" + a["id"]) for a in fake_client.accounts]
    assert sync_accounts(conn, fake_client, new_item, NOW) == ids
    assert {r[0] for r in conn.execute("select account_key from accounts")} == {
        "823:CHECKING_ACCOUNT:3450", "823:CREDIT_CARD:8670"}


def test_null_balance_and_bill_total_stored_as_null(conn, fake_client):
    fake_client.accounts[0]["balance"] = None
    ids = _sync(conn, fake_client)
    assert conn.execute("select balance_cents from accounts where id=?",
                        (ids[0],)).fetchone()[0] is None
    fake_client.bills = [{**fake_client.bills[0], "totalAmount": None}]
    sync_bills(conn, fake_client, ids[1], fake_client.accounts[1]["id"])
    assert conn.execute("select total_cents from bills").fetchone()[0] is None


def _snapshots(conn):
    return [tuple(r) for r in conn.execute(
        "select account_id, date, balance_cents, captured_at, source from account_snapshots"
        " order by account_id")]


def test_e1_snapshot_per_account_with_balance(conn, fake_client):
    """E1: 3 contas, 1 sem saldo -> 2 fotos; 2a coleta no mesmo dia atualiza, não duplica."""
    fake_client.accounts = [*fake_client.accounts, {
        **fake_client.accounts[0], "id": "acc-sem-saldo", "number": "9999", "balance": None}]
    ids = _sync(conn, fake_client)
    assert len(ids) == 3
    assert _snapshots(conn) == [(ids[0], "2026-11-07", 120950, NOW, "pluggy"),
                                (ids[1], "2026-11-07", 120950, NOW, "pluggy")]
    fake_client.accounts[0]["balance"] = 50.25
    later = "2026-11-07T18:00:00"
    upsert_item(conn, fake_client.item, OK, later)
    sync_accounts(conn, fake_client, fake_client.item, later)
    assert _snapshots(conn) == [(ids[0], "2026-11-07", 5025, later, "pluggy"),
                                (ids[1], "2026-11-07", 120950, later, "pluggy")]


def test_ignored_pluggy_snapshot_is_counted_and_logged(conn, fake_client, caplog):
    """Foto da Pluggy que não grava (o dia já tem foto lida mais tarde) não some em silêncio: vai
    para a mensagem do sync e para o log, só com o id da conta (sem valores)."""
    from fin.sync import _skips_text

    ids = _sync(conn, fake_client)
    ofx = "2026-11-08T02:00:00+00:00"                  # extrato das 23:00 de 07/11
    conn.execute("update account_snapshots set balance_cents = 777, source = 'ofx', captured_at = ?"
                 " where account_id = ?", (ofx, ids[0]))
    later = "2026-11-07T18:00:00"
    stats: dict[str, int] = {}
    with caplog.at_level("WARNING", logger="fin.sync_accounts"):
        sync_accounts(conn, fake_client, fake_client.item, later, stats=stats)
    assert stats == {"fotos_saldo_ignoradas": 1}
    assert _snapshots(conn) == [(ids[0], "2026-11-07", 777, ofx, "ofx"),
                                (ids[1], "2026-11-07", 120950, later, "pluggy")]
    assert f"conta {ids[0]}: foto de saldo de 2026-11-07 ignorada" in caplog.text
    assert "120950" not in caplog.text and "1209" not in caplog.text
    assert "1 foto de saldo ignorada (o dia já tinha uma foto lida mais tarde" in _skips_text(stats)


def test_snapshot_uses_given_local_day(conn, fake_client):
    upsert_item(conn, fake_client.item, OK, NOW)
    sync_accounts(conn, fake_client, fake_client.item, NOW, date(2026, 11, 8))
    assert {r[1] for r in _snapshots(conn)} == {"2026-11-08"}


def test_ignored_pluggy_snapshot_without_stats_only_logs(conn, fake_client, caplog):
    ids = _sync(conn, fake_client)
    conn.execute("update account_snapshots set balance_cents = 777, source = 'ofx', captured_at = ?"
                 " where account_id = ?", ("2026-11-08T02:00:00+00:00", ids[0]))
    later = "2026-11-07T18:00:00"
    with caplog.at_level("WARNING", logger="fin.sync_accounts"):
        assert sync_accounts(conn, fake_client, fake_client.item, later) == ids
    assert f"conta {ids[0]}: foto de saldo de 2026-11-07 ignorada" in caplog.text
