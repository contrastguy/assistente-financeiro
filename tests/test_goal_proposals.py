from datetime import date, datetime, timezone

import pytest

from fin.chat import proposals as pr
from fin.organizer import goals as G
from tests.factories import add_account, add_item

TODAY = date(2026, 12, 2)
NOW = datetime(2026, 12, 2, 15, 0, tzinfo=timezone.utc)


@pytest.fixture
def db(conn):
    add_item(conn)
    p = add_account(conn, name="Poupança X", subtype="SAVINGS_ACCOUNT")
    c = add_account(conn, name="Corrente X")
    card = add_account(conn, name="Cartão X", type="CREDIT", subtype="CREDIT_CARD")
    other = add_account(conn, name="Conta dela")
    conn.execute("UPDATE accounts SET balance_cents = 400000 WHERE id = ?", (p,))
    conn.execute("UPDATE accounts SET balance_cents = 100000 WHERE id = ?", (c,))
    conn.execute("INSERT INTO account_weights VALUES (?, 0, 'x')", (other,))
    assert card
    return conn


def goal(**over):
    base = {"kind": "set_goal", "name": "Viagem", "target_cents": 1_000_000, "deadline": "2027-12",
            "monthly_cents": 50_000, "priority": 1, "accounts": ["Poupança X"]}
    base.update(over)
    return base


def ok(conn, raw):
    p = pr.parse_proposal(conn, raw, TODAY)
    assert isinstance(p, pr.ValidProposal), p
    return p


def bad(conn, raw):
    p = pr.parse_proposal(conn, raw, TODAY)
    assert isinstance(p, pr.ProposalError), p
    return p


def test_valid_goal_normalizes_accounts_to_labels(db):
    p = ok(db, goal(accounts=["poupanca x", "Corrente X"], name="  Viagem  "))
    assert p.payload == {"name": "Viagem", "target_cents": 1_000_000, "deadline": "2027-12",
                         "monthly_cents": 50_000, "priority": 1,
                         "accounts": ["Poupança X", "Corrente X"]}


def test_deadline_and_monthly_may_be_null(db):
    p = ok(db, goal(deadline=None, monthly_cents=None))
    assert p.payload["deadline"] is None and p.payload["monthly_cents"] is None


@pytest.mark.parametrize("over", [
    {"name": ""}, {"name": "x"}, {"name": "a" * 41}, {"name": "linha\nquebrada"}, {"name": 5},
    {"target_cents": 0}, {"target_cents": -5}, {"target_cents": 1_000_000_001},
    {"target_cents": "1000"}, {"target_cents": True}, {"target_cents": 10.5}, {"target_cents": 99},
    {"deadline": "2026-12"}, {"deadline": "2026-01"}, {"deadline": "2077-01"},
    {"deadline": "12/2027"}, {"deadline": "2027-13"}, {"deadline": 2027},
    {"monthly_cents": -1}, {"monthly_cents": 10_000_001}, {"monthly_cents": "5"},
    {"monthly_cents": True}, {"priority": 0}, {"priority": 11}, {"priority": "1"},
    {"priority": True}, {"accounts": []}, {"accounts": "Poupança X"}, {"accounts": [5]},
    {"accounts": ["Inexistente"]}, {"accounts": ["Cartão X"]}, {"accounts": ["Conta dela"]},
    {"accounts": ["Poupança X"] * 6}, {"extra": 1},
])
def test_hostile_or_invalid_goal_rejected(db, over):
    bad(db, goal(**over))


def test_missing_fields_rejected(db):
    raw = goal()
    del raw["priority"]
    bad(db, raw)


def test_priority_conflict_with_other_goal_rejected_but_same_goal_ok(db):
    G.upsert(db, "Reserva", 500_000, None, None, 1, [], NOW)
    assert "Reserva" in bad(db, goal(priority=1)).reason
    ok(db, goal(priority=2))
    G.upsert(db, "Viagem", 1_000_000, None, None, 2, [], NOW)
    ok(db, goal(priority=2, target_cents=2_000_000))  # atualizar a própria meta


