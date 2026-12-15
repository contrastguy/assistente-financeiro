from datetime import date, datetime, timedelta, timezone

import pytest

from fin.chat import claude_cli as cc
from fin.chat import history
from fin.chat import service as svc
from fin.organizer.budget import overrides
from tests.factories import add_account, add_history, add_item, add_tx

TODAY = date(2026, 12, 2)
NOW = datetime(2026, 12, 2, 15, 0, tzinfo=timezone.utc)


class FakeAi:
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.prompts = []
        self.events = []

    def ask(self, system, prompt, schema):
        self.prompts.append(prompt)
        o = self.outcomes.pop(0)
        if isinstance(o, Exception):
            raise o
        return o


def out(reply="ok", proposal=None, query=None):
    return cc.AiResult({"reply": reply, "proposal": proposal, "query": query}, reply, 100, 20, 0.01)


@pytest.fixture
def db(conn):
    add_item(conn)
    acc = add_account(conn, name="Inter / GOLD")
    add_history(conn, acc, {m: {"Restaurantes": 64000} for m in
                            ["2026-05", "2026-06", "2026-07", "2026-08", "2026-09", "2026-10",
                             "2026-11"]})
    add_tx(conn, acc, "2026-11-25", "IFOOD *PEDIDO", -4000, category="Restaurantes")
    add_tx(conn, acc, "2026-03-25", "VIAGEM SEGREDO MARCADOR", -9000, category="Viagem")
    return conn


def ask(db, ai, text="oi", now=NOW, **kw):
    commits = []
    r = svc.answer(db, ai, text, TODAY, now, lambda: commits.append(1), **kw)
    return r, commits


def test_plain_question_records_history_and_usage(db):
    ai = FakeAi(out("Você gastou R$ 640,00."))
    r, _ = ask(db, ai, "quanto gastei com restaurantes?")
    assert r == svc.ChatReply("Você gastou R$ 640,00.", None, main="Você gastou R$ 640,00.")
    assert [x[0] for x in db.execute("select role from chat_messages order by id")] == [
        "user", "assistant"]
    row = db.execute("select kind, ok, input_tokens, cost_usd, error from ai_calls").fetchone()
    assert tuple(row) == ("chat", 1, 100, 0.01, None)
    assert "quanto gastei com restaurantes?" in ai.prompts[0]
    assert "IFOOD *PEDIDO" in ai.prompts[0]  # transação recente vai no contexto base


def test_commit_happens_before_the_ai_call(db):
    order = []

    class Ai(FakeAi):
        def ask(self, *a):
            order.append("ai")
            return super().ask(*a)

    svc.answer(db, Ai(out()), "oi", TODAY, NOW, lambda: order.append("commit"))
    assert order[0] == "commit" and order.index("ai") > 0


def test_valid_proposal_creates_pending_with_code_summary(db):
    ai = FakeAi(out("Posso ajustar.", {"kind": "set_budget", "category": "restaurantes",
                                       "amount_cents": 80000}))
    r, _ = ask(db, ai, "aumenta restaurantes para 800")
    assert r.proposal_id is not None
    assert ("Orçamento de Restaurantes: de R$ 640,00 (automático) para R$ 800,00 (ajuste manual)."
            in r.text) and r.text.endswith("Salvar?")
    st = db.execute("select status from proposals where id=?", (r.proposal_id,)).fetchone()[0]
    assert st == "pending" and overrides(db) == {}  # nada gravado sem o botão


def test_invalid_proposal_is_dropped_with_note(db):
    ai = FakeAi(out("Feito!", {"kind": "set_budget", "category": "Nao Existe", "amount_cents": 1}))
    r, _ = ask(db, ai)
    assert r.proposal_id is None and "categoria desconhecida" in r.text
    assert db.execute("select count(*) from proposals").fetchone()[0] == 0


def test_query_round_adds_transactions_to_second_prompt(db):
    ai = FakeAi(out("Vou olhar.", query={"category": "Viagem", "date_from": "2026-01-01"}),
                out("Viagem: R$ 90,00."))
    r, _ = ask(db, ai, "quanto gastei em viagem este ano?")
    assert r.text == "Viagem: R$ 90,00." and len(ai.prompts) == 2
    assert "VIAGEM SEGREDO MARCADOR" not in ai.prompts[0]
    assert "=== CONSULTA" in ai.prompts[1] and "VIAGEM SEGREDO MARCADOR" in ai.prompts[1]
    kinds = [r[0] for r in db.execute("select kind from ai_calls order by id")]
    assert kinds == ["chat", "chat_query"]


def test_second_query_request_is_ignored_and_never_loops(db):
    ai = FakeAi(out("a", query={"text": "x"}), out("b", query={"text": "y"}))
    r, _ = ask(db, ai)
    assert r.text == "b" and len(ai.prompts) == 2


@pytest.mark.parametrize("exc", [cc.AiTimeout("x"), cc.AiFailed("x"), cc.AiUnavailable("x")])
def test_ai_errors_give_friendly_reply_and_are_recorded(db, exc):
    r, _ = ask(db, FakeAi(exc), "PERGUNTA-PRIVADA")
    assert r.text == svc.FALLBACK and r.proposal_id is None
    row = db.execute("select ok, error from ai_calls").fetchone()
    assert row[0] == 0 and row[1] == type(exc).__name__


def test_failure_in_second_round_falls_back(db):
    r, _ = ask(db, FakeAi(out("vou olhar", query={"text": "a"}), cc.AiTimeout("x")))
    assert r.text == svc.FALLBACK


def test_plain_text_without_structure(db):
    r, _ = ask(db, FakeAi(cc.AiResult(None, "só texto")))
    assert r.text == "só texto" and r.proposal_id is None
    r, _ = ask(db, FakeAi(cc.AiResult(None, "")))
    assert r.text == svc.EMPTY


def test_rate_limit_blocks_without_calling_ai(db):
    for i in range(15):
        history.record_call(db, NOW - timedelta(minutes=i), "chat", True, 1, 1, 1)
    ai = FakeAi()
    r, _ = ask(db, ai)
    assert ai.prompts == [] and "limite de 15 perguntas por hora" in r.text
    assert db.execute("select count(*) from chat_messages").fetchone()[0] == 0


def test_history_goes_into_next_prompt(db):
    ai = FakeAi(out("primeira"), out("segunda"))
    ask(db, ai, "pergunta um")
    ask(db, ai, "pergunta dois", now=NOW + timedelta(minutes=1))
    assert "Matheus: pergunta um" in ai.prompts[1] and "Assistente: primeira" in ai.prompts[1]
    assert ai.prompts[1].split("=== PERGUNTA ATUAL ===")[1].strip() == "pergunta dois"
    assert "Matheus: pergunta dois" not in ai.prompts[1]  # a atual não vai duplicada no histórico


def test_prompt_has_no_secrets_or_identifiers(db):
    ai = FakeAi(out())
    ask(db, ai)
    p = ai.prompts[0]
    for forbidden in ("pluggy:acc", "acc1", "MeuPluggy", "1234", "TELEGRAM", "PLUGGY"):
        assert forbidden not in p, forbidden
