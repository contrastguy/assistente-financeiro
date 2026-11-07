from datetime import date, timedelta

from fin.health import Health
from fin.sync_accounts import sync_accounts, upsert_item
from fin.sync_transactions import sync_transactions

NOW = "2026-11-07T10:00:00"
TODAY = date(2026, 11, 7)
TOMORROW = date(2026, 11, 8)


def _accounts(conn, client):
    upsert_item(conn, client.item, Health("OK", "ok"), NOW)
    ids = sync_accounts(conn, client, client.item, NOW)
    rows = [
        conn.execute("select pluggy_account_id from accounts where id=?", (i,)).fetchone()[0]
        for i in ids
    ]
    return list(zip(ids, rows))


def _sync(conn, client, acc, today=TODAY):
    return sync_transactions(conn, client, acc[0], acc[1], client.item["id"], today, now=NOW)


def _tx(id_, desc="x", amount=-10.0, day="2026-10-20", status="POSTED", ttype="DEBIT", **kw):
    return {
        "id": id_, "description": desc, "amount": amount, "type": ttype, "status": status,
        "date": f"{day}T12:00:00.000Z", "category": kw.pop("category", None), **kw,
    }


def test_first_sync_uses_365_days(conn, fake_client):
    acc = _accounts(conn, fake_client)[0]
    _sync(conn, fake_client, acc)
    assert fake_client.transaction_calls == [(acc[1], TODAY - timedelta(days=365), TOMORROW)]


def test_incremental_window_overlap_7_days(conn, fake_client):
    acc = _accounts(conn, fake_client)[0]
    fake_client.transactions = [
        _tx("a", day="2026-10-20"),
        _tx("b", day="2026-11-06", status="PENDING"),  # pendente não conta
    ]
    _sync(conn, fake_client, acc)
    _sync(conn, fake_client, acc)
    assert fake_client.transaction_calls[1] == (acc[1], date(2026, 10, 13), TOMORROW)


def test_window_ignores_ofx_and_other_accounts(conn, fake_client):
    a1, a2 = _accounts(conn, fake_client)
    fake_client.transactions = [_tx("a", day="2026-10-20")]
    _sync(conn, fake_client, a2)
    conn.execute(
        "insert into transactions(account_id, source, external_id, date, description,"
        " amount_cents, status, imported_at) values (?,?,?,?,?,?,?,?)",
        (a1[0], "ofx", "o1", "2026-11-01", "ofx", -100, "POSTED", NOW),
    )
    _sync(conn, fake_client, a1)
    assert fake_client.transaction_calls[1][1] == TODAY - timedelta(days=365)


def test_upsert_idempotent(conn, fake_client):
    acc = _accounts(conn, fake_client)[0]
    n1 = _sync(conn, fake_client, acc)
    rows1 = conn.execute("select * from transactions order by id").fetchall()
    n2 = _sync(conn, fake_client, acc)
    rows2 = conn.execute("select * from transactions order by id").fetchall()
    assert n1 == n2 == len(fake_client.transactions[acc[1]]) > 0
    assert [tuple(r) for r in rows1] == [tuple(r) for r in rows2]


def test_upsert_updates_changed_fields(conn, fake_client):
    acc = _accounts(conn, fake_client)[0]
    fake_client.transactions = [_tx("a", desc="Antes", amount=-10.0, category="Food")]
    _sync(conn, fake_client, acc)
    fake_client.transactions = [_tx("a", desc="Depois", amount=-12.34, category="Shopping")]
    _sync(conn, fake_client, acc)
    rows = conn.execute("select * from transactions").fetchall()
    assert len(rows) == 1
    assert rows[0]["description"] == "Depois"
    assert rows[0]["amount_cents"] == -1234
    assert rows[0]["pluggy_category"] == "Shopping"
    assert rows[0]["source"] == "pluggy" and rows[0]["imported_at"] == NOW


def test_pending_removed_when_gone(conn, fake_client):
    acc = _accounts(conn, fake_client)[0]
    fake_client.transactions_sequence = [
        [_tx("p1", day="2026-11-05", status="PENDING"), _tx("k", day="2026-10-20")],
        [_tx("k", day="2026-10-20"), _tx("n1", day="2026-11-05")],
    ]
    _sync(conn, fake_client, acc)
    _sync(conn, fake_client, acc)
    got = {r[0]: r[1] for r in conn.execute("select external_id, status from transactions")}
    assert got == {"k": "POSTED", "n1": "POSTED"}


