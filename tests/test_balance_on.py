"""E9.0 T2: saldo diário (account_snapshots) e saldo numa data, com origem e avisos à vista."""
from datetime import date

from factories import add_account, add_item, add_tx

from fin.queries import balance_on, balances_on, captured_local, investments_on
from fin.sync_accounts import save_account_snapshot

TS = "2027-01-02T18:30:00+00:00"   # 15:30 em São Paulo


def _snap(conn, account_id, day, cents, source="pluggy", captured_at=TS):
    save_account_snapshot(conn, account_id, day, cents, captured_at, source)


def _snaps(conn):
    return [tuple(r) for r in conn.execute(
        "SELECT account_id, date, balance_cents, source FROM account_snapshots"
        " ORDER BY account_id, date")]


def _setup(conn, **kw):
    add_item(conn)
    return add_account(conn, **kw)


def test_same_day_snapshot_is_partial_capture_with_time(conn):
    acc = _setup(conn)
    _snap(conn, acc, "2027-01-02", 12345)
    b = balance_on(conn, acc, date(2027, 1, 2))
    assert (b.cents, b.source, b.as_of, b.origin, b.captured_at, b.stale_days, b.range_cents) == (
        12345, "foto", "2027-01-02", "pluggy", TS, 0, None)
    assert len(b.warnings) == 1
    assert "captura parcial" in b.warnings[0] and "15:30 de 02/01/2027" in b.warnings[0]


def test_captured_local_converts_utc_and_keeps_unknown_hour():
    assert captured_local(TS) == "2027-01-02T15:30"
    assert captured_local("2027-01-02T00:30:00Z") == "2027-01-01T21:30"
    assert captured_local("2026-11-07T10:00:00") == "2026-11-07T10:00"   # sem fuso: já local
    assert captured_local("2026-12-31") is None                       # OFX sem hora
    assert captured_local(None) is None


def test_e2_snapshot_day_movements_turn_estimate_into_range(conn):
    """E2 (spec): foto só em 02/01, transações em 01 e 02/01. As de 02/01 não têm hora: podem
    ter vindo antes ou depois da captura, então o saldo de 31/12 é uma faixa, não um número."""
    acc = _setup(conn)
    _snap(conn, acc, "2027-01-02", 100000)
    add_tx(conn, acc, "2026-12-31", "antes da data, não conta", -777)
    market = add_tx(conn, acc, "2027-01-01", "mercado", -3000)
    add_tx(conn, acc, "2027-01-02", "salario", 5000)
    add_tx(conn, acc, "2027-01-02", "padaria", -400)
    add_tx(conn, acc, "2027-01-03", "depois da foto, não conta", -999)
    dup = add_tx(conn, acc, "2027-01-01", "duplicata, não conta", -3000)
    conn.execute("UPDATE transactions SET duplicate_of = ? WHERE id = ?", (market, dup))
    b = balance_on(conn, acc, "2026-12-31")
    assert (b.cents, b.source, b.as_of, b.stale_days) == (None, "reconstruido", "2027-01-02", 2)
    # base = 100000 - (-3000) = 103000; dia da foto: +5000 e -400 com hora desconhecida
    assert b.range_cents == (103000 - 5000, 103000 + 400)
    assert any("estimativa, não é saldo do banco" in w for w in b.warnings)
    assert any("sem hora" in w and "faixa" in w for w in b.warnings)


def test_estimate_is_a_number_when_snapshot_day_is_quiet(conn):
    acc = _setup(conn, subtype="SAVINGS_ACCOUNT")
    _snap(conn, acc, "2027-01-05", 1)
    _snap(conn, acc, "2027-01-02", 50000)
    add_tx(conn, acc, "2027-01-01", "rendimento", 100)
    add_tx(conn, acc, "2027-01-01", "pendente, fora", -50, status="PENDING")
    b = balance_on(conn, acc, "2026-12-31")
    assert (b.cents, b.source, b.as_of, b.range_cents) == (49900, "reconstruido", "2027-01-02", None)
    assert b.warnings[0].startswith("estimativa, não é saldo do banco")
    assert any("pendente" in w for w in b.warnings)


def test_far_next_snapshot_is_not_used_to_estimate(conn):
    acc = _setup(conn)
    _snap(conn, acc, "2027-01-20", 1000)
    assert balance_on(conn, acc, "2026-12-31") is None
    _snap(conn, acc, "2026-12-29", 900)
    b = balance_on(conn, acc, "2026-12-31")
    assert (b.cents, b.source, b.stale_days) == (900, "anterior", 2)
    assert "não foi usada para estimar" in b.warnings[0]
    assert balance_on(conn, acc, "2026-12-31", max_stale_days=30).source == "reconstruido"


def test_previous_snapshot_within_limit_is_flagged(conn):
    acc = _setup(conn)
    _snap(conn, acc, "2026-12-28", 4200, source="ofx", captured_at="2026-12-28")
    b = balance_on(conn, acc, "2026-12-31")
    assert (b.cents, b.source, b.as_of, b.origin, b.stale_days) == (4200, "anterior", "2026-12-28", "ofx", 3)
    assert "não é o saldo da data" in b.warnings[0]
    assert "OFX" in b.warnings[1] and "hora não informada" in b.warnings[1]