def test_limit_of_goals(db):
    for i in range(G.MAX_GOALS):
        G.upsert(db, f"Meta {i}", 100_000, None, None, i + 1, [], NOW)
    assert f"já existem {G.MAX_GOALS} metas" in bad(db, goal(name="Nova", priority=10)).reason
    ok(db, goal(name="Meta 3", priority=4))  # atualizar uma existente continua valendo


def test_summary_is_made_by_code_with_progress_and_requirements(db):
    p = ok(db, goal())
    text = pr.render_summary(db, p, TODAY)
    assert "Meta nova" in text and "R$ 10.000,00" in text and "12/2027" in text
    assert "R$ 500,00/mês" in text and "prioridade 1" in text and "Poupança X" in text
    assert "R$ 4.000,00" in text and "40%" in text  # já tem 4 mil de 10 mil nas contas dela
    G.upsert(db, "Viagem", 900_000, None, None, 1, [], NOW)
    assert "atualiza" in pr.render_summary(db, p, TODAY)


def test_apply_creates_updates_and_is_idempotent(db):
    pid = pr.create(db, ok(db, goal()), NOW, TODAY)
    res = pr.apply(db, pid, NOW)
    assert res.status == "applied" and "Viagem" in res.message
    assert pr.apply(db, pid, NOW).status == "already_decided"
    gs = G.list_goals(db)
    assert len(gs) == 1 and gs[0].target_cents == 1_000_000 and len(gs[0].account_ids) == 1
    pid2 = pr.create(db, ok(db, goal(target_cents=2_000_000, accounts=["Poupança X", "Corrente X"])), NOW, TODAY)
    pr.apply(db, pid2, NOW)
    gs = G.list_goals(db)
    assert len(gs) == 1 and gs[0].target_cents == 2_000_000 and len(gs[0].account_ids) == 2


def test_apply_revalidates_when_account_becomes_not_mine(db):
    pid = pr.create(db, ok(db, goal()), NOW, TODAY)
    acc = db.execute("SELECT id FROM accounts WHERE name='Poupança X'").fetchone()[0]
    db.execute("INSERT INTO account_weights VALUES (?, 0, 'x')", (acc,))
    res = pr.apply(db, pid, NOW)
    assert res.status == "invalid" and G.list_goals(db) == []


def test_same_goal_pending_proposals_replace_each_other(db):
    a = pr.create(db, ok(db, goal()), NOW, TODAY)
    pr.create(db, ok(db, goal(target_cents=2_000_000)), NOW, TODAY)
    assert db.execute("SELECT status FROM proposals WHERE id=?", (a,)).fetchone()[0] == "cancelled"


def test_remove_goal_flow(db):
    gid = G.upsert(db, "Viagem", 1_000_000, None, None, 1, [], NOW)
    bad(db, {"kind": "remove_goal", "name": "Outra"})
    bad(db, {"kind": "remove_goal", "name": "Viagem", "x": 1})
    bad(db, {"kind": "remove_goal", "name": 3})
    p = ok(db, {"kind": "remove_goal", "name": "viagem"})
    assert p.payload == {"name": "Viagem"}
    assert "Remover a meta 'Viagem'" in pr.render_summary(db, p, TODAY)
    pid = pr.create(db, p, NOW, TODAY)
    assert pr.apply(db, pid, NOW).status == "applied" and G.list_goals(db) == []
    assert gid


def test_summary_projects_required_contribution_when_market_data_exists(db):
    from test_market import Http
    from fin.market import refresh
    refresh.refresh(db, NOW, TODAY, Http())
    text = pr.render_summary(db, ok(db, goal(monthly_cents=None)), TODAY)
    assert "o aporte base é R$" in text and "em reais de hoje" in text
