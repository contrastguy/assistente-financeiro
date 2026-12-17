from pathlib import Path

import pytest

from fin.ofx_import import ImportReport, _asof, import_ofx, parse_statement, preview

OFX = Path(__file__).parent / "fixtures" / "ofx"
BRADESCO = OFX / "bradesco_v1_latin1.ofx"
INTER = OFX / "inter_v2.ofx"


def _rows(conn, account_id):
    rows = conn.execute(
        "SELECT external_id, date, description, amount_cents, status, pluggy_category "
        "FROM transactions WHERE account_id = ? AND source = 'ofx' ORDER BY external_id",
        (account_id,),
    ).fetchall()
    return [tuple(r) for r in rows]


def test_import_bradesco_v1_latin1(conn):
    report = import_ofx(conn, BRADESCO, new_account_name="Bradesco manual")
    assert report == ImportReport(inserted=3, skipped=0, duplicates=0)
    acc = conn.execute(
        "SELECT id, account_key, type, subtype, name, number_tail, balance_cents "
        "FROM accounts WHERE account_key = 'manual:Bradesco manual'"
    ).fetchone()
    assert tuple(acc)[2:] == ("BANK", "CHECKING_ACCOUNT", "Bradesco manual", "", 144176)
    rows = _rows(conn, acc[0])
    assert rows == [
        (f"{acc[0]}:BRD0001", "2026-11-03", "PAGTO ELETRÔNICO", -4590, "POSTED", None),
        (f"{acc[0]}:BRD0002", "2026-11-04", "SALARIO NOVEMBRO", 150000, "POSTED", None),
        (f"{acc[0]}:BRD0003", "2026-11-05", "COMPRA CARTÃO", -1234, "POSTED", None),
    ]


def test_reimport_is_skipped(conn):
    import_ofx(conn, BRADESCO, new_account_name="B")
    aid = conn.execute("SELECT id FROM accounts WHERE account_key='manual:B'").fetchone()[0]
    again = import_ofx(conn, BRADESCO, account_id=aid)
    assert again == ImportReport(inserted=0, skipped=3, duplicates=0)
    # nova conta com o mesmo nome reaproveita a existente
    third = import_ofx(conn, BRADESCO, new_account_name="B")
    assert third.inserted == 0 and third.skipped == 3
    assert conn.execute("SELECT count(*) FROM accounts").fetchone()[0] == 1


def test_import_dedups_against_pluggy(conn):
    conn.execute("INSERT INTO items VALUES ('it',1,'B',1,'UPDATED',NULL,NULL,NULL,'OK','','2026-11-01')")
    conn.execute(
        "INSERT INTO accounts (id,account_key,type,subtype,name,number_tail,balance_cents,updated_at)"
        " VALUES (1,'k','BANK','CHECKING_ACCOUNT','c','1234',0,'2026-11-01')"
    )
    conn.execute(
        "INSERT INTO transactions (account_id,source,external_id,item_id,date,description,"
        "amount_cents,status,imported_at) VALUES (1,'pluggy','p1','it','2026-11-04',"
        "'Pagto',-4590,'POSTED','2026-11-05')"
    )
    report = import_ofx(conn, BRADESCO, account_id=1)
    assert report == ImportReport(inserted=3, skipped=0, duplicates=1)
    dup = conn.execute(
        "SELECT amount_cents FROM transactions WHERE duplicate_of IS NOT NULL"
    ).fetchall()
    assert [tuple(r) for r in dup] == [(-4590,)]


def test_requires_exactly_one_target(conn):
    with pytest.raises(ValueError):
        import_ofx(conn, BRADESCO)
    with pytest.raises(ValueError):
        import_ofx(conn, BRADESCO, account_id=1, new_account_name="x")


def test_unknown_account_id_raises(conn):
    with pytest.raises(ValueError, match="não encontrada"):
        import_ofx(conn, BRADESCO, account_id=99)


def test_import_inter_v2_utf8_without_fitid(conn):
    """Sem FITID o id é derivado; idênticas no mesmo arquivo ganham ordinal e não colapsam."""
    report = import_ofx(conn, INTER, new_account_name="Inter")
    assert report.inserted == 3
    aid = conn.execute("SELECT id FROM accounts").fetchone()[0]
    ids = [r[0] for r in _rows(conn, aid)]
    assert len(set(ids)) == 3
    assert {r[1] for r in _rows(conn, aid)} == {"2026-11-02"}
    assert import_ofx(conn, INTER, account_id=aid).skipped == 3


def test_fitid_present_and_missing_mixed_ids_stable(conn):
    import_ofx(conn, INTER, new_account_name="Inter")
    aid = conn.execute("SELECT id FROM accounts").fetchone()[0]
    ids = sorted(r[0] for r in _rows(conn, aid))
    assert f"{aid}:INT0001" in ids


