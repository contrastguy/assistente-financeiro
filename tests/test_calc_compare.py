from datetime import date, timedelta

import pytest

from factories_market import TODAY, snap
from fin.calc import compare as cmp
from fin.calc import fixed_income as fi
from fin.calc import scenarios as sc
from fin.market import store
from fin.market.bcb import SgsPoint

FLAT = dict(focus_selic={}, focus_ipca={}, focus_date=None, ipca_ytd=None, ipca_ytd_months=0)
A = 1_000_000  # R$ 10.000,00


def flat():
    return snap(**FLAT)


def row(c, prefix):
    return next(r for r in c.rows if r.name.startswith(prefix))


def test_cdb_100_cdi_12_months_by_hand():
    c = cmp.compare(flat(), A, 12)
    r = row(c, "CDB")
    # CDI constante 13,65% a.a. por 12 meses: bruto 13,65%; 365 dias -> IR 17,5%
    assert r.gross_cents == pytest.approx(A * 0.1365, abs=2)
    assert r.ir_cents == pytest.approx(A * 0.1365 * 0.175, abs=2) and r.iof_cents == 0
    assert r.net_cents == pytest.approx(A * 0.1365 * 0.825, abs=2)
    assert "exemplo" in r.name  # 100% veio do padrão, não do usuário


def test_lci_exempt_and_carencia_note():
    c = cmp.compare(flat(), A, 12, lci_pct=95)
    r = row(c, "LCI")
    assert r.ir_cents == 0 and r.net_cents == r.gross_cents and "exemplo" not in r.name
    assert r.gross_cents == pytest.approx(A * 0.95 * 0.1365, rel=0.01)
    short = cmp.compare(flat(), A, 2)
    assert any("carência" in n for n in row(short, "LCI").notes)


def test_poupanca_gross_equals_net_and_uses_05_plus_tr():
    r = row(cmp.compare(flat(), A, 12), "Poupança")
    assert r.ir_cents == 0 and r.net_cents == r.gross_cents
    assert r.gross_cents == pytest.approx(A * ((1.001705 * 1.005) ** 12 - 1), abs=2)


def test_one_month_cdb_has_no_iof_but_top_ir_bracket():
    r = row(cmp.compare(flat(), A, 1), "CDB")
    assert r.iof_cents == 0  # 1 mês = 30 dias: o IOF já zerou
    assert r.ir_cents == pytest.approx(r.gross_cents * 0.225, abs=2)  # faixa de até 180 dias


def test_tesouro_selic_custody_zero_up_to_10k_and_charged_above():
    assert row(cmp.compare(flat(), A, 12), "Tesouro Selic").custody_cents == 0
    big = row(cmp.compare(flat(), 3_000_000, 12), "Tesouro Selic")
    assert big.custody_cents == pytest.approx(2_000_000 * 0.002 * 365 / 365, abs=2)


def test_tesouro_hold_to_maturity_picks_nearest_title_and_flags_horizon():
    c = cmp.compare(flat(), A, 24)
    ipca = row(c, "Tesouro IPCA+")
    assert ipca.maturity == "2029-05-15" and ipca.months == fi.months_between(TODAY, "2029-05-15")
    pre = row(c, "Tesouro Prefixado")
    assert pre.maturity == "2029-01-01"
    text = cmp.render(flat(), c)
    assert "[vence em" in text and "marcação a mercado" in text
    # prefixado de 13,2% a.a. por ~25 meses, IR 15% (>720 dias)
    gross = (1.132 ** (pre.months / 12) - 1) * A
    assert pre.gross_cents == pytest.approx(gross, rel=0.002)


def test_ranking_sorted_by_net_rate_and_skips_missing_titles():
    c = cmp.compare(snap(**FLAT, tesouro=()), A, 12)
    assert [r.net_aa for r in c.rows] == sorted((r.net_aa for r in c.rows), reverse=True)
    assert len(c.skipped) == 3 and "Sem dados para" in cmp.render(snap(**FLAT, tesouro=()), c)


def test_with_focus_path_changes_result():
    assert row(cmp.compare(snap(), A, 36), "CDB").net_cents < row(cmp.compare(flat(), A, 36), "CDB").net_cents


def test_render_has_sources_and_dates_and_no_recommendation():
    text = cmp.render(snap(), cmp.compare(snap(), A, 12))
    for needle in ("Premissas e fontes", "03/12/2026", "BCB/SGS (01/12/2026)", "27/11/2026",
                   "Tesouro Transparente (01/12/2026)", "não é previsão nem recomendação",
                   "Fundo DI com come-cotas não entra"):
        assert needle in text


def test_missing_market_data_raises():
    with pytest.raises(sc.MissingMarketData):
        cmp.compare(snap(selic=None), A, 12)


def _fill(conn, days=380, cdi=0.05, selic=0.0506, meta=13.75, tr=0.17):
    pts = [(TODAY - timedelta(days=i)) for i in range(days) if (TODAY - timedelta(days=i)).weekday() < 5]
    store.save_sgs(conn, "cdi_dia", [SgsPoint(d.isoformat(), cdi) for d in pts], "x")
    store.save_sgs(conn, "selic_dia", [SgsPoint(d.isoformat(), selic) for d in pts], "x")
    store.save_sgs(conn, "selic_meta", [SgsPoint((TODAY - timedelta(days=days)).isoformat(), meta)], "x")
    store.save_sgs(conn, "tr", [SgsPoint((TODAY - timedelta(days=days)).isoformat(), tr)], "x")


def test_retro_compares_poupanca_with_cdb_and_selic(conn):
    _fill(conn)
    r = cmp.retro(conn, A, TODAY, 12)
    assert r is not None
    assert r.poupanca_cents == pytest.approx(A * ((1.0017 * 1.005) ** 12 - 1), rel=0.001)
    n = len([p for p in store.history(conn, "cdi_dia", TODAY - timedelta(days=365), TODAY)])
    assert r.cdb_net_cents == pytest.approx(A * (1.0005 ** n - 1) * 0.825, rel=0.001)
    assert r.cdb_net_cents > r.poupanca_cents
    text = cmp.render_retro(r)
    assert "histórico, não previsão" in text and "Poupança: rendeu" in text


def test_retro_without_enough_history_is_none(conn):
    assert cmp.retro(conn, A, TODAY, 12) is None
    _fill(conn, days=100)
    assert cmp.retro(conn, A, TODAY, 12) is None


def test_numbers_use_brazilian_formatting_everywhere():
    text = cmp.render(snap(), cmp.compare(snap(), A, 24))
    assert "a,a," not in text and "a.a." in text
    assert "Selic + 0,06% a.a. (taxa de compra do título)" in text
    assert "IPCA + 7,50% a.a. até o vencimento" in text and "13,20% a.a. fixos até o vencimento" in text
    assert "IPCA por ano (Focus;" in text and "2027: 4,50%" in text
