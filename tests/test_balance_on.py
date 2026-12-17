"""E9.0 T2: saldo diário (account_snapshots) e saldo numa data."""
from datetime import date

from factories import add_account, add_item, add_tx

from fin.queries import BalanceOn, balance_on, balances_on, investments_on
from fin.sync_accounts import save_account_snapshot

TS = "2027-01-02T15:00:00+00:00"


def _snap(conn, account_id, day, cents, source="pluggy"):
    save_account_snapshot(conn, account_id, day, cents, TS, source)


def _snaps(conn):
    return [tuple(r) for r in conn.execute(
        "SELECT account_id, date, balance_cents, source FROM account_snapshots"
        " ORDER BY account_id, date")]


def test_same_day_snapshot_is_foto(conn):
    add_item(conn)
    acc = add_account(conn)
    _snap(conn, acc, "2026-12-31", 12345)
    assert balance_on(conn, acc, date(2026, 12, 31)) == BalanceOn(12345, "foto", "2026-12-31", "pluggy")


def test_e2_reconstructs_from_next_snapshot(conn):
    """E2: foto só em 02/01; transações em 01 e 02/01 -> saldo de 31/12 = foto - transações."""
    add_item(conn)
    acc = add_account(conn)
    _snap(conn, acc, "2027-01-02", 100000)
    add_tx(conn, acc, "2026-12-31", "antes da data, não conta", -777)
    market = add_tx(conn, acc, "2027-01-01", "mercado", -3000)
    add_tx(conn, acc, "2027-01-02", "salario", 5000)
    add_tx(conn, acc, "2027-01-03", "depois da foto, não conta", -999)
    add_tx(conn, acc, "2027-01-01", "pendente, não conta", -111, status="PENDING")
    dup = add_tx(conn, acc, "2027-01-01", "duplicata, não conta", -3000)
    conn.execute("UPDATE transactions SET duplicate_of = ? WHERE id = ?", (market, dup))
    got = balance_on(conn, acc, "2026-12-31")
    assert got == BalanceOn(100000 - 2000, "reconstruido", "2027-01-02", "pluggy")


def test_reconstruction_uses_nearest_next_snapshot(conn):
    add_item(conn)
    acc = add_account(conn, subtype="SAVINGS_ACCOUNT")
    _snap(conn, acc, "2027-01-05", 1)
    _snap(conn, acc, "2027-01-02", 50000)
    add_tx(conn, acc, "2027-01-02", "rendimento", 100)
    assert balance_on(conn, acc, "2026-12-31") == BalanceOn(49900, "reconstruido", "2027-01-02", "pluggy")


def test_falls_back_to_previous_snapshot(conn):
    add_item(conn)
    acc = add_account(conn)
    _snap(conn, acc, "2026-12-20", 4200, source="ofx")
    assert balance_on(conn, acc, "2026-12-31") == BalanceOn(4200, "anterior", "2026-12-20", "ofx")


def test_card_is_never_reconstructed(conn):
    add_item(conn)
    card = add_account(conn, "Cartão", type="CREDIT", subtype="CREDIT_CARD")
    _snap(conn, card, "2027-01-02", 9000)
    add_tx(conn, card, "2027-01-01", "compra", -500)
    assert balance_on(conn, card, "2026-12-31") is None
    _snap(conn, card, "2026-12-15", 7000)
    assert balance_on(conn, card, "2026-12-31") == BalanceOn(7000, "anterior", "2026-12-15", "pluggy")


def test_no_snapshot_is_none(conn):
    add_item(conn)
    acc = add_account(conn)
    assert balance_on(conn, acc, "2026-12-31") is None


def test_ofx_never_overwrites_pluggy_but_pluggy_overwrites_ofx(conn):
    add_item(conn)
    a, b = add_account(conn, "A"), add_account(conn, "B", tail="9999")
    _snap(conn, a, "2026-12-31", 100)
    _snap(conn, a, "2026-12-31", 999, source="ofx")
    _snap(conn, b, "2026-12-31", 999, source="ofx")
    _snap(conn, b, "2026-12-31", 200)
    _snap(conn, a, "2026-12-31", 150)  # nova coleta no mesmo dia: a última vale
    assert _snaps(conn) == [(a, "2026-12-31", 150, "pluggy"), (b, "2026-12-31", 200, "pluggy")]


def test_balances_on_includes_hidden_account_with_snapshot(conn):
    add_item(conn, "velho", active=0)
    add_item(conn, "it1")
    old = add_account(conn, "Conta antiga", item_id="velho")
    cur = add_account(conn, "Conta atual", tail="5678")
    hidden_no_snap = add_account(conn, "Sem foto", tail="0000", item_id="velho")
    _snap(conn, old, "2026-12-31", 300)
    rows = {r["id"]: r for r in balances_on(conn, date(2026, 12, 31))}
    assert set(rows) == {old, cur}
    assert hidden_no_snap not in rows
    assert rows[old]["balance_cents"] == 300 and rows[old]["source"] == "foto"
    assert rows[cur]["balance_cents"] is None and rows[cur]["source"] is None


def _inv(conn, key, name, item="it1"):
    cur = conn.execute(
        "INSERT INTO investments(inv_key, pluggy_investment_id, item_id, type, name,"
        " balance_cents, updated_at) VALUES (?, ?, ?, 'FIXED_INCOME', ?, 0, ?)",
        (key, key, item, name, TS))
    return cur.lastrowid


def _inv_snap(conn, inv, day, cents):
    conn.execute("INSERT INTO investment_snapshots(investment_id, date, balance_cents)"
                 " VALUES (?, ?, ?)", (inv, day, cents))


def test_investments_on_latest_snapshot_and_redeemed_drop_out(conn):
    add_item(conn)
    cdb, lci = _inv(conn, "k1", "CDB"), _inv(conn, "k2", "LCI")
    _inv_snap(conn, cdb, "2026-12-20", 1000)
    _inv_snap(conn, lci, "2026-12-20", 2000)
    _inv_snap(conn, cdb, "2026-12-30", 1100)   # LCI resgatada entre 20 e 30/12
    _inv_snap(conn, cdb, "2027-01-02", 1200)   # depois da data: ignorada
    got = investments_on(conn, date(2026, 12, 31))
    assert [(r["name"], r["balance_cents"], r["as_of"], r["source"]) for r in got] == [
        ("CDB", 1100, "2026-12-30", "anterior")]
    got = investments_on(conn, date(2026, 12, 20))
    assert [(r["name"], r["balance_cents"], r["source"]) for r in got] == [
        ("CDB", 1000, "foto"), ("LCI", 2000, "foto")]
    assert investments_on(conn, date(2026, 12, 1)) == []
