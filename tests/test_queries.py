from datetime import date

import pytest

from fin.categories import add_rule, list_rules
from fin.queries import (
    EXCLUDED_FROM_SPENDING, balances, investments_summary, renewal_warnings, spending, status,
    upcoming_bills,
)

NOW = "2026-11-01T00:00:00"


def add_item(conn, item_id="i1", active=1, level="OK", msg="ok"):
    conn.execute(
        "insert into items values (?,?,?,?,?,?,?,?,?,?,?)",
        (item_id, 1, "Banco", active, "UPDATED", None, None, None, level, msg, NOW))


def add_account(conn, key="1:CHECKING_ACCOUNT:0001", pid="p1", item="i1", name="Conta",
                typ="BANK", sub="CHECKING_ACCOUNT", bal=1000, limit=None, avail=None, tail="0001"):
    cur = conn.execute(
        "insert into accounts(account_key,pluggy_account_id,item_id,type,subtype,name,"
        "number_tail,balance_cents,credit_limit_cents,available_limit_cents,updated_at) "
        "values (?,?,?,?,?,?,?,?,?,?,?)",
        (key, pid, item, typ, sub, name, tail, bal, limit, avail, NOW))
    return cur.lastrowid


_n = [0]


def add_tx(conn, acc, desc, amount, d="2026-11-05", cat=None, dup=None):
    _n[0] += 1
    conn.execute(
        "insert into transactions(account_id,source,external_id,date,description,amount_cents,"
        "pluggy_category,status,duplicate_of,imported_at) values (?,?,?,?,?,?,?,?,?,?)",
        (acc, "pluggy", f"x{_n[0]}", d, desc, amount, cat, "POSTED", dup, NOW))
    return conn.execute("select last_insert_rowid()").fetchone()[0]


def totals(conn, month="2026-11"):
    return {r["category"]: r["total_cents"] for r in spending(conn, month)}


@pytest.fixture
def acc(conn):
    add_item(conn)
    return add_account(conn)


def test_bill_payment_not_double_counted(conn, acc):
    card = add_account(conn, key="1:CREDIT_CARD:9999", pid="p2", typ="CREDIT", sub="CREDIT_CARD")
    add_tx(conn, card, "Mercado", -30000, cat="Supermarkets")
    add_tx(conn, acc, "Fatura", -30000, cat="Credit card payment")
    assert sum(totals(conn).values()) == 30000


def test_own_transfer_excluded(conn, acc):
    add_tx(conn, acc, "TED", -5000, cat="Same person transfer - TED")
    add_tx(conn, acc, "x", -700, cat="Transferência própria")
    assert totals(conn) == {}


def card(conn):
    return add_account(conn, key="1:CREDIT_CARD:9999", pid="p2", typ="CREDIT", sub="CREDIT_CARD")


def test_refund_reduces_category(conn, acc):
    c = card(conn)
    add_tx(conn, c, "Loja", -10000, cat="Shopping")
    add_tx(conn, c, "Estorno Loja", 4000, cat="Shopping")
    assert totals(conn) == {"Shopping": 6000}


def test_bank_income_not_netted_against_spending(conn, acc):
    # R39: PIX de saída 1.000 e PIX de entrada 1.200 na mesma categoria (conta corrente)
    add_tx(conn, acc, "PIX enviado", -100000, cat="Transfer - PIX")
    add_tx(conn, acc, "PIX recebido", 120000, cat="Transfer - PIX")
    assert totals(conn) == {"Transfer - PIX": 100000}


def test_card_refund_and_bank_outflow_same_category(conn, acc):
    c = card(conn)
    add_tx(conn, c, "Loja", -10000, cat="Shopping")
    add_tx(conn, c, "Estorno", 3000, cat="Shopping")
    add_tx(conn, acc, "Loja debito", -2000, cat="Shopping")
    add_tx(conn, acc, "Cashback", 5000, cat="Shopping")
    assert totals(conn) == {"Shopping": 9000}


def test_refund_only_category_omitted(conn, acc):
    add_tx(conn, acc, "Estorno", 4000, cat="Shopping")
    assert totals(conn) == {}


def test_rule_overrides_pluggy_category_retroactively(conn, acc):
    add_tx(conn, acc, "PIX FULANO", -80000, cat="Transfers")
    assert totals(conn) == {"Transfers": 80000}
    rid = add_rule(conn, "PIX FULANO", "Aluguel")
    assert totals(conn) == {"Aluguel": 80000}
    assert list_rules(conn)[0]["id"] == rid
    assert list_rules(conn)[0]["category"] == "Aluguel"


