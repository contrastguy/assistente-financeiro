"""E7: plano de aportes, produtos, aprovação, checklist, conferência e raio-X."""
import json
from datetime import timedelta

import pytest

from fin.invest import plan as PL
from fin.invest import portfolio as PF
from fin.organizer import goals as G
from tests.factories import add_account
from tests.factories_invest import (ARROJADO, MODERADO, NOW, TODAY, household, investment, market,
                                    with_profile)

DISCLAIMER = "não é recomendação de analista registrado na CVM"


@pytest.fixture
def db(conn):
    household(conn)
    market(conn)
    with_profile(conn)
    return conn


def by_product(plan):
    return {l.product: l.amount_cents for l in plan.lines}


def total(plan):
    return sum(l.amount_cents for l in plan.lines)


# --- montagem ---

def test_without_profile_asks_for_it(conn):
    household(conn)
    market(conn)
    with pytest.raises(PL.PlanError, match="/perfil"):
        PL.build(conn, 100_000, TODAY)


@pytest.mark.parametrize("amount", [0, 999, 1_000_000_001])
def test_silly_amounts_are_refused(db, amount):
    with pytest.raises(PL.PlanError):
        PL.build(db, amount, TODAY)


def test_every_cent_goes_somewhere_and_units_are_respected(db):
    plan = PL.build(db, 500_000, TODAY)
    assert total(plan) == 500_000
    got = by_product(plan)
    assert got["BOVA11"] % 16_755 == 0 and got["ACWI11"] % 1_816 == 0 and got["XFIX11"] % 1_267 == 0
    ipca = next(l for l in plan.lines if l.product.startswith("Tesouro IPCA+"))
    assert ipca.amount_cents % 2_600 == 0 and ipca.quantity == pytest.approx(ipca.amount_cents / 260_000)
    # o que não completa uma cota/fração vai para o CDB, nunca some
    assert any(l.product.startswith("CDB") for l in plan.lines)


def test_ipca_maturity_follows_the_horizon(db):
    with_profile(db, (3, 2, 2, 2, 2))  # mais de 10 anos
    assert any("IPCA+ 2040" in p for p in by_product(PL.build(db, 500_000, TODAY)))
    with_profile(db, (2, 2, 2, 2, 2))  # 5 a 10 anos
    assert any("IPCA+ 2035" in p for p in by_product(PL.build(db, 500_000, TODAY)))


def test_selic_skips_titles_about_to_mature(db):
    got = by_product(PL.build(db, 500_000, TODAY))
    assert "Tesouro Selic 2029" in got and "Tesouro Selic 2027" not in got


def test_reserve_gap_takes_the_money_first(conn):
    household(conn, liquid_cents=1_700_000, monthly_cost=300_000)  # faltam R$ 1.000
    market(conn)
    with_profile(conn, ARROJADO)
    plan = PL.build(conn, 100_000, TODAY)
    assert plan.reserve.gap_cents == 100_000
    assert all(set(l.parts) == {"reserva"} for l in plan.lines)
    assert not any(l.product in ("BOVA11", "ACWI11", "XFIX11") for l in plan.lines)


def parts_of(plan):
    parts = {}
    for line in plan.lines:
        for key, value in line.parts.items():
            parts[key] = parts.get(key, 0) + value
    return parts


def test_short_goal_comes_before_the_long_term(db):
    empty = add_account(db, "Poupança carro", subtype="SAVINGS_ACCOUNT")
    G.upsert(db, "Carro", 3_000_000, "2027-10", None, 1, [empty], NOW)  # 30 mil em 10 meses
    G.upsert(db, "Casa", 9_000_000, "2035-01", None, 2, [empty], NOW)  # longe: não entra
    parts = parts_of(PL.build(db, 500_000, TODAY))
    assert parts["meta:Carro"] == 300_000 and "meta:Casa" not in parts
    assert sum(parts.values()) == 500_000


def test_selic_already_held_counts_as_reserve(conn):
    household(conn, liquid_cents=1_700_000, monthly_cost=300_000)
    market(conn)
    with_profile(conn, ARROJADO)
    investment(conn, "FIXED_INCOME", "TREASURY", "Tesouro Selic 2029", 100_000, due="2029-03-01")
    plan = PL.build(conn, 100_000, TODAY)
    assert plan.reserve.gap_cents == 0 and "reserva" not in parts_of(plan)


def test_missing_quotes_send_the_class_to_cdb_and_say_so(conn):
    household(conn)
    market(conn, quotes=False)
    with_profile(conn, ARROJADO)
    plan = PL.build(conn, 100_000, TODAY)
    assert total(plan) == 100_000 and "BOVA11" not in by_product(plan)
    assert any("sem cotação" in n for n in plan.notes)


def test_too_little_for_one_share_is_explained(db):
    plan = PL.build(db, 5_000, TODAY)  # R$ 50
    assert "BOVA11" not in by_product(plan) and any("BOVA11" in n for n in plan.notes)