def test_date_is_as_written_not_utc(conn):
    assert b"20261104235900[-3:BRT]" in BRADESCO.read_bytes()
    import_ofx(conn, BRADESCO, new_account_name="L")
    aid = conn.execute("SELECT id FROM accounts").fetchone()[0]
    assert ("2026-11-04" in {r[1] for r in _rows(conn, aid)})  # 23:59 -03 não vira dia 05


def test_malformed_ofx_raises_valueerror(conn, tmp_path):
    f = tmp_path / "ruim.ofx"
    f.write_bytes(b"isto nao e ofx SEGREDO123")
    with pytest.raises(ValueError) as exc:
        import_ofx(conn, f, new_account_name="X")
    assert "ruim.ofx" in str(exc.value)
    assert "SEGREDO123" not in str(exc.value)
    assert conn.execute("SELECT count(*) FROM accounts").fetchone()[0] == 0


def test_header_charset_normalized(conn, tmp_path):
    """Cabeçalho v1 com CHARSET:1252 e acentos cp1252 sobrevive (caminho de normalização)."""
    raw = BRADESCO.read_bytes()
    assert b"CHARSET:1252" in raw and b"\xd4" in raw
    import_ofx(conn, BRADESCO, new_account_name="N")
    assert conn.execute(
        "SELECT count(*) FROM transactions WHERE description = 'PAGTO ELETRÔNICO'"
    ).fetchone()[0] == 1


def test_multiple_statements_rejected(conn, tmp_path):
    raw = INTER.read_bytes().decode("utf-8")
    start, end = raw.index("<STMTTRNRS>"), raw.index("</STMTTRNRS>") + len("</STMTTRNRS>")
    f = tmp_path / "duas.ofx"
    f.write_bytes(raw.replace(raw[start:end], raw[start:end] * 2).encode("utf-8"))
    with pytest.raises(ValueError, match="duas.ofx"):
        import_ofx(conn, f, new_account_name="X")
    assert conn.execute("SELECT count(*) FROM accounts").fetchone()[0] == 0


def test_repeated_fitid_in_file_gets_suffix(conn, tmp_path):
    raw = INTER.read_bytes().decode("utf-8")
    start, end = raw.index("<STMTTRN>"), raw.index("</BANKTRANLIST>")
    trns = (
        "<STMTTRN><TRNTYPE>DEBIT</TRNTYPE><DTPOSTED>20261102</DTPOSTED><TRNAMT>-20.00</TRNAMT>"
        "<FITID>DUP1</FITID><MEMO>Um</MEMO></STMTTRN>"
        "<STMTTRN><TRNTYPE>DEBIT</TRNTYPE><DTPOSTED>20261103</DTPOSTED><TRNAMT>-30.00</TRNAMT>"
        "<FITID>DUP1</FITID><MEMO>Dois</MEMO></STMTTRN>"
    )
    f = tmp_path / "rep.ofx"
    f.write_bytes((raw[:start] + trns + raw[end:]).encode("utf-8"))
    r = import_ofx(conn, f, new_account_name="R")
    aid = conn.execute("SELECT id FROM accounts").fetchone()[0]
    assert r.inserted == 2
    assert [x[0] for x in _rows(conn, aid)] == [f"{aid}:DUP1", f"{aid}:DUP1#2"]
    assert import_ofx(conn, f, account_id=aid) == ImportReport(0, 2, 0)


def test_utf8_bom_xml_imports(conn, tmp_path):
    f = tmp_path / "bom.ofx"
    f.write_bytes(b"\xef\xbb\xbf" + INTER.read_bytes())
    assert import_ofx(conn, f, new_account_name="B").inserted == 3


def test_crlf_v1_preserved_with_accents(conn, tmp_path):
    raw = BRADESCO.read_bytes()
    assert b"\r\n" in raw
    f = tmp_path / "crlf.ofx"
    f.write_bytes(raw)
    assert import_ofx(conn, f, new_account_name="C").inserted == 3
    assert conn.execute(
        "SELECT count(*) FROM transactions WHERE description='COMPRA CARTÃO'"
    ).fetchone()[0] == 1


def test_new_account_without_ledger_balance_is_null(conn, tmp_path):
    raw = INTER.read_bytes().decode("utf-8")
    start = raw.index("<LEDGERBAL>")
    end = raw.index("</LEDGERBAL>") + len("</LEDGERBAL>")
    f = tmp_path / "semsaldo.ofx"
    f.write_bytes((raw[:start] + raw[end:]).encode("utf-8"))
    import_ofx(conn, f, new_account_name="S")
    assert conn.execute("SELECT balance_cents FROM accounts").fetchone()[0] is None  # não 0


def _ofx_snaps(conn):
    return [tuple(r) for r in conn.execute(
        "SELECT date, balance_cents, source FROM account_snapshots ORDER BY account_id, date")]