def test_rule_case_and_accent_insensitive(conn, acc):
    add_tx(conn, acc, "Padaria São João", -1000)
    add_rule(conn, "sao joao", "Padaria")
    assert totals(conn) == {"Padaria": 1000}


def test_empty_rule_rejected(conn):
    with pytest.raises(ValueError):
        add_rule(conn, "  ", "X")
    with pytest.raises(ValueError):
        add_rule(conn, "a", " ")


def test_duplicates_ignored(conn, acc):
    first = add_tx(conn, acc, "Cafe", -500, cat="Food")
    add_tx(conn, acc, "Cafe", -500, cat="Food", dup=first)
    assert totals(conn) == {"Food": 500}


def test_month_filter_and_sorted(conn, acc):
    add_tx(conn, acc, "a", -100, cat="A")
    add_tx(conn, acc, "b", -900, cat="B")
    add_tx(conn, acc, "c", -50, d="2026-10-31", cat="C")
    assert [r["category"] for r in spending(conn, "2026-11")] == ["B", "A"]


def test_status_includes_consent_and_last_update(conn):
    add_item(conn, "i1")
    conn.execute("update items set consent_expires_at='2027-03-01T12:00:00.000Z',"
                 " last_updated_at='2026-11-06T09:30:00.000Z' where id='i1'")
    add_item(conn, "i2")
    rows = {r["item_id"]: r for r in status(conn)}
    assert rows["i1"]["consent_expires_at"] == "2027-03-01T12:00:00.000Z"
    assert rows["i1"]["last_updated_at"] == "2026-11-06T09:30:00.000Z"
    assert rows["i1"]["connector_id"] == 1
    assert rows["i2"]["consent_expires_at"] is None and rows["i2"]["last_updated_at"] is None


def test_status_shows_error_message(conn):
    add_item(conn, "ok1", 1, "OK", "tudo certo")
    add_item(conn, "off", 0, "OK", "x")
    add_item(conn, "bad", 1, "ERRO", "login falhou")
    conn.execute("insert into sync_runs(item_id,started_at,finished_at,ok,message) values "
                 "('bad','a','2026-11-01T10',1,''),('bad','a','2026-11-02T10',0,'e')")
    rows = status(conn)
    assert rows[-1]["item_id"] == "off"
    bad = next(r for r in rows if r["item_id"] == "bad")
    assert bad["health_message"] == "login falhou"
    assert bad["last_ok_sync"] == "2026-11-01T10"
    assert next(r for r in rows if r["item_id"] == "ok1")["last_ok_sync"] is None


def test_balances_visibility(conn):
    add_item(conn, "i1", 1)
    add_item(conn, "i2", 0)
    add_account(conn, key="a", pid="pa", item="i1", name="Ativa")
    add_account(conn, key="b", pid="pb", item="i2", name="Inativa")
    add_account(conn, key="manual:x", pid=None, item=None, name="Manual")
    rows = balances(conn)
    assert {r["name"] for r in rows} == {"Ativa", "Manual"}
    ids = {r["name"]: r["id"] for r in rows}
    assert ids["Ativa"] == conn.execute("select id from accounts where account_key='a'").fetchone()[0]


def test_upcoming_bills(conn):
    add_item(conn, "i1", 1)
    a = add_account(conn, name="Cartao")
    add_item(conn, "i2", 0)
    b = add_account(conn, key="z", pid="pz", item="i2", name="Velho")
    for pid, acc_id, due in (("b1", a, "2026-11-20"), ("b0", a, "2026-11-01"),
                             ("b2", a, "2026-11-10"), ("b3", b, "2026-11-12")):
        conn.execute("insert into bills values (?,?,?,?,?)", (pid, acc_id, due, 100, None))
    rows = upcoming_bills(conn, date(2026, 11, 5))
    assert [r["due_date"] for r in rows] == ["2026-11-10", "2026-11-20"]
    assert rows[0]["account_name"] == "Cartao"