def test_cleanup_scope(conn, fake_client):
    a1, a2 = _accounts(conn, fake_client)
    fake_client.transactions = [_tx("other", day="2026-11-05", status="PENDING")]
    _sync(conn, fake_client, a2)
    fake_client.transactions = [
        _tx("old", day="2026-01-01", status="PENDING"),
        _tx("anchor", day="2026-10-20"),
    ]
    _sync(conn, fake_client, a1)
    # 2ª rodada: a janela recua até o pendente mais antigo (R37), então "old" é limpo;
    # "other" (outra conta) sobrevive
    fake_client.transactions = [_tx("anchor", day="2026-10-20")]
    _sync(conn, fake_client, a1)
    assert fake_client.transaction_calls[-1][1] == date(2026, 1, 1)
    ids = {r[0] for r in conn.execute("select external_id from transactions")}
    assert ids == {"anchor", "other"}


def test_amount_sign_from_type(conn, fake_client):
    acc = _accounts(conn, fake_client)[0]
    fake_client.transactions = [
        _tx("d", amount=89.9, ttype="DEBIT"),
        _tx("c", amount=-5.0, ttype="CREDIT"),
    ]
    _sync(conn, fake_client, acc)
    got = {r[0]: r[1] for r in conn.execute("select external_id, amount_cents from transactions")}
    assert got == {"d": -8990, "c": 500}


def test_local_date_and_fields(conn, fake_client):
    acc = _accounts(conn, fake_client)[0]
    t = _tx("a", desc="Café São João", category="Food")
    t["date"] = "2026-10-15T01:00:00.000Z"  # 22:00 de 14/10 em São Paulo
    fake_client.transactions = [t]
    _sync(conn, fake_client, acc)
    row = conn.execute("select * from transactions").fetchone()
    assert row["date"] == "2026-10-14"
    assert row["description"] == "Café São João"
    assert row["item_id"] == fake_client.item["id"]
    assert row["account_id"] == acc[0]
    assert row["installment_number"] is None and row["total_installments"] is None


def test_installments_mapped(conn, fake_client):
    acc = _accounts(conn, fake_client)[0]
    fake_client.transactions = [
        _tx("p", creditCardMetadata={"installmentNumber": 3, "totalInstallments": 10}),
        _tx("q", creditCardMetadata={"cardNumber": "8670"}),
    ]
    _sync(conn, fake_client, acc)
    got = {
        r[0]: (r[1], r[2])
        for r in conn.execute(
            "select external_id, installment_number, total_installments from transactions"
        )
    }
    assert got == {"p": (3, 10), "q": (None, None)}


def test_stale_pending_cleanup_clears_duplicate_of(conn, fake_client):
    acc = _accounts(conn, fake_client)[0]
    fake_client.transactions_sequence = [
        [_tx("p1", day="2026-11-05", status="PENDING")],
        [_tx("n1", day="2026-11-05")],
    ]
    _sync(conn, fake_client, acc)
    pid = conn.execute("select id from transactions where external_id='p1'").fetchone()[0]
    conn.execute(
        "insert into transactions(account_id, source, external_id, date, description,"
        " amount_cents, status, duplicate_of, imported_at) values (?,?,?,?,?,?,?,?,?)",
        (acc[0], "ofx", "o1", "2026-11-05", "ofx", -1000, "POSTED", pid, NOW),
    )
    _sync(conn, fake_client, acc)
    assert conn.execute("select count(*) from transactions where external_id='p1'").fetchone()[0] == 0
    assert conn.execute("select duplicate_of from transactions where external_id='o1'").fetchone()[0] is None


def test_bad_transactions_skipped_not_fatal(conn, fake_client, caplog):
    acc = _accounts(conn, fake_client)[0]
    fake_client.transactions_sequence = [
        [_tx("keep", day="2026-11-05", status="PENDING")],
        [
            _tx("keep", day="2026-11-05", ttype="WEIRD", amount=-99.99, desc="SEGREDO"),
            {"id": "noamount", "type": "DEBIT", "date": "2026-11-01T12:00:00.000Z"},
            {"description": "sem id", "amount": 1, "type": "CREDIT", "date": "2026-11-01"},
            _tx("good", day="2026-11-02"),
        ],
    ]
    _sync(conn, fake_client, acc)
    with caplog.at_level("WARNING", logger="fin.sync_transactions"):
        n = _sync(conn, fake_client, acc)
    assert n == 1
    ids = {r[0] for r in conn.execute("select external_id from transactions")}
    assert ids == {"keep", "good"}  # PENDING com id problemático sobrevive
    assert len(caplog.records) == 3
    text = caplog.text
    assert "keep" in text and "noamount" in text
    assert "99.99" not in text and "SEGREDO" not in text


