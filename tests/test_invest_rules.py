"""E7: perfil de investidor e regras de alocação (tudo em código, nada vem da IA)."""
from datetime import datetime, timezone

import pytest

from fin.invest import allocation as A
from fin.invest import profile as P

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)


# --- perfil ---

def test_five_questions_with_four_options_each():
    assert len(P.QUESTIONS) == 5
    assert all(len(q.options) == 4 and q.text.endswith("?") for q in P.QUESTIONS)


@pytest.mark.parametrize("answers, level, score", [
    ((1, 1, 1, 1, 1), "conservador", 5),
    ((2, 1, 1, 1, 1), "moderado", 6),
    ((2, 2, 2, 2, 2), "moderado", 10),
    ((3, 2, 2, 2, 2), "arrojado", 11),
    ((3, 3, 3, 3, 3), "arrojado", 15),
    ((0, 0, 0, 0, 0), "conservador", 0),
])
def test_levels_by_score(answers, level, score):
    result = P.evaluate(answers)
    assert (result.level, result.score) == (level, score)


@pytest.mark.parametrize("answers, level, word", [
    ((3, 3, 0, 3, 3), "conservador", "vender"),     # venderia tudo na queda
    ((0, 3, 3, 3, 3), "conservador", "2 anos"),     # usa o dinheiro em menos de 2 anos
    ((1, 3, 3, 3, 3), "moderado", "5 anos"),        # prazo de 2 a 5 anos
])
def test_caps_explain_themselves(answers, level, word):
    result = P.evaluate(answers)
    assert result.level == level and word in result.cap


@pytest.mark.parametrize("bad", [(1, 1, 1, 1), (4, 1, 1, 1, 1), (-1, 1, 1, 1, 1), ()])
def test_bad_answers_are_refused(bad):
    with pytest.raises(ValueError):
        P.evaluate(bad)


def test_save_and_redo_keeps_the_latest(conn):
    assert P.current(conn) is None
    P.save(conn, (0, 0, 0, 0, 0), NOW)
    P.save(conn, (3, 2, 2, 2, 2), NOW)
    got = P.current(conn)
    assert (got.level, got.answers, got.horizon) == ("arrojado", (3, 2, 2, 2, 2), 3)
    assert conn.execute("SELECT count(*) FROM investor_profiles").fetchone()[0] == 2


# --- alocação-alvo ---

@pytest.mark.parametrize("level", P.LEVELS)
@pytest.mark.parametrize("horizon", range(4))
def test_every_target_adds_to_100_over_the_known_classes(level, horizon):
    t = A.target(level, horizon)
    assert tuple(t) == A.CLASSES and sum(t.values()) == 100 and min(t.values()) >= 0


def test_long_horizon_uses_the_table():
    assert A.target("moderado", 3) == {"pos": 35, "ipca": 30, "pre": 10, "fii": 10, "acoes": 10,
                                       "exterior": 5}


def test_under_two_years_is_all_post_fixed():
    assert A.target("conservador", 0)["pos"] == 100


def test_two_to_five_years_caps_risk_at_20():
    t = A.target("moderado", 1)
    assert t["fii"] + t["acoes"] + t["exterior"] == 20 and t["pos"] == 40


def test_excluded_class_goes_to_post_fixed():
    t = A.target("arrojado", 3, exclude={"acoes", "exterior"})
    assert t["acoes"] == 0 and t["exterior"] == 0 and t["pos"] == 55 and sum(t.values()) == 100


def test_the_post_fixed_class_cannot_be_excluded():
    assert A.target("moderado", 3, exclude={"pos"}) == A.target("moderado", 3)


# --- aporte ---

TARGET = {"pos": 35, "ipca": 30, "pre": 10, "fii": 10, "acoes": 10, "exterior": 5}


def test_without_holdings_the_amount_follows_the_target():
    out = A.split(100_000, {}, TARGET, reserve_gap=0, goals=[])
    assert out == {"pos": 35_000, "ipca": 30_000, "pre": 10_000, "fii": 10_000, "acoes": 10_000,
                   "exterior": 5_000}


def test_reserve_comes_first_then_short_goals():
    out = A.split(100_000, {}, TARGET, reserve_gap=60_000, goals=[("Viagem", 30_000)])
    assert out["reserva"] == 60_000 and out["meta:Viagem"] == 30_000
    assert sum(out.values()) == 100_000


def test_big_reserve_gap_takes_everything():
    assert A.split(100_000, {}, TARGET, reserve_gap=500_000, goals=[("x", 1)]) == {"reserva": 100_000}


def test_rebalances_by_contribution_without_selling():
    held = {"pos": 900_000}  # muito acima do alvo
    out = A.split(100_000, held, TARGET, reserve_gap=0, goals=[])
    assert "pos" not in out and all(v > 0 for v in out.values())
    assert sum(out.values()) == 100_000 and out["ipca"] > out["pre"] > out["exterior"]


@pytest.mark.parametrize("amount", [1, 7, 99_999, 100_001])
def test_cents_are_never_lost(amount):
    assert sum(A.split(amount, {"ipca": 3}, TARGET, 0, []).values()) == amount
