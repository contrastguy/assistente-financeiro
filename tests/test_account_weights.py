"""Conta/cartão "não meu" (peso 0) ou "compartilhado" (peso 1..99) nos gastos, orçamento e Vigia."""
from datetime import date

from fin import queries
from fin.organizer import budget, watch
from fin.vigia import rules
from fin.vigia.config import VigiaConfig
from tests.factories import add_account, add_bill, add_history, add_item, add_tx

TODAY = date(2026, 12, 2)
CFG = VigiaConfig()


def weigh(conn, account_id, pct):
    conn.execute("insert or replace into account_weights values (?, ?, 'x')", (account_id, pct))


def _two_cards(conn):
    add_item(conn)
    mine = add_account(conn, name="Meu cartão", type="CREDIT", subtype="CREDIT_CARD")
    other = add_account(conn, name="Cartão da mãe", type="CREDIT", subtype="CREDIT_CARD")
    return mine, other


def test_spending_ignores_not_mine_and_halves_shared(conn):
    mine, other = _two_cards(conn)
    add_tx(conn, mine, "2026-11-05", "A", -10000, category="Mercado")
    add_tx(conn, other, "2026-11-05", "B", -30000, category="Mercado")
    add_tx(conn, other, "2026-11-06", "C", -8000, category="Viagem")
    assert {r["category"]: r["total_cents"] for r in queries.spending(conn, "2026-11")} == {
        "Mercado": 40000, "Viagem": 8000}
    weigh(conn, other, 50)
    assert {r["category"]: r["total_cents"] for r in queries.spending(conn, "2026-11")} == {
        "Mercado": 25000, "Viagem": 4000}
    weigh(conn, other, 0)
    assert {r["category"]: r["total_cents"] for r in queries.spending(conn, "2026-11")} == {
        "Mercado": 10000}  # categoria que só tinha gasto "não meu" some


def test_shared_card_refund_is_weighted_too(conn):
    _, other = _two_cards(conn)
    add_tx(conn, other, "2026-11-05", "A", -10000, category="Shopping")
    add_tx(conn, other, "2026-11-06", "ESTORNO", 4000, category="Shopping")
    weigh(conn, other, 50)
    assert queries.spending(conn, "2026-11")[0]["total_cents"] == 3000


def test_auto_budget_and_status_follow_weights(conn):
    mine, other = _two_cards(conn)
    months = ["2026-05", "2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11"]
    add_history(conn, mine, {m: {"Mercado": 40000} for m in months})
    add_history(conn, other, {m: {"Mercado": 60000} for m in months})
    assert budget.auto_budget(conn, TODAY) == {"Mercado": 100000}
    weigh(conn, other, 0)
    assert budget.auto_budget(conn, TODAY) == {"Mercado": 40000}
    weigh(conn, other, 50)
    assert budget.auto_budget(conn, TODAY) == {"Mercado": 70000}


def test_watch_spent_follows_weights(conn):
    mine, other = _two_cards(conn)
    add_tx(conn, mine, "2026-12-01", "IFOOD", -10000, category="Food delivery")
    add_tx(conn, other, "2026-12-01", "IFOOD", -20000, category="Food delivery")
    rule = watch.WatchRule(1, "category", "Food delivery", 1, "month")
    assert watch.spent_cents(conn, rule, TODAY) == 30000
    weigh(conn, other, 0)
    assert watch.spent_cents(conn, rule, TODAY) == 10000


def test_bills_of_not_mine_account_are_hidden_everywhere(conn):
    mine, other = _two_cards(conn)
    add_bill(conn, mine, "2026-12-04", 50000)
    add_bill(conn, other, "2026-12-04", 90000)
    assert len(queries.upcoming_bills(conn, TODAY)) == 2
    assert len(rules.rule_bill_due(conn, TODAY, CFG, None)) == 2
    weigh(conn, other, 0)
    assert [b["total_cents"] for b in queries.upcoming_bills(conn, TODAY)] == [50000]
    assert [c.text.count("500,00") for c in rules.rule_bill_due(conn, TODAY, CFG, None)] == [1]
    weigh(conn, other, 50)  # compartilhado: a fatura inteira continua aparecendo
    assert len(queries.upcoming_bills(conn, TODAY)) == 2


def test_vigia_ignores_not_mine_transactions_but_not_shared(conn):
    mine, other = _two_cards(conn)
    for acc in (mine, other):
        add_tx(conn, acc, "2026-11-02", "LOJA REPETIDA", -5000, category="Shopping")
        add_tx(conn, acc, "2026-11-03", "LOJA REPETIDA", -5000, category="Shopping")
    assert len(rules.rule_duplicate(conn, TODAY, CFG, None)) == 2
    weigh(conn, other, 50)
    assert len(rules.rule_duplicate(conn, TODAY, CFG, None)) == 2
    weigh(conn, other, 0)
    assert len(rules.rule_duplicate(conn, TODAY, CFG, None)) == 1


def test_account_labels_disambiguate_duplicate_names(conn):
    add_item(conn)
    a = add_account(conn, name="Banco X", subtype="CHECKING_ACCOUNT")
    b = add_account(conn, name="Banco X", subtype="SAVINGS_ACCOUNT")
    c = add_account(conn, name="Cartão Y", type="CREDIT", subtype="CREDIT_CARD")
    assert queries.account_labels(conn) == {a: "Banco X (conta corrente)",
                                            b: "Banco X (poupança)", c: "Cartão Y"}
    d = add_account(conn, name="Banco X", subtype="CHECKING_ACCOUNT")
    labels = queries.account_labels(conn)
    assert labels[a] == f"Banco X (conta corrente) #{a}" and labels[d].endswith(f"#{d}")
    assert labels[b] == "Banco X (poupança)"


def test_weight_tags():
    assert queries.weight_tag(None) == "" and queries.weight_tag(100) == ""
    assert "não é meu" in queries.weight_tag(0)
    assert queries.weight_tag(40) == " [compartilhado: 40% é meu]"


# --- o que a IA e o /saldo mostram ---

def test_snapshot_and_transactions_show_labels_and_weight_tags(conn):
    from fin.chat import context as cx
    add_item(conn)
    a = add_account(conn, name="Banco X", subtype="CHECKING_ACCOUNT")
    b = add_account(conn, name="Banco X", subtype="SAVINGS_ACCOUNT")
    c = add_account(conn, name="Cartão da mãe", type="CREDIT", subtype="CREDIT_CARD")
    weigh(conn, c, 0)
    weigh(conn, b, 40)
    add_tx(conn, c, "2026-11-30", "LOJA DA MAE", -7000, category="Shopping")
    add_tx(conn, a, "2026-11-30", "MERCADO", -3000, category="Mercado")
    s = cx.build_snapshot(conn, TODAY)
    assert "- Banco X (conta corrente):" in s and "- Banco X (poupança) [compartilhado: 40% é meu]:" in s
    assert "- Cartão da mãe [não é meu: fora dos gastos]:" in s
    assert "| Cartão da mãe [não é meu: fora dos gastos] | -R$ 70,00 |" in s  # a IA ainda pode ver
    assert "Shopping" not in s.split("GASTO POR CATEGORIA")[1].split("ORÇAMENTO")[0]  # mas não conta
    rows = cx.query_transactions(conn, cx.parse_query({"account": "banco x (conta"}))
    assert [r["description"] for r in rows] == ["MERCADO"]
    assert cx.query_transactions(conn, cx.parse_query({"account": "inexistente"})) == []
    assert "account_id" in rows[0] and "set_account_share" in cx.RESPONSE_SCHEMA[
        "properties"]["proposal"]["description"]
