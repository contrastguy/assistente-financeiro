"""Documento e foto no Telegram: roteamento, OFX com botões e privacidade."""
import logging
from datetime import date, datetime, timedelta, timezone

import pytest

from fin.chat.claude_cli import AiResult
from fin.ofx_import import import_statement, parse_statement, preview
from fin.telegram import files as tf
from fin.telegram.client import TelegramError
from fin.telegram.handlers import AJUDA, LIVRE, handle_update
from tests import sample_files as s
from tests.factories import add_account, add_item, add_tx

TODAY = date(2026, 12, 7)
NOW = datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc)


class Client:
    def __init__(self, data=b"", error=None):
        self.data, self.error = data, error
        self.sent, self.buttons, self.answers, self.cleared = [], [], [], []
        self.actions, self.downloads = [], []

    def download_file(self, file_id, max_bytes):
        self.downloads.append((file_id, max_bytes))
        if self.error:
            raise self.error
        return self.data

    def send_message(self, chat_id, text, buttons=None):
        self.sent.append(text)
        self.buttons.append(buttons)
        return 55

    def send_chat_action(self, chat_id, action):
        self.actions.append(action)

    def answer_callback(self, callback_id, text):
        self.answers.append(text)

    def edit_message_reply_markup(self, chat_id, message_id):
        self.cleared.append(message_id)


class Ai:
    def __init__(self, reply="resumo do arquivo", proposal=None):
        self.result = AiResult({"reply": reply, "proposal": proposal, "query": None, "calc": None},
                               reply)
        self.calls = []

    def ask(self, system, prompt, schema, images=()):
        self.calls.append((prompt, images))
        return self.result


@pytest.fixture(autouse=True)
def _clear_pending():
    tf.PENDING.clear()


@pytest.fixture
def db(conn):
    add_item(conn)
    add_account(conn, name="Banco A", tail="1234")
    add_account(conn, name="Banco B", tail="5678")
    add_account(conn, name="Cartão C", type="CREDIT", subtype="CREDIT_CARD", tail="1234")
    return conn


def doc(name="a.pdf", mime="", size=100, caption=None, chat=7):
    message = {"message_id": 1, "chat": {"id": chat},
               "document": {"file_id": "F1", "file_name": name, "mime_type": mime,
                            "file_size": size}}
    if caption:
        message["caption"] = caption
    return {"update_id": 1, "message": message}


def photo(caption=None):
    message = {"message_id": 1, "chat": {"id": 7}, "photo": [
        {"file_id": "small", "width": 90, "height": 90, "file_size": 10},
        {"file_id": "big", "width": 1280, "height": 960, "file_size": 90},
        {"file_id": "mid", "width": 320, "height": 240, "file_size": 40}]}
    if caption:
        message["caption"] = caption
    return {"update_id": 1, "message": message}


def press(data, chat=7):
    return {"update_id": 2, "callback_query": {"id": "cb", "data": data,
            "message": {"chat": {"id": chat}, "message_id": 9}}}


def run(db, client, update, ai=None, now=NOW, **kw):
    handle_update(db, client, 7, update, TODAY, now, ai=ai, **kw)
    return client


def tx_count(db):
    return db.execute("SELECT count(*) FROM transactions").fetchone()[0]


# --- roteamento ---

def test_photo_uses_the_largest_size_and_goes_as_image(db):
    ai = Ai()
    c = run(db, Client(s.JPEG), photo("quanto foi?"), ai)
    assert c.downloads == [("big", 20 * 1024 * 1024)] and set(c.actions) == {"typing"}
    prompt, images = ai.calls[0]
    assert images[0].media_type == "image/jpeg" and prompt.rstrip().endswith("quanto foi?")
    assert c.sent == ["resumo do arquivo"]


def test_pdf_without_caption_is_summarized(db):
    ai = Ai()
    run(db, Client(s.pdf_text("FATURA EXEMPLO total R$ 99,00")), doc(), ai)
    assert "FATURA EXEMPLO" in ai.calls[0][0] and "Resuma o arquivo" in ai.calls[0][0]


def test_encrypted_pdf_uses_the_configured_passwords(db):
    data = s.pdf_encrypted("abc123", "Extrato protegido de exemplo")
    ai = Ai()
    c = run(db, Client(data), doc(), ai)
    assert "FIN_PDF_SENHAS" in c.sent[0] and ai.calls == []
    run(db, Client(data), doc(), ai, pdf_passwords=("abc123",))
    assert "Extrato protegido" in ai.calls[0][0] and "abc123" not in ai.calls[0][0]


@pytest.mark.parametrize("name,data", [
    ("a.csv", b"data;valor\n2026-12-01;-5,00\n"), ("a.txt", b"anotacao valor 5,00"),
    ("a.xlsx", s.xlsx([["valor", "5,00"]])),
])
def test_spreadsheets_and_text(db, name, data):
    ai = Ai()
    run(db, Client(data), doc(name), ai)
    assert "5,00" in ai.calls[0][0]


