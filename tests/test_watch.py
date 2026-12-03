import sqlite3
from datetime import date, datetime, timezone

import pytest

from fin.organizer import watch
from tests.factories import add_account, add_item, add_tx

NOW = datetime(2026, 12, 2, 15, 0, tzinfo=timezone.utc)


def test_period_bounds_month_and_week():
    assert watch.period_bounds(date(2026, 12, 2), "month") == (
        date(2026, 12, 1), date(2026, 12, 31), "2026-12")
    # 02/12/2026 é quarta: a semana vai de segunda 30/11 a domingo 06/12
    assert watch.period_bounds(date(2026, 12, 2), "week") == (
        date(2026, 11, 30), date(2026, 12, 6), "2026-W49")
    assert watch.period_bounds(date(2026, 2, 10), "month")[1] == date(2026, 2, 28)


def test_add_list_remove_and_unique(conn):
    rid = watch.add_rule(conn, "category", "Food delivery", 30000, "month", NOW)
    assert watch.list_rules(conn) == [watch.WatchRule(rid, "category", "Food delivery", 30000, "month")]
    with pytest.raises(sqlite3.IntegrityError):
        watch.add_rule(conn, "category", "Food delivery", 99, "month", NOW)
    watch.add_rule(conn, "category", "Food delivery", 9000, "week", NOW)  # outro período: ok
    assert watch.remove_rule(conn, rid) is True and watch.remove_rule(conn, rid) is False
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("insert into watch_rules(kind, target, limit_cents, period, created_at)"
                     " values ('x','a',1,'month','t')")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("insert into watch_rules(kind, target, limit_cents, period, created_at)"
                     " values ('category','a',0,'month','t')")


def test_spent_category_month_vs_week(conn):
    add_item(conn)
    acc = add_account(conn)
    add_tx(conn, acc, "2026-12-01", "RAPPI", -10000, category="Food delivery")  # terça: mês e semana
    add_tx(conn, acc, "2026-11-29", "IFOOD", -3000, category="Food delivery")  # domingo anterior: nenhum
    add_tx(conn, acc, "2026-12-02", "IFOOD", -5000, category="Food delivery")
    add_tx(conn, acc, "2026-11-30", "IFOOD", -7000, category="Food delivery")  # segunda: só a semana
    add_tx(conn, acc, "2026-12-02", "OUTRO", -9999, category="Shopping")
    add_tx(conn, acc, "2026-12-02", "ENTRADA", 4000, category="Food delivery")  # entrada não abate
    today = date(2026, 12, 2)
    month = watch.WatchRule(1, "category", "food delivery", 1, "month")
    week = watch.WatchRule(2, "category", "Food delivery", 1, "week")
    assert watch.spent_cents(conn, month, today) == 15000
    assert watch.spent_cents(conn, week, today) == 22000


def test_spent_merchant_and_excluded_category(conn):
    add_item(conn)
    acc = add_account(conn)
    add_tx(conn, acc, "2026-12-02", "IFOOD *PEDIDO", -4000, category="Food delivery")
    add_tx(conn, acc, "2026-12-03", "iFood pedido 2", -1000, category="Shopping")
    add_tx(conn, acc, "2026-12-03", "PAGAMENTO IFOOD FATURA", -9000, category="Credit card payment")
    r = watch.WatchRule(1, "merchant", "ifood", 1, "month")
    assert watch.spent_cents(conn, r, date(2026, 12, 3)) == 5000


def test_credit_card_refund_reduces_but_never_negative(conn):
    add_item(conn)
    card = add_account(conn, type="CREDIT", subtype="CREDIT_CARD")
    add_tx(conn, card, "2026-12-02", "LOJA", -3000, category="Shopping")
    add_tx(conn, card, "2026-12-03", "ESTORNO", 5000, category="Shopping")
    r = watch.WatchRule(1, "category", "Shopping", 1, "month")
    assert watch.spent_cents(conn, r, date(2026, 12, 3)) == 0


def test_label_and_period_text():
    assert watch.label(watch.WatchRule(1, "merchant", "ifood", 1, "week")) == "gastos com 'ifood'"
    assert watch.period_text("week") == "na semana" and watch.period_text("month") == "no mês"
