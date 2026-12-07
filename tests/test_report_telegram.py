"""E4: /fechamento e a entrega do fechamento automático pelo laço do bot."""
from datetime import date, datetime, timezone

import pytest

from fin.chat.claude_cli import AiResult
from fin.report import service as sv
from fin.telegram.bot import bot_iteration
from fin.telegram.handlers import AJUDA, handle_update
from tests.factories import add_account, add_history, add_item, add_tx

TODAY = date(2026, 12, 4)
NOW = datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)
GOOD = {"summary": "Mês tranquilo.", "highlights": [], "attention": []}


class FakeAi:
    def __init__(self):
        self.n = 0

    def ask(self, system, prompt, schema):
        self.n += 1
        return AiResult(dict(GOOD), "", 1, 1, 0.0)


class FakeClient:
    def __init__(self, batches=()):
        self.batches = list(batches)
        self.sent, self.actions = [], []

    def get_updates(self, offset, timeout=25):
        return self.batches.pop(0) if self.batches else []

    def send_message(self, chat_id, text, buttons=None):
        self.sent.append(("text", text))
        return 1

    def send_photo(self, chat_id, png, caption=None):
        self.sent.append(("photo", caption))
        return 2

    def send_chat_action(self, chat_id, action="typing"):
        self.actions.append(action)

    def answer_callback(self, callback_id, text):
        pass


def msg(text, chat=7):
    return {"update_id": 1, "message": {"message_id": 1, "chat": {"id": chat}, "text": text}}


@pytest.fixture
def db(conn):
    add_item(conn)
    bank = add_account(conn)
    add_history(conn, bank, {f"2026-{m:02d}": {"Eating out": 100_000} for m in range(4, 12)})
    add_tx(conn, bank, "2026-11-05", "SALARIO", 500_000, category="Salary")
    return conn


def run(conn, text, ai=None, chat=7):
    c = FakeClient()
    handle_update(conn, c, 7, msg(text, chat), TODAY, NOW, conn.commit, ai=ai)
    return c


def test_help_lists_the_command():
    assert "/fechamento" in AJUDA


def test_default_is_previous_month_with_text_and_charts(db):
    ai = FakeAi()
    c = run(db, "/fechamento", ai)
    assert c.actions == ["typing"] and ai.n == 1
    assert c.sent[0][0] == "text" and "Fechamento de novembro/2026" in c.sent[0][1]
    assert "Mês tranquilo." in c.sent[0][1] and [k for k, _ in c.sent[1:]] == ["photo"] * (len(c.sent) - 1)
    assert len(c.sent) >= 3


def test_explicit_month_and_bot_suffix(db):
    c = run(db, "/fechamento@meu_bot 2026-10", FakeAi())
    assert "outubro/2026" in c.sent[0][1]


def test_second_call_comes_from_storage_without_ai(db):
    ai = FakeAi()
    run(db, "/fechamento", ai)
    run(db, "/fechamento 2026-11", ai)
    assert ai.n == 1
    run(db, "/fechamento 2026-11 refazer", ai)
    assert ai.n == 2


@pytest.mark.parametrize("text", ["/fechamento novembro", "/fechamento 2026-13", "/fechamento 2026-10 2026-11"])
def test_bad_arguments_get_usage(db, text):
    c = run(db, text, FakeAi())
    assert len(c.sent) == 1 and "Use /fechamento" in c.sent[0][1]


def test_future_and_empty_months_get_a_message(db):
    assert "ainda não começou" in run(db, "/fechamento 2027-02").sent[0][1]
    assert "Não tenho transações" in run(db, "/fechamento 2025-02").sent[0][1]


def test_other_chats_are_ignored(db):
    ai = FakeAi()
    assert run(db, "/fechamento", ai, chat=999).sent == [] and ai.n == 0


def test_works_without_ai(db):
    c = run(db, "/fechamento", None)
    assert "Sem análise por IA" in c.sent[0][1]


def test_bot_iteration_delivers_the_automatic_closing(db):
    sv.auto_close(db, None, TODAY, NOW)
    db.commit()
    c = FakeClient()
    bot_iteration(db, c, 7, NOW)
    assert c.sent[0][0] == "text" and "Fechamento de novembro/2026" in c.sent[0][1]
    assert any(k == "photo" for k, _ in c.sent)
    n = len(c.sent)
    bot_iteration(db, c, 7, NOW)
    assert len(c.sent) == n  # não repete


NIGHT = datetime(2026, 12, 5, 2, 30, tzinfo=timezone.utc)  # 23:30 de 04/12 em Brasília
MORNING = datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc)  # 07:00 de 05/12


def test_bot_holds_the_overdue_closing_until_quiet_hours_end(db):
    sv.auto_close(db, None, TODAY, NOW)
    db.commit()
    c = FakeClient()
    bot_iteration(db, c, 7, NIGHT)
    assert c.sent == []
    bot_iteration(db, c, 7, MORNING)
    assert "Fechamento de novembro/2026" in c.sent[0][1] and any(k == "photo" for k, _ in c.sent)


def test_manual_command_answers_during_quiet_hours(db):
    c = FakeClient([[msg("/fechamento 2026-11")]])
    bot_iteration(db, c, 7, NIGHT)
    assert "Fechamento de novembro/2026" in c.sent[0][1] and any(k == "photo" for k, _ in c.sent)
