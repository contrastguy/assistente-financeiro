from datetime import date, datetime, timezone

import pytest

from factories_market import snap
from fin.calc import goalproj as gp
from fin.organizer import goals as G
from tests.factories import add_account, add_item, add_tx

TODAY = date(2026, 12, 2)
NOW = datetime(2026, 12, 2, 15, 0, tzinfo=timezone.utc)


@pytest.fixture
def db(conn):
    add_item(conn)
    a = add_account(conn, name="Poupança", subtype="SAVINGS_ACCOUNT")
    conn.execute("UPDATE accounts SET balance_cents = 300000 WHERE id = ?", (a,))
    for d in ("2026-09-15", "2026-10-15", "2026-11-15"):
        add_tx(conn, a, d, "RENDIMENTOS - POUP FACIL", 2000)
    return conn, a


def _goal(conn, a, **kw):
    args = dict(name="Viagem", target_cents=1_000_000, deadline="2027-12", monthly_cents=None,
                priority=1)
    args.update(kw)
    G.upsert(conn, args["name"], args["target_cents"], args["deadline"], args["monthly_cents"],
             args["priority"], [a], NOW)
    return G.list_goals(conn)[0]


def test_required_contribution_for_deadline_has_bands_and_alternatives(db):
    conn, a = db
    goal = _goal(conn, a)
    pr = G.progress(conn, TODAY)[goal.id]
    p = gp.project(conn, snap(), goal, pr.saved_cents, pr.pct, TODAY)
    assert p.saved_cents == 300_000 and p.deadline_months == 12
    obs, selic, cdi = p.results
    assert obs.required[0] <= obs.required[1] <= obs.required[2]
    # sobra pouco rendimento observado: precisa de ~ (10000-3000)/12 = 583 por mês, um pouco mais
    assert 55_000 < obs.required[1] < 70_000
    # rendendo como Tesouro Selic/CDB o aporte base é menor
    assert selic.required[1] < obs.required[1] and cdi.required[1] < obs.required[1]
    assert obs.reach is None  # sem aporte planejado não há data


def test_probable_date_with_planned_contribution(db):
    conn, a = db
    goal = _goal(conn, a, deadline=None, monthly_cents=50_000)
    pr = G.progress(conn, TODAY)[goal.id]
    p = gp.project(conn, snap(), goal, pr.saved_cents, pr.pct, TODAY)
    obs = p.results[0]
    o, b, pe = obs.reach[0.1], obs.reach[0.5], obs.reach[0.9]
    assert 12 <= o <= b <= pe <= 20  # ~ (10000-3000)/500 = 14 meses
    assert p.results[2].reach[0.5] <= b  # CDB rende mais que o observado
    assert obs.required is None


def test_goal_already_met(db):
    conn, a = db
    goal = _goal(conn, a, target_cents=200_000)
    pr = G.progress(conn, TODAY)[goal.id]
    text = gp.render_goal(gp.project(conn, snap(), goal, pr.saved_cents, pr.pct, TODAY), TODAY, 1)
    assert "Meta atingida" in text and "100%" in text


def test_render_all_text_has_premises_and_numbers(db):
    conn, a = db
    _goal(conn, a, monthly_cents=60_000)
    text = gp.render_all(conn, snap(), TODAY)
    for needle in ("1. Viagem: R$ 3.000,00 de R$ 10.000,00 (30%)", "prazo 12/2027",
                   "Rendimento observado nas contas: R$ 20,00/mês", "Se rendesse como Tesouro Selic",
                   "chega em", "Premissas e fontes", "reais de hoje", "27/11/2026"):
        assert needle in text, needle


def test_render_all_without_goals_and_without_market(db):
    conn, a = db
    assert "Você ainda não tem metas" in gp.render_all(conn, snap(), TODAY)
    _goal(conn, a)
    text = gp.render_all(conn, None, TODAY)
    assert "Não consegui projetar" in text and "30%" in text
    assert "Não consegui projetar" in gp.render_all(conn, snap(selic=None), TODAY)


def test_goal_without_deadline_or_plan_asks_for_one(db):
    conn, a = db
    goal = _goal(conn, a, deadline=None, monthly_cents=None)
    pr = G.progress(conn, TODAY)[goal.id]
    text = gp.render_goal(gp.project(conn, snap(), goal, pr.saved_cents, pr.pct, TODAY), TODAY, 1)
    assert "Sem prazo nem aporte" in text
