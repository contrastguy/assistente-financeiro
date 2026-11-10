import json
from datetime import datetime, timedelta, timezone

from fin.telegram.client import TelegramError
from fin.telegram.delivery import build_digest, digest_due, flush_outbox, is_quiet, split_text
from fin.vigia.config import VigiaConfig

CFG = VigiaConfig()


def utc(day, hh, mm=0):
    """Hora local de São Paulo (UTC-3) -> datetime UTC."""
    return datetime(2026, 11, day, hh, mm, tzinfo=timezone.utc) + timedelta(hours=3)


class FakeClient:
    def __init__(self, fail_on=()):
        self.calls = []
        self.fail_on = set(fail_on)

    def send_message(self, chat_id, text, buttons=None):
        n = len(self.calls) + 1
        self.calls.append({"chat_id": chat_id, "text": text, "buttons": buttons})
        if n in self.fail_on:
            raise TelegramError("sendMessage", 500, "boom")
        return 1000 + n


def _outbox(conn, text="oi", buttons=None, not_before="2026-11-10T00:00:00+00:00"):
    cur = conn.execute(
        "INSERT INTO outbox(text, buttons_json, not_before, created_at) VALUES (?,?,?,?)",
        (text, json.dumps(buttons) if buttons else None, not_before, not_before))
    return cur.lastrowid


def _pending(conn, key, text, silenceable=1, at=None):
    at = at or utc(10, 9)
    conn.execute(
        "INSERT INTO alerts(key, rule, target, urgency, text, status, silenceable, created_at)"
        " VALUES (?, 'r', ?, 'digest', ?, 'pending_digest', ?, ?)",
        (key, key, text, silenceable, at.isoformat(timespec="seconds")))


def test_split_long_inventory(conn):
    text = "\n".join(f"{i:03d} " + "x" * 56 for i in range(150))
    parts = split_text(text)
    assert all(len(p) <= 4000 for p in parts)
    assert "".join(parts).replace("\n", "") == text.replace("\n", "")
    _outbox(conn, text, buttons=[[["ok", "a:1"]]])
    c = FakeClient()
    assert flush_outbox(conn, c, 7, utc(10, 12)) == 1
    assert len(c.calls) == 3
    assert [x["buttons"] for x in c.calls[:2]] == [None, None]
    assert c.calls[2]["buttons"] == [[("ok", "a:1")]]
    row = conn.execute("SELECT sent_at, telegram_message_id FROM outbox").fetchone()
    assert row[0] is not None and row[1] == 1003


def test_split_long_single_line():
    parts = split_text("a" * 9000)
    assert [len(p) for p in parts] == [4000, 4000, 1000]


def test_quiet_hours():
    assert not is_quiet(utc(10, 21, 59), CFG)
    assert is_quiet(utc(10, 22), CFG)
    assert is_quiet(utc(11, 6, 59), CFG)
    assert not is_quiet(utc(11, 7), CFG)


def test_digest_at_20h_only_if_pending(conn):
    _pending(conn, "a", "Primeiro")
    _pending(conn, "b", "Segundo")
    assert build_digest(conn, utc(10, 19, 59), CFG) is None
    oid = build_digest(conn, utc(10, 20), CFG)
    row = conn.execute("SELECT text, buttons_json FROM outbox WHERE id = ?", (oid,)).fetchone()
    assert "2 itens" in row[0] and "10/11" in row[0]
    assert "1. Primeiro" in row[0] and "2. Segundo" in row[0]
    labels = [b[0] for r in json.loads(row[1]) for b in r]
    assert labels == ["🔕 1", "🔕 2"]
    assert {r[0] for r in conn.execute("SELECT status FROM alerts")} == {"digested"}
    assert {r[0] for r in conn.execute("SELECT outbox_id FROM alerts")} == {oid}
    assert build_digest(conn, utc(10, 20, 5), CFG) is None


def test_digest_buttons_only_silenceable_and_rows_of_8(conn):
    for i in range(10):
        _pending(conn, f"k{i}", f"t{i}", silenceable=0 if i == 1 else 1)
    oid = build_digest(conn, utc(10, 20), CFG)
    rows = json.loads(
        conn.execute("SELECT buttons_json FROM outbox WHERE id = ?", (oid,)).fetchone()[0])
    assert [len(r) for r in rows] == [8, 1]
    labels = [b[0] for r in rows for b in r]
    assert "🔕 2" not in labels and "🔕 1" in labels and "🔕 10" in labels


def test_digest_due_rules():
    old = utc(10, 9)
    assert not digest_due(utc(10, 19, 59), old, CFG)
    assert digest_due(utc(10, 20), old, CFG)
    assert not digest_due(utc(10, 23), old, CFG)  # quieto
    assert digest_due(utc(11, 7, 5), old, CFG)


def test_missed_digest_goes_out_next_morning_once(conn):
    _pending(conn, "a", "Esquecido")
    assert build_digest(conn, utc(10, 23, 30), CFG) is None
    assert build_digest(conn, utc(11, 7, 5), CFG) is not None
    assert build_digest(conn, utc(11, 7, 6), CFG) is None


def test_send_failure_keeps_row_and_stops(conn):
    _outbox(conn, "um")
    _outbox(conn, "dois")
    bad = FakeClient(fail_on={1})
    assert flush_outbox(conn, bad, 7, utc(10, 12)) == 0
    assert len(bad.calls) == 1
    rows = conn.execute(
        "SELECT id, sent_at, attempts, last_error FROM outbox ORDER BY id").fetchall()
    assert rows[0][1] is None and rows[0][2] == 1 and rows[0][3]
    assert rows[1][1] is None and rows[1][2] == 0
    ok = FakeClient()
    assert flush_outbox(conn, ok, 7, utc(10, 12)) == 2
    assert [c["text"] for c in ok.calls] == ["um", "dois"]
    assert flush_outbox(conn, ok, 7, utc(10, 12)) == 0


def test_not_before_in_future_not_sent(conn):
    _outbox(conn, "depois", not_before="2026-11-11T10:00:00+00:00")
    c = FakeClient()
    assert flush_outbox(conn, c, 7, utc(10, 12)) == 0
    assert c.calls == []
