"""E4: texto do fechamento (Relator)."""
from datetime import date

import pytest

from fin.organizer import goals as G
from fin.report import closing as cl
from fin.report import render as rd
from tests.factories import add_account, add_bill, add_history, add_item, add_tx

TODAY = date(2026, 12, 4)
ANALYSIS = {"summary": "Mês de gastos altos com hospedagem.", "highlights": ["Hospedagem pesou."],
            "attention": ["Fatura de dezembro."]}


@pytest.fixture
def rich(conn):
    add_item(conn)
    bank = add_account(conn, name="Corrente", type="BANK", subtype="CHECKING_ACCOUNT")
    card = add_account(conn, name="Cartão X", type="CREDIT", subtype="CREDIT_CARD")
    conn.execute("UPDATE accounts SET balance_cents = 900_000 WHERE id = ?", (bank,))
    add_history(conn, bank, {f"2026-{m:02d}": {"Eating out": 100_000} for m in range(4, 11)})
    add_history(conn, bank, {"2026-11": {"Eating out": 300_000}})
    add_tx(conn, bank, "2026-11-05", "SALARIO", 500_000, category="Salary")
    add_tx(conn, card, "2026-11-03", "HOTEL 3/10", -200_000, category="Accomodation",
           total_installments=10, installment_number=3)
    add_bill(conn, card, "2026-12-10", 250_000)
    G.upsert(conn, "Viagem", 1_000_000, "2027-06", None, 1, [bank])
    return conn


def test_full_text_has_every_section_with_numbers(rich):
    c = cl.compute(rich, "2026-11", TODAY)
    text = rd.render(c, ANALYSIS, "ok")
    assert text.startswith("📊 Fechamento de novembro/2026")
    for part in ("Entradas R$ 5.000,00", "🧠 Análise", "Mês de gastos altos", "• Hospedagem pesou.",
                 "Para ficar de olho: Fatura de dezembro.", "🏷️ Gastos por categoria",
                 "Accomodation: R$ 2.000,00", "💸 Orçamento", "⚠️ Eating out: 300%",
                 "🎯 Metas (posição em 04/12)", "Viagem: R$ 6.500,00 de R$ 10.000,00 (65%)",
                 "💳 Cartões e parcelas", "Faturas a vencer: Cartão X R$ 2.500,00 (10/12)",
                 "Parcelas: 1 compra", "🔎 Maiores despesas", "ℹ️ Última coleta"):
        assert part in text, part
    assert "PARCIAL" not in text


def test_without_ai_says_so(rich):
    c = cl.compute(rich, "2026-11", TODAY)
    assert rd.AI_UNAVAILABLE in rd.render(c, None, "failed")
    assert "Sem análise por IA" in rd.render(c, None, "skipped")


def test_sections_without_data_are_omitted(conn):
    add_item(conn)
    bank = add_account(conn)
    add_tx(conn, bank, "2026-11-06", "Mercado", -10_000, category="Groceries")
    text = rd.render(cl.compute(conn, "2026-11", TODAY), None, "skipped")
    assert "Metas" not in text and "Reserva" not in text and "Cartões e parcelas" not in text
    assert "Avisos do Vigia" not in text
    assert "Sem dados de outubro para comparar." in text
    assert "Ainda não há histórico suficiente" in text


def test_partial_month_is_labeled(rich):
    add_tx(rich, 1, "2026-12-02", "Mercado", -1_000, category="Groceries")
    text = rd.render(cl.compute(rich, "2026-12", TODAY), None, "skipped")
    assert "PARCIAL, até 04/12" in text


def test_stale_rules_reminder(rich):
    text = rd.render(cl.compute(rich, "2026-11", date(2027, 6, 1)), None, "skipped")
    assert "regras tributárias" in text and "reconferir" in text
    assert "regras tributárias" not in rd.render(cl.compute(rich, "2026-11", TODAY), None, "skipped")


def test_goal_delta_since_last_closing(rich):
    c = cl.compute(rich, "2026-11", TODAY)
    c["goals"][0]["delta_cents"] = 100_000
    assert "+R$ 1.000,00 desde o último fechamento" in rd.render(c, None, "skipped")
