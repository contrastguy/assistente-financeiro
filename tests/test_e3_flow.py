"""Critério de pronto da E3: 'Matheus cria uma meta conversando e vê aporte/data' e
'pergunta "e se..." e recebe número'. Telegram e IA falsos; mercado de mentira no cache."""
from datetime import date, datetime, timezone

from fin import queries
from fin.chat.claude_cli import AiResult
from fin.market import refresh
from fin.organizer import goals as G
from fin.telegram.handlers import handle_update
from tests.factories import add_account, add_history, add_item, add_tx

TODAY = date(2026, 12, 2)
NOW = datetime(2026, 12, 2, 15, 0, tzinfo=timezone.utc)
MONTHS = ["2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11"]


class Client:
    def __init__(self):
        self.sent, self.photos, self.answers = [], [], []

    def send_chat_action(self, chat, action):
        pass

    def send_message(self, chat, text, buttons=None):
        self.sent.append((text, buttons))
        return len(self.sent)

    def send_photo(self, chat, png, caption=None):
        self.photos.append(png)

    def answer_callback(self, cid, text):
        self.answers.append(text)

    def edit_message_reply_markup(self, chat, mid):
        pass


class ScriptedAi:
    """Cada pergunta consome as respostas do roteiro, na ordem (1ª etapa e, se houver, 2ª)."""

    def __init__(self, *steps):
        self.steps, self.prompts = list(steps), []

    def ask(self, system, prompt, schema):
        self.prompts.append(prompt)
        reply, proposal, calc = self.steps.pop(0)
        return AiResult({"reply": reply, "proposal": proposal, "query": None, "calc": calc}, reply)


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


def world(conn):
    from test_market import Http
    add_item(conn)
    chk = add_account(conn, name="Corrente")
    sav = add_account(conn, name="Poupança", subtype="SAVINGS_ACCOUNT")
    card = add_account(conn, name="Cartão", type="CREDIT", subtype="CREDIT_CARD")
    add_history(conn, chk, {m: {"Mercado": 300_000} for m in MONTHS})
    conn.execute("UPDATE accounts SET balance_cents = 300000 WHERE id = ?", (chk,))
    conn.execute("UPDATE accounts SET balance_cents = 400000 WHERE id = ?", (sav,))
    for d, desc, cents, tail in [("2026-12-01", "NETFLIX", -5000, "1234"),
                                 ("2026-12-01", "MERCADO Z", -9000, "8670")]:
        t = add_tx(conn, card, d, desc, cents, category="Compras")
        conn.execute("INSERT INTO transaction_cards VALUES (?, ?)", (t, tail))
    refresh.refresh(conn, NOW, TODAY, Http())
    return chk, sav, card


def test_user_creates_a_goal_by_chatting_and_sees_amount_and_date(conn):
    chk, sav, _ = world(conn)
    proposal = {"kind": "set_goal", "name": "Viagem", "target_cents": 1_500_000, "deadline": "2027-12",
                "monthly_cents": 60_000, "priority": 1, "accounts": ["Poupança"]}
    c = Client()
    handle_update(conn, c, 7, msg("quero juntar 15 mil até dezembro de 2027 para uma viagem, pela poupança"),
                  TODAY, NOW, ai=ScriptedAi(("Posso criar essa meta.", proposal, None)))
    text, buttons = c.sent[0]
    assert "Meta nova 'Viagem'" in text and "R$ 15.000,00" in text and "aporte base é R$" in text
    assert [b[0] for b in buttons[0]] == ["Salvar ✅", "Cancelar"]
    assert G.list_goals(conn) == []  # a conversa não grava
    handle_update(conn, c, 7, press(buttons[0][0][1]), TODAY, NOW)
    assert c.answers[-1].startswith("Salvo: meta 'Viagem'")
    handle_update(conn, c, 7, msg("/metas"), TODAY, NOW)
    metas = c.sent[-1][0]
    assert "Viagem" in metas and "R$ 4.000,00 de R$ 15.000,00" in metas and "26%" in metas
    assert "para chegar no prazo: base R$" in metas and "com R$ 600,00/mês chega em" in metas
    assert "Premissas e fontes" not in metas  # ficam atrás do botão
    premises = details_of(c, lambda u: handle_update(conn, c, 7, u, TODAY, NOW))
    assert "Premissas e fontes" in premises and "27/11/2026" in premises
    assert len(c.photos) == 1 and c.photos[0][:4] == b"\x89PNG"


def test_user_asks_what_if_and_gets_numbers_premises_and_chart(conn):
    world(conn)
    calc = {"kind": "what_if", "mode": "mover", "amount_cents": 400_000, "category": None,
            "from_product": "poupanca", "to_product": "cdb", "pct_cdi": 110, "years": [5, 10]}
    ai = ScriptedAi(("Vou simular.", None, calc), ("Em 5 anos o CDB fica à frente da poupança.", None, None))
    c = Client()
    handle_update(conn, c, 7, msg("e se eu tirar 4 mil da poupança e colocar num CDB de 110%?"),
                  TODAY, NOW, ai=ai)
    text = c.sent[0][0]
    assert "Em 5 anos o CDB fica à frente" in text
    assert "Premissas e fontes" not in text  # só no botão
    premises = details_of(c, lambda u: handle_update(conn, c, 7, u, TODAY, NOW))
    assert "Premissas e fontes:" in premises and "CDI = Selic menos" in premises
    assert "Em 10 anos: como está R$" in ai.prompts[1]  # números calculados pelo código na 2ª etapa
    assert len(c.photos) == 1


def test_user_marks_additional_card_as_not_mine_and_spending_changes(conn):
    _, _, card = world(conn)
    before = sum(r["total_cents"] for r in queries.spending(conn, "2026-12"))
    proposal = {"kind": "set_card_share", "account": "Cartão", "card": "final 1234", "weight_pct": 0}
    c = Client()
    handle_update(conn, c, 7, msg("o cartão final 1234 é da minha mãe"), TODAY, NOW,
                  ai=ScriptedAi(("Marco como não seu?", proposal, None)))
    text, buttons = c.sent[0]
    assert "NETFLIX" in text and "1234" not in text.split("Marco como não seu?")[1]
    handle_update(conn, c, 7, press(buttons[0][0][1]), TODAY, NOW)
    after = sum(r["total_cents"] for r in queries.spending(conn, "2026-12"))
    assert (before, after) == (14_000, 9_000)
    handle_update(conn, c, 7, msg("/cartoes"), TODAY, NOW)
    assert "cartão 1 · 1234 (não é meu)" in c.sent[-1][0]


def test_without_market_data_the_bot_says_so_instead_of_inventing(conn):
    add_item(conn)
    add_account(conn, name="Poupança", subtype="SAVINGS_ACCOUNT")
    calc = {"kind": "compare", "amount_cents": 1_000_000, "months": 12, "cdb_pct": None, "lci_pct": None}
    ai = ScriptedAi(("Vou comparar.", None, calc), ("Não tenho os dados de mercado agora.", None, None))
    c = Client()
    handle_update(conn, c, 7, msg("compara poupança e CDB"), TODAY, NOW, ai=ai)
    assert "Não consegui calcular: faltam dados de mercado" in ai.prompts[1]
    assert "Premissas" not in c.sent[0][0]
