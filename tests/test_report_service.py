"""E4: fechar, guardar, enfileirar e entregar o fechamento."""
from datetime import date, datetime, timezone

import pytest

from fin.chat.claude_cli import AiResult, AiTimeout
from fin.report import closing as cl
from fin.report import service as sv
from fin.telegram.client import TelegramError
from fin.vigia.config import VigiaConfig
from tests.factories import add_account, add_history, add_item, add_tx

TODAY = date(2026, 12, 4)
NOW = datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)  # 07:00 em Brasília
GOOD = {"summary": "Mês tranquilo.", "highlights": ["Pouco gasto."], "attention": []}


class FakeAi:
    def __init__(self, structured=None, exc=None):
        self.structured, self.exc, self.n = structured, exc, 0

    def ask(self, system, prompt, schema):
        self.n += 1
        if self.exc:
            raise self.exc
        return AiResult(self.structured, "", 10, 5, 0.01)


class FakeClient:
    def __init__(self, fail_on=None, status=500):
        self.sent, self.fail_on, self.status, self.calls = [], fail_on, status, 0

    def _maybe_fail(self, what):
        self.calls += 1
        if self.fail_on and self.fail_on(what, self.calls):
            raise TelegramError("m", self.status, "x")

    def send_message(self, chat_id, text, buttons=None):
        self._maybe_fail("text")
        self.sent.append(("text", text))
        return 1

    def send_photo(self, chat_id, png, caption=None):
        self._maybe_fail("photo")
        self.sent.append(("photo", caption))
        return 2


@pytest.fixture
def db(conn):
    add_item(conn)
    bank = add_account(conn)
    add_history(conn, bank, {f"2026-{m:02d}": {"Eating out": 100_000} for m in range(4, 12)})
    add_tx(conn, bank, "2026-11-05", "SALARIO", 500_000, category="Salary")
    return conn


def test_build_without_ai_is_skipped_and_with_ai_is_ok(db):
    b = sv.build(db, None, "2026-11", TODAY, NOW)
    assert b.ai_status == "skipped" and b.analysis is None and "Fechamento de novembro/2026" in b.text
    ai = FakeAi(dict(GOOD))
    b = sv.build(db, ai, "2026-11", TODAY, NOW)
    assert b.ai_status == "ok" and "Mês tranquilo." in b.text and ai.n == 1


def test_ai_failure_still_builds_numbers_and_charts(db):
    b = sv.build(db, FakeAi(exc=AiTimeout("x")), "2026-11", TODAY, NOW)
    assert b.ai_status == "failed" and "indisponível" in b.text and len(b.charts()) >= 2


def test_store_roundtrip_and_single_month(db):
    b = sv.build(db, FakeAi(dict(GOOD)), "2026-11", TODAY, NOW)
    assert sv.store(db, b, NOW) is True and sv.store(db, b, NOW) is False
    again = sv.stored(db, "2026-11")
    assert again == b and sv.stored(db, "2026-10") is None


def test_enqueue_text_then_photos_and_quiet_hours(db):
    b = sv.build(db, None, "2026-11", TODAY, NOW)
    sv.store(db, b, NOW)
    night = datetime(2026, 12, 4, 2, 0, tzinfo=timezone.utc)  # 23:00 em Brasília
    n = sv.enqueue(db, b, night)
    rows = db.execute("SELECT seq, kind, not_before FROM report_items ORDER BY seq").fetchall()
    assert n == len(rows) >= 3 and [r["kind"] for r in rows] == ["text"] + ["photo"] * (n - 1)
    assert {r["not_before"] for r in rows} == {"2026-12-04T10:00:00+00:00"}  # 07:00 local


def test_auto_close_closes_previous_month_once(db):
    ai = FakeAi(dict(GOOD))
    assert sv.auto_close(db, ai, TODAY, NOW) == "2026-11"
    assert sv.auto_close(db, ai, TODAY, NOW) is None and ai.n == 1
    assert db.execute("SELECT count(*) FROM monthly_reports").fetchone()[0] == 1
    assert db.execute("SELECT count(*) FROM report_items WHERE kind='text'").fetchone()[0] == 1


def test_auto_close_without_data_or_with_failed_ai(db, conn):
    assert sv.auto_close(db, None, date(2027, 6, 1), NOW) is None  # maio/2027 sem transações
    assert sv.auto_close(db, FakeAi(exc=AiTimeout("x")), TODAY, NOW) == "2026-11"
    row = db.execute("SELECT ai_status FROM monthly_reports").fetchone()
    assert row["ai_status"] == "failed"  # entregue só com números


