from datetime import date, datetime, timedelta, timezone

import pytest

from fin.categories import list_rules
from fin.chat import proposals as pr
from fin.organizer import budget
from tests.factories import add_account, add_history, add_item, add_tx

TODAY = date(2026, 12, 2)
NOW = datetime(2026, 12, 2, 15, 0, tzinfo=timezone.utc)


@pytest.fixture
def db(conn):
    add_item(conn)
    acc = add_account(conn)
    add_history(conn, acc, {m: {"Restaurantes": 64000, "Compras": 20000}
                            for m in ["2026-05", "2026-06", "2026-07", "2026-08", "2026-09",
                                      "2026-10", "2026-11"]})
    add_tx(conn, acc, "2026-11-20", "IFOOD *PEDIDO 1", -3000, category="Compras")
    add_tx(conn, acc, "2026-11-21", "IFOOD *PEDIDO 2", -4000, category="Compras")
    add_tx(conn, acc, "2026-11-22", "iFood pedido 3", -2500, category=None)
    return conn


def ok(conn, raw):
    p = pr.parse_proposal(conn, raw)
    assert isinstance(p, pr.ValidProposal), p
    return p


def bad(conn, raw):
    p = pr.parse_proposal(conn, raw)
    assert isinstance(p, pr.ProposalError), p
    return p


def test_valid_set_budget_normalizes_category(db):
    p = ok(db, {"kind": "set_budget", "category": "restaurantes", "amount_cents": 80000})
    assert p.payload == {"category": "Restaurantes", "amount_cents": 80000}


@pytest.mark.parametrize("raw", [
    {"kind": "set_budget", "category": "Inexistente", "amount_cents": 1},
    {"kind": "set_budget", "category": "Restaurantes", "amount_cents": -1},
    {"kind": "set_budget", "category": "Restaurantes", "amount_cents": 10_000_001},
    {"kind": "set_budget", "category": "Restaurantes", "amount_cents": "800"},
    {"kind": "set_budget", "category": "Restaurantes", "amount_cents": True},
    {"kind": "set_budget", "category": "Restaurantes", "amount_cents": 80.5},
    {"kind": "set_budget", "category": "Restaurantes"},
    {"kind": "set_budget", "category": "Restaurantes", "amount_cents": 1, "extra": 1},
    {"kind": "set_budget", "category": ["Restaurantes"], "amount_cents": 1},
    {"kind": "set_budget", "category": "x'); DROP TABLE items; --", "amount_cents": 1},
    {"kind": "drop_everything"},
    {"kind": None},
    {"kind": ["set_budget"]},
    {},
    [], None, "set_budget", 5,
    {"kind": "clear_budget", "category": "Restaurantes"},  # sem ajuste manual
    {"kind": "add_category_rule", "pattern": "a", "category": "Compras"},
    {"kind": "add_category_rule", "pattern": "x" * 61, "category": "Compras"},
    {"kind": "add_category_rule", "pattern": "ifood\nvarios", "category": "Compras"},
    {"kind": "add_category_rule", "pattern": 123456, "category": "Compras"},
    {"kind": "add_category_rule", "pattern": "ifood", "category": "Categoria Nova"},
    {"kind": "add_category_rule", "pattern": "ifood", "category": "Compras", "x": 1},
])
def test_hostile_or_invalid_never_valid(db, raw):
    bad(db, raw)
    assert db.execute("select count(*) from proposals").fetchone()[0] == 0


def test_budget_excluded_category_refused(db):
    add_tx(db, 1, "2026-11-02", "pgto", -5, category="Credit card payment")
    bad(db, {"kind": "set_budget", "category": "Credit card payment", "amount_cents": 1000})


def test_summary_set_budget_is_code_generated(db):
    p = ok(db, {"kind": "set_budget", "category": "Restaurantes", "amount_cents": 80000})
    assert pr.render_summary(db, p, TODAY) == (
        "Orçamento de Restaurantes: de R$ 640,00 (automático) para R$ 800,00 (ajuste manual)."
        " Vale todo mês até você desfazer.")


