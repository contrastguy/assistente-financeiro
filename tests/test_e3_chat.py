"""E3: a IA pede cálculos, o código calcula, anexa as premissas e avisa percentual inventado."""
from datetime import date, datetime, timezone

import pytest

from fin.chat import claude_cli as cc
from fin.chat import context as cx
from fin.chat import service as svc
from fin.market import refresh
from fin.organizer import goals as G
from tests.factories import add_account, add_history, add_item, add_tx

TODAY = date(2026, 12, 2)
NOW = datetime(2026, 12, 2, 15, 0, tzinfo=timezone.utc)
MONTHS = ["2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11"]
COMPARE = {"kind": "compare", "amount_cents": 1_000_000, "months": 12, "cdb_pct": None, "lci_pct": None}


class FakeAi:
    def __init__(self, *outcomes):
        self.outcomes, self.prompts = list(outcomes), []

    def ask(self, system, prompt, schema):
        self.prompts.append(prompt)
        o = self.outcomes.pop(0)
        if isinstance(o, Exception):
            raise o
        return o


def out(reply="ok", proposal=None, query=None, calc=None):
    return cc.AiResult({"reply": reply, "proposal": proposal, "query": query, "calc": calc}, reply)


@pytest.fixture
def db(conn):
    from test_market import Http
    add_item(conn)
    chk = add_account(conn, name="Corrente")
    sav = add_account(conn, name="Poupança", subtype="SAVINGS_ACCOUNT")
    card = add_account(conn, name="Cartão", type="CREDIT", subtype="CREDIT_CARD")
    add_history(conn, chk, {m: {"Mercado": 300_000} for m in MONTHS})
    conn.execute("UPDATE accounts SET balance_cents = 500_000 WHERE id = ?", (chk,))
    conn.execute("UPDATE accounts SET balance_cents = 1_500_000 WHERE id = ?", (sav,))
    for d, desc, cents, tail, n in [("2026-11-20", "NETFLIX", -5000, "1234", None),
                                    ("2026-11-21", "MERCADO Z", -9000, "8670", None),
                                    ("2026-11-22", "LOJA X Parcela 2/6", -10000, "8670", 2)]:
        t = add_tx(conn, card, d, desc, cents, category="Compras", total_installments=6 if n else None,
                   installment_number=n)
        conn.execute("INSERT INTO transaction_cards VALUES (?, ?)", (t, tail))
    refresh.refresh(conn, NOW, TODAY, Http())
    return conn


def test_schema_and_prompt_describe_calc_and_new_proposals():
    props = cx.RESPONSE_SCHEMA["properties"]
    assert "calc" in props and "calc" in cx.RESPONSE_SCHEMA["required"]
    desc = props["proposal"]["description"] + props["calc"]["description"]
    for kind in ("set_goal", "remove_goal", "set_card_share", "compare", "what_if", "emergency"):
        assert kind in desc
    assert "SOMENTE dos blocos MERCADO e CONSULTA" in cx.SYSTEM_PROMPT
    assert "Mostre números e diferenças, nunca mande escolher ou comprar" in cx.SYSTEM_PROMPT


def test_snapshot_has_market_goals_installments_and_card_aliases_but_no_tail(db):
    G.upsert(db, "Viagem", 1_000_000, "2027-12", 50_000, 1,
             [db.execute("SELECT id FROM accounts WHERE name='Poupança'").fetchone()[0]], NOW)
    text = cx.build_snapshot(db, TODAY, NOW)
    assert "MERCADO (fonte e data em cada número" in text
    assert "CDI: 13,65% a.a. (BCB/SGS, 01/12/2026)" in text
    assert "METAS DO USUÁRIO" in text and "Viagem: R$ 10.000,00 de R$ 10.000,00" in text
    assert "PARCELAS EM ANDAMENTO" in text and "parcela 2/6" in text
    assert "CARTÕES (apelidos" in text and "cartão 1:" in text and "cartão 2:" in text
    assert "1234" not in text and "8670" not in text


def test_calc_flow_two_calls_with_premises_appended_by_code(db):
    ai = FakeAi(out("Vou calcular.", calc=COMPARE), out("A poupança rende menos que o CDB."))
    r = svc.answer(db, ai, "vale a pena sair da poupança?", TODAY, NOW)
    assert len(ai.prompts) == 2
    assert "CÁLCULO FEITO PELO CÓDIGO" in ai.prompts[1] and "Comparação para R$ 10.000,00" in ai.prompts[1]
    assert r.text.startswith("A poupança rende menos que o CDB.")
    assert "Premissas e fontes:" in r.text and "BCB/SGS (01/12/2026)" in r.text
    assert "Premissas e fontes" not in ai.prompts[1]  # a IA não precisa repeti-las
    assert r.proposal_id is None
    assert [x[0] for x in db.execute("select kind from ai_calls order by id")] == ["chat", "chat_query"]