def test_auto_close_never_sends(db):
    client = FakeClient()
    sv.auto_close(db, None, TODAY, NOW)
    assert client.sent == []


def test_deliver_in_order_marks_sent_and_drops_png(db):
    sv.auto_close(db, None, TODAY, NOW)
    client = FakeClient()
    sent = sv.deliver(db, client, 1, NOW)
    assert sent == len(client.sent) >= 3 and client.sent[0][0] == "text"
    assert all(k == "photo" for k, _ in client.sent[1:])
    assert db.execute("SELECT count(*) FROM report_items WHERE sent_at IS NULL OR png IS NOT NULL"
                      ).fetchone()[0] == 0
    assert sv.deliver(db, client, 1, NOW) == 0  # nada se repete


def test_deliver_waits_for_not_before(db):
    sv.auto_close(db, None, TODAY, datetime(2026, 12, 4, 2, 0, tzinfo=timezone.utc))
    client = FakeClient()
    assert sv.deliver(db, client, 1, datetime(2026, 12, 4, 5, 0, tzinfo=timezone.utc)) == 0
    assert sv.deliver(db, client, 1, NOW) >= 3


def test_overdue_item_does_not_leave_during_quiet_hours(db):
    """PC desligado de dia: o item já venceu, mas às 23:30 espera o fim do silêncio."""
    sv.auto_close(db, None, TODAY, NOW)  # vence 07:00 de 04/12
    client = FakeClient()
    at = lambda day, hour, minute: datetime(2026, 12, day, hour, minute, tzinfo=timezone.utc)
    assert sv.deliver(db, client, 1, at(5, 2, 30)) == 0   # 23:30 de 04/12
    assert sv.deliver(db, client, 1, at(5, 9, 59)) == 0   # 06:59 de 05/12
    assert client.sent == []
    assert db.execute("SELECT count(*) FROM report_items WHERE attempts > 0 OR sent_at IS NOT NULL"
                      ).fetchone()[0] == 0
    assert sv.deliver(db, client, 1, at(5, 10, 0)) >= 3   # 07:00


def test_deliver_follows_the_configured_quiet_hours(db):
    sv.auto_close(db, None, TODAY, NOW)
    cfg = VigiaConfig(quiet_start=20, quiet_end=9)
    client = FakeClient()
    assert sv.deliver(db, client, 1, NOW, cfg=cfg) == 0  # 07:00 ainda é silêncio nesta configuração
    assert sv.deliver(db, client, 1, datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc), cfg=cfg) >= 3


def test_transient_failure_keeps_order_and_resumes(db):
    sv.auto_close(db, None, TODAY, NOW)
    client = FakeClient(fail_on=lambda what, n: what == "photo" and n == 2)  # 1ª foto cai
    first = sv.deliver(db, client, 1, NOW)
    assert first == 1 and [k for k, _ in client.sent] == ["text"]  # parou: não pula para a 2ª foto
    assert db.execute("SELECT attempts FROM report_items WHERE seq = 1").fetchone()[0] == 1
    client.fail_on = None
    rest = sv.deliver(db, client, 1, NOW)
    assert rest >= 2 and [k for k, _ in client.sent] == ["text"] + ["photo"] * rest


def test_permanent_photo_failure_is_skipped_after_five_tries(db):
    sv.auto_close(db, None, TODAY, NOW)
    first_caption = db.execute("SELECT body FROM report_items WHERE seq = 1").fetchone()[0]
    client = FakeClient()
    ok_photo = client.send_photo

    def photo(chat_id, png, caption=None):  # a 1ª foto sempre volta 400; as outras passam
        if caption == first_caption:
            raise TelegramError("sendPhoto", 400, "bad")
        return ok_photo(chat_id, png, caption)

    client.send_photo = photo
    for _ in range(sv._MAX_ATTEMPTS):
        sv.deliver(db, client, 1, NOW)
    photos = db.execute("SELECT count(*) FROM report_items WHERE kind='photo'").fetchone()[0]
    assert [k for k, _ in client.sent].count("photo") == photos - 1
    assert db.execute("SELECT attempts, sent_at FROM report_items WHERE seq = 1").fetchone()[:] == (
        sv._MAX_ATTEMPTS, None)


def test_send_now_reuses_stored_without_ai(db):
    sv.auto_close(db, None, TODAY, NOW)
    ai, client = FakeAi(dict(GOOD)), FakeClient()
    b = sv.send_now(db, client, 1, ai, "2026-11", TODAY, NOW)
    assert ai.n == 0 and client.sent[0] == ("text", b.text) and len(client.sent) >= 3


