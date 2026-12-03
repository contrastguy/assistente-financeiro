from datetime import date

import pytest

from fin.calc import emergency as em
from tests.factories import add_account, add_bill, add_history, add_item

TODAY = date(2026, 12, 2)
MONTHS = ["2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11"]


@pytest.fixture
def db(conn):
    add_item(conn)
    chk = add_account(conn, name="Corrente")
    sav = add_account(conn, name="Poupança", subtype="SAVINGS_ACCOUNT")
    card = add_account(conn, name="Cartão", type="CREDIT", subtype="CREDIT_CARD")
    add_history(conn, chk, {m: {"Mercado": 300_000, "Lazer": 100_000} for m in MONTHS})
    conn.execute("UPDATE accounts SET balance_cents = 600_000 WHERE id = ?", (chk,))
    conn.execute("UPDATE accounts SET balance_cents = 1_400_000 WHERE id = ?", (sav,))
    return conn, card


def test_cost_liquidity_and_months(db):
    conn, card = db
    e = em.compute(conn, TODAY)
    assert e.cost_cents == 400_000 and e.months_used == 6
    assert e.liquid_cents == 2_000_000 and e.covered_months == pytest.approx(5.0)
    assert e.gap_cents == 400_000  # 6 meses = 2,4 milhões


def test_open_bills_reduce_liquidity_and_target_is_a_parameter(db):
    conn, card = db
    add_bill(conn, card, "2026-12-10", 300_000)
    e = em.compute(conn, TODAY, target_months=3)
    assert e.liquid_cents == 1_700_000 and e.gap_cents == 0
    assert "passa dos 3 meses de referência" in em.render(e)


def test_text_has_premises_and_never_recommends(db):
    conn, _ = db
    text = em.render(em.compute(conn, TODAY))
    assert "cobre 5,0 meses" in text and "R$ 4.000,00 por mês" in text
    assert "Premissas" in text and "não recomendação" in text and "faltam R$ 4.000,00" in text


def test_without_history_says_so(conn):
    assert em.compute(conn, TODAY) is None
    assert "3 meses de histórico" in em.render(None)


def test_money_keeps_its_thousands_separator(db):
    conn, _ = db
    text = em.render(em.compute(conn, TODAY))
    assert "R$ 20.000,00" in text and "20,000" not in text
