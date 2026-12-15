from datetime import date, datetime, timedelta, timezone

from fin.telegram.handlers import handle_update
from tests.factories import add_account, add_item, add_tx

TODAY = date(2026, 11, 10)
NOW = datetime(2026, 11, 10, 15, 0, tzinfo=timezone.utc)


class FakeClient:
    def __init__(self):
        self.sent = []
        self.answers = []
        self.cleared = []
        self.last_buttons = None
        self.fail_answer = False

    def edit_message_reply_markup(self, chat_id, message_id):
        self.cleared.append((chat_id, message_id))

    def send_message(self, chat_id, text, buttons=None):
        self.sent.append((chat_id, text))
        self.last_buttons = buttons
        return 1

    def answer_callback(self, callback_id, text):
        if self.fail_answer:
            from fin.telegram.client import TelegramError
            raise TelegramError("answerCallbackQuery", 500, "boom")
        self.answers.append((callback_id, text))


def msg(text, chat=7, n=1):
    return {"update_id": n, "message": {"message_id": 1, "chat": {"id": chat}, "text": text}}


def cb(data, chat=7, cid="cb1"):
    return {"update_id": 2, "callback_query": {"id": cid, "data": data,
            "message": {"chat": {"id": chat}, "message_id": 9}}}


def run(conn, update):
    c = FakeClient()
    handle_update(conn, c, 7, update, TODAY, NOW)
    return c


def open_details(conn, c, today=TODAY):
    """Aperta o botão 'Ver detalhes' da última mensagem e devolve o texto enviado."""
    data = next(b[1] for row in (c.last_buttons or []) for b in row if b[1].startswith("dt:"))
    before = len(c.sent)
    handle_update(conn, c, 7, cb(data), today, NOW)
    assert len(c.sent) == before + 1
    return c.sent[-1][1]


def add_alert(conn, silenceable=1, rule="r1", target="t1"):
    cur = conn.execute(
        "insert into alerts(key, rule, target, urgency, text, status, silenceable, created_at)"
        " values (?, ?, ?, 'digest', 'x', 'queued', ?, '2026-11-10T12:00:00+00:00')",
        (f"{rule}:{target}:{silenceable}", rule, target, silenceable))
    return cur.lastrowid


def test_other_chat_ignored(conn):
    aid = add_alert(conn)
    c = FakeClient()
    handle_update(conn, c, 7, msg("/saldo", chat=999), TODAY, NOW)
    handle_update(conn, c, 7, cb(f"sup:{aid}", chat=999), TODAY, NOW)
    assert c.sent == [] and c.answers == []
    assert conn.execute("select count(*) from alert_suppressions").fetchone()[0] == 0


def test_message_without_text_ignored(conn):
    c = run(conn, {"update_id": 1, "message": {"message_id": 1, "chat": {"id": 7}}})
    assert c.sent == [] and c.answers == []


def test_saldo_lists_accounts_and_card_limit(conn):
    add_item(conn)
    a = add_account(conn, "Conta Corrente")
    k = add_account(conn, "VISA", type="CREDIT", subtype="CREDIT_CARD")
    conn.execute("update accounts set balance_cents = 4011674 where id = ?", (a,))
    conn.execute("update accounts set balance_cents = -50000, available_limit_cents = 100000,"
                 " credit_limit_cents = 300000 where id = ?", (k,))
    text = run(conn, msg("/saldo")).sent[0][1]
    assert text.startswith("<b>Você tem R$ 40.116,74 em contas e R$ 500,00 em faturas de cartão.</b>")
    assert "Conta Corrente" in text and "40.116,74" in text
    assert "1.000,00  33%" in text  # limite livre, com a porcentagem
    assert len(text) < 1200


def test_saldo_empty(conn):
    assert run(conn, msg("/saldo")).sent[0][1] == "Nenhuma conta."


def test_gastos_month_argument_and_invalid(conn):
    assert "10/2026" in run(conn, msg("/gastos 2026-10")).sent[0][1]
    assert "Mês inválido" in run(conn, msg("/gastos 2026-13")).sent[0][1]


def test_gastos_default_month_and_total(conn):
    add_item(conn)
    a = add_account(conn)
    add_tx(conn, a, "2026-11-03", "mercado", -2500, category="Groceries")
    text = run(conn, msg("/gastos")).sent[0][1]
    assert text.startswith("<b>Você gastou R$ 25,00 em 11/2026")
    assert "Groceries" in text and "100%" in text


