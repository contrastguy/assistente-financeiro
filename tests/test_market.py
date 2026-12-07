"""E3: dados de mercado — parse das fontes públicas, cache e atualização diária."""
import json
from datetime import date, datetime, timedelta, timezone

import pytest

from fin.market import bcb, refresh, store, tesouro
from tests.test_market_b3 import cotahist, line

TODAY = date(2026, 12, 2)
NOW = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)

SGS_CDI = json.dumps([{"data": "30/11/2026", "valor": "13.65"}, {"data": "01/12/2026", "valor": "13.65"},
                      {"data": "xx", "valor": "1"}, {"data": "02/12/2026", "valor": "abc"}])
SGS_TR = json.dumps([{"data": "01/11/2026", "dataFim": "01/12/2026", "valor": "0.1687"},
                     {"data": "01/12/2026", "dataFim": "01/01/2027", "valor": "0.1705"}])
FOCUS = json.dumps({"value": [
    {"Indicador": "Selic", "Data": "2026-11-27", "DataReferencia": "2026", "Mediana": 13.75,
     "DesvioPadrao": 0.03, "baseCalculo": 0},
    {"Indicador": "Selic", "Data": "2026-11-27", "DataReferencia": "2027", "Mediana": 13.0,
     "DesvioPadrao": 0.76, "baseCalculo": 0},
    {"Indicador": "Selic", "Data": "2026-11-20", "DataReferencia": "2027", "Mediana": 12.0,
     "DesvioPadrao": 0.5, "baseCalculo": 0},
    {"Indicador": "Selic", "Data": "2026-11-27", "DataReferencia": "2027", "Mediana": 9.0,
     "DesvioPadrao": 0.5, "baseCalculo": 1},
    {"Indicador": "IPCA", "Data": "2026-11-27", "DataReferencia": "2026", "Mediana": 5.17,
     "DesvioPadrao": None, "baseCalculo": 0}]})
CSV = ("Tipo Titulo;Data Vencimento;Data Base;Taxa Compra Manha;Taxa Venda Manha;PU Compra Manha;"
       "PU Venda Manha;PU Base Manha\n"
       "Tesouro Selic;01/03/2027;01/12/2026;0,05;0,06;20415,38;20404,42;20404,42\n"
       "Tesouro IPCA+;15/05/2035;01/12/2026;7,95;8,05;2.100,10;2.050,00;2050,00\n"
       "Tesouro IPCA+;15/05/2035;30/11/2026;7,90;8,00;2100,10;2050,00;2050,00\n"
       "Tesouro Selic;99/99/9999;01/12/2026;x;y;z;w;v\n")


def test_parse_sgs_skips_bad_rows_and_keeps_end_date():
    pts = bcb.parse_sgs(SGS_CDI)
    assert [(p.date, p.value) for p in pts] == [("2026-11-30", 13.65), ("2026-12-01", 13.65)]
    tr = bcb.parse_sgs(SGS_TR)
    assert tr[0].end_date == "2026-12-01"


def test_parse_sgs_api_error_raises():
    with pytest.raises(ValueError):
        bcb.parse_sgs('{"erro": "ParamMod invalido"}')


def test_parse_focus_keeps_only_newest_survey_and_base_zero():
    pts = bcb.parse_focus(FOCUS, "Selic")
    assert {(p.ref_year, p.median, p.stddev, p.data_date) for p in pts} == {
        (2026, 13.75, 0.03, "2026-11-27"), (2027, 13.0, 0.76, "2026-11-27")}
    assert bcb.parse_focus(FOCUS, "IPCA")[0].stddev is None


def test_urls_use_dates_and_literal_quotes():
    assert "dataInicial=01/12/2025&dataFinal=02/12/2026" in bcb.sgs_url(
        4389, date(2025, 12, 1), TODAY)
    assert "Indicador%20eq%20'IPCA'" in bcb.focus_url("IPCA", TODAY) and "%27" not in bcb.focus_url("IPCA", TODAY)


def test_parse_tesouro_latest_base_only_and_decimal_comma():
    rows = tesouro.parse_csv(CSV)
    assert {(r.kind, r.maturity, r.sell_rate, r.sell_pu) for r in rows} == {
        ("Tesouro Selic", "2027-03-01", 0.06, 20404.42),
        ("Tesouro IPCA+", "2035-05-15", 8.05, 2050.0)}
    assert {r.base_date for r in rows} == {"2026-12-01"}
    with pytest.raises(ValueError):
        tesouro.parse_csv("a;b\n1;2\n")


class Http:
    # o COTAHIST falso vem de test_market_b3
    def __init__(self, fail=()):
        self.calls, self.fail = [], set(fail)

    def __call__(self, url):
        self.calls.append(url)
        for key in self.fail:
            if key in url:
                raise OSError("rede")
        if "COTAHIST" in url:
            return cotahist(line("BOVA11", 16755))
        if "olinda" in url:
            return (FOCUS if "'Selic'" in url else FOCUS.replace("Selic", "IPCA")).encode()
        if "tesourotransparente" in url:
            return CSV.encode()
        return (SGS_TR if "sgs.226" in url else SGS_CDI).encode()


