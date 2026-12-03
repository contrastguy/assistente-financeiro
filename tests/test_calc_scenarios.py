import pytest

from factories_market import TODAY, snap
from fin.calc import scenarios as sc
from fin.market.store import Point


def test_selic_average_between_year_ends_and_carry_after_focus():
    s = sc.build(snap(), 60)  # 5 anos: 2026..2031
    assert s.selic_aa[2026] == pytest.approx((13.75 + 13.75) / 2)
    assert s.selic_aa[2027] == pytest.approx((13.75 + 13.0) / 2)
    assert s.selic_aa[2028] == pytest.approx((13.0 + 11.25) / 2)
    assert s.selic_aa[2029] == pytest.approx(11.25)  # repete o último ano do Focus
    assert s.spread == pytest.approx(0.10) and s.cdi_aa(2027) == pytest.approx(s.selic_aa[2027] - 0.10)


def test_sd_has_floor_and_carries():
    s = sc.build(snap(), 60)
    assert s.sd_selic[2026] == sc.MIN_SD_SELIC and s.sd_selic[2027] == 0.76
    assert s.sd_selic[2031] == 1.06 and s.sd_ipca[2026] == sc.MIN_SD_IPCA


def test_current_year_ipca_discounts_published_months():
    s = sc.build(snap(), 6)
    ratio = 1.05 / 1.04
    assert s.ipca_m[2026] == pytest.approx(ratio ** (1 / 2) - 1)
    assert s.ipca_m[2027] == pytest.approx(1.045 ** (1 / 12) - 1)


def test_year_of_month_one_is_current_month():
    s = sc.build(snap(), 3)
    assert s.year_of == (2026, 2027, 2027)  # dez/26, jan/27, fev/27


def test_without_focus_uses_constants_and_says_so():
    s = sc.build(snap(focus_selic={}, focus_ipca={}, focus_date=None), 24)
    assert s.selic_aa[2027] == 13.75 and not s.has_focus
    assert s.ipca_m[2027] == pytest.approx(1.05 ** (1 / 12) - 1)
    assert "sem Focus" in " ".join(sc.assumptions(s))


def test_missing_data_raises_and_names_it():
    with pytest.raises(sc.MissingMarketData, match="Selic"):
        sc.build(snap(selic=None), 12)
    with pytest.raises(sc.MissingMarketData, match="IPCA"):
        sc.build(snap(focus_ipca={}, ipca_12m=None), 12)
    assert TODAY and Point


def test_assumptions_mention_source_date():
    text = " ".join(sc.assumptions(sc.build(snap(), 24)))
    assert "27/11/2026" in text and "CDI = Selic menos 0,10" in text
