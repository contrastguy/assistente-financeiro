"""E7 no Telegram: /perfil, /carteira, /investir, botões, envio mensal e conferência."""
import json
from datetime import timedelta

import pytest

from fin.chat import context as chat_context
from fin.invest import plan as PL
from fin.invest import profile as P
from fin.telegram import invest as TI
from fin.telegram.handlers import AJUDA, handle_update
from fin.vigia.runner import run_vigia
from tests.factories_invest import NOW, TODAY, household, investment, market, with_profile


class Client:
    def __init__(self):
        self.sent, self.answers, self.edits = [], [], []

    def send_message(self, chat, text, buttons=None):
        self.sent.append((text, buttons))
        return len(self.sent)

    def answer_callback(self, cid, text):
        self.answers.append(text)

    def edit_message_reply_markup(self, chat, mid, buttons=None):
        self.edits.append((mid, buttons))

    def send_chat_action(self, chat, action="typing"):
        pass


@pytest.fixture
def db(conn):
    household(conn)
    market(conn)
    return conn


def say(conn, client, text, chat=7, now=NOW):
    update = {"update_id": 1, "message": {"message_id": 1, "chat": {"id": chat}, "text": text}}
    handle_update(conn, client, 7, update, TODAY, now, conn.commit)
    return client.sent[-1] if client.sent else None


def press(conn, client, data, chat=7, now=NOW, mid=5):
    update = {"update_id": 2, "callback_query": {
        "id": "c", "data": data, "message": {"chat": {"id": chat}, "message_id": mid}}}
    handle_update(conn, client, 7, update, TODAY, now, conn.commit)
    return client.sent[-1] if client.sent else None


def datas(buttons):
    return [d for row in buttons or [] for _, d in row]


def count(conn, table):
    return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


# --- /perfil ---

def test_questionnaire_saves_only_on_the_save_button(db):
    c = Client()
    text, buttons = say(db, c, "/perfil")
    assert "1/5" in text and len(datas(buttons)) == 4
    for i in range(5):
        text, buttons = press(db, c, datas(buttons)[2])
    assert "moderado" in text and "10/15" in text and count(db, "investor_profiles") == 0
    assert datas(buttons)[0] == "pfs:22222"
    text, _ = press(db, c, datas(buttons)[0])
    assert P.current(db).level == "moderado" and "/investir" in text


def test_profile_shows_what_is_saved_and_can_be_redone(db):
    with_profile(db)
    c = Client()
    text, buttons = say(db, c, "/perfil")
    assert "moderado" in text and datas(buttons) == ["pf:"]
    text, _ = press(db, c, "pf:")
    assert "1/5" in text


def test_cancel_saves_nothing(db):
    c = Client()
    press(db, c, "pfx")
    assert count(db, "investor_profiles") == 0 and "nada foi salvo" in c.sent[-1][0].lower()


@pytest.mark.parametrize("data", ["pf:9", "pfs:12", "pf:123456", "pfs:abcde", "pl:ok:x", "pl:zz:1"])
def test_garbage_in_a_button_changes_nothing(db, data):
    c = Client()
    press(db, c, data)
    assert count(db, "investor_profiles") == 0 and count(db, "invest_plans") == 0


def test_other_chats_get_nothing(db):
    c = Client()
    say(db, c, "/perfil", chat=999)
    press(db, c, "pfs:22222", chat=999)
    assert c.sent == [] and c.answers == [] and count(db, "investor_profiles") == 0


# --- /investir ---

@pytest.mark.parametrize("typed, cents", [
    ("1000", 100_000), ("1.000", 100_000), ("1000,50", 100_050), ("R$ 2.500,00", 250_000),
    ("1000.5", 100_050), ("mil", None), ("", None), ("-5", None),
])
def test_parse_money(typed, cents):
    assert TI.parse_money(typed) == cents


def test_investir_needs_profile_and_value(db):
    c = Client()
    assert "/perfil" in say(db, c, "/investir 1000")[0]
    with_profile(db)
    assert "/investir 1000" in say(db, c, "/investir")[0]
    assert "/investir 1000" in say(db, c, "/investir muito")[0]
    assert count(db, "invest_plans") == 0


def start(db, c, amount="5000"):
    with_profile(db)
    text, buttons = say(db, c, f"/investir {amount}")
    return text, buttons, datas(buttons)[0].split(":")[2]


def test_plan_approve_checklist_done(db):
    c = Client()
    text, buttons, pid = start(db, c)
    assert "R$ 5.000,00" in text and datas(buttons) == [f"pl:ok:{pid}", f"pl:adj:{pid}",
                                                        f"pl:no:{pid}"]
    text, buttons = press(db, c, f"pl:ok:{pid}")
    assert "Checklist" in text and PL.get(db, int(pid))["status"] == "approved"
    first, total = datas(buttons)[0], len(datas(buttons))
    press(db, c, first, mid=9)
    assert "Anotado" in c.answers[-1]
    mid, left = c.edits[-1]
    assert mid == 9 and len(datas(left)) == total - 1 and first not in datas(left)
    assert "Checklist" in say(db, c, "/investir")[0]  # reabre o que falta