def test_invented_percentage_is_flagged_but_real_ones_are_not(db):
    ai = FakeAi(out(calc=COMPARE), out("O CDI está em 13,65% e a poupança rende 99,9% ao ano."))
    r = svc.answer(db, ai, "oi", TODAY, NOW)
    assert "⚠️ Confira: os percentuais 99,9%" in r.text and "13,65%" not in r.text.split("Confira")[1]
    ai2 = FakeAi(out("O CDI está em 13,65% a.a. e o IR é 17,5%."))
    r2 = svc.answer(db, ai2, "oi 2", TODAY, NOW)
    assert "Confira" not in r2.text


def test_ai_failure_after_calc_still_delivers_the_numbers(db):
    ai = FakeAi(out(calc=COMPARE), cc.AiTimeout("x"))
    r = svc.answer(db, ai, "compara", TODAY, NOW)
    assert "Comparação para R$ 10.000,00" in r.text and "Premissas e fontes" in r.text


def test_invalid_calc_is_refused_to_the_ai_and_nothing_is_computed(db):
    ai = FakeAi(out(calc={"kind": "compare", "amount_cents": -5, "months": 12, "cdb_pct": None,
                          "lci_pct": None}), out("Qual valor?"))
    r = svc.answer(db, ai, "compara", TODAY, NOW)
    assert "CÁLCULO RECUSADO" in ai.prompts[1] and r.text.startswith("Qual valor?")
    assert "Premissas" not in r.text


def test_query_and_calc_together_use_one_second_call(db):
    ai = FakeAi(out(calc=COMPARE, query={"text": "netflix"}), out("pronto"))
    svc.answer(db, ai, "x", TODAY, NOW)
    assert len(ai.prompts) == 2
    assert "NETFLIX" in ai.prompts[1] and "CÁLCULO FEITO PELO CÓDIGO" in ai.prompts[1]


def test_goal_proposal_through_chat(db):
    proposal = {"kind": "set_goal", "name": "Viagem", "target_cents": 2_000_000, "deadline": "2027-12",
                "monthly_cents": None, "priority": 1, "accounts": ["Poupança"]}
    r = svc.answer(db, FakeAi(out("Posso criar a meta.", proposal=proposal)), "quero juntar 20 mil",
                   TODAY, NOW)
    assert r.proposal_id and "Meta nova 'Viagem'" in r.text and r.text.endswith("Salvar?")
    assert G.list_goals(db) == []  # só o botão grava


def test_card_proposal_through_chat_by_alias_hides_tail_from_summary(db):
    proposal = {"kind": "set_card_share", "account": "Cartão", "card": "cartão 1", "weight_pct": 0}
    r = svc.answer(db, FakeAi(out("Marco como não seu?", proposal=proposal)), "o cartão da netflix é da minha mãe",
                   TODAY, NOW)
    assert r.proposal_id and "NETFLIX" in r.text and "1234" not in r.text


def test_unsupported_percentages_helper():
    allowed = "CDI 13,65% a.a.; IR 17,5%; Selic 13,75%"
    assert cx.unsupported_percentages("13,7% e 17,5 % e 22%", allowed) == ["22%"]
    assert cx.unsupported_percentages("sem números", allowed) == []
    assert cx.unsupported_percentages("22% e 22%", "") == ["22%"]


WHAT_IF = {"kind": "what_if", "mode": "aporte", "amount_cents": 50_000, "category": None,
           "from_product": None, "to_product": "tesouro_selic", "pct_cdi": None, "years": [5]}


def test_what_if_reply_carries_a_png_chart(db):
    r = svc.answer(db, FakeAi(out(calc=WHAT_IF), out("Dá uns R$ 30 mil.")), "e se eu guardar 500?",
                   TODAY, NOW)
    assert r.chart is not None and r.chart[:8] == b"\x89PNG\r\n\x1a\n"
    assert r.text.startswith("Dá uns R$ 30 mil.")


def test_compare_has_no_chart_and_failed_ai_keeps_chart_with_numbers(db):
    assert svc.answer(db, FakeAi(out(calc=COMPARE), out("ok")), "a", TODAY, NOW).chart is None
    r = svc.answer(db, FakeAi(out(calc=WHAT_IF), cc.AiTimeout("x")), "b", TODAY, NOW)
    assert r.chart is not None and "Em 5 anos" in r.text