def test_gastos_empty_total_zero(conn):
    text = run(conn, msg("/gastos")).sent[0][1]
    assert text == "Sem gastos em 11/2026."


def test_faturas(conn):
    assert run(conn, msg("/faturas")).sent[0][1] == "Nenhuma fatura a vencer."
    add_item(conn)
    k = add_account(conn, "VISA", type="CREDIT", subtype="CREDIT_CARD")
    from tests.factories import add_bill
    add_bill(conn, k, "2026-11-20", 123456)
    text = run(conn, msg("/faturas")).sent[0][1]
    assert text.startswith("<b>") and "R$ 1.234,56" in text
    assert "20/11" in text and "VISA" in text and "10 dias" in text


def test_status_uses_bank_account_names(conn):
    add_item(conn, "it1", level="OK", message="ok")
    add_account(conn, "Banco Bradesco")
    add_account(conn, "VISA SIGNATURE", type="CREDIT", subtype="CREDIT_CARD")
    conn.execute("update items set consent_expires_at = '2027-01-15T12:00:00Z'")
    add_item(conn, "old", active=0)
    text = run(conn, msg("/status")).sent[0][1]
    assert "Banco Bradesco" in text and "MeuPluggy" not in text
    assert "✅" in text and "consentimento até 15/01/2027" in text
    assert len([l for l in text.splitlines() if "Banco Bradesco" in l]) == 1


def test_ajuda_and_start(conn):
    for cmd in ("/ajuda", "/start"):
        text = run(conn, msg(cmd)).sent[0][1]
        for c in ("/saldo", "/gastos [AAAA-MM]", "/faturas", "/status", "/ajuda"):
            assert c in text


def test_suppress_button(conn):
    aid = add_alert(conn, silenceable=1)
    c = run(conn, cb(f"sup:{aid}"))
    assert "Ok, não aviso mais" in c.answers[0][1]
    assert [tuple(r) for r in conn.execute("select rule, target from alert_suppressions")] == [("r1", "t1")]
    run(conn, cb(f"sup:{aid}"))  # repetir não falha
    assert conn.execute("select count(*) from alert_suppressions").fetchone()[0] == 1


def test_suppress_not_silenceable_or_missing(conn):
    aid = add_alert(conn, silenceable=0)
    for data in (f"sup:{aid}", "sup:9999", "sup:abc"):
        c = run(conn, cb(data))
        assert c.answers[0][1] == "Esse aviso não pode ser silenciado."
    assert conn.execute("select count(*) from alert_suppressions").fetchone()[0] == 0


def test_command_with_bot_suffix(conn):
    assert run(conn, msg("/saldo@finbot")).sent[0][1] == "Nenhuma conta."


def test_free_text_reply(conn):
    text = run(conn, msg("oi tudo bem?")).sent[0][1]
    assert text == "Ainda não converso livremente (vem na próxima etapa). Comandos: /ajuda"


# --- E2 Task 3: /orcamento ---

def _history(conn):
    from tests.factories import add_history
    add_item(conn)
    acc = add_account(conn)
    months = {m: {"Restaurantes": 10000, "Mercado": 50000}
              for m in ["2026-04", "2026-05", "2026-06", "2026-07", "2026-08", "2026-09",
                        "2026-10"]}
    add_history(conn, acc, months)
    return acc


def test_orcamento_lists_pct_and_flag(conn):
    acc = _history(conn)
    add_tx(conn, acc, "2026-11-03", "x", -12000, category="Restaurantes")
    add_tx(conn, acc, "2026-11-03", "y", -5000, category="Mercado")
    text = run(conn, msg("/orcamento")).sent[0][1]
    assert text.startswith("<b>1 categoria estourou o orçamento de 11/2026")
    assert "Restaurantes" in text and "120%" in text
    assert "Mercado" not in text  # o que está tranquilo fica só nos detalhes


def test_orcamento_marks_manual_adjustment(conn):
    from fin.organizer.budget import set_override
    _history(conn)
    set_override(conn, "Restaurantes", 80000)
    c = run(conn, msg("/orcamento"))
    assert "Restaurantes" in open_details(conn, c) and "ajustado" in c.sent[-1][1]


def test_orcamento_invalid_month_and_no_history_and_help(conn):
    assert run(conn, msg("/orcamento 2026-13")).sent[0][1] == "Mês inválido. Use /orcamento AAAA-MM."
    assert "histórico suficiente" in run(conn, msg("/orcamento")).sent[0][1]
    assert "/orcamento" in run(conn, msg("/ajuda")).sent[0][1]


