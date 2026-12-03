import json
from datetime import date, datetime, timedelta, timezone

from factories import add_account, add_bill, add_item, add_tx

from fin.vigia.config import VigiaConfig
from fin.vigia.runner import run_vigia, schedule_time

# regra de orçamento desligada aqui (piso altíssimo): tem testes próprios em test_vigia_rules.py
CFG = VigiaConfig(budget_min_cents=10**12)
NOW = datetime(2026, 11, 10, 15, 0, tzinfo=timezone.utc)  # 12:00 em São Paulo
TODAY = date(2026, 11, 10)


def d(n: int) -> str:
    return (TODAY - timedelta(days=n)).isoformat()


def _outbox(conn):
    return conn.execute("SELECT * FROM outbox ORDER BY id").fetchall()


def _statuses(conn):
    return [r[0] for r in conn.execute("SELECT status FROM alerts")]


def _seed_history(conn):
    """Recorrência Spotify, duplicada antiga e gasto fora do padrão antigo."""
    add_item(conn)
    acc = add_account(conn)
    add_tx(conn, acc, "2026-09-05", "EBN SPOTIFY CURITIBA BRA", -2190)
    add_tx(conn, acc, "2026-10-05", "EBN SPOTIFY CURITIBA BRA", -2190)
    for i in range(6):
        add_tx(conn, acc, d(30 * (i + 1) + 60), "LOJA", -10000, category="Shopping")
    add_tx(conn, acc, d(60), "JOIA ANTIGA", -120000, category="Shopping")
    add_tx(conn, acc, d(100), "NETFLIX", -5590)
    add_tx(conn, acc, d(99), "NETFLIX", -5590)
    return acc


def test_first_run_is_silent_baseline_plus_inventory(conn):
    _seed_history(conn)
    report = run_vigia(conn, NOW, CFG)
    assert report.baseline is True
    sts = _statuses(conn)
    assert sts and set(sts) == {"baseline"}
    (row,) = _outbox(conn)
    assert "Vigia ligado" in row["text"] and "SPOTIFY" in row["text"]
    assert "R$ 21,90/mês" in row["text"] and "Total:" in row["text"]
    assert row["not_before"] == NOW.isoformat(timespec="seconds")


def test_first_run_without_recurrences(conn):
    add_item(conn)
    run_vigia(conn, NOW, CFG)
    (row,) = _outbox(conn)
    assert row["text"] == ("👀 Vigia ligado. Não achei cobranças recorrentes."
                           " Daqui pra frente só aviso o que for novo.")


def test_first_run_still_sends_connection_error_and_bill(conn):
    add_item(conn, level="ERRO", message="login falhou")
    acc = add_account(conn, type="CREDIT", subtype="CREDIT_CARD")
    add_bill(conn, acc, "2026-11-11", 50000)
    report = run_vigia(conn, NOW, CFG)
    assert report.baseline is True and report.new == 2
    assert len(_outbox(conn)) == 3  # inventário + conexão + fatura
    assert sorted(_statuses(conn)) == ["queued", "queued"]


def test_second_run_same_day_adds_nothing(conn):
    _seed_history(conn)
    run_vigia(conn, NOW, CFG)
    n = len(_outbox(conn))
    report = run_vigia(conn, NOW, CFG)
    assert report.baseline is False and report.new == 0
    assert len(_outbox(conn)) == n
    report = run_vigia(conn, NOW, CFG)
    assert report.new == 0 and len(_outbox(conn)) == n


def test_new_outlier_after_baseline_is_queued_with_button(conn):
    acc = _seed_history(conn)
    run_vigia(conn, NOW, CFG)
    before = len(_outbox(conn))
    add_tx(conn, acc, d(1), "TV NOVA", -150000, category="Shopping")
    report = run_vigia(conn, NOW, CFG)
    assert report.new == 1 and report.queued == 1
    rows = _outbox(conn)
    assert len(rows) == before + 1
    alert = conn.execute("SELECT * FROM alerts WHERE rule = 'outlier'"
                         " AND status = 'queued'").fetchone()
    assert alert["outbox_id"] == rows[-1]["id"]
    buttons = json.loads(rows[-1]["buttons_json"])
    assert buttons == [[["Normal, não avisar mais", f"sup:{alert['id']}"]]]


