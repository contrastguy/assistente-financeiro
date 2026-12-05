"""E4: gráficos do fechamento (PNG locais)."""
from datetime import date

from fin import charts
from fin.organizer import goals as G
from fin.report import charts as rc
from fin.report import closing as cl
from tests.factories import add_account, add_history, add_item, add_tx
from tests.test_charts import decode

SERIES = [("2026-06", 100_000, 80_000), ("2026-07", 0, 0), ("2026-08", 500_000, 450_000),
          ("2026-09", 300_000, 350_000), ("2026-10", 2_000_000, 400_000), ("2026-11", 40_000, 680_000)]


def test_flow_chart_is_valid_png_with_bars_in_the_right_colors():
    w, h, px = decode(charts.flow_chart(SERIES, title="FLUXO", subtitle="X"))
    assert (w, h) == (720, 405)
    colors = {px(x, y) for x in range(0, w, 3) for y in range(0, h, 3)}
    assert charts.BAR in colors and charts.LINE in colors


def test_flow_chart_handles_all_zero_and_empty():
    assert decode(charts.flow_chart([("2026-11", 0, 0)]))[0] == 720
    assert decode(charts.flow_chart([]))[0] == 720


def test_budget_chart_marks_over_budget_in_red_and_budget_tick():
    png = charts.budget_chart([("Shopping", 193_583, 100_000, True), ("Eating out", 5_000, 20_000, False),
                               ("Sem orcamento", 7_000, None, False)], title="T")
    w, h, px = decode(png)
    assert (w, h) == (900, 44 + 36 * 3 + 10)
    colors = {px(x, y) for x in range(0, w, 2) for y in range(0, h, 2)}
    assert charts.TARGET in colors and charts.BAR in colors and charts.AXIS in colors


def test_budget_chart_zero_values():
    assert decode(charts.budget_chart([("A", 0, None, False)]))[0] == 900
    assert decode(charts.budget_chart([]))[0] == 900


def test_build_returns_three_charts_for_a_rich_month(conn):
    add_item(conn)
    bank = add_account(conn)
    conn.execute("UPDATE accounts SET balance_cents = 900_000 WHERE id = ?", (bank,))
    add_history(conn, bank, {f"2026-{m:02d}": {"Eating out": 100_000} for m in range(4, 12)})
    add_tx(conn, bank, "2026-11-05", "SALARIO", 500_000, category="Salary")
    G.upsert(conn, "Viagem", 1_000_000, None, None, 1, [bank])
    made = rc.build(cl.compute(conn, "2026-11", date(2026, 12, 4)))
    assert len(made) == 3 and all(decode(png)[0] > 0 for _, png in made)
    assert "novembro/2026" in made[0][0]


def test_build_skips_charts_without_data(conn):
    add_item(conn)
    add_account(conn)
    assert rc.build(cl.compute(conn, "2026-11", date(2026, 12, 4))) == []
