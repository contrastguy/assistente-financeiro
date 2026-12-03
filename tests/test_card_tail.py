"""E3: o sync guarda o final do cartão por transação (creditCardMetadata.cardNumber)."""
from datetime import date

from test_sync_transactions import _accounts, _sync, _tx

TODAY = date(2026, 11, 7)


def _tails(conn):
    return {r[0]: r[1] for r in conn.execute(
        "SELECT t.external_id, c.card_tail FROM transaction_cards c"
        " JOIN transactions t ON t.id = c.transaction_id")}


def _client(fake_client, *txs):
    fake_client.transactions = list(txs)
    return fake_client


def test_card_tail_saved_and_idempotent(conn, fake_client):
    acc = _accounts(conn, fake_client)[0]
    c = _client(fake_client,
                _tx("a", creditCardMetadata={"cardNumber": "8670"}),
                _tx("b", creditCardMetadata={"cardNumber": "1234"}),
                _tx("c"), _tx("d", creditCardMetadata={"installmentNumber": 1}))
    _sync(conn, c, acc)
    _sync(conn, c, acc)
    assert _tails(conn) == {"a": "8670", "b": "1234"}


def test_card_tail_rewritten_when_it_changes(conn, fake_client):
    acc = _accounts(conn, fake_client)[0]
    c = _client(fake_client, _tx("a", creditCardMetadata={"cardNumber": "8670"}))
    _sync(conn, c, acc)
    c.transactions = [_tx("a", creditCardMetadata={"cardNumber": "9999"})]
    _sync(conn, c, acc)
    assert _tails(conn) == {"a": "9999"}


def test_invalid_card_number_is_ignored(conn, fake_client):
    acc = _accounts(conn, fake_client)[0]
    c = _client(fake_client,
                _tx("a", creditCardMetadata={"cardNumber": "12 34"}),
                _tx("b", creditCardMetadata={"cardNumber": 1234}),
                _tx("c", creditCardMetadata={"cardNumber": "1" * 30}),
                _tx("d", creditCardMetadata={"cardNumber": "1234"}))
    _sync(conn, c, acc)
    assert _tails(conn) == {"d": "1234"}


def test_vanished_pending_leaves_no_orphan_card(conn, fake_client):
    acc = _accounts(conn, fake_client)[0]
    c = _client(fake_client, _tx("p", status="PENDING", day="2026-11-05",
                                 creditCardMetadata={"cardNumber": "8670"}))
    _sync(conn, c, acc)
    assert _tails(conn) == {"p": "8670"}
    c.transactions = []
    _sync(conn, c, acc)
    assert _tails(conn) == {}
    assert conn.execute("SELECT count(*) FROM transaction_cards").fetchone()[0] == 0
