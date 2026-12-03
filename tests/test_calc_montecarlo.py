import time

import pytest

from factories_market import snap
from fin.calc import scenarios as sc
from fin.calc.montecarlo import MAX_MONTHS, Paths, ProductSpec

FLAT = dict(focus_selic={}, focus_ipca={}, focus_date=None, ipca_ytd=None, ipca_ytd_months=0,
            ipca_12m=0.0)
OBS = ProductSpec("observed", annual=12.0)


def scn(months, **over):
    return sc.build(snap(**{**FLAT, **over}), months)


def test_no_shocks_matches_compound_interest_formula():
    p = Paths(scn(24), OBS, 24, shocks=False)
    r = 1.12 ** (1 / 12) - 1
    expected = 1000 * (1 + r) ** 24 + 100 * ((1 + r) ** 24 - 1) / r  # aporte no fim do mês
    lo, mid, hi = p.percentiles(1000, 100)
    assert lo == mid == hi == pytest.approx(expected, rel=1e-9)


def test_inflation_is_deducted_to_get_today_reais():
    s = scn(12, ipca_12m=6.0)
    mid = Paths(s, OBS, 12, shocks=False).percentiles(1000, 0)[1]
    assert mid == pytest.approx(1000 * 1.12 / 1.06, rel=1e-9)


def test_required_contribution_reaches_target_exactly_without_shocks():
    p = Paths(scn(60), OBS, 60, shocks=False)
    need = p.required_contribution(5000, 100_000)
    assert need[0] == need[1] == need[2]
    assert p.percentiles(5000, need[1])[1] == pytest.approx(100_000, rel=1e-9)


def test_required_contribution_with_ir_regressive_is_higher():
    taxed = ProductSpec("observed", annual=12.0, taxable=True)
    a = Paths(scn(60), OBS, 60, shocks=False).required_contribution(0, 100_000)[1]
    b = Paths(scn(60), taxed, 60, shocks=False).required_contribution(0, 100_000)[1]
    assert b > a
    p = Paths(scn(60), taxed, 60, shocks=False)
    assert p.percentiles(0, p.required_contribution(0, 100_000)[1])[1] == pytest.approx(100_000, rel=1e-9)


def test_goal_already_met_needs_no_contribution():
    p = Paths(scn(12), OBS, 12, shocks=False)
    assert p.required_contribution(200_000, 100_000) == (0.0, 0.0, 0.0)
    assert p.reach_months(200_000, 0, 100_000) == {0.10: 0, 0.50: 0, 0.90: 0}


def test_bands_ordered_and_reproducible():
    spec = ProductSpec("cdi", pct=100, taxable=True)
    s = sc.build(snap(), 60)
    p1, p2 = Paths(s, spec, 60), Paths(s, spec, 60)
    assert p1.percentiles(1000, 200) == p2.percentiles(1000, 200)  # mesma semente, mesmo número
    lo, mid, hi = p1.percentiles(1000, 200)
    assert lo < mid < hi
    opt, base, pess = p1.required_contribution(1000, 20_000)
    assert opt <= base <= pess and opt < pess
    months = p1.reach_months(1000, 200, 12_000)
    assert months[0.10] <= months[0.50] <= months[0.90]
    assert Paths(s, spec, 60, seed=1).percentiles(1000, 200) != p1.percentiles(1000, 200)


def test_longer_horizon_needs_less_contribution():
    s = sc.build(snap(), 120)
    short = Paths(s, ProductSpec("selic"), 36).required_contribution(0, 50_000)[1]
    long = Paths(s, ProductSpec("selic"), 120).required_contribution(0, 50_000)[1]
    assert long < short


def test_reach_month_matches_closed_form_and_caps_at_horizon():
    p = Paths(scn(120), OBS, 120, shocks=False)
    m = p.reach_months(0, 100, 5000)[0.50]
    r = 1.12 ** (1 / 12) - 1
    assert 100 * ((1 + r) ** m - 1) / r >= 5000 > 100 * ((1 + r) ** (m - 1) - 1) / r
    assert p.reach_months(0, 1, 10 ** 9)[0.50] is None


def test_fan_has_marks_and_final_month():
    p = Paths(scn(60), OBS, 60, shocks=False)
    fan = p.fan(1000, 100, points=12)
    assert fan[-1][0] == 60 and fan[0][0] == 5
    assert fan[-1][2] == pytest.approx(p.percentiles(1000, 100)[1])


def test_invalid_horizon():
    with pytest.raises(ValueError):
        Paths(scn(12), OBS, 0)
    assert MAX_MONTHS == 360


def test_thirty_years_runs_fast_enough():
    s = sc.build(snap(), 360)
    t0 = time.monotonic()
    p = Paths(s, ProductSpec("cdi", taxable=True), 360)
    p.required_contribution(0, 500_000)
    p.reach_months(0, 500, 500_000)
    p.fan(0, 500)
    assert time.monotonic() - t0 < 15


def test_poupanca_and_selic_kinds_work():
    s = sc.build(snap(), 24)
    for spec in (ProductSpec("poupanca"), ProductSpec("selic", spread=0.06, taxable=True)):
        assert Paths(s, spec, 24).percentiles(1000, 0)[1] > 0
