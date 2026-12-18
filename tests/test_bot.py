import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from fin.config import TelegramSettings
from fin.db import connect, migrate
from fin.ops import heartbeat as heartbeat_mod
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
        if isinstance(item, BaseException):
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

    def fake_handle(conn, client, chat_id, update, today, now_utc, commit=None, **kw):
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


# --- C1: lock do SQLite segurado pelo fin sync ---

def _seed_db(path, texts=()):
    seed = connect(path)
    migrate(seed)
    for t in texts:
        seed.execute(
            "INSERT INTO outbox(text, buttons_json, not_before, created_at) VALUES (?,?,?,?)",
            (t, None, "2026-11-10T00:00:00+00:00", "2026-11-10T00:00:00+00:00"))
    seed.commit()
    return seed


def _locker(path):
    """Segunda conexão que faz o papel do fin sync segurando o lock de escrita."""
    return sqlite3.connect(path, isolation_level=None)


def _release_on_sleep(lock, sleeps):
    def sleep(seconds):
        sleeps.append(seconds)
        if lock.in_transaction:
            lock.execute("ROLLBACK")
    return sleep


def test_run_bot_sets_long_busy_timeout(tmp_path, monkeypatch):
    seen = []
    real_connect = bot.connect

    def spy_connect(path):
        c = real_connect(path)
        seen.append(c)
        return c

    class Probe(FakeClient):
        def get_updates(self, offset, timeout=25):
            self.timeout_ms = seen[0].execute("PRAGMA busy_timeout").fetchone()[0]
            return super().get_updates(offset, timeout)

    monkeypatch.setattr(bot, "connect", spy_connect)
    c = Probe()
    run_bot(TelegramSettings(TOKEN, 7, Path(tmp_path / "bot.db")), client=c,
            clock=lambda: NOW, sleep=lambda s: None, max_iterations=1)
    assert c.timeout_ms == 300000


def test_run_bot_survives_lock_at_startup(tmp_path, monkeypatch, caplog):
    path = tmp_path / "bot.db"
    _seed_db(path).close()
    monkeypatch.setattr(bot, "_BUSY_TIMEOUT_MS", 50)
    lock = _locker(path)
    lock.execute("BEGIN IMMEDIATE")
    sleeps = []
    c = FakeClient([[upd(10)]])
    with caplog.at_level(logging.ERROR, logger="fin.bot"):
        run_bot(TelegramSettings(TOKEN, 7, path), client=c, clock=lambda: NOW,
                sleep=_release_on_sleep(lock, sleeps), max_iterations=2)
    lock.close()
    assert sleeps == [5]
    assert "OperationalError" in caplog.text and TOKEN not in caplog.text
    assert len(c.sent) == 1


def test_run_bot_survives_lock_mid_flush_without_resending(tmp_path, monkeypatch, caplog):
    path = tmp_path / "bot.db"
    seed = _seed_db(path, ["um", "dois"])
    monkeypatch.setattr(bot, "_BUSY_TIMEOUT_MS", 50)
    lock = _locker(path)

    class SyncStartsMidFlush(FakeClient):
        def send_message(self, chat_id, text, buttons=None):
            if text == "dois" and "dois" not in self.sent:
                # "um" já saiu: o sent_at dele tem que estar gravado antes do próximo envio
                assert seed.execute(
                    "SELECT sent_at FROM outbox WHERE text = 'um'").fetchone()[0] is not None
                lock.execute("BEGIN IMMEDIATE")  # o sync pega o lock no meio da entrega
            return super().send_message(chat_id, text, buttons)

    sleeps = []
    c = SyncStartsMidFlush()
    with caplog.at_level(logging.ERROR, logger="fin.bot"):
        run_bot(TelegramSettings(TOKEN, 7, path), client=c, clock=lambda: NOW,
                sleep=_release_on_sleep(lock, sleeps), max_iterations=2)
    lock.close()
    assert c.sent == ["um", "dois", "dois"]  # "um" nunca é reenviado
    assert sleeps == [5]
    assert "OperationalError" in caplog.text
    assert [r[0] is not None for r in seed.execute("SELECT sent_at FROM outbox")] == [True, True]
    seed.close()


