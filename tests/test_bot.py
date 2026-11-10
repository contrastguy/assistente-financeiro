import logging
from datetime import datetime, timezone
from pathlib import Path

from fin.config import TelegramSettings
from fin.telegram import bot
from fin.telegram.bot import bot_iteration, run_bot
from fin.telegram.client import TelegramError

NOW = datetime(2026, 11, 10, 15, 0, tzinfo=timezone.utc)
TOKEN = "123456:SEGREDO-do-token"


class FakeClient:
    def __init__(self, batches=()):
        self.batches = list(batches)
        self.offsets = []
        self.sent = []

    def get_updates(self, offset, timeout=25):
        self.offsets.append(offset)
        item = self.batches.pop(0) if self.batches else []
        if isinstance(item, Exception):
            raise item
        return item

    def send_message(self, chat_id, text, buttons=None):
        self.sent.append(text)
        return 1

    def answer_callback(self, callback_id, text):
        pass


def upd(n):
    return {"update_id": n, "message": {"message_id": 1, "chat": {"id": 7}, "text": "/ajuda"}}


def offset(conn):
    return conn.execute("SELECT value FROM app_state WHERE key='telegram_offset'").fetchone()[0]


def test_iteration_handles_updates_and_advances_offset(conn):
    c = FakeClient([[upd(10), upd(11)], []])
    bot_iteration(conn, c, 7, NOW)
    assert offset(conn) == "12"
    assert len(c.sent) == 2
    bot_iteration(conn, c, 7, NOW)
    assert c.offsets == [None, 12]


def test_iteration_skips_poison_update(conn, monkeypatch, caplog):
    seen = []

    def fake_handle(conn, client, chat_id, update, today, now_utc):
        if update["update_id"] == 10:
            raise RuntimeError("boom")
        seen.append(update["update_id"])

    monkeypatch.setattr(bot, "handle_update", fake_handle)
    c = FakeClient([[upd(10), upd(11)]])
    with caplog.at_level(logging.ERROR, logger="fin.bot"):
        bot_iteration(conn, c, 7, NOW)
    assert offset(conn) == "12"
    assert seen == [11]
    assert "RuntimeError" in caplog.text and "10" in caplog.text


def test_iteration_flushes_outbox_and_digest(conn):
    conn.execute(
        "INSERT INTO outbox(text, buttons_json, not_before, created_at) VALUES (?,?,?,?)",
        ("aviso", None, "2026-11-10T00:00:00+00:00", "2026-11-10T00:00:00+00:00"))
    conn.commit()
    c = FakeClient()
    bot_iteration(conn, c, 7, NOW)
    assert c.sent == ["aviso"]
    assert conn.execute("SELECT sent_at FROM outbox").fetchone()[0] is not None


def test_run_bot_backs_off_on_error(tmp_path, caplog):
    c = FakeClient([TelegramError("getUpdates", 502, "bad gateway"),
                    TelegramError("getUpdates", 502, "bad gateway"), []])
    settings = TelegramSettings(TOKEN, 7, Path(tmp_path / "bot.db"))
    sleeps = []
    with caplog.at_level(logging.INFO):
        run_bot(settings, client=c, clock=lambda: NOW, sleep=sleeps.append, max_iterations=3)
    assert sleeps == [5, 10]
    assert TOKEN not in caplog.text


def test_run_bot_uses_retry_after(tmp_path):
    c = FakeClient([TelegramError("getUpdates", 429, "slow", retry_after=42), []])
    settings = TelegramSettings(TOKEN, 7, Path(tmp_path / "bot.db"))
    sleeps = []
    run_bot(settings, client=c, clock=lambda: NOW, sleep=sleeps.append, max_iterations=2)
    assert sleeps == [42]