def test_empty_response_preserves_posted(conn, fake_client):
    acc = _accounts(conn, fake_client)[0]
    fake_client.transactions_sequence = [[_tx("a", day="2026-10-20")], []]
    _sync(conn, fake_client, acc)
    assert _sync(conn, fake_client, acc) == 0
    assert conn.execute("select count(*) from transactions").fetchone()[0] == 1


def test_stale_pending_older_than_overlap_is_cleaned(conn, fake_client):
    # R37: pendente de 01/10 com último postado em 21/10 (janela padrão começaria em 14/10)
    acc = _accounts(conn, fake_client)[0]
    fake_client.transactions_sequence = [
        [_tx("hold", amount=-100.0, day="2026-10-01", status="PENDING"),
         _tx("k", day="2026-10-21")],
        [_tx("hold-posted", amount=-100.0, day="2026-10-02"), _tx("k", day="2026-10-21")],
    ]
    _sync(conn, fake_client, acc)
    _sync(conn, fake_client, acc)
    assert fake_client.transaction_calls[1] == (acc[1], date(2026, 10, 1), TOMORROW)
    ids = {r[0] for r in conn.execute("select external_id from transactions")}
    assert ids == {"hold-posted", "k"}
    assert conn.execute(
        "select count(*) from transactions where amount_cents=-10000").fetchone()[0] == 1


def test_window_without_pending_unchanged(conn, fake_client):
    acc = _accounts(conn, fake_client)[0]
    fake_client.transactions = [_tx("k", day="2026-10-21")]
    _sync(conn, fake_client, acc)
    _sync(conn, fake_client, acc)
    assert fake_client.transaction_calls[1][1] == date(2026, 10, 14)


def test_invalid_tx_ids_skipped(conn, fake_client, caplog):
    acc = _accounts(conn, fake_client)[0]
    fake_client.transactions = [
        _tx(None), _tx({"x": "SEGREDO"}), _tx(True), _tx(""), _tx(1.5),
        _tx(42, day="2026-10-21"), _tx("ok"),
    ]
    with caplog.at_level("WARNING", logger="fin.sync_transactions"):
        n = _sync(conn, fake_client, acc)
    assert n == 2
    assert {r[0] for r in conn.execute("select external_id from transactions")} == {"42", "ok"}
    assert len(caplog.records) == 5 and "SEGREDO" not in caplog.text
    assert _sync(conn, fake_client, acc) == 2  # id inteiro idempotente
    assert conn.execute("select count(*) from transactions").fetchone()[0] == 2


def test_integrity_error_skipped(conn, fake_client, caplog):
    acc = _accounts(conn, fake_client)[0]
    fake_client.transactions = [
        _tx("bad", desc="SEGREDO", creditCardMetadata={"installmentNumber": "abc"}),
        _tx("good"),
    ]
    with caplog.at_level("WARNING", logger="fin.sync_transactions"):
        n = _sync(conn, fake_client, acc)
    assert n == 1
    assert {r[0] for r in conn.execute("select external_id from transactions")} == {"good"}
    assert "bad" in caplog.text and "IntegrityError" in caplog.text
    assert "SEGREDO" not in caplog.text and "abc" not in caplog.text


def test_midnight_utc_date_kept(conn, fake_client):
    acc = _accounts(conn, fake_client)[0]
    t = _tx("m")
    t["date"] = "2026-10-15T00:00:00.000Z"  # formato da Pluggy: data de calendário
    fake_client.transactions = [t]
    _sync(conn, fake_client, acc)
    assert conn.execute("select date from transactions").fetchone()[0] == "2026-10-15"


def test_skip_count_exposed_in_stats(conn, fake_client):
    acc = _accounts(conn, fake_client)[0]
    fake_client.transactions = [_tx(None), _tx("x", ttype="WEIRD"), _tx("ok")]
    stats = {}
    assert sync_transactions(conn, fake_client, acc[0], acc[1], "i", TODAY, NOW, stats=stats) == 1
    assert stats == {"transacoes_ignoradas": 2}
    sync_transactions(conn, fake_client, acc[0], acc[1], "i", TODAY, NOW, stats=stats)
    assert stats == {"transacoes_ignoradas": 4}  # acumula entre contas
