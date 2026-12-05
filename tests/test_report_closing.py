"""E4: números do fechamento mensal (feitos pelo código)."""
import json
from datetime import date

import pytest

from fin.organizer import goals as G
from fin.report import closing as cl
from tests.factories import add_account, add_bill, add_history, add_item, add_tx

TODAY = date(2026, 12, 4)


@pytest.fixture
def db(conn):
    add_item(conn)
    return conn


@pytest.fixture
def bank(db):
    return add_account(db, name="Corrente", type="BANK", subtype="CHECKING_ACCOUNT")


@pytest.fixture
def card(db):
    return add_account(db, name="Cartão X", type="CREDIT", subtype="CREDIT_CARD")


def test_month_helpers():
    assert cl.prev_month("2026-01") == "2025-12" and cl.prev_month("2026-11") == "2026-10"
    assert cl.last_day("2026-02") == date(2026, 2, 28) and cl.last_day("2026-12") == date(2026, 12, 31)
    assert cl.month_label("2026-03") == "março/2026"


def test_income_counts_only_real_credits_in_bank_accounts(db, bank, card):
    add_tx(db, bank, "2026-11-05", "SALARIO", 500_000, category="Salary")
    add_tx(db, bank, "2026-11-06", "PIX recebido", 20_000, category="Transfer - PIX")
    add_tx(db, bank, "2026-11-07", "TED mesma titularidade", 90_000, category="Same person transfer - TED")
    add_tx(db, bank, "2026-11-08", "Aplicação", 70_000, category="Fixed income")
    add_tx(db, bank, "2026-11-09", "Despesa", -30_000, category="Shopping")
    add_tx(db, card, "2026-11-10", "Pagamento da fatura", 400_000, category="Credit card payment")
    add_tx(db, card, "2026-11-11", "Estorno", 5_000, category="Shopping")
    add_tx(db, bank, "2026-12-01", "Outro mês", 1_000, category="Salary")
    assert cl.income_cents(db, "2026-11") == 520_000


def test_income_respects_account_weights(db, bank):
    add_tx(db, bank, "2026-11-05", "SALARIO", 100_000, category="Salary")
    db.execute("INSERT INTO account_weights VALUES (?, 50, 'x')", (bank,))
    assert cl.income_cents(db, "2026-11") == 50_000
    db.execute("UPDATE account_weights SET weight_pct = 0")
    assert cl.income_cents(db, "2026-11") == 0


def test_flow_and_series(db, bank):
    add_tx(db, bank, "2026-10-05", "SALARIO", 300_000, category="Salary")
    add_tx(db, bank, "2026-10-06", "Mercado", -100_000, category="Groceries")
    add_tx(db, bank, "2026-11-05", "SALARIO", 400_000, category="Salary")
    add_tx(db, bank, "2026-11-06", "Mercado", -150_000, category="Groceries")
    c = cl.compute(db, "2026-11", TODAY)
    f = c["flow"]
    assert (f["income_cents"], f["spent_cents"], f["net_cents"]) == (400_000, 150_000, 250_000)
    assert (f["prev_income_cents"], f["prev_spent_cents"], f["spent_delta_pct"]) == (300_000, 100_000, 50)
    assert [s["month"] for s in f["series"]] == ["2026-06", "2026-07", "2026-08", "2026-09",
                                                  "2026-10", "2026-11"]
    assert f["series"][-1]["spent_cents"] == 150_000 and f["series"][0]["spent_cents"] == 0
    assert c["partial"] is False and c["through"] == "2026-11-30"
    json.dumps(c)  # tudo JSON-seguro


def test_no_previous_month_has_no_percentage(db, bank):
    add_tx(db, bank, "2026-11-06", "Mercado", -150_000, category="Groceries")
    c = cl.compute(db, "2026-11", TODAY)
    assert c["flow"]["spent_delta_pct"] is None
    assert c["categories"]["top"][0]["delta_pct"] is None


