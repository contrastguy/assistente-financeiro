from datetime import date

import pytest

from conftest import FakeClient, load_fixture
from fin.db import connect
from fin.pluggy.client import PluggyError
from fin.sync import ItemResult, run_sync

NOW = "2026-11-07T10:00:00+00:00"
TODAY = date(2026, 11, 7)
A = "11111111-1111-4111-8111-111111111111"
B = "22222222-2222-4222-8222-222222222222"
B_ACC = "bbbbbbbb-acc0-4000-8000-000000000001"


class TwoItemClient(FakeClient):
    """Item A = fixtures; item B = outro conector com uma conta corrente."""

    def __init__(self):
        super().__init__()
        self.items = {
            A: self.item,
            B: {**self.item, "id": B, "connector": {"id": 260, "name": "Nubank"}},
        }
        self.accounts_by_item = {
            A: self.accounts,
            B: [{
                "id": B_ACC, "type": "BANK", "subtype": "CHECKING_ACCOUNT",
                "number": "9999-1", "name": "Conta Nubank", "balance": 10, "itemId": B,
            }],
        }
        self.tx_by_account = {
            B_ACC: [{
                "id": "tx-b-1", "description": "Padaria B", "amount": -5, "type": "DEBIT",
                "status": "POSTED", "date": "2026-11-01T12:00:00.000Z", "category": None,
            }],
        }
        self.investments_by_item = {A: self.investments, B: []}
        self.bills_calls = []

    def get_item(self, item_id):
        if item_id not in self.items:
            raise PluggyError(f"/items/{item_id}", 404, "ITEM_NOT_FOUND")
        return self.items[item_id]

    def list_accounts(self, item_id):
        return self.accounts_by_item[item_id]

    def list_transactions(self, account_id, date_from, date_to):
        data = self.tx_by_account.get(account_id)
        if data is None:  # contas do item A: dados por conta do FakeClient
            return super().list_transactions(account_id, date_from, date_to)
        self.transaction_calls.append((account_id, date_from, date_to))
        if isinstance(data, Exception):
            raise data
        return data

    def list_bills(self, account_id):
        self.bills_calls.append(account_id)
        return self.bills

    def list_investments(self, item_id):
        return self.investments_by_item[item_id]


def _count(conn, sql, *params):
    return conn.execute(sql, params).fetchone()[0]


@pytest.mark.parametrize("order", [[A, B], [B, A]])
def test_one_item_failing_does_not_block_other(conn, tmp_path, order):
    client = TwoItemClient()
    client.tx_by_account[B_ACC] = PluggyError("/v2/transactions", 503)

    results = run_sync(conn, client, order, TODAY, NOW)

    assert all(isinstance(r, ItemResult) for r in results)
    by_id = {r.item_id: r for r in results}
    assert [r.item_id for r in results] == order
    assert by_id[A].ok is True and by_id[B].ok is False
    assert "status=503" in by_id[B].message
    assert not conn.in_transaction

    fresh = connect(tmp_path / "fin.db")  # outra conexão: prova o COMMIT
    assert _count(fresh, "select count(*) from accounts where item_id=?", A) == 2
    assert _count(fresh, "select count(*) from transactions where item_id=?", A) > 0
    assert _count(fresh, "select count(*) from investments where item_id=?", A) > 0
    assert _count(fresh, "select count(*) from bills") == 1
    # nada parcial de B: a conta gravada antes da falha foi desfeita
    assert _count(fresh, "select count(*) from accounts where item_id=?", B) == 0
    assert _count(fresh, "select count(*) from transactions where item_id=?", B) == 0
    rows = {r["id"]: r for r in fresh.execute("select * from items")}
    assert rows[A]["health_level"] == "OK"
    assert rows[B]["health_level"] == "ERRO" and "status=503" in rows[B]["health_message"]
    assert rows[B]["connector_name"] == "Nubank" and rows[B]["checked_at"] == NOW
    runs = {r["item_id"]: r for r in fresh.execute("select * from sync_runs")}
    assert runs[A]["ok"] == 1 and runs[B]["ok"] == 0
    assert "status=503" in runs[B]["message"] and runs[B]["started_at"] == NOW
    assert runs[B]["finished_at"]


