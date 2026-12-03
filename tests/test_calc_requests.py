from datetime import date, datetime, timedelta, timezone

import pytest

from fin.calc import requests as rq
from fin.market import refresh, store
from fin.market.bcb import SgsPoint
from tests.factories import add_account, add_history, add_item

TODAY = date(2026, 12, 2)
NOW = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
MONTHS = ["2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11"]


@pytest.fixture
def db(conn):
    from test_market import Http
    add_item(conn)
    chk = add_account(conn, name="Corrente")
    sav = add_account(conn, name="Poupança", subtype="SAVINGS_ACCOUNT")
    add_history(conn, chk, {m: {"Mercado": 300_000, "Delivery": 40_000} for m in MONTHS})
    conn.execute("UPDATE accounts SET balance_cents = 500_000 WHERE id = ?", (chk,))
    conn.execute("UPDATE accounts SET balance_cents = 1_500_000 WHERE id = ?", (sav,))
    refresh.refresh(conn, NOW, TODAY, Http())
    return conn


def compare(**over):
    return {"kind": "compare", "amount_cents": 1_000_000, "months": 12, "cdb_pct": None,
            "lci_pct": None, **over}


def what_if(**over):
    return {"kind": "what_if", "mode": "aporte", "amount_cents": 50_000, "category": None,
            "from_product": None, "to_product": "tesouro_selic", "pct_cdi": None, "years": None,
            **over}


def test_none_means_no_calc_and_garbage_is_an_error():
    assert rq.parse_calc(None) is None
    for raw in ("x", [], {"kind": "x"}, {}, {"kind": "compare"}, {**compare(), "extra": 1}):
        assert isinstance(rq.parse_calc(raw), rq.CalcError)


@pytest.mark.parametrize("raw", [
    compare(months=0), compare(months=121), compare(months="12"), compare(months=True),
    compare(amount_cents=-1), compare(amount_cents=0), compare(amount_cents="10"),
    compare(amount_cents=True), compare(cdb_pct=0), compare(cdb_pct=301), compare(cdb_pct="100"),
    {"kind": "retro", "amount_cents": 1, "months": 2}, {"kind": "retro", "amount_cents": 1, "months": 25},
    {"kind": "emergency", "target_months": 0}, {"kind": "emergency", "target_months": "6"},
    {"kind": "emergency", "target_months": 37},
    what_if(mode="trocar"), what_if(amount_cents=0), what_if(to_product=None),
    what_if(to_product="bitcoin"), what_if(mode="mover"), what_if(mode="corte"),
    what_if(mode="corte", category="  "), what_if(years=[31]), what_if(years=[0]),
    what_if(years=[5, True]), what_if(years="5"), what_if(years=[1, 2, 3, 4, 5]), what_if(pct_cdi=0),
])
def test_invalid_requests_rejected(raw):
    assert isinstance(rq.parse_calc(raw), rq.CalcError)


def test_valid_requests_parse():
    assert rq.parse_calc(compare()).kind == "compare"
    assert rq.parse_calc({"kind": "goals"}).kind == "goals"
    assert rq.parse_calc({"kind": "emergency", "target_months": None}).params == {"target_months": None}
    assert rq.parse_calc(what_if(mode="mover", from_product="poupanca")).kind == "what_if"


def test_compare_runs_and_splits_premises(db):
    res = rq.run(db, rq.parse_calc(compare(cdb_pct=110)), TODAY)
    assert "Comparação para R$ 10.000,00 por 12 meses" in res.body and "CDB/RDB 110% do CDI" in res.body
    assert "Premissas" not in res.body and res.premises.startswith("Premissas e fontes:")
    assert "27/11/2026" in res.premises


def test_compare_without_amount_uses_available_money(db):
    res = rq.run(db, rq.parse_calc(compare(amount_cents=None)), TODAY)
    assert "R$ 20.000,00" in res.body


def test_emergency_and_goals_kinds(db):
    res = rq.run(db, rq.parse_calc({"kind": "emergency", "target_months": 3}), TODAY)
    assert "cobre" in res.body and "referência" in (res.body + res.premises)
    assert "ainda não tem metas" in rq.run(db, rq.parse_calc({"kind": "goals"}), TODAY).body.lower().replace("você ", "")


def test_what_if_modes(db):
    a = rq.run(db, rq.parse_calc(what_if()), TODAY)
    assert "E se eu aportar R$ 500,00/mês em Tesouro Selic" in a.body and "Em 5 anos" in a.body
    m = rq.run(db, rq.parse_calc(what_if(mode="mover", amount_cents=1_000_000, from_product="poupanca",
                                         to_product="cdb", years=[5])), TODAY)
    assert "mover R$ 10.000,00 de poupança para CDB" in m.body and "Em 10 anos" not in m.body
    c = rq.run(db, rq.parse_calc(what_if(mode="corte", category="delivery", amount_cents=100_000,
                                         to_product="tesouro_selic", years=[5])), TODAY)
    assert "limitei o corte" in c.body and "R$ 400,00" in c.body  # gasta 400/mês, pediu 1000
    none = rq.run(db, rq.parse_calc(what_if(mode="corte", category="Viagens")), TODAY)
    assert "Não achei gasto mensal" in none.body


def test_retro_uses_cached_history(db):
    days = [TODAY - timedelta(days=i) for i in range(380) if (TODAY - timedelta(days=i)).weekday() < 5]
    for series, v in (("cdi_dia", 0.05), ("selic_dia", 0.0506)):
        store.save_sgs(db, series, [SgsPoint(d.isoformat(), v) for d in days], "x")
    first = (TODAY - timedelta(days=380)).isoformat()
    store.save_sgs(db, "selic_meta", [SgsPoint(first, 13.75)], "x")
    store.save_sgs(db, "tr", [SgsPoint(first, 0.17)], "x")
    res = rq.run(db, rq.parse_calc({"kind": "retro", "amount_cents": 1_000_000, "months": 12}), TODAY)
    assert "histórico, não previsão" in res.body


def test_missing_market_data_is_reported_not_raised(conn):
    add_item(conn)
    res = rq.run(conn, rq.parse_calc(compare()), TODAY)
    assert "Não consegui calcular" in res.body and "fin mercado" in res.body and res.premises == ""