def test_run_bot_survives_unexpected_error(tmp_path, caplog):
    c = FakeClient([RuntimeError("conteudo-secreto"), []])
    sleeps = []
    with caplog.at_level(logging.ERROR, logger="fin.bot"):
        run_bot(TelegramSettings(TOKEN, 7, Path(tmp_path / "bot.db")), client=c,
                clock=lambda: NOW, sleep=sleeps.append, max_iterations=2)
    assert sleeps == [5]
    assert "RuntimeError" in caplog.text and "conteudo-secreto" not in caplog.text


def test_run_bot_keyboard_interrupt_propagates(tmp_path):
    c = FakeClient([KeyboardInterrupt()])
    with pytest.raises(KeyboardInterrupt):
        run_bot(TelegramSettings(TOKEN, 7, Path(tmp_path / "bot.db")), client=c,
                clock=lambda: NOW, sleep=lambda s: None, max_iterations=3)


def cb_upd(n, alert_id):
    return {"update_id": n, "callback_query": {
        "id": "cb1", "data": f"sup:{alert_id}", "message": {"chat": {"id": 7}, "message_id": 9}}}


def _alert(conn, status="queued"):
    cur = conn.execute(
        "INSERT INTO alerts(key, rule, target, urgency, text, status, silenceable, created_at)"
        f" VALUES ('k', 'outlier', 'category:X', 'digest', 'x', '{status}', 1,"
        " '2026-11-10T09:00:00+00:00')")
    return cur.lastrowid


def test_iteration_never_holds_write_during_http(conn):
    aid = _alert(conn, status="pending_digest")
    conn.execute(
        "INSERT INTO outbox(text, buttons_json, not_before, created_at) VALUES (?,?,?,?)",
        ("aviso", None, "2026-11-10T00:00:00+00:00", "2026-11-10T00:00:00+00:00"))
    conn.commit()

    class Strict(FakeClient):
        def get_updates(self, offset, timeout=25):
            assert not conn.in_transaction
            return super().get_updates(offset, timeout)

        def send_message(self, chat_id, text, buttons=None):
            assert not conn.in_transaction
            return super().send_message(chat_id, text, buttons)

        def answer_callback(self, callback_id, text):
            assert not conn.in_transaction

    c = Strict([[cb_upd(5, aid), upd(6)]])
    evening = datetime(2026, 11, 10, 23, 30, tzinfo=timezone.utc)  # 20:30 em São Paulo
    bot_iteration(conn, c, 7, evening)
    assert len(c.sent) == 3  # resposta do /ajuda, "aviso" e o resumo
    assert conn.execute("SELECT count(*) FROM alert_suppressions").fetchone()[0] == 1
    assert offset(conn) == "7"


# --- I4: falha no answer_callback não desfaz o silêncio ---

def test_suppression_kept_when_answer_callback_fails(conn, caplog):
    aid = _alert(conn)
    conn.commit()

    class Failing(FakeClient):
        def answer_callback(self, callback_id, text):
            raise TelegramError("answerCallbackQuery", 400, "query is too old")

    with caplog.at_level(logging.WARNING):
        bot_iteration(conn, Failing([[cb_upd(5, aid)]]), 7, NOW)
    assert [tuple(r) for r in conn.execute("SELECT rule, target FROM alert_suppressions")] == [
        ("outlier", "category:X")]
    assert "descartado" not in caplog.text
    assert "TelegramError" in caplog.text and TOKEN not in caplog.text


# --- E2 Task 10: conversa livre no laço do bot ---

class _Ai:
    def __init__(self, result):
        self.result = result
        self.prompts = []

    def ask(self, system, prompt, schema):
        self.prompts.append(prompt)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def _text(n, text):
    return {"update_id": n, "message": {"message_id": 1, "chat": {"id": 7}, "text": text}}