@pytest.mark.parametrize("fixture,patch", [
    ("item_expired.json", {}),
    ("item_revoked.json", {}),
    ("item.json", {"status": "WAITING_USER_INPUT"}),
    ("item.json", {"status": "LOGIN_ERROR"}),
    ("item.json", {"consentExpiresAt": "2026-11-01T12:00:00.000Z"}),
])
def test_expired_consent_skips_collection(conn, fake_client, fixture, patch):
    fake_client.item = {**load_fixture(fixture), **patch}
    item_id = fake_client.item["id"]

    [res] = run_sync(conn, fake_client, [item_id], TODAY, NOW)

    assert res.ok is False and res.item_id == item_id
    assert fake_client.transaction_calls == []
    assert _count(conn, "select count(*) from accounts") == 0
    assert _count(conn, "select count(*) from investments") == 0
    row = conn.execute("select * from items where id=?", (item_id,)).fetchone()
    assert row["health_level"] == "ERRO" and row["active"] == 1
    assert res.message.startswith(row["health_message"]) and "Coleta não executada" in res.message
    assert _count(conn, "select ok from sync_runs where item_id=?", item_id) == 0
    assert not conn.in_transaction


def test_other_erro_still_collects(conn, fake_client):
    fake_client.item = {**fake_client.item, "status": "OUTDATED"}
    [res] = run_sync(conn, fake_client, [A], TODAY, NOW)
    assert res.ok is True
    assert _count(conn, "select health_level = 'ERRO' from items where id=?", A) == 1
    assert _count(conn, "select count(*) from accounts") == 2
    assert fake_client.transaction_calls


def test_removed_item_becomes_inactive(conn):
    client = TwoItemClient()
    run_sync(conn, client, [A, B], TODAY, NOW)
    assert _count(conn, "select count(*) from items where active=1") == 2

    results = run_sync(conn, client, [A], TODAY, NOW)

    assert [r.item_id for r in results] == [A]
    active = dict(conn.execute("select id, active from items").fetchall())
    assert active == {A: 1, B: 0}
    assert _count(conn, "select count(*) from sync_runs where item_id=?", B) == 1


def test_bills_only_for_credit_accounts(conn):
    client = TwoItemClient()
    run_sync(conn, client, [A, B], TODAY, NOW)
    assert client.bills_calls == ["aaaaaaaa-0000-4000-8000-000000000002"]


def test_transactions_use_internal_and_pluggy_ids(conn):
    client = TwoItemClient()
    run_sync(conn, client, [B], TODAY, NOW)
    assert [c[0] for c in client.transaction_calls] == [B_ACC]
    row = conn.execute("select a.pluggy_account_id, t.item_id from transactions t"
                       " join accounts a on a.id = t.account_id").fetchone()
    assert tuple(row) == (B_ACC, B)


def test_get_item_failure_for_unknown_item_records_erro(conn):
    client = TwoItemClient()
    results = run_sync(conn, client, ["zzz", A], TODAY, NOW)
    assert [r.ok for r in results] == [False, True]
    assert "ITEM_NOT_FOUND" in results[0].message
    row = conn.execute("select * from items where id='zzz'").fetchone()
    assert row["health_level"] == "ERRO" and row["active"] == 1
    assert "ITEM_NOT_FOUND" in row["health_message"]


def test_get_item_failure_keeps_known_item_row(conn):
    client = TwoItemClient()
    run_sync(conn, client, [B], TODAY, NOW)
    del client.items[B]
    [res] = run_sync(conn, client, [B], TODAY, "2026-11-08T10:00:00+00:00")
    assert res.ok is False
    row = conn.execute("select * from items where id=?", (B,)).fetchone()
    assert row["connector_name"] == "Nubank" and row["health_level"] == "ERRO"
    assert row["checked_at"] == "2026-11-08T10:00:00+00:00"
    # dados da rodada anterior continuam lá
    assert _count(conn, "select count(*) from transactions where item_id=?", B) == 1


