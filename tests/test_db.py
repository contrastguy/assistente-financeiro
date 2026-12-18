import sqlite3

import pytest

from fin.db import connect, migrate


def test_migrate_idempotent(tmp_path):
    conn = connect(tmp_path / "x" / "fin.db"); migrate(conn); migrate(conn)
    assert conn.execute("select count(*) from schema_version").fetchone()[0] == 1


def _seed(conn, description, pluggy_category=None):
    conn.execute("insert or ignore into accounts(id, account_key, type, subtype, name, number_tail, balance_cents, updated_at)"
                 " values (1,'k','BANK','CHECKING_ACCOUNT','c','1234',0,'2026-01-01')")
    cur = conn.execute(
        "insert into transactions(account_id, source, external_id, date, description, amount_cents,"
        " pluggy_category, status, imported_at) values (1,'pluggy',?,?,?,?,?,'POSTED','2026-01-01')",
        (description + str(pluggy_category), "2026-01-01", description, -100, pluggy_category))
    return cur.lastrowid


def _category(conn, tx_id):
    return conn.execute("select category from v_transactions where id=?", (tx_id,)).fetchone()[0]


def test_view_category_priority(tmp_path):
    conn = connect(tmp_path / "fin.db"); migrate(conn)
    t1 = _seed(conn, "PAGTO Uber *TRIP", "Transport")
    t2 = _seed(conn, "Padaria", "Food")
    t3 = _seed(conn, "Outro", None)
    assert [_category(conn, t) for t in (t1, t2, t3)] == ["Transport", "Food", "Sem categoria"]
    conn.execute("insert into category_rules(pattern, category, created_at) values ('uber','Viagem','x')")
    conn.execute("insert into category_rules(pattern, category, created_at) values ('UBER','Outra','x')")
    assert _category(conn, t1) == "Outra"  # mesmo texto: a regra mais recente vence (case-insensitive)
    assert _category(conn, t2) == "Food"
    conn.execute("insert into category_rules(pattern, category, created_at) values ('outro','Diversos','x')")
    assert _category(conn, t3) == "Diversos"


def test_view_excludes_duplicates(tmp_path):
    conn = connect(tmp_path / "fin.db"); migrate(conn)
    a = _seed(conn, "A", "x")
    b = _seed(conn, "B", "y")
    conn.execute("update transactions set duplicate_of=? where id=?", (a, b))
    ids = [r[0] for r in conn.execute("select id from v_transactions")]
    assert ids == [a]


def test_foreign_keys_on(tmp_path):
    conn = connect(tmp_path / "fin.db"); migrate(conn)
    try:
        conn.execute("insert into bills(pluggy_bill_id, account_id, due_date, total_cents) values ('b',99,'2026-01-01',1)")
        raised = False
    except sqlite3.IntegrityError:
        raised = True
    assert raised


def test_view_rules_ignore_case_and_accents(tmp_path):
    conn = connect(tmp_path / "fin.db"); migrate(conn)
    a = _seed(conn, "PAG*ACAI DA PRAIA")
    b = _seed(conn, "AÇAÍ BAR")
    c = _seed(conn, "açaí Zé")
    conn.execute("insert into category_rules(pattern, category, created_at) values ('açaí','Lanche','x')")
    assert [_category(conn, t) for t in (a, b, c)] == ["Lanche"] * 3
    conn.execute("delete from category_rules")
    conn.execute("insert into category_rules(pattern, category, created_at) values ('ACAI','Doce','x')")
    assert [_category(conn, t) for t in (b, c)] == ["Doce"] * 2


def test_connect_uses_wal_and_busy_timeout(tmp_path):
    conn = connect(tmp_path / "fin.db")
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000


def test_migrate_creates_e1_tables(tmp_path):
    conn = connect(tmp_path / "fin.db"); migrate(conn); migrate(conn)
    names = {r[0] for r in conn.execute("select name from sqlite_master where type='table'")}
    assert {"app_state", "alerts", "alert_suppressions", "outbox"} <= names
    ins = ("insert into alerts(key, rule, target, urgency, text, status, silenceable, created_at)"
           " values ('k','r','t','digest','x','queued',1,'2026-01-01')")
    conn.execute(ins)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(ins)


def test_migrate_creates_e2_tables(conn):
    names = {r[0] for r in conn.execute("select name from sqlite_master where type='table'")}
    assert {"budget_overrides", "proposals", "chat_messages", "ai_calls"} <= names
    migrate(conn)  # idempotente


def test_e2_constraints(conn):
    import sqlite3

    import pytest
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("insert into budget_overrides values ('x', -1, 'now')")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("insert into proposals(kind, payload_json, summary, status, created_at,"
                     " expires_at) values (NULL,'{}','s','pending','a','b')")  # tipo: só no código
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("insert into proposals(kind, payload_json, summary, status, created_at,"
                     " expires_at) values ('set_budget','{}','s','weird','a','b')")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("insert into chat_messages(day, role, text, created_at)"
                     " values ('2026-12-02','system','x','a')")


def test_rule_precedence_most_specific_wins_then_newest(tmp_path):
    conn = connect(tmp_path / "fin.db"); migrate(conn)
    t = _seed(conn, "IFOOD *PEDIDO MERCADO 7", "Food")
    plain = _seed(conn, "IFOOD *LANCHE", "Food")
    add = lambda p, c: conn.execute(  # noqa: E731
        "insert into category_rules(pattern, category, created_at) values (?,?,'x')", (p, c))
    add("ifood", "Restaurantes")
    assert _category(conn, t) == "Restaurantes" and _category(conn, plain) == "Restaurantes"
    # regra nova MAIS ESPECÍFICA vence a antiga e mais genérica (correção que aprende)
    add("ifood *pedido mercado", "Mercado")
    assert _category(conn, t) == "Mercado" and _category(conn, plain) == "Restaurantes"
    # regra nova MAIS GENÉRICA não passa por cima da específica já existente (não fica "sombreada" ao contrário)
    add("ifood", "Delivery")  # mesmo texto da primeira: a mais recente vence só entre iguais
    assert _category(conn, t) == "Mercado" and _category(conn, plain) == "Delivery"
    add("pedido", "Outros")  # mais curta que as demais: não muda nada
    assert _category(conn, t) == "Mercado" and _category(conn, plain) == "Delivery"



def test_account_weights_table_and_view_columns(tmp_path):
    import sqlite3

    import pytest
    conn = connect(tmp_path / "fin.db"); migrate(conn); migrate(conn)
    t = _seed(conn, "LOJA", "Food")
    row = conn.execute("select weight_pct, my_cents, amount_cents from v_transactions where id=?",
                       (t,)).fetchone()
    assert tuple(row) == (100, -100, -100)  # sem linha em account_weights: 100% meu
    conn.execute("insert into account_weights values (1, 50, 'x')")
    row = conn.execute("select weight_pct, my_cents from v_transactions where id=?", (t,)).fetchone()
    assert tuple(row) == (50, -50)
    conn.execute("update account_weights set weight_pct = 0")
    assert conn.execute("select my_cents from v_transactions where id=?", (t,)).fetchone()[0] == 0
    for bad in (-1, 100, 150):
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("update account_weights set weight_pct = ?", (bad,))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("insert into account_weights values (999, 10, 'x')")  # conta inexistente