def test_receipt_proposal_has_buttons_and_writes_only_on_click(db):
    ai = Ai(proposal={"kind": "add_transaction", "account": "Banco A", "date": "2026-12-05",
                      "amount_cents": 500, "direction": "saida", "description": "Padaria"})
    c = run(db, Client(s.JPEG), photo(), ai)
    ok = c.buttons[-1][0][0][1]
    assert ok.startswith("pr:ok:") and tx_count(db) == 0
    run(db, Client(), press(ok), ai)
    assert tx_count(db) == 1


def test_unsupported_type_lists_formats(db):
    c = run(db, Client(b"PK\x03\x04"), doc("a.docx"), Ai())
    assert "PDF" in c.sent[0] and "OFX" in c.sent[0]


def test_video_lists_formats_without_downloading(db):
    update = {"update_id": 1, "message": {"chat": {"id": 7}, "video": {"file_id": "v"}}}
    c = run(db, Client(), update, Ai())
    assert "PDF" in c.sent[0] and c.downloads == []


def test_too_big_is_refused_before_downloading(db):
    c = run(db, Client(), doc(size=21 * 1024 * 1024), Ai())
    assert "20 MB" in c.sent[0] and c.downloads == []


def test_download_failure(db):
    c = run(db, Client(error=TelegramError("getFile", 400, "x")), doc(), Ai())
    assert "Não consegui baixar" in c.sent[0]


def test_without_ai(db):
    assert run(db, Client(s.JPEG), photo()).sent == [LIVRE]


def test_other_chat_is_ignored(db):
    c = run(db, Client(s.JPEG), doc(chat=999), Ai())
    assert c.sent == [] and c.downloads == []


def test_nothing_from_the_file_in_logs_or_database(db, caplog):
    secret = "PALAVRAUNICA"
    with caplog.at_level(logging.DEBUG, logger="fin"):
        run(db, Client(f"conteudo {secret}".encode()), doc("a.txt"), Ai())
        run(db, Client(f"%PDF {secret}".encode()), doc(f"{secret}.pdf"), Ai())
    assert secret not in caplog.text
    for table in ("chat_messages", "ai_calls", "transactions", "proposals"):
        for row in db.execute(f"SELECT * FROM {table}"):
            assert f"conteudo {secret}" not in str(tuple(row))


def test_help_mentions_files():
    assert "OFX" in AJUDA and "PDF" in AJUDA


# --- OFX ---

def test_preview_writes_nothing_and_counts_existing(db):
    statement = parse_statement(s.ofx())
    assert (statement.acct_id, statement.card, len(statement.txs)) == ("99887-1234", False, 2)
    tx = add_tx(db, 1, "2026-11-03", "MERCADO", -4590)
    db.execute("UPDATE transactions SET item_id='it1' WHERE id=?", (tx,))
    db.commit()
    report = preview(db, statement, 1)
    assert (report.inserted, report.skipped, report.duplicates) == (2, 0, 1)
    assert tx_count(db) == 1
    import_statement(db, statement, 1)
    assert preview(db, statement, 1).skipped == 2 and tx_count(db) == 3


def test_ofx_matches_account_and_only_imports_on_click(db):
    c = run(db, Client(s.ofx()), doc("extrato.ofx"))  # funciona sem IA
    text = c.sent[0]
    for piece in ("Banco A", "03/11/2026", "05/11/2026", "Lançamentos: 2", "Já existem: 0"):
        assert piece in text
    ok, no = c.buttons[0][0]
    assert ok[0] == "Importar" and no[0] == "Cancelar" and tx_count(db) == 0
    c2 = run(db, Client(), press(ok[1]))
    assert tx_count(db) == 2 and "2 novos" in c2.sent[0] and c2.cleared == [9]
    c3 = run(db, Client(), press(ok[1]))  # clique repetido
    assert tx_count(db) == 2 and "mande o OFX de novo" in c3.answers[0]


def test_ofx_card_statement_matches_the_card(db):
    c = run(db, Client(s.ofx(card=True)), doc("fatura.ofx"))
    assert "Cartão C" in c.sent[0]


def test_ofx_unknown_account_asks_to_choose(db):
    c = run(db, Client(s.ofx(acctid="000-0000")), doc("extrato.ofx"))
    choices = [row[0] for row in c.buttons[0]]
    labels = [label for label, _ in choices]
    assert labels == ["Banco A", "Banco B", "Cancelar"]
    c2 = run(db, Client(), press(choices[1][1]))
    assert "Banco B" in c2.sent[0] and c2.buttons[0][0][0][0] == "Importar" and tx_count(db) == 0
    run(db, Client(), press(c2.buttons[0][0][0][1]))
    assert {r[0] for r in db.execute("SELECT account_id FROM transactions")} == {2}


