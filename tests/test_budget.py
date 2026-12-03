from datetime import date

from fin.organizer import budget
from tests.factories import add_account, add_history, add_item, add_tx

TODAY = date(2026, 12, 2)  # meses completos anteriores: 2026-11 ... 2026-06


def _setup(conn, months):
    add_item(conn)
    acc = add_account(conn)
    add_history(conn, acc, months)
    return acc


def _six(rest, mercado=None):
    out = {}
    for i, m in enumerate(["2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11"]):
        out[m] = {"Restaurantes": rest[i]}
        if mercado:
            out[m]["Mercado"] = mercado[i]
    out["2026-05"] = {"Restaurantes": 1}  # primeiro mês (parcial): ignorado
    return out


def test_previous_months_crosses_year():
    assert budget.previous_months(date(2026, 2, 5), 3) == ["2026-01", "2025-12", "2025-11"]


def test_auto_budget_is_median_of_six_complete_months(conn):
    _setup(conn, _six([100, 200, 300, 400, 500, 600]))
    conn.execute("INSERT INTO transactions(account_id, source, external_id, date, description,"
                 " amount_cents, pluggy_category, status, imported_at)"
                 " VALUES (1,'pluggy','z','2026-12-01','x',-999999,'Restaurantes','POSTED','t')")
    assert budget.auto_budget(conn, TODAY) == {"Restaurantes": 350}  # ignora o mês corrente


def test_missing_month_counts_zero(conn):
    months = _six([100, 100, 100, 100, 100, 100], mercado=[500, 0, 0, 0, 0, 0])
    for m in list(months)[1:6]:
        months[m].pop("Mercado", None)
    _setup(conn, months)
    assert "Mercado" not in budget.auto_budget(conn, TODAY)  # mediana 0


def test_excluded_categories_never_budgeted(conn):
    months = _six([100] * 6)
    for m in list(months)[:6]:
        months[m]["Credit card payment"] = 90000
    _setup(conn, months)
    assert set(budget.auto_budget(conn, TODAY)) == {"Restaurantes"}


def test_short_history_gives_nothing_or_uses_available(conn):
    _setup(conn, {"2026-10": {"Restaurantes": 100}, "2026-11": {"Restaurantes": 100}})
    assert budget.auto_budget(conn, TODAY) == {}


def test_four_months_of_history_use_four(conn):
    _setup(conn, {"2026-07": {"Restaurantes": 1}, "2026-08": {"Restaurantes": 100},
                  "2026-09": {"Restaurantes": 200}, "2026-10": {"Restaurantes": 300},
                  "2026-11": {"Restaurantes": 400}})
    assert budget.auto_budget(conn, TODAY) == {"Restaurantes": 250}


def test_override_replaces_zero_removes_clear_restores(conn):
    _setup(conn, _six([100] * 6, mercado=[200] * 6))
    eff = budget.effective_budget(conn, TODAY)
    assert eff["Restaurantes"] == budget.BudgetLine("Restaurantes", 100, "auto")
    budget.set_override(conn, "Restaurantes", 800)
    budget.set_override(conn, "Mercado", 0)
    eff = budget.effective_budget(conn, TODAY)
    assert eff["Restaurantes"] == budget.BudgetLine("Restaurantes", 800, "manual")
    assert "Mercado" not in eff
    assert budget.clear_override(conn, "Restaurantes") is True
    assert budget.clear_override(conn, "Restaurantes") is False
    assert budget.effective_budget(conn, TODAY)["Restaurantes"].source == "auto"


def test_manual_override_without_history(conn):
    _setup(conn, _six([100] * 6))
    budget.set_override(conn, "Viagem", 5000)
    assert budget.effective_budget(conn, TODAY)["Viagem"].source == "manual"


def test_budget_status_pct_order_and_unbudgeted(conn):
    acc = _setup(conn, _six([10000] * 6, mercado=[50000] * 6))
    add_tx(conn, acc, "2026-12-01", "x", -12000, category="Restaurantes")
    add_tx(conn, acc, "2026-12-01", "y", -10000, category="Mercado")
    add_tx(conn, acc, "2026-12-01", "z", -777, category="Outros")
    st = budget.budget_status(conn, "2026-12", TODAY)
    assert [(r["category"], r["pct"]) for r in st.lines] == [("Restaurantes", 120), ("Mercado", 20)]
    assert st.unbudgeted_cents == 777
    assert st.lines[0]["spent_cents"] == 12000 and st.lines[0]["source"] == "auto"


def test_resolve_category(conn):
    acc = _setup(conn, _six([100] * 6))
    add_tx(conn, acc, "2026-11-02", "pgto", -5, category="Credit card payment")
    assert budget.resolve_category(conn, "restaurantes") == "Restaurantes"
    assert budget.resolve_category(conn, "  RESTAURANTES ") == "Restaurantes"
    assert budget.resolve_category(conn, "Inexistente") is None
    assert budget.resolve_category(conn, None) is None
    assert budget.resolve_category(conn, 5) is None
    assert budget.resolve_category(conn, "credit card payment") == "Credit card payment"
    assert budget.resolve_category(conn, "credit card payment", budgetable=True) is None
