from datetime import date, datetime, timezone

import pytest

from fin.organizer import goals as g
from tests.factories import add_account, add_bill, add_item, add_tx

TODAY = date(2026, 12, 2)
NOW = datetime(2026, 12, 2, 15, 0, tzinfo=timezone.utc)


def acct(conn, name, balance, subtype="CHECKING_ACCOUNT", type_="BANK"):
    a = add_account(conn, name=name, type=type_, subtype=subtype)
    conn.execute("UPDATE accounts SET balance_cents = ? WHERE id = ?", (balance, a))
    return a


@pytest.fixture
def db(conn):
    add_item(conn)
    return conn


def test_upsert_find_update_remove(db):
    a = acct(db, "Corrente", 100_000)
    gid = g.upsert(db, "Viagem", 500_000, "2027-06", 30_000, 1, [a], NOW)
    assert g.find(db, "viagem").id == gid
    g.upsert(db, "VIAGEM", 600_000, None, None, 2, [a], NOW)  # mesmo nome: atualiza
    goals = g.list_goals(db)
    assert len(goals) == 1 and goals[0].target_cents == 600_000 and goals[0].deadline is None
    assert goals[0].account_ids == (a,)
    assert g.remove(db, gid) and g.list_goals(db) == []
    assert db.execute("SELECT count(*) FROM goal_accounts").fetchone()[0] == 0


def test_progress_fills_by_priority_and_shares_accounts(db):
    a = acct(db, "Corrente", 300_000)
    b = acct(db, "Poupança", 200_000, subtype="SAVINGS_ACCOUNT")
    g.upsert(db, "Reserva", 400_000, None, None, 1, [a, b], NOW)
    g.upsert(db, "Viagem", 250_000, None, None, 2, [b], NOW)
    p = g.progress(db, TODAY)
    ids = {x.name: x.id for x in g.list_goals(db)}
    assert p[ids["Reserva"]].saved_cents == 400_000 and p[ids["Reserva"]].pct == 100
    # a Reserva tomou toda a corrente (300k) e 100k da poupança; sobram 100k da poupança
    assert p[ids["Viagem"]].saved_cents == 100_000 and p[ids["Viagem"]].pct == 40


def test_available_discounts_open_bills_pro_rata_from_checking_only(db):
    a = acct(db, "Corrente A", 300_000)
    b = acct(db, "Corrente B", 100_000)
    s = acct(db, "Poup", 500_000, subtype="SAVINGS_ACCOUNT")
    card = acct(db, "Cartão", 0, subtype="CREDIT_CARD", type_="CREDIT")
    add_bill(db, card, "2026-12-10", 80_000)
    av = g.available_balances(db, TODAY)
    assert av == {a: 240_000, b: 80_000, s: 500_000}  # 80k tirados 3:1 das correntes


def test_bills_larger_than_checking_leave_zero_not_negative(db):
    a = acct(db, "Corrente", 10_000)
    card = acct(db, "Cartão", 0, subtype="CREDIT_CARD", type_="CREDIT")
    add_bill(db, card, "2026-12-10", 80_000)
    assert g.available_balances(db, TODAY)[a] == 0


def test_not_mine_account_excluded_and_shared_counts_its_part(db):
    a = acct(db, "Dela", 100_000)
    b = acct(db, "Dividida", 100_000)
    c = acct(db, "Minha", 100_000)
    db.execute("INSERT INTO account_weights VALUES (?, 0, 'x')", (a,))
    db.execute("INSERT INTO account_weights VALUES (?, 50, 'x')", (b,))
    assert set(g.eligible_accounts(db)) == {b, c}
    assert g.available_balances(db, TODAY) == {b: 50_000, c: 100_000}


def test_observed_yield_from_credit_descriptions_over_three_full_months(db):
    s = acct(db, "Poup", 1_000_000, subtype="SAVINGS_ACCOUNT")
    for d, v in [("2026-09-15", 3000), ("2026-10-15", 3000), ("2026-11-15", 3000)]:
        add_tx(db, s, d, "RENDIMENTOS - POUP FACIL", v)
    add_tx(db, s, "2026-11-20", "PIX recebido", 500_000)       # não é rendimento
    add_tx(db, s, "2026-08-31", "RENDIMENTOS - POUP FACIL", 99_000)  # fora da janela
    add_tx(db, s, "2026-12-01", "RENDIMENTOS - POUP FACIL", 99_000)  # mês corrente: fora
    y = g.observed_yield(db, (s,), TODAY)
    assert y.monthly_cents == 3000 and y.balance_cents == 1_000_000
    assert y.annual_pct == pytest.approx(((1 + 3000 / 1_000_000) ** 12 - 1) * 100)


def test_observed_yield_zero_without_credits(db):
    a = acct(db, "Corrente", 100_000)
    assert g.observed_yield(db, (a,), TODAY).annual_pct == 0.0
    assert g.observed_yield(db, (), TODAY).monthly_cents == 0


def test_deadline_months():
    assert g.deadline_months("2027-06", TODAY) == 6
    assert g.deadline_months("2026-12", TODAY) == 0
    assert g.deadline_months("2027-12", TODAY) == 12
    assert g.deadline_months("2026-01", TODAY) == 0