def test_suppressed_target_not_sent(conn):
    acc = _seed_history(conn)
    run_vigia(conn, NOW, CFG)
    before = len(_outbox(conn))
    conn.execute("INSERT INTO alert_suppressions(rule, target, created_at)"
                 " VALUES ('outlier', 'category:Shopping', 'x')")
    add_tx(conn, acc, d(1), "TV NOVA", -150000, category="Shopping")
    report = run_vigia(conn, NOW, CFG)
    assert report.suppressed == 1 and report.queued == 0
    assert len(_outbox(conn)) == before
    assert conn.execute("SELECT status FROM alerts WHERE rule = 'outlier'"
                        " AND status = 'suppressed'").fetchone()


def test_digest_candidate_is_pending_digest(conn):
    acc = _seed_history(conn)
    run_vigia(conn, NOW, CFG)
    before = len(_outbox(conn))
    add_tx(conn, acc, d(1), "TV MEDIA", -35000, category="Shopping")
    report = run_vigia(conn, NOW, CFG)
    assert report.digest == 1 and report.queued == 0
    assert len(_outbox(conn)) == before
    assert "pending_digest" in _statuses(conn)


def test_connection_error_has_no_button(conn):
    add_item(conn, level="ERRO", message="login falhou")
    run_vigia(conn, NOW, CFG)
    row = conn.execute("SELECT o.* FROM outbox o JOIN alerts a ON a.outbox_id = o.id"
                       " WHERE a.rule = 'connection'").fetchone()
    assert row["buttons_json"] is None


def test_schedule_time():
    late = datetime(2026, 11, 10, 23, 30, tzinfo=timezone(timedelta(hours=-3)))
    assert schedule_time(late, "immediate", CFG) == datetime(
        2026, 11, 11, 10, 0, tzinfo=timezone.utc)
    assert schedule_time(late, "immediate", CFG).isoformat() == "2026-11-11T10:00:00+00:00"
    assert schedule_time(NOW, "immediate", CFG) == NOW
    night = datetime(2026, 11, 10, 6, 0, tzinfo=timezone.utc)  # 03:00 local
    assert schedule_time(night, "urgent", CFG) == night
    assert schedule_time(night, "immediate", CFG) == datetime(
        2026, 11, 10, 10, 0, tzinfo=timezone.utc)  # 07:00 local do mesmo dia


def _assert_rerun_is_noop(conn):
    first = run_vigia(conn, NOW, CFG)
    n_out = len(_outbox(conn))
    n_alerts = conn.execute("SELECT count(*) FROM alerts").fetchone()[0]
    second = run_vigia(conn, NOW, CFG)
    assert second.new == 0 and second.queued == 0
    assert len(_outbox(conn)) == n_out
    assert conn.execute("SELECT count(*) FROM alerts").fetchone()[0] == n_alerts
    return first


def test_rerun_redetected_outlier_is_deduped(conn):
    acc = _seed_history(conn)
    run_vigia(conn, NOW, CFG)  # base
    add_tx(conn, acc, d(1), "TV NOVA", -150000, category="Shopping")  # recente: reentra no since
    first = _assert_rerun_is_noop(conn)
    assert first.new == 1 and first.queued == 1


def test_rerun_persistent_connection_error_is_deduped(conn):
    add_item(conn, level="ERRO", message="login falhou")
    run_vigia(conn, NOW, CFG)  # base (urgent entra como novo)
    first = _assert_rerun_is_noop(conn)
    assert first.new == 0  # já registrado na base: mesma key no mesmo dia
    # e o alerta existe uma única vez
    assert conn.execute("SELECT count(*) FROM alerts WHERE rule = 'connection'").fetchone()[0] == 1


def test_rerun_bill_due_from_first_run_is_deduped(conn):
    add_item(conn)
    acc = add_account(conn, type="CREDIT", subtype="CREDIT_CARD")
    add_bill(conn, acc, "2026-11-11", 50000)
    first = run_vigia(conn, NOW, CFG)
    assert first.baseline and first.new == 1
    n_out = len(_outbox(conn))
    second = run_vigia(conn, NOW, CFG)
    assert second.new == 0 and len(_outbox(conn)) == n_out
    assert conn.execute("SELECT count(*) FROM alerts WHERE rule = 'bill_due'").fetchone()[0] == 1


def test_first_run_sends_connection_warning_too(conn):
    """M1: na base inicial todo alerta de conexão sai (não só o urgente)."""
    add_item(conn, level="AVISO", message="consentimento vence logo")
    report = run_vigia(conn, NOW, CFG)
    assert report.baseline is True and report.new == 1 and report.queued == 1
    texts = [r["text"] for r in _outbox(conn)]
    assert len(texts) == 2 and any("consentimento vence logo" in t for t in texts)
    assert _statuses(conn) == ["queued"]