def test_summary_rule_counts_and_covered_warning(db):
    p = ok(db, {"kind": "add_category_rule", "pattern": "IFOOD", "category": "Restaurantes"})
    s = pr.render_summary(db, p, TODAY)
    assert "Afeta 3 lançamentos" in s and "R$ 95,00 em gastos" in s
    assert "Compras (2)" in s and "Atenção" not in s
    from fin.categories import add_rule
    add_rule(db, "pedido 1", "Compras")
    assert "Atenção: 1 deles" in pr.render_summary(db, p, TODAY)


def test_summary_rule_no_match(db):
    p = ok(db, {"kind": "add_category_rule", "pattern": "zzzzzz", "category": "Compras"})
    assert "Nenhum lançamento" in pr.render_summary(db, p, TODAY)


def test_apply_writes_once_and_is_idempotent(db):
    p = ok(db, {"kind": "add_category_rule", "pattern": "ifood", "category": "Restaurantes"})
    pid = pr.create(db, p, NOW, TODAY)
    r = pr.apply(db, pid, NOW)
    assert r.status == "applied" and len(list_rules(db)) == 1
    again = pr.apply(db, pid, NOW)
    assert again.status == "already_decided" and len(list_rules(db)) == 1


def test_apply_set_and_clear_budget(db):
    pid = pr.create(db, ok(db, {"kind": "set_budget", "category": "Restaurantes",
                                "amount_cents": 80000}), NOW, TODAY)
    assert pr.apply(db, pid, NOW).status == "applied"
    assert budget.effective_budget(db, TODAY)["Restaurantes"].amount_cents == 80000
    cid = pr.create(db, ok(db, {"kind": "clear_budget", "category": "restaurantes"}), NOW, TODAY)
    assert "volta para R$ 640,00 (automático)" in db.execute(
        "select summary from proposals where id=?", (cid,)).fetchone()[0]
    assert pr.apply(db, cid, NOW).status == "applied"
    assert budget.effective_budget(db, TODAY)["Restaurantes"].source == "auto"


def test_expired_proposal_does_not_write(db):
    pid = pr.create(db, ok(db, {"kind": "set_budget", "category": "Restaurantes",
                                "amount_cents": 80000}), NOW, TODAY)
    r = pr.apply(db, pid, NOW + timedelta(hours=24, seconds=1))
    assert r.status == "expired" and budget.overrides(db) == {}


def test_cancel_blocks_apply_and_unknown_id(db):
    pid = pr.create(db, ok(db, {"kind": "set_budget", "category": "Restaurantes",
                                "amount_cents": 1000}), NOW, TODAY)
    assert pr.cancel(db, pid, NOW) is True and pr.cancel(db, pid, NOW) is False
    assert pr.apply(db, pid, NOW).status == "already_decided"
    assert pr.apply(db, 999, NOW).status == "unknown"


def test_new_proposal_for_same_target_cancels_older_pending(db):
    raw = {"kind": "set_budget", "category": "Restaurantes", "amount_cents": 1000}
    a = pr.create(db, ok(db, raw), NOW, TODAY)
    b = pr.create(db, ok(db, {**raw, "amount_cents": 2000}), NOW, TODAY)
    st = dict(db.execute("select id, status from proposals").fetchall())
    assert st[a] == "cancelled" and st[b] == "pending"


def test_expire_due_only_marks_old(db):
    old = pr.create(db, ok(db, {"kind": "set_budget", "category": "Restaurantes",
                                "amount_cents": 1000}), NOW - timedelta(days=2), TODAY)
    new = pr.create(db, ok(db, {"kind": "set_budget", "category": "Compras",
                                "amount_cents": 1000}), NOW, TODAY)
    assert pr.expire_due(db, NOW) == 1
    st = dict(db.execute("select id, status from proposals").fetchall())
    assert st[old] == "expired" and st[new] == "pending"


def test_apply_revalidates_when_db_changed(db):
    pid = pr.create(db, ok(db, {"kind": "add_category_rule", "pattern": "ifood",
                                "category": "Restaurantes"}), NOW, TODAY)
    from fin.categories import add_rule
    add_rule(db, "ifood", "Restaurantes")  # alguém criou a mesma regra no meio
    r = pr.apply(db, pid, NOW)
    assert r.status == "invalid" and len(list_rules(db)) == 1