# --- E2 Task 6: botões Salvar / Cancelar ---

def _proposal(conn, kind="set_budget", **payload):
    from fin.chat import proposals as pr
    _history(conn)
    raw = {"kind": kind, **(payload or {"category": "Restaurantes", "amount_cents": 80000})}
    return pr.create(conn, pr.parse_proposal(conn, raw), NOW, TODAY)


def test_save_button_writes_once_and_clears_buttons(conn):
    from fin.organizer.budget import overrides
    pid = _proposal(conn)
    c = run(conn, cb(f"pr:ok:{pid}"))
    assert overrides(conn) == {"Restaurantes": 80000}
    assert "Salvo" in c.answers[0][1] and c.cleared == [(7, 9)]
    c2 = run(conn, cb(f"pr:ok:{pid}"))
    assert "já foi decidida" in c2.answers[0][1] and overrides(conn) == {"Restaurantes": 80000}


def test_cancel_button(conn):
    from fin.organizer.budget import overrides
    pid = _proposal(conn)
    c = run(conn, cb(f"pr:no:{pid}"))
    assert c.answers[0][1] == "Cancelado." and overrides(conn) == {}
    assert "já foi decidida" in run(conn, cb(f"pr:ok:{pid}")).answers[0][1]


def test_expired_proposal_button(conn):
    from fin.chat import proposals as pr
    from fin.organizer.budget import overrides
    pid = _proposal(conn)
    c = FakeClient()
    handle_update(conn, c, 7, cb(f"pr:ok:{pid}"), TODAY, NOW + pr.TTL + timedelta(minutes=1))
    assert "expirou" in c.answers[0][1] and overrides(conn) == {}


def test_garbage_proposal_ids_write_nothing(conn):
    for data in ("pr:ok:abc", "pr:ok:", "pr:xx:1", "pr:ok:1:2", "pr:ok:999", "pr:no:-1"):
        c = run(conn, cb(data))
        assert len(c.answers) == 1
    assert conn.execute("select count(*) from budget_overrides").fetchone()[0] == 0


def test_proposal_callback_from_other_chat_ignored(conn):
    from fin.organizer.budget import overrides
    pid = _proposal(conn)
    c = run(conn, cb(f"pr:ok:{pid}", chat=999))
    assert c.answers == [] and c.cleared == [] and overrides(conn) == {}


def test_proposal_survives_answer_callback_failure(conn):
    from fin.organizer.budget import overrides
    pid = _proposal(conn)
    c = FakeClient()
    c.fail_answer = True
    handle_update(conn, c, 7, cb(f"pr:ok:{pid}"), TODAY, NOW)
    assert overrides(conn) == {"Restaurantes": 80000}


# --- E2 Task 10: texto livre com IA ---

class _Ai:
    def __init__(self, result):
        self.result = result
        self.calls = 0

    def ask(self, system, prompt, schema):
        self.calls += 1
        return self.result


def _run_ai(conn, update, ai):
    c = FakeClient()
    c.actions = []
    c.buttons = []

    def send_message(chat_id, text, buttons=None):
        c.sent.append((chat_id, text))
        c.buttons.append(buttons)
        return 55

    c.send_message = send_message
    c.send_chat_action = lambda chat, action: c.actions.append(action)
    handle_update(conn, c, 7, update, TODAY, NOW, ai=ai)
    return c


def test_free_text_with_ai_sends_typing_and_reply(conn):
    from fin.chat.claude_cli import AiResult
    ai = _Ai(AiResult({"reply": "oi!", "proposal": None, "query": None}, "oi!"))
    c = _run_ai(conn, msg("oi tudo bem?"), ai)
    assert c.actions == ["typing"] and c.sent == [(7, "oi!")] and c.buttons == [None]


def test_free_text_proposal_gets_save_cancel_buttons_and_message_id(conn):
    from fin.chat.claude_cli import AiResult
    _history(conn)
    prop = {"kind": "set_budget", "category": "Restaurantes", "amount_cents": 80000}
    ai = _Ai(AiResult({"reply": "Posso ajustar.", "proposal": prop, "query": None}, "Posso ajustar."))
    c = _run_ai(conn, msg("aumenta restaurantes para 800"), ai)
    pid = conn.execute("select id from proposals").fetchone()[0]
    assert c.buttons == [[[("Salvar ✅", f"pr:ok:{pid}"), ("Cancelar", f"pr:no:{pid}")]]]
    assert "para R$ 800,00 (ajuste manual)" in c.sent[0][1]
    assert conn.execute("select telegram_message_id from proposals").fetchone()[0] == 55


