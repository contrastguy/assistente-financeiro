"""Critério de pronto da E2: 'Matheus ajusta um orçamento conversando'.

Fluxo inteiro com Telegram e IA falsos: pergunta livre → proposta → botão Salvar → /orcamento
→ alerta de estouro do Vigia → 'volta ao automático' → proposta → Salvar → /orcamento.
"""
from datetime import date, datetime, timezone

from fin.chat.claude_cli import AiResult
from fin.telegram.handlers import handle_update
from fin.vigia.config import VigiaConfig
from fin.vigia.runner import run_vigia
from tests.factories import add_account, add_history, add_item, add_tx

TODAY = date(2026, 12, 20)
NOW = datetime(2026, 12, 20, 15, 0, tzinfo=timezone.utc)  # 12:00 em São Paulo


class Client:
    def __init__(self):
        self.sent = []  # (texto, botões)
        self.answers = []

    def send_chat_action(self, chat, action):
        pass

    def send_message(self, chat, text, buttons=None):
        self.sent.append((text, buttons))
        return len(self.sent)

    def answer_callback(self, cid, text):
        self.answers.append(text)

    def edit_message_reply_markup(self, chat, mid):
        pass


class ScriptedAi:
    def __init__(self, *replies):
        self.replies = list(replies)

    def ask(self, system, prompt, schema):
        reply, proposal = self.replies.pop(0)
        return AiResult({"reply": reply, "proposal": proposal, "query": None}, reply)


def msg(text, n=1):
    return {"update_id": n, "message": {"message_id": n, "chat": {"id": 7}, "text": text}}


def press(data):
    return {"update_id": 99, "callback_query": {"id": "c", "data": data,
            "message": {"chat": {"id": 7}, "message_id": 1}}}


def details_of(c, send):
    """Aperta 'Ver detalhes' da última mensagem enviada e devolve o texto dos detalhes."""
    data = next(b[1] for row in (c.sent[-1][1] or []) for b in row if b[1].startswith("dt:"))
    send(press(data))
    return c.sent[-1][0]


def test_user_adjusts_a_budget_by_chatting(conn):
    add_item(conn)
    acc = add_account(conn)
    add_history(conn, acc, {m: {"Restaurantes": 64000, "Mercado": 90000} for m in
                            ["2026-05", "2026-06", "2026-07", "2026-08", "2026-09", "2026-10",
                             "2026-11"]})
    conn.commit()
    c = Client()

    def send(update, ai=None):
        handle_update(conn, c, 7, update, TODAY, NOW, conn.commit, ai=ai)

    run_vigia(conn, NOW, VigiaConfig())  # base inicial (nada do passado vira alerta)
    conn.commit()

    # 1. conversa → proposta com botões; nada gravado ainda
    send(msg("aumenta o orçamento de restaurantes para 800"), ScriptedAi(
        ("Posso ajustar.", {"kind": "set_budget", "category": "restaurantes",
                            "amount_cents": 80000})))
    text, buttons = c.sent[-1]
    assert "de R$ 640,00 (automático) para R$ 800,00 (ajuste manual)" in text
    assert [b[0] for b in buttons[0]] == ["Salvar ✅", "Cancelar"]
    assert conn.execute("select count(*) from budget_overrides").fetchone()[0] == 0

    # 2. Salvar → grava; /orcamento mostra o ajuste
    send(press(buttons[0][0][1]))
    assert c.answers[-1].startswith("Salvo")
    send(msg("/orcamento", 2))
    assert "Restaurantes*" in details_of(c, send)  # * = ajustado por você

    # 3. gasto passa de 100% do ajuste manual (e de 120% do automático não): Vigia avisa 1 vez
    add_tx(conn, acc, "2026-12-10", "JANTAR", -81000, category="Restaurantes")
    add_tx(conn, acc, "2026-12-11", "SUPERMERCADO", -95000, category="Mercado")  # 105% do auto
    conn.commit()
    r = run_vigia(conn, NOW, VigiaConfig())
    conn.commit()
    assert r.new == 1 and r.digest == 1
    alert = conn.execute("select text from alerts where rule = 'budget'").fetchone()[0]
    assert "Restaurantes está em 101%" in alert
    assert run_vigia(conn, NOW, VigiaConfig()).new == 0  # sem repetir

    # 4. voltar ao automático, também com botão
    send(msg("volta o restaurantes ao automático", 3), ScriptedAi(
        ("Posso desfazer.", {"kind": "clear_budget", "category": "Restaurantes"})))
    text, buttons = c.sent[-1]
    assert "volta para R$ 640,00 (automático)" in text
    send(press(buttons[0][0][1]))
    send(msg("/orcamento", 4))
    detail = details_of(c, send)
    assert "Restaurantes*" not in detail and "640,00" in detail  # voltou ao automático