def test_iteration_free_text_goes_to_ai_and_commands_do_not(conn):
    from fin.chat.claude_cli import AiResult
    ai = _Ai(AiResult({"reply": "resposta da IA", "proposal": None, "query": None}, "resposta da IA"))
    c = FakeClient([[_text(10, "como estão meus gastos?"), upd(11)]])
    c.send_chat_action = lambda chat, action: None
    bot_iteration(conn, c, 7, NOW, ai=ai)
    assert c.sent[0] == "resposta da IA" and "Posso responder por comando ou conversa" in c.sent[1]
    assert len(ai.prompts) == 1  # /ajuda não chamou a IA


def test_iteration_ai_failure_does_not_break_loop(conn):
    from fin.chat.claude_cli import AiTimeout
    c = FakeClient([[_text(10, "oi"), upd(11)]])
    c.send_chat_action = lambda chat, action: None
    bot_iteration(conn, c, 7, NOW, ai=_Ai(AiTimeout("x")))
    assert "Não consegui responder agora" in c.sent[0] and offset(conn) == "12"


def test_iteration_expires_old_proposals_and_purges_old_chat(conn):
    conn.execute("INSERT INTO proposals(kind, payload_json, summary, status, created_at,"
                 " expires_at) VALUES ('set_budget','{}','s','pending',"
                 "'2026-11-08T10:00:00+00:00','2026-11-09T10:00:00+00:00')")
    conn.execute("INSERT INTO chat_messages(day, role, text, created_at)"
                 " VALUES ('2026-09-01','user','velha','2026-09-01T10:00:00+00:00')")
    bot_iteration(conn, FakeClient([[]]), 7, NOW)
    assert conn.execute("select status from proposals").fetchone()[0] == "expired"
    assert conn.execute("select count(*) from chat_messages").fetchone()[0] == 0


def test_iteration_runs_market_job_and_survives_its_failure(conn):
    calls = []
    c = FakeClient([[upd(1)], [upd(2)]])
    bot_iteration(conn, c, 7, NOW, market=lambda *a: calls.append(a))
    assert len(calls) == 1 and calls[0][2].isoformat() == "2026-11-10"

    def boom(*a):
        raise OSError("sem rede")
    bot_iteration(conn, c, 7, NOW, market=boom)  # a rodada segue e o offset avança
    assert offset(conn) == "3"


# --- E9.0 T5: batimento, aviso "voltei" e catch-up (executor falso) ---

def _heartbeat(conn):
    row = conn.execute("SELECT value FROM app_state WHERE key = 'bot_heartbeat'").fetchone()
    return row[0] if row else None


def test_e11_run_bot_says_it_was_away_once_per_start(tmp_path):
    path = tmp_path / "bot.db"
    seed = _seed_db(path)
    seed.execute("INSERT INTO app_state(key, value) VALUES ('bot_heartbeat', ?)",
                 ("2026-11-10T13:00:00+00:00",))   # 10:00 local; NOW é 12:00 local
    seed.commit()
    c = FakeClient()
    run_bot(TelegramSettings(TOKEN, 7, path), client=c, clock=lambda: NOW,
            sleep=lambda s: None, max_iterations=3)
    assert c.sent == ["Fiquei fora das 10:00 às 12:00."]
    assert [tuple(r) for r in seed.execute(
        "SELECT source, urgency, sent_at IS NOT NULL FROM outbox")] == [
        ("sistema", "immediate", 1)]
    c2 = FakeClient()   # reinício logo depois: sem aviso novo
    run_bot(TelegramSettings(TOKEN, 7, path), client=c2, clock=lambda: NOW,
            sleep=lambda s: None, max_iterations=1)
    assert c2.sent == [] and seed.execute("SELECT count(*) FROM outbox").fetchone()[0] == 1
    seed.close()


