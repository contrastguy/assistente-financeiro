from fin.reconcile import reconcile


def _setup(conn):
    conn.execute("INSERT INTO items VALUES ('new',1,'B',1,'UPDATED',NULL,NULL,NULL,'OK','','2026-11-01')")
    conn.execute("INSERT INTO items VALUES ('old',1,'B',0,'UPDATED',NULL,NULL,NULL,'OK','','2026-11-01')")
    conn.execute(
        "INSERT INTO accounts (id,account_key,type,subtype,name,number_tail,balance_cents,updated_at)"
        " VALUES (1,'k','BANK','CHECKING','c','1234',0,'2026-11-01')"
    )


_n = [0]


def _tx(conn, source, date, cents, item=None, status="POSTED"):
    _n[0] += 1
    cur = conn.execute(
        "INSERT INTO transactions (account_id,source,external_id,item_id,date,description,"
        "amount_cents,status,imported_at) VALUES (1,?,?,?,?,'x',?,?,'2026-11-07')",
        (source, f"e{_n[0]}", item, date, cents, status),
    )
    return cur.lastrowid


def _dup(conn, i):
    return conn.execute("SELECT duplicate_of FROM transactions WHERE id=?", (i,)).fetchone()[0]


def test_ofx_matches_pluggy_within_2_days(conn):
    _setup(conn)
    p = _tx(conn, "pluggy", "2026-11-04", -4590, "new")
    o = _tx(conn, "ofx", "2026-11-03", -4590)
    assert reconcile(conn, 1) == 1
    assert _dup(conn, o) == p
    assert _dup(conn, p) is None


def test_two_identical_purchases_not_collapsed(conn):
    _setup(conn)
    p = [_tx(conn, "pluggy", "2026-11-05", -1200, "new") for _ in range(2)]
    o = [_tx(conn, "ofx", "2026-11-05", -1200) for _ in range(2)]
    assert reconcile(conn, 1) == 2
    assert {_dup(conn, x) for x in o} == set(p)


def test_more_ofx_than_pluggy_leaves_one(conn):
    _setup(conn)
    [_tx(conn, "pluggy", "2026-11-05", -1200, "new") for _ in range(2)]
    o = [_tx(conn, "ofx", "2026-11-05", -1200) for _ in range(3)]
    assert reconcile(conn, 1) == 2
    assert sum(_dup(conn, x) is None for x in o) == 1


def test_no_match_beyond_2_days(conn):
    _setup(conn)
    _tx(conn, "pluggy", "2026-11-06", -1000, "new")
    o = _tx(conn, "ofx", "2026-11-03", -1000)
    assert reconcile(conn, 1) == 0
    assert _dup(conn, o) is None


def test_closest_date_wins(conn):
    _setup(conn)
    _tx(conn, "pluggy", "2026-11-05", -1000, "new")
    near = _tx(conn, "pluggy", "2026-11-04", -1000, "new")
    o = _tx(conn, "ofx", "2026-11-03", -1000)
    reconcile(conn, 1)
    assert _dup(conn, o) == near


def test_retired_item_rows_deduped_by_new_item(conn):
    _setup(conn)
    new = _tx(conn, "pluggy", "2026-11-05", -700, "new")
    old = _tx(conn, "pluggy", "2026-11-05", -700, "old")
    assert reconcile(conn, 1) == 1
    assert _dup(conn, old) == new
    assert _dup(conn, new) is None


def test_unknown_item_untouched(conn):
    # pluggy sem linha em items (ou item_id NULL): nem primária nem secundária.
    _setup(conn)
    ghost = _tx(conn, "pluggy", "2026-11-05", -700, "ghost")
    nul = _tx(conn, "pluggy", "2026-11-05", -700, None)
    new = _tx(conn, "pluggy", "2026-11-05", -700, "new")
    assert reconcile(conn, 1) == 0
    assert _dup(conn, ghost) is None and _dup(conn, nul) is None and _dup(conn, new) is None
    o = _tx(conn, "ofx", "2026-11-05", -700)
    reconcile(conn, 1)
    assert _dup(conn, o) == new


def test_idempotent(conn):
    _setup(conn)
    _tx(conn, "pluggy", "2026-11-04", -4590, "new")
    _tx(conn, "ofx", "2026-11-03", -4590)
    assert reconcile(conn, 1) == 1
    assert reconcile(conn, 1) == 0