def test_user_creates_and_removes_a_watch_by_chatting(conn):
    """'me avise se delivery passar de R$ 300 no mês' → proposta → Salvar → Vigia avisa → /vigias remove."""
    add_item(conn)
    acc = add_account(conn)
    add_history(conn, acc, {m: {"Food delivery": 20000} for m in
                            ["2026-05", "2026-06", "2026-07", "2026-08", "2026-09", "2026-10",
                             "2026-11"]})
    conn.commit()
    c = Client()

    def send(update, ai=None):
        handle_update(conn, c, 7, update, TODAY, NOW, conn.commit, ai=ai)

    run_vigia(conn, NOW, VigiaConfig(budget_min_cents=10**12))  # base inicial
    conn.commit()
    send(msg("me avise se delivery passar de R$ 300 no mês"), ScriptedAi(
        ("Crio esse vigia.", {"kind": "add_watch_rule", "target_kind": "category",
                              "target": "food delivery", "limit_cents": 30000,
                              "period": "month"})))
    text, buttons = c.sent[-1]
    assert "Vigia: avisar quando Food delivery passar de R$ 300,00 no mês." in text
    assert conn.execute("select count(*) from watch_rules").fetchone()[0] == 0  # só o botão grava
    send(press(buttons[0][0][1]))
    assert conn.execute("select count(*) from watch_rules").fetchone()[0] == 1

    cfg = VigiaConfig(budget_min_cents=10**12)
    assert run_vigia(conn, NOW, cfg).new == 0  # ainda abaixo do limite
    add_tx(conn, acc, "2026-12-05", "IFOOD", -32000, category="Food delivery")
    conn.commit()
    r = run_vigia(conn, NOW, cfg)
    conn.commit()
    assert r.new == 1 and r.queued == 1
    outbox = conn.execute("select text from outbox order by id desc").fetchone()[0]
    assert "Food delivery: R$ 320,00 no mês (seu limite: R$ 300,00)" in outbox
    assert run_vigia(conn, NOW, cfg).new == 0  # uma vez por mês

    send(msg("/vigias", 5))
    assert "1. Food delivery: R$ 320,00 de R$ 300,00 no mês (106%)" in c.sent[-1][0]
    send(press("wr:1"))
    assert c.answers[-1] == "Vigia removido."
    assert conn.execute("select count(*) from watch_rules").fetchone()[0] == 0


def _chat(conn):
    c = Client()

    def send(update, ai=None):
        handle_update(conn, c, 7, update, TODAY, NOW, conn.commit, ai=ai)

    return c, send


