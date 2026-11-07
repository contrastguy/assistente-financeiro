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


def test_detail_failure_existing_row_updated(conn, fake_client, caplog):
    _sync(conn, fake_client)
    fake_client.investments[0] = {**fake_client.investments[0], "balance": 5200}
    fake_client.investment_detail[ID1] = PluggyError("segredo 123")
    with caplog.at_level(logging.WARNING):
        assert _sync(conn, fake_client) == 2
    assert "segredo" not in caplog.text and "CDB Exemplo" not in caplog.text
    rows = conn.execute("select inv_key, balance_cents from investments order by inv_key")
    assert [(r[0], r[1]) for r in rows.fetchall()] == [
        ("823:BRXXXXCDB001:2027-06-30", 520000), ("823:LCI Sem Codigo:2028-01-15", 150075)]
    assert [s["balance_cents"] for s in _snaps(conn)] == [520000, 150075]


def test_detail_failure_new_investment_skipped(conn, fake_client, caplog):
    fake_client.investment_detail[ID1] = PluggyError("x")
    with caplog.at_level(logging.WARNING):
        assert _sync(conn, fake_client) == 1
    assert conn.execute("select count(*) from investments").fetchone()[0] == 1
    assert "CDB Exemplo" not in caplog.text


def test_malformed_investment_skipped(conn, fake_client, caplog):
    fake_client.investments.append({"id": "bad", "name": "Sem balance", "type": "X"})
    fake_client.investment_detail["bad"] = {"id": "bad", "name": "Sem balance", "type": "X"}
    with caplog.at_level(logging.WARNING):
        assert _sync(conn, fake_client) == 2
    assert "Sem balance" not in caplog.text and "ValueError" in caplog.text


def test_same_key_lots_stay_separate(conn, fake_client):
    lot2 = {**fake_client.investments[0], "id": "lot-2", "balance": 700}
    fake_client.investments = [fake_client.investments[0], lot2]
    fake_client.investment_detail["lot-2"] = {
        **fake_client.investment_detail[ID1], "id": "lot-2", "balance": 700}
    assert _sync(conn, fake_client) == 2
    rows = conn.execute("select balance_cents from investments order by balance_cents")
    assert [r[0] for r in rows.fetchall()] == [70000, 500000]
    assert len(_snaps(conn)) == 2
    keys = {r[0] for r in conn.execute("select inv_key from investments")}
    assert keys == {f"823:BRXXXXCDB001:2027-06-30:{ID1}", "823:BRXXXXCDB001:2027-06-30:lot-2"}


def test_renewal_with_new_pluggy_ids(conn, fake_client):
    _sync(conn, fake_client)
    before = {r[0]: r[1] for r in conn.execute("select inv_key, id from investments")}
    new1 = "iiiiiiii-0000-4000-8000-0000000000aa"
    fake_client.investments[0] = {**fake_client.investments[0], "id": new1}
    fake_client.investment_detail[new1] = {**fake_client.investment_detail[ID1], "id": new1}
    _sync(conn, fake_client)
    after = {r[0]: r[1] for r in conn.execute("select inv_key, id from investments")}
    assert before == after
    assert conn.execute(
        "select pluggy_investment_id from investments where inv_key like '%CDB001%'"
    ).fetchone()[0] == new1


def test_null_balance_skipped_others_kept(conn, fake_client):
    fake_client.investments[0] = {**fake_client.investments[0], "balance": None}
    fake_client.investment_detail[ID1] = {**fake_client.investment_detail[ID1], "balance": None}
    assert _sync(conn, fake_client) == 1
    assert conn.execute("select count(*) from investments").fetchone()[0] == 1


def test_detail_none_does_not_override_list(conn, fake_client):
    fake_client.investment_detail[ID1] = {**fake_client.investment_detail[ID1], "balance": None}
    _sync(conn, fake_client)
    assert conn.execute("select balance_cents from investments where pluggy_investment_id=?",
                        (ID1,)).fetchone()[0] == 500000