def test_categories_top_others_and_movers(db, bank):
    add_history(db, bank, {"2026-10": {"Eating out": 10_000, "Shopping": 50_000}})
    cats = {f"Cat{i}": 1_000 * (i + 1) for i in range(10)}
    add_history(db, bank, {"2026-11": {"Eating out": 40_000, "Shopping": 52_000, **cats}})
    out = cl.compute(db, "2026-11", TODAY)["categories"]
    assert out["top"][0] == {"category": "Shopping", "cents": 52_000, "prev_cents": 50_000,
                             "delta_pct": 4, "share_pct": out["top"][0]["share_pct"]}
    assert len(out["top"]) == cl.TOP_CATEGORIES and out["others_count"] == 4
    assert out["others_cents"] == 1_000 + 2_000 + 3_000 + 4_000
    # Eating out subiu R$ 300 (+300%): destaque; categoria nova acima de R$ 50 também (delta None);
    # Shopping +4% não
    assert [m["category"] for m in out["movers"]] == ["Eating out", "Cat9", "Cat8"]
    assert out["movers"][1]["delta_pct"] is None


def test_budget_uses_the_six_months_before_the_closed_month(db, bank):
    add_history(db, bank, {f"2026-{m:02d}": {"Eating out": 100_000} for m in range(4, 11)})
    add_history(db, bank, {"2026-11": {"Eating out": 300_000}})
    b = cl.compute(db, "2026-11", TODAY)["budget"]
    line = b["lines"][0]
    # o orçamento automático NÃO inclui novembro (senão a mediana distorceria): 1.000, não 1.500+
    assert (line["category"], line["budget_cents"], line["spent_cents"]) == ("Eating out", 100_000, 300_000)
    assert line["over"] is True and b["over"] == ["Eating out"]
    assert b["total_budget_cents"] == 100_000 and b["total_spent_cents"] == 300_000


def test_budget_over_thresholds_and_floor(db, bank):
    add_history(db, bank, {f"2026-{m:02d}": {"A": 100_000, "B": 5_000} for m in range(4, 11)})
    add_history(db, bank, {"2026-11": {"A": 110_000, "B": 50_000}})  # A 110% (auto precisa de 120), B abaixo de R$100
    b = cl.compute(db, "2026-11", TODAY)["budget"]
    assert b["over"] == []
    db.execute("INSERT INTO budget_overrides VALUES ('A', 100_000, 'x')")  # manual: 100%
    assert cl.compute(db, "2026-11", TODAY)["budget"]["over"] == ["A"]


def test_no_budget_without_history(db, bank):
    add_tx(db, bank, "2026-11-06", "Mercado", -150_000, category="Groceries")
    assert cl.compute(db, "2026-11", TODAY)["budget"] is None


def test_top_expenses_masked_and_ordered(db, bank, card):
    add_tx(db, bank, "2026-11-02", "PIX JOAO 123.456.789-09", -80_000, category="Transfer - PIX")
    add_tx(db, card, "2026-11-03", "HOTEL", -200_000, category="Accomodation")
    add_tx(db, bank, "2026-11-04", "Fatura", -500_000, category="Credit card payment")
    add_tx(db, bank, "2026-11-05", "Café", -1_000, category="Eating out")
    top = cl.compute(db, "2026-11", TODAY)["top_expenses"]
    assert [t["description"] for t in top][:2] == ["HOTEL", "PIX JOAO [cpf]"]
    assert top[0]["cents"] == 200_000 and top[0]["account"] == "Cartão X"
    assert all(t["category"] != "Credit card payment" for t in top)


def test_cards_bills_and_installments(db, card):
    add_tx(db, card, "2026-11-03", "LOJA 3/10", -10_000, category="Shopping",
           total_installments=10, installment_number=3)
    add_tx(db, card, "2026-11-04", "Pagamento", 99_000, category="Credit card payment")
    add_bill(db, card, "2026-12-10", 123_000)
    c = cl.compute(db, "2026-11", TODAY)["cards"]
    assert c["spent"] == [{"account": "Cartão X", "cents": 10_000}]
    assert c["bills"][0]["total_cents"] == 123_000
    assert c["installments"]["count"] == 1 and c["installments"]["per_month_cents"] == 10_000
    assert c["installments"]["remaining_cents"] == 70_000


