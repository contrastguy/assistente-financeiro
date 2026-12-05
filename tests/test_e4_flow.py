"""Critério de pronto da E4: "chega o fechamento de um mês real". Telegram e IA falsos."""
from datetime import date, datetime, timezone

from fin.chat.claude_cli import AiResult
from fin.organizer import goals as G
from fin.report import service as sv
from fin.telegram.bot import bot_iteration
from fin.telegram.handlers import handle_update
from tests.factories import add_account, add_bill, add_history, add_item, add_tx

NOV = date(2026, 12, 1)
DEC = date(2027, 1, 1)
AT = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)  # 07:00 em Brasília, dia 1


class Ai:
    def __init__(self):
        self.prompts = []

    def ask(self, system, prompt, schema):
        self.prompts.append(prompt)
        return AiResult({"summary": "Novembro teve gasto alto com hospedagem.",
                         "highlights": ["Hospedagem: R$ 2.000,00."], "attention": []}, "", 1, 1, 0.0)


class Telegram:
    def __init__(self):
        self.sent = []

    def get_updates(self, offset, timeout=25):
        return []

    def send_message(self, chat_id, text, buttons=None):
        self.sent.append(("text", text))
        return 1

    def send_photo(self, chat_id, png, caption=None):
        assert png[:8] == b"\x89PNG\r\n\x1a\n"
        self.sent.append(("photo", caption))
        return 2

    def send_chat_action(self, chat_id, action="typing"):
        pass

    def answer_callback(self, *a):
        pass


def test_closing_arrives_on_day_one_and_not_twice(conn):
    add_item(conn)
    bank = add_account(conn, name="Corrente")
    card = add_account(conn, name="Cartão X", type="CREDIT", subtype="CREDIT_CARD")
    conn.execute("UPDATE accounts SET balance_cents = 900_000 WHERE id = ?", (bank,))
    add_history(conn, bank, {f"2026-{m:02d}": {"Eating out": 100_000} for m in range(4, 11)})
    add_tx(conn, bank, "2026-10-05", "SALARIO", 800_000, category="Salary")
    add_tx(conn, bank, "2026-11-05", "SALARIO", 800_000, category="Salary")
    add_tx(conn, bank, "2026-11-08", "Restaurante", -300_000, category="Eating out")
    add_tx(conn, card, "2026-11-17", "HOTEL", -200_000, category="Accomodation")
    add_bill(conn, card, "2026-12-10", 200_000)
    G.upsert(conn, "Viagem", 1_000_000, "2027-06", None, 1, [bank])
    conn.commit()

    ai = Ai()
    # 07:00 do dia 1: a tarefa do sync fecha novembro e enfileira; nada vai ao Telegram ainda
    assert sv.auto_close(conn, ai, NOV, AT, conn.commit) == "2026-11"
    assert sv.auto_close(conn, ai, NOV, AT, conn.commit) is None and len(ai.prompts) == 1
    assert "Hospedagem" not in ai.prompts[0].split("FATOS")[0]  # prompt só tem fatos do código
    tg = Telegram()
    assert tg.sent == []

    # o bot entrega na rodada seguinte: texto primeiro, depois os 3 gráficos
    bot_iteration(conn, tg, 7, AT)
    kinds = [k for k, _ in tg.sent]
    assert kinds == ["text", "photo", "photo", "photo"]
    text = tg.sent[0][1]
    assert "Fechamento de novembro/2026" in text and "Novembro teve gasto alto" in text
    assert "Entradas R$ 8.000,00" in text and "Eating out" in text and "Viagem" in text
    bot_iteration(conn, tg, 7, AT)
    assert len(tg.sent) == 4

    # sob demanda: vem do guardado, sem nova chamada à IA
    handle_update(conn, tg, 7, {"update_id": 1, "message": {"chat": {"id": 7}, "text": "/fechamento"}},
                  NOV, AT, conn.commit, ai=ai)
    assert len(ai.prompts) == 1 and len(tg.sent) == 8 and tg.sent[4][1] == text

    # no mês seguinte a meta mostra a variação desde este fechamento (a fatura de 10/12 já não conta
    # como a vencer: 9.500 - 7.000 = +2.500)
    conn.execute("UPDATE accounts SET balance_cents = 950_000 WHERE id = ?", (bank,))
    add_tx(conn, bank, "2026-12-05", "SALARIO", 800_000, category="Salary")
    assert sv.auto_close(conn, ai, DEC, datetime(2027, 1, 1, 10, tzinfo=timezone.utc), conn.commit) == "2026-12"
    dec_text = conn.execute("SELECT text FROM monthly_reports WHERE month = '2026-12'").fetchone()[0]
    assert "desde o último fechamento" in dec_text and "+R$ 2.500,00" in dec_text