def test_excluding_a_class(db):
    with_profile(db, ARROJADO)
    plan = PL.build(db, 100_000, TODAY, exclude={"acoes"})
    assert "BOVA11" not in by_product(plan) and plan.excluded == ("acoes",)


def test_render_has_premises_dates_and_disclaimer(db):
    text = PL.render(PL.build(db, 100_000, TODAY))
    for piece in ("R$ 1.000,00", "moderado", "04/12/2026", "IPCA + 7,53% a.a.", "R$ 167,55",
                  "FGC", "reserva", DISCLAIMER):
        assert piece.lower() in text.lower(), piece
    assert len(text) < 4000


def test_old_market_data_is_flagged(conn):
    household(conn)
    market(conn, base="2026-11-02")
    with_profile(conn)
    assert "desatualizad" in PL.render(PL.build(conn, 100_000, TODAY))


# --- aprovação e checklist ---

def saved(db, amount=100_000):
    plan = PL.build(db, amount, TODAY)
    return PL.save(db, plan, NOW)


def test_saved_plan_is_only_a_proposal(db):
    pid = saved(db)
    row = PL.get(db, pid)
    assert row["status"] == "proposed" and row["amount_cents"] == 100_000
    assert db.execute("SELECT sum(amount_cents) FROM invest_items WHERE plan_id = ?", (pid,)
                      ).fetchone()[0] == 100_000


def test_approve_once_and_checklist_by_institution(db):
    pid = saved(db)
    assert PL.approve(db, pid, NOW) is None
    assert PL.approve(db, pid, NOW) == "Esse plano já estava aprovado."
    text, buttons = PL.checklist(db, pid)
    assert "Bradesco" in text and "corretora" in text
    n = db.execute("SELECT count(*) FROM invest_items WHERE plan_id = ?", (pid,)).fetchone()[0]
    flat = [b for row in buttons for b in row]
    assert len(flat) == n and all(d.startswith("pl:done:") for _, d in flat)


def test_cancelled_or_old_plan_cannot_be_approved(db):
    pid = saved(db)
    PL.cancel(db, pid, NOW)
    assert "cancelado" in PL.approve(db, pid, NOW)
    old = saved(db)
    assert "venceu" in PL.approve(db, old, NOW + timedelta(days=8))
    assert PL.get(db, old)["status"] == "proposed"


def test_done_only_after_approval(db):
    pid = saved(db)
    item = db.execute("SELECT id FROM invest_items WHERE plan_id = ?", (pid,)).fetchone()[0]
    assert "aprove" in PL.mark_done(db, item, NOW).lower()
    PL.approve(db, pid, NOW)
    assert "Anotado" in PL.mark_done(db, item, NOW)
    assert "já estava" in PL.mark_done(db, item, NOW)


def approved_item(db, product_prefix):
    pid = saved(db, 500_000)
    PL.approve(db, pid, NOW)
    row = db.execute("SELECT * FROM invest_items WHERE plan_id = ? AND product LIKE ?",
                     (pid, product_prefix + "%")).fetchone()
    return pid, row


def test_verify_confirms_what_pluggy_shows(db):
    _, item = approved_item(db, "BOVA11")
    PL.mark_done(db, item["id"], NOW)
    assert PL.verify(db, NOW + timedelta(days=1)) == []
    investment(db, "ETF", "ETF", "iShares Ibovespa", item["amount_cents"], code="BOVA11")
    [msg] = PL.verify(db, NOW + timedelta(days=2))
    assert "BOVA11" in msg and "apareceu" in msg
    assert PL.verify(db, NOW + timedelta(days=3)) == []


def test_verify_needs_new_money_not_what_was_already_there(db):
    investment(db, "ETF", "ETF", "iShares", 33_510, code="BOVA11")
    _, item = approved_item(db, "BOVA11")
    PL.mark_done(db, item["id"], NOW)
    assert PL.verify(db, NOW + timedelta(days=1)) == []
    investment(db, "ETF", "ETF", "iShares", 33_510 + item["amount_cents"], code="BOVA11")
    assert len(PL.verify(db, NOW + timedelta(days=2))) == 1


def test_verify_warns_once_after_a_week(db):
    _, item = approved_item(db, "BOVA11")
    PL.mark_done(db, item["id"], NOW)
    [msg] = PL.verify(db, NOW + timedelta(days=8))
    assert "ainda não apareceu" in msg and "Meu Pluggy" in msg
    assert PL.verify(db, NOW + timedelta(days=9)) == []


def test_done_but_not_yet_seen_counts_for_the_next_plan(db):
    with_profile(db, ARROJADO)
    before = by_product(PL.build(db, 100_000, TODAY))
    _, item = approved_item(db, "BOVA11")
    PL.mark_done(db, item["id"], NOW)
    after = by_product(PL.build(db, 100_000, TODAY))
    assert after.get("BOVA11", 0) < before["BOVA11"] or "BOVA11" not in after


# --- carteira ---

