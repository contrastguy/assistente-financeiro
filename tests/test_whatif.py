import pytest

from factories_market import snap
from fin.calc import whatif as wi
from fin.calc.montecarlo import ProductSpec

S = snap()


def plans(monthly_a=0, monthly_b=50_000, pa="poupanca", pb="tesouro_selic", pr_a=0, pr_b=0):
    sa, la = wi.product_spec(S, pa)
    sb, lb = wi.product_spec(S, pb)
    return (wi.Plan(la, pr_a, monthly_a, sa), wi.Plan(lb, pr_b, monthly_b, sb))


def test_monthly_contribution_scenario_orders_horizons_and_bands():
    a, b = plans()
    rows = wi.run(S, a, b)
    assert [r.years for r in rows] == [5, 10, 20]
    assert all(r.a == (0, 0, 0) for r in rows)  # sem aporte e sem principal: zero
    meds = [r.b[1] for r in rows]
    assert meds == sorted(meds)
    for r in rows:
        assert r.b[0] < r.b[1] < r.b[2]
    # 500/mês por 5 anos em real ~ 30 mil, um pouco acima por juros reais positivos
    assert 2_900_000 < rows[0].b[1] < 3_600_000


def test_move_lump_sum_between_products_positive_difference():
    a, b = plans(monthly_b=0, pa="poupanca", pb="cdb", pr_a=10_000_000, pr_b=10_000_000)
    rows = wi.run(S, a, b, (5,))
    assert rows[0].b[1] > rows[0].a[1]  # CDB 100% do CDI líquido > poupança (Selic 13,75%)
    text = wi.render(S, "mover R$ 100.000 da poupança para um CDB", a, b, rows)
    assert "diferença na mediana +R$" in text and "percentual de exemplo" in text
    assert "Premissas e fontes" in text and "Lei 8.177/1991" in text and "reais de hoje" in text


def test_same_plan_zero_difference():
    a, _ = plans(monthly_a=10_000)
    rows = wi.run(S, a, a, (5, 10))
    assert all(r.a == r.b for r in rows)


def test_invalid_horizon_and_product():
    a, b = plans()
    with pytest.raises(ValueError):
        wi.run(S, a, b, (31,))
    with pytest.raises(ValueError):
        wi.run(S, a, b, ())
    with pytest.raises(ValueError):
        wi.product_spec(S, "bitcoin")


def test_user_percentage_is_not_marked_as_example():
    spec, label = wi.product_spec(S, "cdb", 110)
    assert spec == ProductSpec("cdi", pct=110, taxable=True) and "exemplo" not in label
    assert wi.product_spec(S, "lci")[0].taxable is False
