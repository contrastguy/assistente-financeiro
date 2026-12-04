"""E3: cartão adicional "não é meu" dentro de uma conta de cartão (final por transação)."""
from datetime import date, datetime, timezone

import pytest

from fin import queries
from fin.chat import proposals as pr
from fin.vigia import rules
from fin.vigia.config import VigiaConfig
from tests.factories import add_account, add_item, add_tx

TODAY = date(2026, 11, 20)
NOW = datetime(2026, 12, 2, 15, 0, tzinfo=timezone.utc)


def tail(conn, tx_id, card):
    conn.execute("INSERT INTO transaction_cards(transaction_id, card_tail) VALUES (?, ?)",
                 (tx_id, card))


@pytest.fixture
def db(conn):
    add_item(conn)
    acc = add_account(conn, name="Cartão Banco", type="CREDIT", subtype="CREDIT_CARD")
    # cartão 8670 (meu), cartão 1234 (adicional de outra pessoa), uma sem final
    for d, desc, cents, card in [("2026-11-03", "SUPERMERCADO X", -10000, "8670"),
                                 ("2026-11-04", "NETFLIX", -5000, "1234"),
                                 ("2026-11-09", "RESTAURANTE Y", -7000, "1234"),
                                 ("2026-11-10", "SEM FINAL", -2000, None)]:
        t = add_tx(conn, acc, d, desc, cents, category="Mercado")
        if card:
            tail(conn, t, card)
    return conn


def acc_id(conn):
    return conn.execute("SELECT id FROM accounts WHERE name='Cartão Banco'").fetchone()[0]


def month(conn):
    return sum(r["total_cents"] for r in queries.spending(conn, "2026-11"))


def test_card_weight_overrides_account_weight_in_view(db):
    assert month(db) == 24000
    db.execute("INSERT INTO card_weights VALUES (?, '1234', 0, 'x')", (acc_id(db),))
    assert month(db) == 12000  # 10000 + 2000; o adicional saiu
    db.execute("INSERT INTO account_weights VALUES (?, 50, 'x')", (acc_id(db),))
    # cartão com peso próprio vence o da conta: 8670 e sem final a 50%, 1234 a 0%
    assert month(db) == 6000


def test_cards_listing_aliases_and_spend(db):
    db.execute("INSERT INTO card_weights VALUES (?, '1234', 0, 'x')", (acc_id(db),))
    cards = queries.cards(db, TODAY)
    assert [(c["alias"], c["tail"]) for c in cards] == [("cartão 1", "8670"), ("cartão 2", "1234")]
    c1, c2 = cards
    assert (c1["month_cents"], c1["my_month_cents"], c1["weight_pct"]) == (10000, 10000, 100)
    assert (c2["month_cents"], c2["my_month_cents"], c2["weight_pct"]) == (12000, 0, 0)
    assert c2["merchants"][:2] == ["RESTAURANTE Y", "NETFLIX"]
    assert queries.cards_untagged_cents(db, TODAY) == 2000


def share(card, pct, account="Cartão Banco"):
    return {"kind": "set_card_share", "account": account, "card": card, "weight_pct": pct}


@pytest.mark.parametrize("card", ["1234", "final 1234", "cartão 2", "Cartao 2"])
def test_parse_accepts_tail_or_alias(db, card):
    p = pr.parse_proposal(db, share(card, 0))
    assert isinstance(p, pr.ValidProposal), p
    assert p.payload == {"account": "Cartão Banco", "card": "1234", "weight_pct": 0}


@pytest.mark.parametrize("raw", [
    share("9999", 0), share("cartão 7", 0), share("", 0), share(1234, 0), share("1234", -1),
    share("1234", 101), share("1234", True), share("1234", "0"), share("1234", 0, "Inexistente"),
    {**share("1234", 0), "extra": 1}, {"kind": "set_card_share", "account": "Cartão Banco"},
])
def test_parse_rejects_hostile(db, raw):
    assert isinstance(pr.parse_proposal(db, raw), pr.ProposalError)


def test_rejects_non_credit_account_unchanged_state_and_whole_account_excluded(db):
    other = add_account(db, name="Corrente", type="BANK", subtype="CHECKING_ACCOUNT")
    assert isinstance(pr.parse_proposal(db, share("1234", 0, "Corrente")), pr.ProposalError)
    assert other
    assert isinstance(pr.parse_proposal(db, share("1234", 100)), pr.ProposalError)  # já é 100%
    db.execute("INSERT INTO account_weights VALUES (?, 0, 'x')", (acc_id(db),))
    assert isinstance(pr.parse_proposal(db, share("1234", 0)), pr.ProposalError)


def test_summary_has_no_tail_and_shows_effect(db):
    p = pr.parse_proposal(db, share("final 1234", 0))
    text = pr.render_summary(db, p, TODAY)
    assert "1234" not in text and "8670" not in text
    assert "cartão 2" in text and "NETFLIX" in text
    assert "R$ 120,00" in text and "R$ 0,00" in text


def test_apply_sets_updates_and_restores(db):
    def go(pct):
        p = pr.parse_proposal(db, share("1234", pct))
        pid = pr.create(db, p, NOW, TODAY)
        return pr.apply(db, pid, NOW)

    assert go(0).status == "applied"
    assert db.execute("SELECT weight_pct FROM card_weights WHERE card_tail='1234'").fetchone()[0] == 0
    assert go(40).status == "applied"
    assert db.execute("SELECT weight_pct FROM card_weights WHERE card_tail='1234'").fetchone()[0] == 40
    assert go(100).status == "applied"
    assert db.execute("SELECT count(*) FROM card_weights").fetchone()[0] == 0


def test_apply_revalidates_when_card_disappears(db):
    p = pr.parse_proposal(db, share("1234", 0))
    pid = pr.create(db, p, NOW, TODAY)
    db.execute("DELETE FROM transaction_cards WHERE card_tail='1234'")
    assert pr.apply(db, pid, NOW).status == "invalid"
    assert db.execute("SELECT count(*) FROM card_weights").fetchone()[0] == 0


def test_vigia_ignores_not_mine_card_transactions(db):
    db.execute("INSERT INTO card_weights VALUES (?, '1234', 0, 'x')", (acc_id(db),))
    rows = rules._spending_rows(db, "1=1")
    assert {r["description"] for r in rows} == {"SUPERMERCADO X", "SEM FINAL"}


def test_parse_finds_account_by_tail_when_account_is_null(db):
    p = pr.parse_proposal(db, share("final 1234", 0, None))
    assert isinstance(p, pr.ValidProposal), p
    assert p.payload == {"account": "Cartão Banco", "card": "1234", "weight_pct": 0}


@pytest.mark.parametrize("card", ["cartão 2", "9999", "", "abc", 1234, None])
def test_null_account_needs_a_known_tail(db, card):
    assert isinstance(pr.parse_proposal(db, share(card, 0, None)), pr.ProposalError)


def test_null_account_with_tail_in_two_accounts_is_ambiguous(db):
    other = add_account(db, name="Outro Cartão", type="CREDIT", subtype="CREDIT_CARD")
    t = add_tx(db, other, "2026-11-05", "LOJA Z", -1000, category="Mercado")
    tail(db, t, "1234")
    err = pr.parse_proposal(db, share("1234", 0, None))
    assert isinstance(err, pr.ProposalError)
    assert "Cartão Banco" in str(err) and "Outro Cartão" in str(err)
    ok = pr.parse_proposal(db, share("1234", 0, "Outro Cartão"))
    assert isinstance(ok, pr.ValidProposal)
