import logging
from datetime import date

from fin.pluggy.client import PluggyError
from fin.sync_investments import sync_investments

NOW = "2026-11-07T10:00:00"
TODAY = date(2026, 11, 7)
ID1 = "iiiiiiii-0000-4000-8000-000000000001"
ID2 = "iiiiiiii-0000-4000-8000-000000000002"


def _sync(conn, client, today=TODAY, item=None):
    return sync_investments(conn, client, item or client.item, today, now=NOW)


def _snaps(conn):
    return conn.execute(
        "select i.inv_key, s.date, s.balance_cents from investment_snapshots s"
        " join investments i on i.id=s.investment_id order by i.inv_key, s.date"
    ).fetchall()


def test_investments_upsert_and_snapshot(conn, fake_client):
    assert _sync(conn, fake_client) == 2
    rows = conn.execute("select * from investments order by inv_key").fetchall()
    assert [r["inv_key"] for r in rows] == [
        "823:BRXXXXCDB001:2027-06-30",
        "823:LCI Sem Codigo:2028-01-15",
    ]
    cdb = rows[0]
    assert cdb["isin"] == "BRXXXXCDB001" and cdb["due_date"] == "2027-06-30"
    assert cdb["balance_cents"] == 500000 and cdb["invested_cents"] == 480000
    assert cdb["pluggy_investment_id"] == ID1 and cdb["item_id"] == fake_client.item["id"]
    assert [(s["date"], s["balance_cents"]) for s in _snaps(conn)] == [
        ("2026-11-07", 500000), ("2026-11-07", 150075)]

    fake_client.investments[0] = {**fake_client.investments[0], "balance": 5100}
    fake_client.investment_detail[ID1] = {**fake_client.investment_detail[ID1], "balance": 5100}
    _sync(conn, fake_client)
    assert conn.execute("select count(*) from investments").fetchone()[0] == 2
    assert [s["balance_cents"] for s in _snaps(conn)] == [510000, 150075]
    _sync(conn, fake_client, today=date(2026, 11, 8))
    assert len(_snaps(conn)) == 4


def test_investment_survives_item_renewal(conn, fake_client):
    _sync(conn, fake_client)
    before = conn.execute("select id from investments order by inv_key").fetchall()
    new_item = {**fake_client.item, "id": "22222222-2222-4222-8222-222222222222"}
    _sync(conn, fake_client, item=new_item)
    after = conn.execute("select id, item_id from investments order by inv_key").fetchall()
    assert [r["id"] for r in before] == [r["id"] for r in after]
    assert {r["item_id"] for r in after} == {new_item["id"]}


def test_inv_key_fallback_name(conn, fake_client):
    _sync(conn, fake_client)
    key = conn.execute(
        "select inv_key from investments where pluggy_investment_id=?", (ID2,)).fetchone()[0]
    assert key == "823:LCI Sem Codigo:2028-01-15"
    # sem detalhe (falha): chave usa name e due_date vazio
    fake_client.investment_detail[ID2] = PluggyError("boom")
    conn.execute("delete from investment_transactions")
    conn.execute("delete from investment_snapshots")
    conn.execute("delete from investments")
    _sync(conn, fake_client)
    assert conn.execute(
        "select inv_key from investments where pluggy_investment_id=?", (ID2,)
    ).fetchone()[0] == "823:LCI Sem Codigo:"


def test_get_investment_failure_keeps_other(conn, fake_client, caplog):
    fake_client.investment_detail[ID1] = PluggyError("segredo 123")
    with caplog.at_level(logging.WARNING):
        assert _sync(conn, fake_client) == 2
    assert "segredo" not in caplog.text and "CDB Exemplo" not in caplog.text
    keys = {r[0] for r in conn.execute("select inv_key from investments")}
    assert "823:CDB Exemplo 2027:" in keys


def test_malformed_investment_skipped(conn, fake_client, caplog):
    fake_client.investments.append({"id": "bad", "name": "Sem balance", "type": "X"})
    fake_client.investment_detail["bad"] = {"id": "bad", "name": "Sem balance", "type": "X"}
    with caplog.at_level(logging.WARNING):
        assert _sync(conn, fake_client) == 2
    assert "Sem balance" not in caplog.text and "KeyError" in caplog.text


def test_vanished_investment_kept(conn, fake_client):
    _sync(conn, fake_client)
    fake_client.investments = fake_client.investments[:1]
    _sync(conn, fake_client, today=date(2026, 11, 8))
    assert conn.execute("select count(*) from investments").fetchone()[0] == 2


def test_investment_transactions_idempotent(conn, fake_client):
    txs = fake_client.investment_transactions
    fake_client.investment_transactions = {ID1: txs}
    _sync(conn, fake_client)
    _sync(conn, fake_client)
    rows = conn.execute(
        "select t.*, i.pluggy_investment_id pid from investment_transactions t"
        " join investments i on i.id=t.investment_id order by t.pluggy_tx_id"
    ).fetchall()
    assert len(rows) == 2 and {r["pid"] for r in rows} == {ID1}
    buy = rows[0]
    assert (buy["date"], buy["type"], buy["quantity"]) == ("2026-01-31", "BUY", 5)
    assert (buy["value_cents"], buy["amount_cents"]) == (96000, 480000)


def test_malformed_investment_tx_skipped(conn, fake_client, caplog):
    good = fake_client.investment_transactions
    fake_client.investment_transactions = {ID1: [{"id": "t-bad", "amount": 1}] + good}
    with caplog.at_level(logging.WARNING):
        _sync(conn, fake_client)
    assert conn.execute("select count(*) from investment_transactions").fetchone()[0] == 2
    assert "KeyError" in caplog.text