def test_investments_summary_hides_vanished(conn):
    add_item(conn, "i1")
    for i, (name, typ, bal, last) in enumerate(
            [("CDB", "FIXED_INCOME", 1000, "2026-11-05"), ("LCI", "FIXED_INCOME", 500, "2026-11-05"),
             ("Sumido", "FIXED_INCOME", 9999, "2026-11-01"), ("ETF", "MUTUAL_FUND", 200, "2026-11-05")], 1):
        conn.execute(
            "insert into investments(id,inv_key,pluggy_investment_id,item_id,type,name,"
            "balance_cents,invested_cents,updated_at) values (?,?,?,?,?,?,?,?,?)",
            (i, f"k{i}", f"p{i}", "i1", typ, name, bal, bal - 100, NOW))
        conn.execute("insert into investment_snapshots values (?,?,?)", (i, last, bal))
    r = investments_summary(conn)
    assert {a["name"] for a in r["assets"]} == {"CDB", "LCI", "ETF"}
    ft = next(t for t in r["by_type"] if t["type"] == "FIXED_INCOME")
    assert ft["balance_cents"] == 1500 and ft["invested_cents"] == 1300


def test_excluded_contains_required():
    assert {"Credit card payment", "Same person transfer", "Transferência própria",
            "Pagamento de fatura"} <= EXCLUDED_FROM_SPENDING


@pytest.mark.parametrize("cat", [
    "transferencia propria", "TRANSFERÊNCIA PRÓPRIA", "pagamento de fatura",
    "Transferência própria", "credit card payment"])
def test_exclusion_is_fold_insensitive(conn, acc, cat):
    add_tx(conn, acc, "qualquer", -5000, cat=cat)
    assert totals(conn) == {}


def _inv(conn, i, item, name, bal, day="2026-11-05"):
    conn.execute(
        "insert into investments(id,inv_key,pluggy_investment_id,item_id,type,name,"
        "balance_cents,invested_cents,updated_at) values (?,?,?,?,?,?,?,?,?)",
        (i, f"k{i}", f"p{i}", item, "FIXED_INCOME", name, bal, None, NOW))
    conn.execute("insert into investment_snapshots values (?,?,?)", (i, day, bal))


def test_investments_summary_hides_inactive_item(conn):
    # R40: item removido da configuração -> posições somem do resumo
    add_item(conn, "i1", 1)
    add_item(conn, "old", 0)
    _inv(conn, 1, "i1", "CDB ativo", 1000)
    _inv(conn, 2, "old", "CDB velho", 5000)
    r = investments_summary(conn)
    assert [a["name"] for a in r["assets"]] == ["CDB ativo"]
    assert r["by_type"] == [{"type": "FIXED_INCOME", "balance_cents": 1000,
                             "invested_cents": 0, "count": 1}]


TODAY = date(2026, 11, 7)


def test_renewal_warning_for_rekeyed_account(conn):
    # R41: conta do item inativo com transações recentes e sem par (subtipo+final) no ativo
    add_item(conn, "old", 0)
    add_item(conn, "new", 1)
    old_card = add_account(conn, key="1:CREDIT_CARD:1111", pid=None, item="old", name="Cartao",
                           typ="CREDIT", sub="CREDIT_CARD", tail="1111")
    add_account(conn, key="1:CREDIT_CARD:2222", pid="pn", item="new", name="Cartao",
                typ="CREDIT", sub="CREDIT_CARD", tail="2222")
    add_tx(conn, old_card, "x", -100, d="2026-10-01")
    [w] = renewal_warnings(conn, TODAY)
    assert w["item_id"] == "old" and w["account_id"] == old_card
    assert "Cartao" in w["message"] and "1111" in w["message"]
    assert "renovacao" in w["message"]


def test_no_renewal_warning_when_matched_or_old(conn):
    add_item(conn, "old", 0)
    add_item(conn, "new", 1)
    # par com mesmo subtipo+final em item ativo -> sem aviso
    a = add_account(conn, key="1:CHECKING_ACCOUNT:0001", pid=None, item="old", tail="0001")
    add_account(conn, key="2:CHECKING_ACCOUNT:0001", pid="pn", item="new", tail="0001")
    add_tx(conn, a, "x", -100, d="2026-10-01")
    # sem transação nos últimos 365 dias -> sem aviso
    b = add_account(conn, key="1:SAVINGS_ACCOUNT:7777", pid=None, item="old",
                    sub="SAVINGS_ACCOUNT", tail="7777")
    add_tx(conn, b, "x", -100, d="2025-11-06")
    # conta de item ativo -> sem aviso
    c = add_account(conn, key="2:CREDIT_CARD:5555", pid="pc", item="new", typ="CREDIT",
                    sub="CREDIT_CARD", tail="5555")
    add_tx(conn, c, "x", -100, d="2026-11-01")
    assert renewal_warnings(conn, TODAY) == []