def test_ofx_cancel(db):
    c = run(db, Client(s.ofx()), doc("extrato.ofx"))
    ok, no = c.buttons[0][0]
    run(db, Client(), press(no[1]))
    c3 = run(db, Client(), press(ok[1]))
    assert tx_count(db) == 0 and "mande o OFX de novo" in c3.answers[0]


def test_ofx_pending_expires(db):
    c = run(db, Client(s.ofx()), doc("extrato.ofx"))
    run(db, Client(), press(c.buttons[0][0][0][1]), now=NOW + timedelta(hours=2))
    assert tx_count(db) == 0


def test_ofx_button_from_other_chat_is_ignored(db):
    c = run(db, Client(s.ofx()), doc("extrato.ofx"))
    run(db, Client(), press(c.buttons[0][0][0][1], chat=999))
    assert tx_count(db) == 0


def test_ofx_forged_account_id_is_refused(db):
    run(db, Client(s.ofx(acctid="000-0000")), doc("extrato.ofx"))
    token = next(iter(tf.PENDING))
    c = run(db, Client(), press(f"fx:acc:{token}:999"))
    assert c.sent == [] and tx_count(db) == 0


def test_ofx_with_caption_also_answers_without_proposing_entries(db):
    ai = Ai(proposal={"kind": "add_transaction", "account": "Banco A", "date": "2026-12-05",
                      "amount_cents": 500, "direction": "saida", "description": "Padaria"})
    c = run(db, Client(s.ofx()), doc("extrato.ofx", caption="o que é o maior gasto?"), ai)
    assert "MERCADO EXEMPLO" in ai.calls[0][0] and len(c.sent) == 2
    assert db.execute("SELECT count(*) FROM proposals").fetchone()[0] == 0


def test_ofx_broken(db):
    c = run(db, Client(b"OFXHEADER:100\nlixo"), doc("extrato.ofx"))
    assert "OFX" in c.sent[0] and tf.PENDING == {}


def test_ofx_card_without_balance_has_no_balance_line(db):
    raw = s.ofx(card=True).replace(b"<LEDGERBAL><BALAMT>-100.00<DTASOF>20261130</LEDGERBAL>", b"")
    c = run(db, Client(raw), doc("fatura.ofx"))
    assert "Cartão C" in c.sent[0] and "Saldo:" not in c.sent[0]
    ok = c.buttons[0][0][0]
    c2 = run(db, Client(), press(ok[1]))
    assert "2 novos" in c2.sent[0] and "Saldo:" not in c2.sent[0]


def test_ofx_without_entries_or_without_accounts_is_refused(db, conn):
    c = run(db, Client(s.ofx(txs=())), doc("extrato.ofx"))
    assert c.sent == ["Esse OFX não tem nenhum lançamento."] and not tf.PENDING
    db.execute("DELETE FROM accounts")
    c = run(db, Client(s.ofx()), doc("extrato.ofx"))
    assert c.sent[0].startswith("Ainda não há conta para receber esse OFX") and not tf.PENDING


def test_ofx_pending_list_is_capped(db, monkeypatch):
    monkeypatch.setattr(tf, "MAX_PENDING", 1)
    run(db, Client(s.ofx()), doc("extrato.ofx"))
    first = next(iter(tf.PENDING))
    run(db, Client(s.ofx()), doc("extrato.ofx"))
    assert len(tf.PENDING) == 1 and first not in tf.PENDING


class Flaky(Client):
    def answer_callback(self, callback_id, text):
        self.answers.append(text)
        raise TelegramError("answerCallbackQuery", 400)

    def edit_message_reply_markup(self, chat_id, message_id):
        raise TelegramError("editMessageReplyMarkup", 400)


def test_ofx_buttons_survive_telegram_errors_and_odd_presses(db, monkeypatch, caplog):
    c = run(db, Client(s.ofx()), doc("extrato.ofx"))
    token = next(iter(tf.PENDING))
    with caplog.at_level(logging.WARNING, logger="fin.telegram.files"):
        bad = run(db, Flaky(), press(f"fx:zzz:{token}"))
    assert bad.answers == ["Botão inválido."] and "answerCallbackQuery falhou" in caplog.text
    monkeypatch.setattr(tf.queries, "account_labels", lambda conn: {})
    gone = run(db, Client(), press(c.buttons[0][0][0][1]))
    assert gone.answers == ["Essa conta não existe mais."] and tx_count(db) == 0
    monkeypatch.undo()
    no_id = press(c.buttons[0][0][0][1])
    del no_id["callback_query"]["message"]["message_id"]
    done = run(db, Client(), no_id)
    assert tx_count(db) == 2 and done.cleared == [] and "2 novos" in done.sent[0]
