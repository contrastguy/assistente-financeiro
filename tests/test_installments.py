from datetime import date

import pytest

from fin.calc import installments as inst
from tests.factories import add_account, add_item, add_tx

TODAY = date(2026, 12, 2)


@pytest.fixture
def db(conn):
    add_item(conn)
    card = add_account(conn, name="Cartão", type="CREDIT", subtype="CREDIT_CARD")
    return conn, card


def parc(conn, card, day, desc, cents, n, total):
    return add_tx(conn, card, day, desc, -cents, total_installments=total, installment_number=n)


def test_latest_installment_wins_and_remaining_computed(db):
    conn, card = db
    parc(conn, card, "2026-10-10", "LOJA X Parcela 3/10", 15_920, 3, 10)
    parc(conn, card, "2026-11-10", "LOJA X Parcela 4/10", 15_920, 4, 10)
    items = inst.active(conn, TODAY)
    assert len(items) == 1
    i = items[0]
    assert (i.number, i.total, i.remaining, i.amount_cents, i.remaining_cents) == (4, 10, 6, 15_920, 95_520)
    assert i.due_months()[0] == (2026, 12) and i.due_months()[-1] == (2027, 5)


def test_finished_stale_not_mine_and_single_payment_are_ignored(db):
    conn, card = db
    parc(conn, card, "2026-11-10", "ACABOU", 1000, 10, 10)           # última parcela
    parc(conn, card, "2026-08-10", "VELHA", 1000, 2, 10)             # série sem parcela nova há meses
    parc(conn, card, "2026-11-10", "A VISTA", 1000, 1, 1)
    other = add_account(conn, name="Cartão da mãe", type="CREDIT", subtype="CREDIT_CARD")
    conn.execute("INSERT INTO account_weights VALUES (?, 0, 'x')", (other,))
    parc(conn, other, "2026-11-10", "DELA", 5000, 2, 6)
    assert inst.active(conn, TODAY) == []


def test_shared_account_counts_user_part_and_distinct_purchases_stay_apart(db):
    conn, card = db
    conn.execute("INSERT INTO account_weights VALUES (?, 50, 'x')", (card,))
    parc(conn, card, "2026-11-10", "LOJA A 2/4", 10_000, 2, 4)
    parc(conn, card, "2026-11-11", "LOJA B 1/3", 10_000, 1, 3)
    items = inst.active(conn, TODAY)
    assert sorted((i.amount_cents, i.remaining) for i in items) == [(5000, 2), (5000, 2)]


def test_calendar_sums_overlapping_series_by_month(db):
    conn, card = db
    parc(conn, card, "2026-11-10", "A 4/6", 10_000, 4, 6)   # faltam 2: dez e jan
    parc(conn, card, "2026-11-20", "B 1/3", 5_000, 1, 3)    # faltam 2: dez e jan
    parc(conn, card, "2026-11-25", "C 2/4", 1_000, 2, 4)    # faltam 2: dez e jan
    cal = dict(inst.calendar(inst.active(conn, TODAY), TODAY))
    assert cal["12/2026"] == 16_000 and cal["01/2027"] == 16_000 and cal["02/2027"] == 0


def test_render_text(db):
    conn, card = db
    parc(conn, card, "2026-11-10", "LOJA X Parcela 4/10", 15_920, 4, 10)
    text = inst.render(inst.active(conn, TODAY), TODAY)
    assert "1 compra, R$ 159,20 por mês; faltam R$ 955,20" in text
    assert "parcela 4/10" in text and "termina em 05/2027" in text and "12/2026 R$ 159,20" in text
    assert inst.render([], TODAY) == "Nenhuma compra parcelada em andamento."
