import json
from pathlib import Path

import pytest

from fin.db import connect, migrate

FIXTURES = Path(__file__).parent / "fixtures" / "pluggy"


def load_fixture(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _results(data):
    return data["results"] if isinstance(data, dict) and "results" in data else data


INV_CDB = "iiiiiiii-0000-4000-8000-000000000001"


def _by_account(txs: list[dict]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for t in txs:
        out.setdefault(t["accountId"], []).append(t)
    return out


class FakeClient:
    """Stub em memória com os nomes de método do PluggyClient.

    Testes sobrescrevem os dados atribuindo aos atributos (item, accounts, bills, ...).
    `transactions` e `investment_transactions` são dicts por id (conta Pluggy / investimento),
    como a API real; id ausente -> []. Atribuir uma lista serve a mesma lista para qualquer id.
    """

    def __init__(self):
        self.item = load_fixture("item.json")
        self.accounts = _results(load_fixture("accounts.json"))
        self.bills = _results(load_fixture("bills.json"))
        # cada transação da fixture vai para a conta do seu accountId
        self.transactions = _by_account(_results(load_fixture("transactions.json")))
        self.investments = _results(load_fixture("investments.json"))
        # as movimentações da fixture (compra de 5 cotas a 960) são do CDB
        self.investment_transactions = {
            INV_CDB: _results(load_fixture("investment_transactions.json"))}
        # dict id -> detalhe; atribuir um detalhe único (com "id") também funciona
        self.investment_detail = {
            d["id"]: d
            for d in (load_fixture("investment_detail.json"),
                      load_fixture("investment_detail_no_isin.json"))
        }
        self.investment_detail_calls = []
        self.transaction_calls = []  # (account_id, date_from, date_to) por chamada
        self.transactions_sequence = []  # se preenchida, cada chamada consome o primeiro item

    def get_item(self, item_id):
        return self.item

    def list_accounts(self, item_id):
        return self.accounts

    def list_transactions(self, account_id, date_from, date_to):
        self.transaction_calls.append((account_id, date_from, date_to))
        if self.transactions_sequence:
            return self.transactions_sequence.pop(0)
        if isinstance(self.transactions, dict):
            return self.transactions.get(account_id, [])
        return self.transactions

    def list_bills(self, account_id):
        return self.bills

    def list_investments(self, item_id):
        return self.investments

    def list_investment_transactions(self, investment_id):
        if isinstance(self.investment_transactions, dict):  # id do investimento -> lista
            return self.investment_transactions.get(investment_id, [])
        return self.investment_transactions

    def get_investment(self, investment_id):
        self.investment_detail_calls.append(investment_id)
        detail = self.investment_detail
        if isinstance(detail, dict) and "id" in detail:
            return detail
        result = detail[investment_id]
        if isinstance(result, Exception):
            raise result
        return result


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "fin.db")
    migrate(c)
    return c


@pytest.fixture
def fake_client():
    return FakeClient()