def test_rematch_after_unmark_does_not_reuse_taken_primary(conn):
    _setup(conn)
    p1 = _tx(conn, "pluggy", "2026-11-05", -500, "new")
    o1 = _tx(conn, "ofx", "2026-11-05", -500)
    o2 = _tx(conn, "ofx", "2026-11-05", -500)
    assert reconcile(conn, 1) == 1
    assert _dup(conn, o1) == p1 and _dup(conn, o2) is None
    p2 = _tx(conn, "pluggy", "2026-11-05", -500, "new")
    assert reconcile(conn, 1) == 1
    assert _dup(conn, o2) == p2
    # R16: marca zerada (primaria apagada) -> reconcile casa de novo
    conn.execute("UPDATE transactions SET duplicate_of = NULL WHERE id = ?", (o1,))
    assert reconcile(conn, 1) == 1  # p1 ficou livre
    assert _dup(conn, o1) == p1


def test_exactly_2_days_matches(conn):
    _setup(conn)
    p = _tx(conn, "pluggy", "2026-11-05", -100, "new")
    o = _tx(conn, "ofx", "2026-11-03", -100)
    assert reconcile(conn, 1) == 1 and _dup(conn, o) == p


def test_equal_diff_smallest_id_wins(conn):
    _setup(conn)
    a = _tx(conn, "pluggy", "2026-11-04", -100, "new")
    _tx(conn, "pluggy", "2026-11-06", -100, "new")
    o = _tx(conn, "ofx", "2026-11-05", -100)
    reconcile(conn, 1)
    assert _dup(conn, o) == a


def test_secondaries_processed_by_date_then_id(conn):
    _setup(conn)
    p = _tx(conn, "pluggy", "2026-11-05", -100, "new")
    late = _tx(conn, "ofx", "2026-11-05", -100)
    early = _tx(conn, "ofx", "2026-11-04", -100)
    assert reconcile(conn, 1) == 1
    assert _dup(conn, early) == p and _dup(conn, late) is None


def test_marked_row_not_usable_as_primary_after_reactivation(conn):
    _setup(conn)
    y = _tx(conn, "pluggy", "2026-11-05", -300, "new")
    x = _tx(conn, "pluggy", "2026-11-05", -300, "old")
    assert reconcile(conn, 1) == 1 and _dup(conn, x) == y
    conn.execute("UPDATE items SET active = 1 WHERE id = 'old'")
    s = _tx(conn, "ofx", "2026-11-05", -300)
    reconcile(conn, 1)
    assert _dup(conn, s) != x
    assert _dup(conn, x) == y
    assert y in [r[0] for r in conn.execute("SELECT id FROM v_transactions")]


def test_renewal_chain_leaves_only_newest_visible(conn):
    _setup(conn)
    conn.execute("UPDATE items SET active = 1 WHERE id = 'old'")
    y = _tx(conn, "pluggy", "2026-11-05", -900, "old")
    s = _tx(conn, "ofx", "2026-11-05", -900)
    assert reconcile(conn, 1) == 1 and _dup(conn, s) == y
    conn.execute("UPDATE items SET active = 0 WHERE id = 'old'")
    z = _tx(conn, "pluggy", "2026-11-05", -900, "new")
    reconcile(conn, 1)
    assert _dup(conn, s) == y  # R26: marca antiga nao e limpa
    assert _dup(conn, y) == z
    assert [r[0] for r in conn.execute("SELECT id FROM v_transactions")] == [z]


def test_other_account_ignored(conn):
    _setup(conn)
    conn.execute(
        "INSERT INTO accounts (id,account_key,type,subtype,name,number_tail,balance_cents,updated_at)"
        " VALUES (2,'k2','BANK','CHECKING','c','9999',0,'2026-11-01')"
    )
    _tx(conn, "pluggy", "2026-11-05", -500, "new")
    o = _tx(conn, "ofx", "2026-11-05", -500)
    conn.execute("UPDATE transactions SET account_id=2 WHERE id=?", (o,))
    assert reconcile(conn, 1) == 0


def test_view_hides_duplicates(conn):
    _setup(conn)
    p = _tx(conn, "pluggy", "2026-11-04", -4590, "new")
    _tx(conn, "ofx", "2026-11-03", -4590)
    reconcile(conn, 1)
    ids = [r[0] for r in conn.execute("SELECT id FROM v_transactions")]
    assert ids == [p]