def test_free_text_from_other_chat_never_calls_ai(conn):
    ai = _Ai(None)
    _run_ai(conn, msg("oi", chat=999), ai)
    assert ai.calls == 0


def test_commands_never_call_ai(conn):
    ai = _Ai(None)
    _run_ai(conn, msg("/saldo"), ai)
    assert ai.calls == 0


# --- vigias criados pelo chat: /vigias e botão de remover ---

def test_vigias_empty_hint_and_help_entry(conn):
    assert "Você ainda não tem vigias" in run(conn, msg("/vigias")).sent[0][1]
    assert "/vigias" in run(conn, msg("/ajuda")).sent[0][1]


def test_vigias_lists_progress_with_remove_buttons(conn):
    from fin.organizer import watch
    acc = _history(conn)
    watch.add_rule(conn, "category", "Restaurantes", 30000, "month")
    watch.add_rule(conn, "merchant", "uber", 10000, "week")
    add_tx(conn, acc, "2026-11-03", "x", -7500, category="Restaurantes")
    c = run(conn, msg("/vigias@finbot"))
    lines = c.sent[0][1].splitlines()
    assert lines[1] == "1. Restaurantes: R$ 75,00 de R$ 300,00 no mês (25%)"
    assert lines[2] == "2. gasto com 'uber': R$ 0,00 de R$ 100,00 na semana (0%)"
    assert c.last_buttons == [[("🗑 1", "wr:1"), ("🗑 2", "wr:2")]]


def test_remove_watch_button_removes_once_and_clears_buttons(conn):
    from fin.organizer import watch
    watch.add_rule(conn, "category", "Restaurantes", 30000, "month")
    c = run(conn, cb("wr:1"))
    assert c.answers[0][1] == "Vigia removido." and watch.list_rules(conn) == []
    assert c.cleared == [(7, 9)]
    assert run(conn, cb("wr:1")).answers[0][1] == "Esse vigia já foi removido."


def test_remove_watch_garbage_and_other_chat(conn):
    from fin.organizer import watch
    watch.add_rule(conn, "category", "Restaurantes", 30000, "month")
    assert run(conn, cb("wr:abc")).answers[0][1] == "Vigia inválido."
    assert run(conn, cb("wr:")).answers[0][1] == "Vigia inválido."
    c = run(conn, cb("wr:1", chat=999))
    assert c.answers == [] and len(watch.list_rules(conn)) == 1


def test_saldo_disambiguates_duplicate_names_and_tags_weights(conn):
    add_item(conn)
    add_account(conn, name="Banco X", subtype="CHECKING_ACCOUNT")
    b = add_account(conn, name="Banco X", subtype="SAVINGS_ACCOUNT")
    c = add_account(conn, name="Cartão da mãe", type="CREDIT", subtype="CREDIT_CARD")
    conn.execute("insert into account_weights values (?, 0, 'x')", (c,))
    conn.execute("insert into account_weights values (?, 30, 'x')", (b,))
    text = run(conn, msg("/saldo")).sent[0][1]
    assert "X corrente" in text and "X poupança*" in text
    assert "Cartão da mãe*" in text and "* compartilhada" in text


def _e3_world(conn):
    from test_market import Http
    from fin.market import refresh
    from fin.organizer import goals as G
    add_item(conn)
    card = add_account(conn, name="Cartão", type="CREDIT", subtype="CREDIT_CARD")
    sav = add_account(conn, name="Poupança", subtype="SAVINGS_ACCOUNT")
    conn.execute("UPDATE accounts SET balance_cents = 300000 WHERE id = ?", (sav,))
    for d, desc, cents, tail, n in [("2026-11-05", "NETFLIX", -5000, "1234", None),
                                    ("2026-11-06", "LOJA X Parcela 2/6", -10000, "8670", 2)]:
        t = add_tx(conn, card, d, desc, cents, category="Compras",
                   total_installments=6 if n else None, installment_number=n)
        conn.execute("INSERT INTO transaction_cards VALUES (?, ?)", (t, tail))
    refresh.refresh(conn, NOW, date(2026, 12, 2), Http())
    G.upsert(conn, "Viagem", 1_000_000, "2027-12", None, 1, [sav], NOW)


