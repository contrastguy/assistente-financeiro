"""Envio das respostas: 'Ver detalhes', botões de proposta, gráfico com legenda e callback expirado."""
from fin.chat import proposals
from fin.chat.service import ChatReply
from fin.telegram import details, view
from fin.telegram.client import TelegramError
from fin.telegram import reply as R


class C:
    def __init__(self):
        self.sent, self.photos = [], []

    def send_message(self, chat_id, text, buttons=None):
        self.sent.append((text, buttons))
        return len(self.sent)

    def send_photo(self, chat_id, png, caption=None):
        self.photos.append((png, caption))


def test_long_ai_reply_folds_the_rest_behind_details_button(conn):
    details.clear()
    paras = ["Conclusão curta." ] + [f"Item {i}: " + "texto " * 40 for i in range(8)]
    c = C()
    R.send_reply(conn, c, 7, ChatReply("\n\n".join(paras), None, main="\n\n".join(paras)), lambda: None)
    assert len(c.sent) == 1
    text, buttons = c.sent[0]
    assert len(text) < 1400 and text.startswith("<b>Conclusão curta.</b>")
    assert [b[0] for b in buttons[-1]] == [view.DETAILS_LABEL]
    sent = []
    R.show_details(C_with(sent), 7, buttons[-1][0][1])
    assert "Item 7" in sent[0][0]


def C_with(sent):
    class X(C):
        def __init__(self):
            self.sent = sent
            self.photos = []
    return X()


def test_short_reply_has_no_details_button_and_premises_are_behind_the_button(conn):
    c = C()
    R.send_reply(conn, c, 7, ChatReply("x", None, main="Você gastou R$ 10,00."), lambda: None)
    assert c.sent == [("Você gastou R$ 10,00.", None)]
    c = C()
    R.send_reply(conn, c, 7, ChatReply("x", None, main="Em 5 anos o CDB ganha.",
                                       details="Premissas e fontes:\n- CDI = 13%"), lambda: None)
    text, buttons = c.sent[0]
    assert "Premissas" not in text and buttons[0][0][0] == view.DETAILS_LABEL
    got = details.get(buttons[0][0][1])
    assert "Premissas e fontes" in got and "CDI = 13%" in got


def test_proposal_keeps_save_cancel_and_details_on_the_last_part(conn):
    c = C()
    from datetime import date, datetime, timezone
    from tests.factories import add_account, add_history, add_item
    add_item(conn)
    acc = add_account(conn)
    add_history(conn, acc, {m: {"Mercado": 50000} for m in
                            ["2026-05", "2026-06", "2026-07", "2026-08", "2026-09", "2026-10"]})
    pid = proposals.create(conn, proposals.parse_proposal(
        conn, {"kind": "set_budget", "category": "Mercado", "amount_cents": 10000}),
        datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc), date(2026, 12, 15))
    R.send_reply(conn, c, 7, ChatReply("x", pid, main="Posso ajustar.\n\nMercado vai a R$ 100,00.",
                                       details="Premissas: histórico"), lambda: None)
    text, buttons = c.sent[-1]
    assert [b[0] for b in buttons[0]] == ["Salvar ✅", "Cancelar"]
    assert buttons[1][0][0] == view.DETAILS_LABEL


def test_chart_goes_after_text_with_short_caption_and_failure_is_ignored(conn):
    c = C()
    R.send_reply(conn, c, 7, ChatReply("x", None, chart=b"\x89PNG", main="ok", caption="Gastos 12/2026"),
                 lambda: None)
    assert c.photos == [(b"\x89PNG", "Gastos 12/2026")]

    class Bad(C):
        def send_photo(self, *a, **k):
            raise TelegramError("sendPhoto", 500, "x")
    b = Bad()
    R.send_chart(b, 7, b"\x89PNG", "legenda")  # não levanta
    assert b.sent == []


def test_expired_details_button_tells_the_user():
    details.clear()
    c = C()
    assert R.show_details(c, 7, "dt:00000000") == "Os detalhes expiraram. Peça de novo."
    assert c.sent == []


def test_html_text_is_split_in_blocks_under_the_limit():
    c = C()
    text = view.Html("\n\n".join(f"<b>T{i}</b>\n<pre>" + "w" * 800 + "</pre>" for i in range(12)))
    R.send_text(c, 7, text, [[("Ok", "x")]])
    assert len(c.sent) > 1 and all(len(t) <= 4096 for t, _ in c.sent)
    assert c.sent[-1][1] == [[("Ok", "x")]] and all(b is None for _, b in c.sent[:-1])