def test_previous_snapshot_beyond_limit_has_no_value(conn):
    acc = _setup(conn)
    _snap(conn, acc, "2026-12-20", 4200)
    b = balance_on(conn, acc, "2026-12-31")
    assert (b.cents, b.source, b.stale_days) == (None, "anterior", 11)
    assert "valor omitido" in b.warnings[0]
    assert balance_on(conn, acc, "2026-12-31", max_stale_days=11).cents == 4200


def test_card_is_never_reconstructed(conn):
    card = _setup(conn, name="Cartão", type="CREDIT", subtype="CREDIT_CARD")
    _snap(conn, card, "2027-01-02", 9000)
    add_tx(conn, card, "2027-01-01", "compra", -500)
    assert balance_on(conn, card, "2026-12-31") is None
    _snap(conn, card, "2026-12-29", 7000)
    assert balance_on(conn, card, "2026-12-31").source == "anterior"


def test_no_snapshot_is_none(conn):
    acc = _setup(conn)
    assert balance_on(conn, acc, "2026-12-31") is None


def test_ofx_never_overwrites_pluggy_but_pluggy_overwrites_ofx(conn):
    add_item(conn)
    a, b = add_account(conn, "A"), add_account(conn, "B", tail="9999")
    _snap(conn, a, "2026-12-31", 100)
    _snap(conn, a, "2026-12-31", 999, source="ofx")
    _snap(conn, b, "2026-12-31", 999, source="ofx")
    _snap(conn, b, "2026-12-31", 200)
    _snap(conn, a, "2026-12-31", 150)  # nova coleta no mesmo dia: a última vale
    assert _snaps(conn) == [(a, "2026-12-31", 150, "pluggy"), (b, "2026-12-31", 200, "pluggy")]


def test_balances_on_cards_hidden_accounts_and_share(conn):
    add_item(conn, "velho", active=0)
    add_item(conn, "it1")
    old = add_account(conn, "Conta antiga", item_id="velho")
    cur = add_account(conn, "Conta atual", tail="5678")
    card = add_account(conn, "Cartão", type="CREDIT", subtype="CREDIT_CARD", tail="1111")
    hidden_no_snap = add_account(conn, "Sem foto", tail="0000", item_id="velho")
    _snap(conn, old, "2026-12-31", 300)
    _snap(conn, card, "2026-12-31", 5000)
    conn.execute("INSERT INTO account_weights(account_id, weight_pct, created_at) VALUES (?, 50, 'x')",
                 (old,))
    rows = {r["id"]: r for r in balances_on(conn, date(2026, 12, 31))}
    assert set(rows) == {old, cur, card} and hidden_no_snap not in rows
    o = rows[old]
    assert (o["balance_cents"], o["source"], o["captured_at"], o["captured_at_local"]) == (
        300, "foto", TS, "2027-01-02T15:30")
    assert (o["is_card"], o["share_pct"], o["share_cents"]) == (False, 50, 150)
    assert any("peso de gastos 50%" in w for w in o["warnings"])
    assert rows[cur]["balance_cents"] is None and rows[cur]["warnings"] == []
    c = rows[card]
    assert c["is_card"] and c["share_pct"] is None and c["warnings"][0].startswith("cartão de crédito")


def _inv(conn, key, name, item="it1"):
    cur = conn.execute(
        "INSERT INTO investments(inv_key, pluggy_investment_id, item_id, type, name,"
        " balance_cents, updated_at) VALUES (?, ?, ?, 'FIXED_INCOME', ?, 0, ?)",
        (key, key, item, name, TS))
    return cur.lastrowid


def _inv_snap(conn, inv, day, cents):
    conn.execute("INSERT INTO investment_snapshots(investment_id, date, balance_cents)"
                 " VALUES (?, ?, ?)", (inv, day, cents))


def test_investments_on_latest_snapshot_stale_and_redeemed(conn):
    add_item(conn)
    cdb, lci = _inv(conn, "k1", "CDB"), _inv(conn, "k2", "LCI")
    _inv_snap(conn, cdb, "2026-12-20", 1000)
    _inv_snap(conn, lci, "2026-12-20", 2000)
    _inv_snap(conn, cdb, "2026-12-30", 1100)   # LCI resgatada entre 20 e 30/12
    _inv_snap(conn, cdb, "2027-01-02", 1200)   # depois da data: ignorada
    got = investments_on(conn, date(2026, 12, 31))
    assert [(r["name"], r["balance_cents"], r["as_of"], r["source"], r["stale_days"]) for r in got] == [
        ("CDB", 1100, "2026-12-30", "anterior", 1)]
    assert "não é o valor da data" in got[0]["warnings"][0]
    got = investments_on(conn, date(2026, 12, 20))
    assert [(r["name"], r["balance_cents"], r["source"]) for r in got] == [
        ("CDB", 1000, "foto"), ("LCI", 2000, "foto")]
    assert "sem hora" in got[0]["warnings"][0]
    got = investments_on(conn, date(2026, 12, 29))   # 9 dias depois da última coleta
    assert [(r["name"], r["balance_cents"]) for r in got] == [("CDB", None), ("LCI", None)]
    assert "valor omitido" in got[0]["warnings"][0]
    assert investments_on(conn, date(2026, 12, 1)) == []
