"""Ponta a ponta: run_sync sobre as fixtures e renovação do consentimento (novo itemId)."""
from datetime import date

from conftest import FakeClient
from fin.queries import balances, investments_summary, renewal_warnings, spending
from fin.sync import run_sync

TODAY = date(2026, 11, 7)
OLD = "11111111-1111-4111-8111-111111111111"
NEW = "33333333-3333-4333-8333-333333333333"


def _snapshot(conn):
    return {
        "gastos_10": spending(conn, "2026-10"),
        "gastos_11": spending(conn, "2026-11"),
        "investimentos": investments_summary(conn),
        "saldo": balances(conn),
        "contas": conn.execute("select count(*) from accounts").fetchone()[0],
        "investimentos_linhas": conn.execute("select count(*) from investments").fetchone()[0],
        "movimentacoes": conn.execute(
            "select count(*) from investment_transactions").fetchone()[0],
        "transacoes_visiveis": conn.execute(
            "select count(*) from v_transactions").fetchone()[0],
    }


def _renewed(client: FakeClient) -> FakeClient:
    """Mesmos dados com ids novos de item, contas, transações, investimentos e movimentações."""
    new = FakeClient()
    new.item = {**client.item, "id": NEW}
    acc_map = {a["id"]: "n-" + a["id"] for a in client.accounts}
    new.accounts = [{**a, "id": acc_map[a["id"]], "itemId": NEW} for a in client.accounts]
    new.transactions = {
        acc_map[acc]: [{**t, "id": "n-" + t["id"], "accountId": acc_map[acc]} for t in txs]
        for acc, txs in client.transactions.items()}
    inv_map = {i["id"]: "n-" + i["id"] for i in client.investments}
    new.investments = [{**i, "id": inv_map[i["id"]], "itemId": NEW} for i in client.investments]
    new.investment_detail = {
        inv_map[k]: {**d, "id": inv_map[k], "itemId": NEW}
        for k, d in client.investment_detail.items()}
    new.investment_transactions = {
        inv_map[k]: [{**t, "id": "n-" + t["id"]} for t in txs]
        for k, txs in client.investment_transactions.items()}
    return new


def test_sync_then_renewal_keeps_totals(conn):
    client = FakeClient()
    [res] = run_sync(conn, client, [OLD], TODAY, "2026-11-07T10:00:00+00:00")
    assert res.ok, res.message
    before = _snapshot(conn)
    # sanidade do snapshot: fixtures realmente chegaram às consultas
    assert {r["category"] for r in before["gastos_10"]} == {"Supermarkets", "Shopping",
                                                            "Eating out"}
    assert before["gastos_11"] == [{"category": "Sem categoria", "total_cents": 1850}]
    assert len(before["investimentos"]["assets"]) == 2 and before["contas"] == 2
    assert before["movimentacoes"] == 2

    [res] = run_sync(conn, _renewed(client), [NEW], TODAY, "2026-11-08T10:00:00+00:00")
    assert res.ok, res.message

    after = _snapshot(conn)
    assert after == before
    assert renewal_warnings(conn, TODAY) == []
    assert {r[0] for r in conn.execute("select item_id from accounts")} == {NEW}
    assert {r[0] for r in conn.execute("select item_id from investments")} == {NEW}