def test_ledger_balance_writes_ofx_snapshot_on_dtasof(conn):
    import_ofx(conn, BRADESCO, new_account_name="Bradesco manual")
    assert _ofx_snaps(conn) == [("2026-11-05", 144176, "ofx")]
    # DTASOF só com data: captured_at fica só a data (hora desconhecida), não a hora da importação
    assert conn.execute("SELECT captured_at FROM account_snapshots").fetchone()[0] == "2026-11-05"
    import_ofx(conn, BRADESCO, new_account_name="Bradesco manual")  # reimportar não duplica
    assert _ofx_snaps(conn) == [("2026-11-05", 144176, "ofx")]


def test_ofx_snapshot_does_not_overwrite_pluggy(conn):
    import_ofx(conn, INTER, new_account_name="Inter manual")
    acc = conn.execute("SELECT id FROM accounts").fetchone()[0]
    conn.execute("UPDATE account_snapshots SET balance_cents = 1, source = 'pluggy'")
    import_ofx(conn, INTER, account_id=acc)
    assert _ofx_snaps(conn) == [("2026-11-05", 1, "pluggy")]


def test_ledger_balance_without_dtasof_writes_no_snapshot(conn, tmp_path):
    raw = INTER.read_bytes().decode("utf-8")
    f = tmp_path / "semdata.ofx"
    f.write_bytes(raw.replace("<DTASOF>20261105</DTASOF>", "").encode("utf-8"))
    import_ofx(conn, f, new_account_name="S")
    assert conn.execute("SELECT balance_cents FROM accounts").fetchone()[0] == 10050
    assert _ofx_snaps(conn) == []


def test_without_ledger_balance_no_snapshot(conn, tmp_path):
    raw = INTER.read_bytes().decode("utf-8")
    start = raw.index("<LEDGERBAL>")
    end = raw.index("</LEDGERBAL>") + len("</LEDGERBAL>")
    f = tmp_path / "semsaldo.ofx"
    f.write_bytes((raw[:start] + raw[end:]).encode("utf-8"))
    import_ofx(conn, f, new_account_name="S")
    assert _ofx_snaps(conn) == []


def test_preview_writes_no_snapshot(conn):
    import_ofx(conn, INTER, new_account_name="Inter manual")
    conn.execute("DELETE FROM account_snapshots")
    acc = conn.execute("SELECT id FROM accounts").fetchone()[0]
    preview(conn, parse_statement(INTER.read_bytes(), INTER.name), acc)
    assert _ofx_snaps(conn) == []


@pytest.mark.parametrize("raw,expected", [
    ("20261105", ("2026-11-05", "2026-11-05")),
    ("20261231120000[-3:BRT]", ("2026-12-31", "2026-12-31T15:00:00+00:00")),
    ("20270101013000[0:GMT]", ("2026-12-31", "2027-01-01T01:30:00+00:00")),   # 22:30 em SP
    ("20270101013000.000[+0:UTC]", ("2026-12-31", "2027-01-01T01:30:00+00:00")),
    ("20261231235959", ("2026-12-31", "2027-01-01T02:59:59+00:00")),         # sem fuso: local
    ("20261231000000[-3:BRT]", ("2026-12-31", "2026-12-31")),                # meia-noite: sem hora
    ("lixo", None),
])
def test_dtasof_timezone(raw, expected):
    assert _asof(raw) == expected


def test_dtasof_with_utc_timezone_moves_snapshot_to_local_day(conn, tmp_path):
    raw = INTER.read_bytes().decode("utf-8")
    f = tmp_path / "gmt.ofx"
    f.write_bytes(raw.replace("<DTASOF>20261105</DTASOF>",
                              "<DTASOF>20261106013000[0:GMT]</DTASOF>").encode("utf-8"))
    import_ofx(conn, f, new_account_name="S")
    row = conn.execute("SELECT date, captured_at FROM account_snapshots").fetchone()
    assert tuple(row) == ("2026-11-05", "2026-11-06T01:30:00+00:00")


def test_credit_card_statement_writes_no_snapshot(conn, tmp_path):
    raw = INTER.read_bytes().decode("utf-8")
    card = (raw.replace("BANKMSGSRSV1", "CREDITCARDMSGSRSV1")
               .replace("STMTTRNRS", "CCSTMTTRNRS").replace("STMTRS", "CCSTMTRS")
               .replace("<BANKACCTFROM><BANKID>0077</BANKID><ACCTID>98765</ACCTID>"
                        "<ACCTTYPE>CHECKING</ACCTTYPE></BANKACCTFROM>",
                        "<CCACCTFROM><ACCTID>98765</ACCTID></CCACCTFROM>"))
    f = tmp_path / "cartao.ofx"
    f.write_bytes(card.encode("utf-8"))
    assert parse_statement(f.read_bytes(), f.name).card
    import_ofx(conn, f, new_account_name="Cartão manual")
    assert _ofx_snaps(conn) == []