def test_cancel_plan(db):
    c = Client()
    _, _, pid = start(db, c)
    press(db, c, f"pl:no:{pid}")
    assert PL.get(db, int(pid))["status"] == "cancelled"
    press(db, c, f"pl:ok:{pid}")
    assert "cancelado" in c.answers[-1]


def test_adjust_replaces_the_plan_without_that_class(db):
    c = Client()
    _, _, pid = start(db, c)
    text, buttons = press(db, c, f"pl:adj:{pid}")
    assert f"pl:x:{pid}:acoes" in datas(buttons)
    text, buttons = press(db, c, f"pl:x:{pid}:acoes")
    new = int(datas(buttons)[0].split(":")[2])
    assert "BOVA11" not in text and "Ações Brasil" in text
    assert PL.get(db, int(pid))["status"] == "cancelled"
    assert json.loads(PL.get(db, new)["excluded_json"]) == ["acoes"]


# --- envio mensal ---

def test_auto_is_turned_on_only_by_button_and_off_by_command(db):
    with_profile(db)
    c = Client()
    text, buttons = say(db, c, "/investir auto 500")
    assert datas(buttons) == ["pl:auto:50000"] and TI.auto_amount(db) is None
    press(db, c, "pl:auto:50000")
    assert TI.auto_amount(db) == 50_000
    say(db, c, "/investir auto off")
    assert TI.auto_amount(db) is None


def test_monthly_plan_is_queued_once_with_buttons_and_respects_quiet_hours(db):
    with_profile(db)
    assert TI.monthly(db, TODAY, NOW) is False  # desligado
    TI.set_auto(db, 50_000)
    assert TI.monthly(db, TODAY, NOW) is True
    assert TI.monthly(db, TODAY, NOW) is False  # uma vez por mês
    [row] = db.execute("SELECT text, buttons_json, urgency FROM outbox").fetchall()
    assert "R$ 500,00" in row["text"] and "pl:ok:" in row["buttons_json"]
    assert row["urgency"] == "immediate"
    assert db.execute("SELECT origin, status FROM invest_plans").fetchone()[:] == ("mensal", "proposed")


def test_monthly_without_profile_does_nothing(db):
    TI.set_auto(db, 50_000)
    assert TI.monthly(db, TODAY, NOW) is False and count(db, "outbox") == 0


def test_cli_closing_triggers_the_monthly_plan(db, tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from fin import cli
    with_profile(db)
    TI.set_auto(db, 50_000)
    db.commit()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FIN_DB_PATH", str(tmp_path / "fin.db"))
    monkeypatch.setattr(cli, "_today", lambda: TODAY)
    monkeypatch.setattr(cli, "_now_utc", lambda: NOW)
    result = CliRunner().invoke(cli.app, ["fechamento", "--auto", "--sem-ia"])
    assert result.exit_code == 0, result.output
    assert count(db, "invest_plans") == 1 and "plano" in result.output.lower()


# --- conferência pelo Vigia ---

def test_vigia_tells_when_the_purchase_shows_up(db):
    c = Client()
    _, _, pid = start(db, c)
    press(db, c, f"pl:ok:{pid}")
    item = db.execute("SELECT id, amount_cents FROM invest_items WHERE product = 'BOVA11'").fetchone()
    press(db, c, f"pl:done:{item['id']}")
    run_vigia(db, NOW)  # primeira rodada: base
    investment(db, "ETF", "ETF", "iShares", item["amount_cents"], code="BOVA11")
    run_vigia(db, NOW + timedelta(days=1))
    texts = [r[0] for r in db.execute("SELECT text FROM outbox")]
    assert sum("apareceu na sua carteira" in t for t in texts) == 1


# --- carteira, ajuda e conversa ---

def test_carteira_command(db):
    c = Client()
    assert "/perfil" in say(db, c, "/carteira")[0]
    with_profile(db)
    assert "Carteira sugerida" in say(db, c, "/carteira")[0]


def test_help_and_chat_know_the_new_commands(db):
    assert all(x in AJUDA for x in ("/perfil", "/carteira", "/investir"))
    assert "Não recomende comprar ativos" not in chat_context.SYSTEM_PROMPT
    assert "/investir" in chat_context.SYSTEM_PROMPT
    with_profile(db)
    snapshot = chat_context.build_snapshot(db, TODAY, NOW)
    assert "perfil moderado" in snapshot and "IPCA+ 30%" in snapshot