@pytest.mark.parametrize("args, cls", [
    (("FIXED_INCOME", "TREASURY", "Tesouro Selic 2029"), "pos"),
    (("FIXED_INCOME", "TREASURY", "Tesouro IPCA+ 2035"), "ipca"),
    (("FIXED_INCOME", "TREASURY", "Tesouro Prefixado 2031"), "pre"),
    (("FIXED_INCOME", "CDB", "CDB Banco X"), "pos"),
    (("EQUITY", "STOCK", "PETR4"), "acoes"),
    (("EQUITY", "BDR", "Apple"), "exterior"),
    (("EQUITY", "REAL_ESTATE_FUND", "HGLG11"), "fii"),
    (("MUTUAL_FUND", "MULTIMARKET_FUND", "Fundo"), "outros"),
    (("SECURITY", "RETIREMENT", "PGBL"), "outros"),
])
def test_classify_what_pluggy_brings(args, cls):
    type_, subtype, name = args
    assert PF.classify({"type": type_, "subtype": subtype, "name": name, "code": None,
                        "rate_type": None}) == cls


def test_etf_class_by_ticker():
    for code, cls in (("BOVA11", "acoes"), ("ACWI11", "exterior"), ("IVVB11", "exterior"),
                      ("XFIX11", "fii")):
        assert PF.classify({"type": "ETF", "subtype": "ETF", "name": code, "code": code,
                            "rate_type": None}) == cls


def test_empty_portfolio_says_so_with_the_target(db):
    text = PL.portfolio_text(db, TODAY)
    assert "ainda não há investimentos" in text.lower() and "IPCA+ 30%" in text
    assert DISCLAIMER in text


def test_xray_with_holdings(db):
    investment(db, "FIXED_INCOME", "CDB", "CDB Bradesco", 600_000, issuer="Bradesco",
               due="2028-05-10", invested=500_000)
    investment(db, "ETF", "ETF", "iShares", 400_000, code="BOVA11")
    text = PL.portfolio_text(db, TODAY)
    for piece in ("R$ 10.000,00", "Pós-fixado", "60%", "Ações Brasil", "40%", "Bradesco", "2028",
                  "FGC", "R$ 1.000,00"):
        assert piece in text, piece


def test_vanished_investment_is_not_counted(db):
    investment(db, "ETF", "ETF", "velho", 400_000, code="BOVA11", day="2026-11-01")
    investment(db, "FIXED_INCOME", "CDB", "novo", 100_000, day="2026-12-07")
    assert PF.holdings(db) == {"pos": 100_000}


# --- sobras e dinheiro já aplicado ---

def test_leftover_in_cdb_counts_as_post_fixed_so_the_risk_classes_catch_up(db):
    plan = PL.build(db, 100_000, TODAY)
    cdb = next(l for l in plan.lines if l.product.startswith("CDB"))
    assert set(cdb.parts) == {"pos"}
    assert any("BOVA11" in n for n in plan.notes)


def test_bank_lines_come_before_the_broker_ones(db):
    plan = PL.build(db, 500_000, TODAY)
    order = [l.institution == "Bradesco" for l in plan.lines]
    assert order == sorted(order, reverse=True) and True in order and False in order


def mark_all_done(db, amount):
    pid = saved(db, amount)
    PL.approve(db, pid, NOW)
    for row in PL.items(db, pid):
        PL.mark_done(db, row["id"], NOW)


def test_reserve_invested_in_cdb_is_not_asked_again(conn):
    acc = household(conn, liquid_cents=1_790_000, monthly_cost=300_000)  # faltam R$ 100
    market(conn)
    with_profile(conn)
    mark_all_done(conn, 10_000)  # abaixo da fração do Selic: vai tudo para o CDB
    conn.execute("UPDATE accounts SET balance_cents = 1780000 WHERE id = ?", (acc,))
    assert PL.situation(conn, TODAY).reserve.gap_cents == 10_000  # ainda não visto, mas feito
    investment(conn, "FIXED_INCOME", "CDB", "CDB Bradesco", 10_000)
    assert len(PL.verify(conn, NOW + timedelta(days=1))) == 1
    assert PL.situation(conn, TODAY).reserve.gap_cents == 10_000  # só o que saiu da conta
    assert PL.situation(conn, TODAY).held.get("pos", 0) == 0


def test_goal_money_already_invested_lowers_what_is_asked(db):
    empty = add_account(db, "Poupança carro", subtype="SAVINGS_ACCOUNT")
    G.upsert(db, "Carro", 3_000_000, "2027-10", None, 1, [empty], NOW)
    mark_all_done(db, 300_000)
    assert PL.situation(db, TODAY).goals == [("Carro", 270_000)]  # (30 mil - 3 mil) / 10


def test_a_prefixed_cdb_does_not_cover_the_reserve(conn):
    household(conn, liquid_cents=1_790_000, monthly_cost=300_000)
    market(conn)
    with_profile(conn)
    mark_all_done(conn, 10_000)
    investment(conn, "FIXED_INCOME", "CDB", "CDB Prefixado Bradesco", 10_000)
    PL.verify(conn, NOW + timedelta(days=1))
    s = PL.situation(conn, TODAY)
    assert (s.reserve.gap_cents, s.held) == (10_000, {"pre": 10_000})