def test_unexpected_exception_message_is_generic(conn, fake_client):
    def boom(item_id):
        raise RuntimeError("detalhe-sensivel-xyz")
    fake_client.list_accounts = boom
    [res] = run_sync(conn, fake_client, [A], TODAY, NOW)
    assert res.ok is False
    assert "RuntimeError" in res.message and "detalhe-sensivel-xyz" not in res.message
    row = conn.execute("select health_level, health_message from items").fetchone()
    assert row[0] == "ERRO" and "detalhe-sensivel-xyz" not in row[1]
    assert _count(conn, "select count(*) from accounts") == 0


def test_reconcile_runs_for_every_account(conn, fake_client):
    run_sync(conn, fake_client, [A], TODAY, NOW)
    acc = conn.execute("select account_id from transactions where external_id=?",
                       ("tttttttt-0000-4000-8000-000000000001",)).fetchone()[0]
    conn.execute(
        "insert into transactions(account_id, source, external_id, date, description,"
        " amount_cents, status, imported_at) values (?, 'ofx', 'ofx-1', '2026-10-15',"
        " 'MERCADO', -21245, 'POSTED', ?)", (acc, NOW))
    conn.commit()

    run_sync(conn, fake_client, [A], TODAY, NOW)

    assert conn.execute("select duplicate_of from transactions where external_id='ofx-1'"
                        ).fetchone()[0] is not None


def test_commits_when_caller_already_in_transaction(conn, fake_client, tmp_path):
    conn.execute("BEGIN")
    run_sync(conn, fake_client, [A], TODAY, NOW)
    assert not conn.in_transaction
    assert _count(connect(tmp_path / "fin.db"), "select count(*) from accounts") == 2


def test_skipped_counts_in_item_message(conn, fake_client):
    card = fake_client.accounts[1]["id"]
    fake_client.transactions[card] = fake_client.transactions[card] + [
        {"id": "bad-1", "type": "DEBIT", "date": "2026-11-01T12:00:00.000Z"},
        {"id": "bad-2", "amount": 1, "type": "X", "date": "2026-11-01T12:00:00.000Z"},
    ]
    fake_client.investments = fake_client.investments + [{"id": "bad-inv", "name": "x"}]
    fake_client.investment_detail["bad-inv"] = {"id": "bad-inv", "name": "x"}
    [res] = run_sync(conn, fake_client, [A], TODAY, NOW)
    assert res.ok is True
    assert "(2 transações ignoradas, 1 investimento ignorado)" in res.message
    run = conn.execute("select message from sync_runs").fetchone()[0]
    assert "2 transações ignoradas" in run


def test_no_skips_no_suffix(conn, fake_client):
    [res] = run_sync(conn, fake_client, [A], TODAY, NOW)
    assert "ignorad" not in res.message


def test_malformed_item_falls_back_to_the_minimal_error_record(conn):
    from fin.sync import _record_error
    msg = _record_error(conn, "it-x", {"connector": {"name": "Banco X"}}, "falhou", "2026-12-17T10:00:00Z")
    assert "falhou" in msg


def test_failure_after_the_items_rolls_everything_back(conn, fake_client, monkeypatch):
    import fin.sync as sync_mod

    def boom(conn, account_id):
        raise RuntimeError("bug")
    monkeypatch.setattr(sync_mod, "reconcile", boom)
    with pytest.raises(RuntimeError):
        run_sync(conn, fake_client, [fake_client.item["id"]], date(2026, 11, 7), "2026-11-07T12:00:00Z")
    assert not conn.in_transaction
    assert _count(conn, "SELECT count(*) FROM sync_runs") == 0