def test_send_now_generates_and_stores_closed_month(db):
    ai, client = FakeAi(dict(GOOD)), FakeClient()
    sv.send_now(db, client, 1, ai, "2026-11", TODAY, NOW)
    assert ai.n == 1 and sv.stored(db, "2026-11") is not None
    assert db.execute("SELECT count(*) FROM report_items").fetchone()[0] == 0  # direto, sem fila
    sv.send_now(db, client, 1, ai, "2026-11", TODAY, NOW)
    assert ai.n == 1  # a 2ª vez vem do guardado


def test_send_now_current_month_is_partial_and_not_stored(db):
    add_tx(db, 1, "2026-12-02", "Mercado", -1_000, category="Groceries")
    client = FakeClient()
    b = sv.send_now(db, client, 1, None, "2026-12", TODAY, NOW)
    assert "PARCIAL" in b.text and sv.stored(db, "2026-12") is None


def test_send_now_redo_replaces_stored_and_pending_items(db):
    sv.auto_close(db, None, TODAY, NOW)
    ai = FakeAi(dict(GOOD))
    sv.send_now(db, FakeClient(), 1, ai, "2026-11", TODAY, NOW, redo=True)
    assert ai.n == 1 and sv.stored(db, "2026-11").ai_status == "ok"
    assert db.execute("SELECT count(*) FROM report_items").fetchone()[0] == 0


def test_send_now_refuses_future_and_empty_months(db):
    for month in ("2027-01", "2025-01"):
        with pytest.raises(sv.ReportError):
            sv.send_now(db, FakeClient(), 1, None, month, TODAY, NOW)


def test_charts_failure_does_not_lose_the_text(db):
    sv.auto_close(db, None, TODAY, NOW)
    client = FakeClient(fail_on=lambda what, n: what == "photo", status=400)
    sv.send_now(db, client, 1, None, "2026-11", TODAY, NOW)
    assert client.sent[0][0] == "text"


# --- /fechamento com o fechamento automático ainda na fila ---

NIGHT = datetime(2026, 12, 5, 2, 30, tzinfo=timezone.utc)    # 23:30 de 04/12
MORNING = datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc)  # 07:00 de 05/12


def _queued(db):
    return [r[0] for r in db.execute("SELECT seq FROM report_items WHERE sent_at IS NULL ORDER BY seq")]


def test_command_takes_the_queued_closing_out_of_the_queue(db):
    sv.auto_close(db, None, TODAY, NOW)
    client = FakeClient()
    sv.send_now(db, client, 1, None, "2026-11", TODAY, NIGHT)
    assert _queued(db) == []
    assert db.execute("SELECT count(*) FROM report_items WHERE png IS NOT NULL OR"
                      " last_error NOT LIKE 'cancelado%' OR last_error IS NULL").fetchone()[0] == 0
    n = len(client.sent)
    assert sv.deliver(db, client, 1, MORNING) == 0 and len(client.sent) == n


def test_command_for_another_month_keeps_the_queue(db):
    sv.auto_close(db, None, TODAY, NOW)
    before = _queued(db)
    sv.send_now(db, FakeClient(), 1, None, "2026-10", TODAY, NIGHT)
    assert _queued(db) == before


def test_command_that_fails_to_send_the_text_keeps_the_queue(db):
    sv.auto_close(db, None, TODAY, NOW)
    before = _queued(db)

    class Down(FakeClient):
        def send_message(self, chat_id, text, buttons=None):
            raise TelegramError("sendMessage", 500, "boom")

    with pytest.raises(TelegramError):
        sv.send_now(db, Down(), 1, None, "2026-11", TODAY, NIGHT)
    assert _queued(db) == before


def test_chart_that_failed_in_the_command_still_arrives_later(db):
    sv.auto_close(db, None, TODAY, NOW)

    class NoFirstPhoto(FakeClient):
        failed = False

        def send_photo(self, chat_id, png, caption=None):
            if not self.failed:
                self.failed = True
                raise TelegramError("sendPhoto", 500, "boom")
            return super().send_photo(chat_id, png, caption)

    sv.send_now(db, NoFirstPhoto(), 1, None, "2026-11", TODAY, NIGHT)
    assert _queued(db) == [1]
    client = FakeClient()
    assert sv.deliver(db, client, 1, MORNING) == 1 and client.sent[0][0] == "photo"
