from datetime import date, datetime, timezone

from fin.telegram.handlers import handle_update
from tests.factories import add_account, add_item, add_tx

TODAY = date(2026, 11, 10)
NOW = datetime(2026, 11, 10, 15, 0, tzinfo=timezone.utc)


class FakeClient:
    def __init__(self):
        self.sent = []
        self.answers = []

    def send_message(self, chat_id, text, buttons=None):
        self.sent.append((chat_id, text))
        return 1

    def answer_callback(self, callback_id, text):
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
    assert "R$ 40.116,74" in text
    assert "limite disponível R$ 1.000,00 de R$ 3.000,00" in text


def test_saldo_empty(conn):
    assert run(conn, msg("/saldo")).sent[0][1] == "Nenhuma conta."


def test_gastos_month_argument_and_invalid(conn):
    assert "Gastos de 10/2026:" in run(conn, msg("/gastos 2026-10")).sent[0][1]
    assert "Mês inválido" in run(conn, msg("/gastos 2026-13")).sent[0][1]


def test_gastos_default_month_and_total(conn):
    add_item(conn)
    a = add_account(conn)
    add_tx(conn, a, "2026-11-03", "mercado", -2500, category="Groceries")
    text = run(conn, msg("/gastos")).sent[0][1]
    assert text.startswith("Gastos de 11/2026:")
    assert "Total: R$ 25,00" in text


def test_gastos_empty_total_zero(conn):
    assert "Total: R$ 0,00" in run(conn, msg("/gastos")).sent[0][1]


def test_faturas(conn):
    assert run(conn, msg("/faturas")).sent[0][1] == "Nenhuma fatura a vencer."
    add_item(conn)
    k = add_account(conn, "VISA", type="CREDIT", subtype="CREDIT_CARD")
    from tests.factories import add_bill
    add_bill(conn, k, "2026-11-20", 123456)
    text = run(conn, msg("/faturas")).sent[0][1]
    assert "20/11/2026" in text and "VISA" in text and "R$ 1.234,56" in text


def test_status_uses_bank_account_names(conn):
    add_item(conn, "it1", level="OK", message="ok")
    add_account(conn, "Banco Bradesco")
    add_account(conn, "VISA SIGNATURE", type="CREDIT", subtype="CREDIT_CARD")
    conn.execute("update items set consent_expires_at = '2027-01-15T12:00:00Z'")
    add_item(conn, "old", active=0)
    text = run(conn, msg("/status")).sent[0][1]
    assert "Banco Bradesco" in text and "MeuPluggy" not in text
    assert "OK" in text and "consentimento até 15/01/2027" in text
    assert len(text.splitlines()) == 1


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
