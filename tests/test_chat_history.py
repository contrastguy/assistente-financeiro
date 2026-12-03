from datetime import datetime, timedelta, timezone

from fin.chat import history as h

NOW = datetime(2026, 12, 2, 15, 0, tzinfo=timezone.utc)  # 12:00 em São Paulo


def call(conn, at, kind="chat", ok=True):
    h.record_call(conn, at, kind, ok, 1000, 10, 5)


def test_history_is_only_today_and_ordered_and_truncated(conn):
    h.save_message(conn, "user", "ontem", NOW - timedelta(days=1))
    h.save_message(conn, "user", "a" * 900, NOW)
    h.save_message(conn, "assistant", "resposta", NOW + timedelta(minutes=1))
    msgs = h.todays_messages(conn, NOW + timedelta(minutes=2))
    assert [m["role"] for m in msgs] == ["user", "assistant"]
    assert len(msgs[0]["text"]) == h.PROMPT_MESSAGE_CHARS
    assert h.todays_messages(conn, NOW + timedelta(days=1)) == []  # dia novo começa do zero


def test_history_day_is_local_not_utc(conn):
    late = datetime(2026, 12, 3, 1, 30, tzinfo=timezone.utc)  # 22:30 de 02/12 em São Paulo
    h.save_message(conn, "user", "tarde", late)
    assert h.todays_messages(conn, NOW)[0]["text"] == "tarde"


def test_purge_old_keeps_30_days(conn):
    h.save_message(conn, "user", "velha", NOW - timedelta(days=31))
    h.save_message(conn, "user", "limite", NOW - timedelta(days=30))
    h.save_message(conn, "user", "nova", NOW)
    assert h.purge_old(conn, NOW) == 1
    assert [r[0] for r in conn.execute("select text from chat_messages order by id")] == [
        "limite", "nova"]


def test_rate_limit_per_hour_with_minutes_to_release(conn):
    for i in range(15):
        call(conn, NOW - timedelta(minutes=50 - i), ok=bool(i % 2))  # falhas também contam
    d = h.check_rate(conn, NOW)
    assert not d.ok and d.retry_in_minutes == 10  # a mais antiga tem 50 min
    assert "15 perguntas por hora" in d.reason
    assert h.check_rate(conn, NOW + timedelta(minutes=30)).ok  # abriu vaga


def test_rate_limit_14_ok_and_other_kinds_not_counted(conn):
    for i in range(14):
        call(conn, NOW - timedelta(minutes=i))
    for i in range(20):
        call(conn, NOW - timedelta(minutes=i), kind="chat_query")
    assert h.check_rate(conn, NOW).ok


def test_rate_limit_per_day(conn):
    for i in range(60):
        call(conn, datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc) + timedelta(minutes=i * 2))
    d = h.check_rate(conn, datetime(2026, 12, 2, 20, 0, tzinfo=timezone.utc))
    assert not d.ok and "60 perguntas por dia" in d.reason and d.retry_in_minutes > 60
    assert h.check_rate(conn, datetime(2026, 12, 3, 4, 0, tzinfo=timezone.utc)).ok  # 01:00 local