def test_alerts_of_the_month(db):
    def alert(key, rule, status, created, urgency="digest"):
        db.execute("INSERT INTO alerts(key, rule, target, urgency, text, status, silenceable,"
                   " created_at) VALUES (?,?,?,?,?,?,1,?)",
                   (key, rule, "t", urgency, f"texto {key} 123.456.789-09", status, created))
    alert("a", "outlier", "digested", "2026-11-10T15:00:00+00:00", "urgent")
    alert("b", "subscription", "queued", "2026-11-20T15:00:00+00:00")
    alert("c", "fee", "baseline", "2026-11-20T15:00:00+00:00")        # inventário inicial: fora
    alert("d", "fee", "suppressed", "2026-11-21T15:00:00+00:00")      # silenciado: fora
    alert("e", "outlier", "queued", "2026-12-01T01:00:00+00:00")      # 30/11 22h em Brasília: dentro
    alert("f", "outlier", "queued", "2026-12-01T04:00:00+00:00")      # 01/12 01h: fora
    alert("g", "budget", "digested", "2026-11-22T15:00:00+00:00")
    a = cl.compute(db, "2026-11", TODAY)["alerts"]
    assert a["by_rule"] == {"outlier": 2, "subscription": 1, "budget": 1} and a["total"] == 4
    assert a["featured"][0].startswith("texto a") and "[cpf]" in a["featured"][0]
    assert len(a["featured"]) == 3  # sem o de orçamento (já tem seção própria)


def test_goals_with_delta_from_previous_report(db, bank):
    db.execute("UPDATE accounts SET balance_cents = 800_000 WHERE id = ?", (bank,))
    G.upsert(db, "Viagem", 1_000_000, "2027-06", None, 1, [bank])
    first = cl.compute(db, "2026-10", TODAY)["goals"]
    assert first[0]["saved_cents"] == 800_000 and first[0]["delta_cents"] is None
    db.execute("INSERT INTO monthly_reports(month, generated_at, closing_json, ai_status, text)"
               " VALUES ('2026-10', 'x', ?, 'ok', 't')", (json.dumps({"goals": first}),))
    db.execute("UPDATE accounts SET balance_cents = 900_000 WHERE id = ?", (bank,))
    again = cl.compute(db, "2026-11", TODAY)["goals"]
    assert again[0]["saved_cents"] == 900_000 and again[0]["delta_cents"] == 100_000


def test_reserve_needs_history(db, bank):
    add_tx(db, bank, "2026-11-06", "Mercado", -150_000, category="Groceries")
    assert cl.compute(db, "2026-11", TODAY)["reserve"] is None


def test_partial_current_month(db, bank):
    add_tx(db, bank, "2026-12-02", "Mercado", -1_000, category="Groceries")
    c = cl.compute(db, "2026-12", TODAY)
    assert c["partial"] is True and c["through"] == "2026-12-04"


def test_quality_flags(db, bank):
    add_item(db, "it2", level="ERROR", message="x")
    add_tx(db, bank, "2026-11-06", "Coisa", -5_000, category=None)
    q = cl.compute(db, "2026-11", TODAY)["quality"]
    assert q["problems"] and q["uncategorized_cents"] == 5_000
    assert q["rules_stale"] is False  # conferidas em 03/12/2026
    assert cl.compute(db, "2026-11", date(2027, 6, 1))["quality"]["rules_stale"] is True


def test_has_data(db, bank):
    assert cl.has_data(db, "2026-11") is False
    add_tx(db, bank, "2026-11-06", "x", -1, category="A")
    assert cl.has_data(db, "2026-11") is True