def test_new_commands_listed_in_help(conn):
    text = run(conn, msg("/ajuda")).sent[0][1]
    for cmd in ("/metas", "/parcelas", "/cartoes", "/mercado"):
        assert cmd in text


def test_mercado_command_shows_sources_and_dates(conn):
    _e3_world(conn)
    c = FakeClient()
    handle_update(conn, c, 7, msg("/mercado"), date(2026, 12, 2), NOW)
    text = c.sent[0][1]
    assert ".." not in text
    assert text.startswith("<b>CDI 13,65% a.a.") and "BCB/SGS" in text and "01/12" in text
    assert "Tesouro Selic" in open_details(conn, c, date(2026, 12, 2))


def test_metas_command_lists_progress_and_points_to_chat(conn):
    _e3_world(conn)
    c = FakeClient()
    handle_update(conn, c, 7, msg("/metas"), date(2026, 12, 2), NOW)
    text = c.sent[0][1]
    assert "Viagem" in text and "R$ 3.000,00 de R$ 10.000,00" in text and "30%" in text
    assert "Premissas e fontes" not in text and "Premissas e fontes" in open_details(
        conn, c, date(2026, 12, 2))
    assert "diga na conversa" in text
    assert c.last_buttons is None  # remover meta é por proposta na conversa, não por botão


def test_metas_command_empty_and_without_market(conn):
    add_item(conn)
    assert "ainda não tem metas" in run(conn, msg("/metas")).sent[0][1]


def test_parcelas_and_cartoes_commands(conn):
    _e3_world(conn)
    c = FakeClient()
    handle_update(conn, c, 7, msg("/parcelas"), date(2026, 12, 2), NOW)
    handle_update(conn, c, 7, msg("/cartoes"), date(2026, 11, 20), NOW)
    assert "R$ 100,00" in c.sent[0][1] and "LOJA X" in c.sent[0][1]
    cards = c.sent[1][1]
    assert "cartão 1 · 1234" in cards and "cartão 2 · 8670" in cards
    assert "não é meu" in cards  # a dica de como marcar
    assert "NETFLIX" in open_details(conn, c, date(2026, 11, 20))


def test_cartoes_without_tails_explains(conn):
    add_item(conn)
    add_account(conn, name="Cartão", type="CREDIT", subtype="CREDIT_CARD")
    assert "Ainda não identifiquei" in run(conn, msg("/cartoes")).sent[0][1]


class PhotoClient(FakeClient):
    def __init__(self, fail=False):
        super().__init__()
        self.photos, self.fail = [], fail

    def send_photo(self, chat_id, png, caption=None):
        if self.fail:
            from fin.telegram.client import TelegramError
            raise TelegramError("sendPhoto", 400, "bad")
        self.photos.append((chat_id, png[:8]))
        return 2


def test_metas_sends_progress_chart_after_text(conn):
    _e3_world(conn)
    c = PhotoClient()
    handle_update(conn, c, 7, msg("/metas"), date(2026, 12, 2), NOW)
    assert "1. Viagem" in c.sent[0][1] and c.photos == [(7, b"\x89PNG\r\n\x1a\n")]


def test_metas_chart_failure_is_ignored_and_no_goals_means_no_chart(conn):
    _e3_world(conn)
    c = PhotoClient(fail=True)
    handle_update(conn, c, 7, msg("/metas"), date(2026, 12, 2), NOW)
    assert "1. Viagem" in c.sent[0][1] and c.photos == []
    empty = PhotoClient()
    from fin.db import connect, migrate
    handle_update(conn, empty, 7, msg("/saldo"), date(2026, 12, 2), NOW)
    assert empty.photos == []


def test_free_text_reply_chart_is_sent_after_the_message(conn):
    from fin.chat import claude_cli as cc
    _e3_world(conn)

    class Ai:
        def __init__(self):
            self.n = 0

        def ask(self, system, prompt, schema):
            self.n += 1
            calc = {"kind": "what_if", "mode": "aporte", "amount_cents": 50_000, "category": None,
                    "from_product": None, "to_product": "tesouro_selic", "pct_cdi": None,
                    "years": [5]} if self.n == 1 else None
            return cc.AiResult({"reply": "ok", "proposal": None, "query": None, "calc": calc}, "ok")

    c = PhotoClient()
    c.send_chat_action = lambda chat, action: None
    handle_update(conn, c, 7, msg("e se eu guardar 500?"), date(2026, 12, 2), NOW, ai=Ai())
    assert c.sent and c.photos == [(7, b"\x89PNG\r\n\x1a\n")]
