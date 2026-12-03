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


def test_summary_rule_effect_counts_and_examples(db):
    p = ok(db, {"kind": "add_category_rule", "pattern": "IFOOD", "category": "Restaurantes"})
    s = pr.render_summary(db, p, TODAY)
    assert "Casa com 3 lançamentos" in s and "R$ 95,00 em gastos" in s
    assert "Mudam de categoria: 3 (hoje em: Compras (2), Sem categoria (1))." in s
    assert "Exemplos: iFood pedido 3; IFOOD *PEDIDO 2; IFOOD *PEDIDO 1." in s
    assert "Atenção" not in s


def test_summary_rule_more_specific_old_rule_blocks_and_same_category_counts(db):
    from fin.categories import add_rule
    add_rule(db, "pedido 1", "Compras")  # mais específica que 'ifood'? não: 8 > 5, sim
    add_tx(db, 1, "2026-11-23", "IFOOD *RESTAURANTE X", -1000, category="Restaurantes")
    p = ok(db, {"kind": "add_category_rule", "pattern": "IFOOD", "category": "Restaurantes"})
    s = pr.render_summary(db, p, TODAY)
    assert "Continuam como estão por uma regra mais específica: 1." in s
    assert "Já estão em Restaurantes: 1." in s and "Mudam de categoria: 2" in s


def test_summary_rule_equal_text_older_rule_is_overridden_by_newer(db):
    from fin.categories import add_rule
    add_rule(db, "ifood", "Compras")
    p = ok(db, {"kind": "add_category_rule", "pattern": "ifood", "category": "Restaurantes"})
    s = pr.render_summary(db, p, TODAY)
    assert "Mudam de categoria: 3" in s and "mais específica" not in s


def test_summary_rule_applied_really_changes_the_view_as_announced(db):
    pid = pr.create(db, ok(db, {"kind": "add_category_rule", "pattern": "IFOOD",
                                "category": "Restaurantes"}), NOW, TODAY)
    assert pr.apply(db, pid, NOW).status == "applied"
    cats = [r[0] for r in db.execute(
        "select category from v_transactions where description like '%FOOD%' or description like '%Food%'")]
    assert set(cats) == {"Restaurantes"}


def test_summary_rule_too_broad_warns(db):
    for i in range(60):
        add_tx(db, 1, "2026-11-10", f"LOJA {i}", -100, category="Compras")
    p = ok(db, {"kind": "add_category_rule", "pattern": "LOJA", "category": "Restaurantes"})
    assert "texto muito amplo" in pr.render_summary(db, p, TODAY)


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


# --- vigias criados pelo chat (4º tipo) ---

WATCH = {"kind": "add_watch_rule", "target_kind": "category", "target": "restaurantes",
         "limit_cents": 30000, "period": "month"}


def test_valid_watch_rule_normalizes_and_summarizes(db):
    p = ok(db, WATCH)
    assert p.payload == {"target_kind": "category", "target": "Restaurantes",
                         "limit_cents": 30000, "period": "month"}
    s = pr.render_summary(db, p, date(2026, 12, 2))
    assert s.startswith("Vigia: avisar quando Restaurantes passar de R$ 300,00 no mês.")
    assert "Até agora: R$ 0,00 (0%)" in s and "/vigias" in s


def test_valid_merchant_watch_counts_current_spend(db):
    p = ok(db, {**WATCH, "target_kind": "merchant", "target": " ifood ", "period": "week"})
    assert p.payload["target"] == "ifood"
    s = pr.render_summary(db, p, date(2026, 11, 22))  # domingo: semana de 16 a 22/11
    assert "gasto com 'ifood' passar de R$ 300,00 na semana" in s and "R$ 95,00 (31%)" in s


@pytest.mark.parametrize("patch", [
    {"target_kind": "conta"}, {"period": "ano"}, {"period": None}, {"limit_cents": 999},
    {"limit_cents": 10_000_001}, {"limit_cents": "300"}, {"limit_cents": True},
    {"limit_cents": 300.5}, {"target": "Categoria Nova"}, {"target": 5}, {"target": None},
    {"target_kind": "merchant", "target": "ab"}, {"target_kind": "merchant", "target": "x" * 61},
    {"target_kind": "merchant", "target": "ifood\nvarios"}, {"extra": 1},
])
def test_invalid_watch_rules_rejected(db, patch):
    bad(db, {**WATCH, **patch})
    assert db.execute("select count(*) from proposals").fetchone()[0] == 0


def test_watch_excluded_category_missing_field_and_non_dict_rejected(db):
    add_tx(db, 1, "2026-11-02", "pgto", -5, category="Credit card payment")
    bad(db, {**WATCH, "target": "Credit card payment"})
    bad(db, {k: v for k, v in WATCH.items() if k != "period"})