def test_tx_none_tolerated(conn, fake_client):
    fake_client.investment_transactions = {ID1: None}
    assert _sync(conn, fake_client) == 2


def test_tx_renewal_new_ids_no_duplicates(conn, fake_client):
    txs = fake_client.investment_transactions
    fake_client.investment_transactions = {ID1: txs}
    _sync(conn, fake_client)
    fake_client.investment_transactions = {ID1: [{**t, "id": t["id"] + "-n"} for t in txs]}
    _sync(conn, fake_client)
    ids = [r[0] for r in conn.execute("select pluggy_tx_id from investment_transactions")]
    assert sorted(ids) == sorted(t["id"] + "-n" for t in txs)


def test_identical_movements_both_kept(conn, fake_client):
    t = fake_client.investment_transactions[0]
    twin = {**t, "id": t["id"] + "-b"}
    fake_client.investment_transactions = {ID1: [t, twin]}
    _sync(conn, fake_client)
    _sync(conn, fake_client)
    assert conn.execute("select count(*) from investment_transactions").fetchone()[0] == 2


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
    assert (buy["date"], buy["type"], buy["quantity"]) == ("2026-02-01", "BUY", 5)  # meia-noite UTC = data (R38)
    assert (buy["value_cents"], buy["amount_cents"]) == (96000, 480000)


def test_malformed_investment_tx_skipped(conn, fake_client, caplog):
    good = fake_client.investment_transactions
    fake_client.investment_transactions = {ID1: [{"id": "t-bad", "amount": 1}] + good}
    with caplog.at_level(logging.WARNING):
        _sync(conn, fake_client)
    assert conn.execute("select count(*) from investment_transactions").fetchone()[0] == 2
    assert "KeyError" in caplog.text


def test_cross_item_inv_key_clash_keeps_both(conn, fake_client):
    # R44: dois items ativos do mesmo conector com o mesmo isin+vencimento -> 2 linhas
    from fin.health import Health
    from fin.sync_accounts import upsert_item
    item_b = {**fake_client.item, "id": "22222222-2222-4222-8222-222222222222"}
    upsert_item(conn, fake_client.item, Health("OK", "ok"), NOW)
    upsert_item(conn, item_b, Health("OK", "ok"), NOW)
    _sync(conn, fake_client)
    fake_client.investments = [{**fake_client.investments[0], "id": "b-1"},
                               {**fake_client.investments[1], "id": "b-2"}]
    fake_client.investment_detail["b-1"] = {**fake_client.investment_detail[ID1], "id": "b-1",
                                            "issuer": "Outro Banco S.A."}
    fake_client.investment_detail["b-2"] = {**fake_client.investment_detail[ID2], "id": "b-2"}
    assert _sync(conn, fake_client, item=item_b) == 2
    _sync(conn, fake_client, item=item_b)  # estável
    keys = {r[0] for r in conn.execute("select inv_key from investments")}
    assert keys == {
        "823:BRXXXXCDB001:2027-06-30", "823:LCI Sem Codigo:2028-01-15",
        "823:BRXXXXCDB001:2027-06-30:outro banco s.a.",  # issuer
        f"823:LCI Sem Codigo:2028-01-15:{item_b['id']}",  # issuer nulo: item id
    }


def test_skip_counts_exposed_in_stats(conn, fake_client):
    fake_client.investments.append({"id": "bad", "name": "Sem balance", "type": "X"})
    fake_client.investment_detail["bad"] = {"id": "bad", "name": "Sem balance", "type": "X"}
    fake_client.investment_detail[ID2] = PluggyError("x")  # novo sem detalhe (R22)
    fake_client.investment_transactions = {
        ID1: [{"id": "t-bad", "amount": 1}] + fake_client.investment_transactions}
    stats = {}
    assert sync_investments(conn, fake_client, fake_client.item, TODAY, NOW, stats=stats) == 1
    assert stats == {"investimentos_ignorados": 2, "movimentacoes_ignoradas": 1}
