"""Fronteiras das regras tributárias (fontes em calc/rules.py)."""
import pytest

from fin.calc import rules, tax


@pytest.mark.parametrize("days,rate", [(1, .225), (180, .225), (181, .20), (360, .20), (361, .175),
                                       (720, .175), (721, .15), (3650, .15)])
def test_ir_brackets(days, rate):
    assert tax.ir_rate(days) == rate


@pytest.mark.parametrize("days,frac", [(0, .96), (1, .96), (2, .93), (10, .66), (20, .33),
                                       (29, .03), (30, 0.0), (31, 0.0), (365, 0.0)])
def test_iof_table(days, frac):
    assert tax.iof_fraction(days) == frac


def test_iof_table_is_monotonic_and_complete():
    assert len(rules.IOF_PCT_BY_DAY) == 29
    assert list(rules.IOF_PCT_BY_DAY) == sorted(rules.IOF_PCT_BY_DAY, reverse=True)


def test_net_yield_orders_iof_before_ir():
    r = tax.net_yield(1000.0, 10)  # IOF 66% -> sobra 340; IR 22,5% de 340 = 76,5
    assert (r.iof, round(r.ir, 2), round(r.net, 2)) == (660.0, 76.5, 263.5)
    r = tax.net_yield(1000.0, 400)  # sem IOF, IR 17,5%
    assert (r.iof, r.ir, r.net) == (0.0, 175.0, 825.0)


def test_net_yield_exempt_and_loss():
    assert tax.net_yield(1000.0, 10, ir=False, iof=False).net == 1000.0
    assert tax.net_yield(-50.0, 10).net == -50.0
    assert tax.net_yield(0.0, 10).net == 0.0


def test_poupanca_regimes_and_boundary():
    assert tax.poupanca_monthly(13.75, 0.1705) == pytest.approx(1.001705 * 1.005 - 1)
    assert tax.poupanca_monthly(8.51, 0.0) == pytest.approx(0.005)
    # na fronteira (8,5%) vale a regra de 70% da Selic
    assert tax.poupanca_monthly(8.5, 0.0) == pytest.approx(0.7 * 8.5 / 12 / 100)
    assert tax.poupanca_monthly(7.0, 0.1) == pytest.approx(1.001 * (1 + 0.7 * 7 / 12 / 100) - 1)


def test_custody_selic_exempt_up_to_10k_and_only_excess():
    assert tax.custody_fee_cents(1_000_000, 365, selic=True) == 0
    assert tax.custody_fee_cents(2_000_000, 365, selic=True) == pytest.approx(1_000_000 * 0.002)
    assert tax.custody_fee_cents(1_000_000, 365, selic=False) == pytest.approx(2_000)
    assert tax.custody_fee_cents(1_000_000, 182, selic=False) == pytest.approx(2_000 * 182 / 365)


def test_every_rule_has_source_and_check_date():
    assert set(rules.DESCRIPTIONS) == {"ir", "iof", "lci_lca", "poupanca", "custodia"}
    assert all("03/12/2026" in r.source for r in rules.DESCRIPTIONS.values())