def test_refresh_fills_cache_and_snapshot(conn):
    report = refresh.refresh(conn, NOW, TODAY, Http())
    assert report == {"sgs": "ok", "focus": "ok", "tesouro": "ok", "b3": "ok"}
    snap = store.load_snapshot(conn, TODAY)
    assert snap.cdi_aa == store.Point("2026-12-01", 13.65)
    assert snap.tr_month == store.Point("2026-12-01", 0.1705)
    assert snap.focus_selic[2027] == (13.0, 0.76) and snap.focus_date == "2026-11-27"
    assert snap.tesouro_date == "2026-12-01" and len(snap.tesouro) == 2
    assert snap.fetched["sgs"] == "2026-12-02T12:00:00+00:00"


def test_refresh_skips_fresh_sources_and_retries_failures_later(conn):
    http = Http(fail=("olinda",))
    assert refresh.refresh(conn, NOW, TODAY, http)["focus"] == "falhou (OSError)"
    n = len(http.calls)
    again = refresh.refresh(conn, NOW + timedelta(minutes=30), TODAY, http)
    assert again == {"sgs": "em dia", "focus": "em dia", "tesouro": "em dia", "b3": "em dia"} and len(http.calls) == n
    later = refresh.refresh(conn, NOW + timedelta(hours=2), TODAY, Http())
    assert later["focus"] == "ok" and later["sgs"] == "em dia"
    # 21 h depois tudo é buscado de novo
    assert set(refresh.due_sources(conn, NOW + timedelta(hours=23))) == {"sgs", "tesouro", "focus", "b3"}


def test_refresh_failure_keeps_old_cache(conn):
    refresh.refresh(conn, NOW, TODAY, Http())
    bad = refresh.refresh(conn, NOW + timedelta(hours=25), TODAY, Http(fail=("tesouro", "api.bcb")))
    assert bad["tesouro"].startswith("falhou") and bad["sgs"].startswith("falhou")
    snap = store.load_snapshot(conn, TODAY)
    assert snap.cdi_aa is not None and snap.tesouro_date == "2026-12-01"
    assert snap.fetched["sgs"] == "2026-12-02T12:00:00+00:00"  # a idade real do dado antigo


def test_refresh_is_idempotent_and_force(conn):
    refresh.refresh(conn, NOW, TODAY, Http())
    refresh.refresh(conn, NOW, TODAY, Http(), force=True)
    assert conn.execute("SELECT count(*) FROM market_series WHERE series='cdi_aa'").fetchone()[0] == 2
    assert conn.execute("SELECT count(*) FROM market_tesouro").fetchone()[0] == 2


def test_ipca_12m_needs_twelve_months(conn):
    store.save_sgs(conn, "ipca_mensal", [bcb.SgsPoint(f"2026-{m:02d}-01", 0.5) for m in range(1, 12)], "x")
    assert store.load_snapshot(conn, TODAY).ipca_12m is None
    store.save_sgs(conn, "ipca_mensal", [bcb.SgsPoint("2025-12-01", 0.5)], "x")
    assert store.load_snapshot(conn, TODAY).ipca_12m == pytest.approx((1.005 ** 12 - 1) * 100)


def test_report_has_source_and_date_for_every_number(conn):
    from fin.market import report
    refresh.refresh(conn, NOW, TODAY, Http())
    snap = store.load_snapshot(conn, TODAY)
    text = report.market_text(snap, NOW)
    assert "CDI: 13,65% a.a. (BCB/SGS, 01/12/2026)" in text
    assert "TR: 0,1705%" in text and "Focus, Selic de fim de ano (mediana, pesquisa de 27/11/2026)" in text
    assert "Tesouro Transparente, base 01/12/2026" in text
    assert "desatualizados" not in text
    assert "desatualizados" in report.market_text(snap, NOW + timedelta(days=4))


def test_report_without_data(conn):
    from fin.market import report
    assert "fin mercado" in report.market_text(store.load_snapshot(conn, TODAY), NOW)


def test_daily_job_commits_and_does_nothing_when_fresh(conn):
    http = Http()
    refresh.daily_job(conn, NOW, TODAY, http)
    n = len(http.calls)
    assert n > 0
    refresh.daily_job(conn, NOW + timedelta(hours=1), TODAY, http)
    assert len(http.calls) == n


def test_report_lists_only_titles_the_comparator_uses():
    from fin.market import report
    from fin.market.tesouro import TesouroRow
    from factories_market import snap
    extra = (TesouroRow("Tesouro IPCA+ com Juros Semestrais", "2035-05-15", "2026-12-01", 7.4, 7.5, 1, 1),
             TesouroRow("Tesouro IGPM+ com Juros Semestrais", "2031-01-01", "2026-12-01", 7.5, 7.6, 1, 1))
    text = report.market_text(snap(tesouro=snap().tesouro + extra), NOW)
    assert "Tesouro IPCA+ (" in text and "Juros Semestrais" not in text and "IGPM" not in text