def test_watch_apply_creates_rule_once_and_duplicate_refused(db):
    from fin.organizer import watch
    pid = pr.create(db, ok(db, WATCH), NOW, TODAY)
    assert pr.apply(db, pid, NOW).status == "applied"
    assert [r.target for r in watch.list_rules(db)] == ["Restaurantes"]
    assert pr.apply(db, pid, NOW).status == "already_decided"
    assert len(watch.list_rules(db)) == 1
    bad(db, {**WATCH, "target": "RESTAURANTES"})  # já existe
    ok(db, {**WATCH, "period": "week"})  # outro período é outro vigia


def test_watch_limit_of_20_rules(db):
    from fin.organizer import watch
    for i in range(watch.MAX_RULES):
        watch.add_rule(db, "merchant", f"loja{i:02d}", 5000, "month")
    assert "20 vigias" in bad(db, {**WATCH, "target_kind": "merchant", "target": "outra"}).reason


def test_newer_watch_proposal_cancels_older_for_same_target(db):
    a = pr.create(db, ok(db, WATCH), NOW, TODAY)
    b = pr.create(db, ok(db, {**WATCH, "limit_cents": 50000}), NOW, TODAY)
    st = dict(db.execute("select id, status from proposals").fetchall())
    assert st[a] == "cancelled" and st[b] == "pending"


# --- conta "não meu" / "compartilhado" (5º tipo) ---

def _accounts(db):
    add_account(db, name="Banco X", subtype="SAVINGS_ACCOUNT")  # id 2; id 1 = "Conta"
    add_account(db, name="Cartão da mãe", type="CREDIT", subtype="CREDIT_CARD")  # id 3
    add_account(db, name="Banco X", subtype="CHECKING_ACCOUNT")  # id 4
    return db


SHARE = {"kind": "set_account_share", "account": "cartão da mãe", "weight_pct": 0}


def test_share_valid_normalizes_label_and_summarizes(db):
    _accounts(db)
    add_tx(db, 3, "2026-12-01", "LOJA", -20000, category="Shopping")
    p = ok(db, SHARE)
    assert p.payload == {"account": "Cartão da mãe", "weight_pct": 0}
    s = pr.render_summary(db, p, date(2026, 12, 2))
    assert "Conta Cartão da mãe: hoje conta 100% como sua; passa a NÃO SER SUA" in s
    assert "Gasto dela neste mês: R$ 200,00 no total; contava R$ 200,00, passa a contar R$ 0,00." in s
    half = ok(db, {**SHARE, "weight_pct": 50})
    assert "compartilhada: só 50%" in pr.render_summary(db, half, date(2026, 12, 2))
    assert "passa a contar R$ 100,00" in pr.render_summary(db, half, date(2026, 12, 2))


def test_share_ambiguous_and_unknown_accounts_rejected(db):
    _accounts(db)
    assert "ambígua" in bad(db, {**SHARE, "account": "Banco X"}).reason
    assert "Banco X (poupança)" in bad(db, {**SHARE, "account": "banco x"}).reason
    ok(db, {**SHARE, "account": "banco x (poupança)"})
    assert bad(db, {**SHARE, "account": "Cartão que não existe"}).reason == "conta desconhecida"


@pytest.mark.parametrize("patch", [
    {"weight_pct": -1}, {"weight_pct": 101}, {"weight_pct": "0"}, {"weight_pct": True},
    {"weight_pct": 50.5}, {"account": None}, {"account": 5}, {"account": "   "}, {"extra": 1},
])
def test_share_invalid_values_rejected(db, patch):
    _accounts(db)
    bad(db, {**SHARE, **patch})
    assert db.execute("select count(*) from proposals").fetchone()[0] == 0


def test_share_apply_set_update_and_restore(db):
    _accounts(db)
    pid = pr.create(db, ok(db, SHARE), NOW, TODAY)
    assert pr.apply(db, pid, NOW).message == "Salvo: Cartão da mãe agora não é sua (fora dos gastos)."
    assert dict(db.execute("select account_id, weight_pct from account_weights").fetchall()) == {3: 0}
    assert pr.apply(db, pid, NOW).status == "already_decided"
    bad(db, SHARE)  # já está assim
    pid = pr.create(db, ok(db, {**SHARE, "weight_pct": 50}), NOW, TODAY)
    assert "compartilhada, 50% é seu" in pr.apply(db, pid, NOW).message
    assert dict(db.execute("select account_id, weight_pct from account_weights").fetchall()) == {3: 50}
    pid = pr.create(db, ok(db, {**SHARE, "weight_pct": 100}), NOW, TODAY)
    assert "volta a contar 100%" in pr.apply(db, pid, NOW).message
    assert db.execute("select count(*) from account_weights").fetchone()[0] == 0
    bad(db, {**SHARE, "weight_pct": 100})  # já é 100%


def test_share_apply_revalidates_if_account_disappears(db):
    _accounts(db)
    pid = pr.create(db, ok(db, SHARE), NOW, TODAY)
    db.execute("update items set active = 0")  # contas do Pluggy deixam de ser visíveis
    r = pr.apply(db, pid, NOW)
    assert r.status == "invalid" and db.execute("select count(*) from account_weights").fetchone()[0] == 0