def test_e11_run_bot_new_database_says_nothing_and_starts_beating(tmp_path):
    c = FakeClient()
    path = tmp_path / "bot.db"
    run_bot(TelegramSettings(TOKEN, 7, path), client=c, clock=lambda: NOW,
            sleep=lambda s: None, max_iterations=1)
    probe = connect(path)
    assert c.sent == [] and _heartbeat(probe) == "2026-11-10T15:00:00+00:00"
    probe.close()


def test_run_bot_bug_in_the_notice_never_blocks_the_bot(tmp_path, monkeypatch, caplog):
    def boom(conn, now):
        raise ValueError("conteudo")
    monkeypatch.setattr(bot.heartbeat, "on_start", boom)
    c = FakeClient([[upd(10)]])
    sleeps = []
    with caplog.at_level(logging.ERROR, logger="fin.bot"):
        run_bot(TelegramSettings(TOKEN, 7, Path(tmp_path / "bot.db")), client=c,
                clock=lambda: NOW, sleep=sleeps.append, max_iterations=2)
    assert len(c.sent) == 1 and sleeps == []
    assert "aviso de volta falhou: ValueError" in caplog.text and "conteudo" not in caplog.text


def test_run_bot_retries_the_notice_when_the_database_is_locked(tmp_path, monkeypatch):
    calls = []

    def locked_once(conn, now):
        calls.append(now)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(bot.heartbeat, "on_start", locked_once)
    sleeps = []
    run_bot(TelegramSettings(TOKEN, 7, Path(tmp_path / "bot.db")), client=FakeClient(),
            clock=lambda: NOW, sleep=sleeps.append, max_iterations=3)
    assert len(calls) == 2 and sleeps == [5]


def test_iteration_beats_and_fires_catchup_with_fake_runner(conn):
    conn.execute("INSERT INTO sync_runs(item_id, started_at, finished_at, ok, message)"
                 " VALUES ('i', '2026-11-09T10:00:00+00:00', '2026-11-09T10:00:00+00:00', 1, 'x')")
    conn.commit()
    fired = []

    def runner():
        assert not conn.in_transaction
        fired.append(1)
        return True
    catchup = heartbeat_mod.Catchup(runner=runner, sync_running=lambda: False)
    c = FakeClient([[], []])
    bot_iteration(conn, c, 7, NOW, catchup=catchup)          # coleta boa há 29 h
    assert fired == [1] and _heartbeat(conn) == "2026-11-10T15:00:00+00:00"
    later = datetime(2026, 11, 10, 17, 0, tzinfo=timezone.utc)
    bot_iteration(conn, c, 7, later, catchup=catchup)        # 2 h depois: não repete
    assert fired == [1] and _heartbeat(conn) == "2026-11-10T17:00:00+00:00"


def test_iteration_survives_catchup_failure(conn, monkeypatch, caplog):
    def boom(*a, **kw):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(bot.heartbeat, "maybe_catchup", boom)
    catchup = heartbeat_mod.Catchup(runner=lambda: pytest.fail("não dispara"),
                                    sync_running=lambda: False)
    c = FakeClient([[upd(10)]])
    with caplog.at_level(logging.ERROR, logger="fin.bot"):
        bot_iteration(conn, c, 7, NOW, catchup=catchup)
    assert len(c.sent) == 1 and offset(conn) == "11" and not conn.in_transaction
    assert "batimento/catch-up falhou: OperationalError" in caplog.text


def test_iteration_without_catchup_never_fires(conn):
    conn.execute("INSERT INTO sync_runs(item_id, started_at, finished_at, ok, message)"
                 " VALUES ('i', '2026-11-01T10:00:00+00:00', '2026-11-01T10:00:00+00:00', 1, 'x')")
    conn.commit()
    bot_iteration(conn, FakeClient([[]]), 7, NOW)
    assert conn.execute("SELECT count(*) FROM app_state WHERE key = 'sync_catchup_at'"
                        ).fetchone()[0] == 0