def test_correction_that_learns_applies_to_history_and_respects_specific_rules(conn):
    """Sherlock: 'o ifood é Alimentação' → resumo com o efeito real → Salvar → vale ao histórico todo."""
    from fin.categories import add_rule
    add_item(conn)
    acc = add_account(conn)
    add_tx(conn, acc, "2026-12-03", "IFOOD *PEDIDO 1", -4000, category="Shopping")
    add_tx(conn, acc, "2026-12-04", "IFOOD *PEDIDO 2", -6000, category="Shopping")
    add_tx(conn, acc, "2026-12-05", "IFOOD *MERCADO 9", -9000, category="Shopping")
    add_tx(conn, acc, "2026-12-06", "PADARIA", -1000, category="Alimentação")
    add_rule(conn, "ifood", "Compras")  # regra antiga, mesmo texto: a correção nova vence
    add_rule(conn, "ifood *mercado", "Mercado")  # regra antiga MAIS específica: continua valendo
    conn.commit()
    c, send = _chat(conn)
    send(msg("o ifood é Alimentação, não compras"), ScriptedAi(
        ("Corrijo isso.", {"kind": "add_category_rule", "pattern": "ifood",
                           "category": "Alimentação"})))
    text, buttons = c.sent[-1]
    assert "Casa com 3 lançamentos" in text
    assert "Mudam de categoria: 2 (hoje em: Compras (2))." in text
    assert "Continuam como estão por uma regra mais específica: 1." in text
    assert conn.execute("select count(*) from category_rules").fetchone()[0] == 2  # nada gravado ainda
    send(press(buttons[0][0][1]))
    cats = dict(conn.execute("select description, category from v_transactions").fetchall())
    assert cats == {"IFOOD *PEDIDO 1": "Alimentação", "IFOOD *PEDIDO 2": "Alimentação",
                    "IFOOD *MERCADO 9": "Mercado", "PADARIA": "Alimentação"}
    send(msg("/gastos 2026-12", 2))
    gastos = c.sent[-1][0]
    assert "R$ 200,00" in gastos and "Alimentação  110,00  55%" in gastos and "Mercado       90,00  45%" in gastos


def test_user_marks_a_card_as_not_mine_then_shared(conn):
    """'o cartão da mãe não é meu' → fora de gastos, orçamento, faturas e avisos; depois 'metade é meu'."""
    from fin.organizer.budget import budget_status
    add_item(conn)
    mine = add_account(conn, name="Meu cartão", type="CREDIT", subtype="CREDIT_CARD")
    mom = add_account(conn, name="Cartão da mãe", type="CREDIT", subtype="CREDIT_CARD")
    months = ["2026-05", "2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11"]
    add_history(conn, mine, {m: {"Mercado": 40000} for m in months})
    add_history(conn, mom, {m: {"Mercado": 60000} for m in months})
    from tests.factories import add_bill
    add_bill(conn, mom, "2026-12-22", 90000)
    conn.commit()
    c, send = _chat(conn)
    cfg = VigiaConfig()
    run_vigia(conn, NOW, cfg)  # base inicial (fatura da mãe vence em 2 dias: sai mesmo assim)
    conn.commit()
    assert budget_status(conn, "2026-12", TODAY).lines[0]["budget_cents"] == 100000

    send(msg("o cartão da mãe não é meu"), ScriptedAi(
        ("Marco como não seu.", {"kind": "set_account_share", "account": "cartão da mãe",
                                 "weight_pct": 0})))
    text, buttons = c.sent[-1]
    assert "passa a NÃO SER SUA" in text and conn.execute(
        "select count(*) from account_weights").fetchone()[0] == 0
    send(press(buttons[0][0][1]))
    assert budget_status(conn, "2026-12", TODAY).lines[0]["budget_cents"] == 40000  # orçamento só do meu
    send(msg("/gastos 2026-11", 2))
    assert "R$ 400,00" in c.sent[-1][0] and "Mercado  400,00  100%" in c.sent[-1][0]
    send(msg("/faturas", 3))
    assert c.sent[-1][0] == "Nenhuma fatura a vencer."
    send(msg("/saldo", 4))
    assert "Cartão da mãe*" in c.sent[-1][0] and "compartilhada ou fora da sua conta" in c.sent[-1][0]

    send(msg("na verdade metade é minha", 5), ScriptedAi(
        ("Compartilhada.", {"kind": "set_account_share", "account": "Cartão da mãe",
                            "weight_pct": 50})))
    send(press(c.sent[-1][1][0][0][1]))
    send(msg("/gastos 2026-11", 6))
    assert "Mercado  700,00" in c.sent[-1][0]  # 400 + 50% de 600
