import json
import logging
from datetime import date
from pathlib import Path

import httpx
import pytest
import respx

from fin.pluggy.client import PluggyClient, PluggyError

BASE = "https://api.pluggy.ai"
FIX = Path(__file__).parent / "fixtures" / "pluggy"
SECRET = "s3cr3t-value-xyz"


def fixture(name):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


@pytest.fixture
def sleeps():
    return []


@pytest.fixture
def client(sleeps):
    return PluggyClient("cid", SECRET, sleep=sleeps.append)


@pytest.fixture
def mock():
    with respx.mock(base_url=BASE, assert_all_called=False) as m:
        yield m


def auth_route(mock, key="KEY1"):
    return mock.post("/auth").respond(200, json={"apiKey": key})


def test_auth_once_and_header(mock, client):
    auth = auth_route(mock)
    item = mock.get("/items/i1").respond(200, json=fixture("item.json"))
    accs = mock.get("/accounts").respond(200, json=fixture("accounts.json"))
    assert client.get_item("i1")["connector"]["id"] == 823
    assert len(client.list_accounts("i1")) == 2
    assert auth.call_count == 1
    assert json.loads(auth.calls[0].request.content) == {"clientId": "cid", "clientSecret": SECRET}
    assert item.calls[0].request.headers["X-API-KEY"] == "KEY1"
    assert accs.calls[0].request.headers["X-API-KEY"] == "KEY1"
    assert accs.calls[0].request.url.params["itemId"] == "i1"


def test_paginates_transactions_v2_cursor(mock, client):
    auth_route(mock)
    p1 = {"results": [{"id": "a"}, {"id": "b"}], "next": "?accountId=acc&after=cur%2B1"}
    p2 = {"results": [{"id": "c"}], "next": None}
    route = mock.get("/v2/transactions").mock(
        side_effect=[httpx.Response(200, json=p1), httpx.Response(200, json=p2)]
    )
    out = client.list_transactions("acc", date(2026, 10, 1), date(2026, 10, 31))
    assert [t["id"] for t in out] == ["a", "b", "c"]
    q = route.calls[0].request.url.params
    assert q["accountId"] == "acc"
    assert q["dateFrom"] == "2026-10-01" and q["dateTo"] == "2026-10-31"
    assert "after" not in q
    q2 = route.calls[1].request.url.params
    assert q2["after"] == "cur+1" and q2["accountId"] == "acc"
    assert q2["dateFrom"] == "2026-10-01"


def test_transactions_fixture_parity(mock, client):
    auth_route(mock)
    mock.get("/v2/transactions").respond(200, json=fixture("transactions.json"))
    txs = client.list_transactions("acc", date(2026, 10, 1), date(2026, 11, 7))
    assert len(txs) == 6
    inst = [t for t in txs if t.get("creditCardMetadata")][0]["creditCardMetadata"]
    assert (inst["installmentNumber"], inst["totalInstallments"]) == (3, 10)


def test_transactions_retry_and_reauth(mock, client, sleeps):
    mock.post("/auth").mock(
        side_effect=[httpx.Response(200, json={"apiKey": "K1"}), httpx.Response(200, json={"apiKey": "K2"})]
    )
    route = mock.get("/v2/transactions").mock(
        side_effect=[
            httpx.Response(503),
            httpx.Response(401),
            httpx.Response(200, json={"results": [{"id": "z"}], "next": None}),
        ]
    )
    assert client.list_transactions("acc", date(2026, 10, 1), date(2026, 10, 2)) == [{"id": "z"}]
    assert sleeps == [0.5]
    assert route.calls[2].request.headers["X-API-KEY"] == "K2"


def test_get_investment(mock, client):
    auth_route(mock)
    route = mock.get("/investments/inv1").respond(200, json=fixture("investment_detail.json"))
    inv = client.get_investment("inv1")
    assert inv["isin"] == "BRXXXXCDB001" and inv["dueDate"].startswith("2027-06-30")
    assert route.call_count == 1


def test_other_lists_paginated_and_fixtures(mock, client):
    auth_route(mock)
    mock.get("/bills").respond(200, json=fixture("bills.json"))
    mock.get("/investments").respond(200, json=fixture("investments.json"))
    mock.get("/investments/inv1/transactions").respond(200, json=fixture("investment_transactions.json"))
    assert client.list_bills("acc")[0]["totalAmount"] == 1209.5
    assert all("isin" not in i and "dueDate" not in i for i in client.list_investments("i1"))
    assert len(client.list_investment_transactions("inv1")) == 2


def test_reauth_on_401(mock, client):
    auth = mock.post("/auth").mock(
        side_effect=[httpx.Response(200, json={"apiKey": "K1"}), httpx.Response(200, json={"apiKey": "K2"})]
    )
    route = mock.get("/items/i1").mock(
        side_effect=[httpx.Response(401, json={}), httpx.Response(200, json=fixture("item.json"))]
    )
    assert client.get_item("i1")["status"] == "UPDATED"
    assert auth.call_count == 2
    assert route.calls[1].request.headers["X-API-KEY"] == "K2"


def test_401_twice_fails(mock, client):
    auth_route(mock)
    mock.get("/items/i1").respond(401, json={})
    with pytest.raises(PluggyError) as e:
        client.get_item("i1")
    assert e.value.status == 401


def test_retries_5xx_then_fails(mock, client, sleeps):
    auth_route(mock)
    route = mock.get("/items/i1").respond(503, json={"code": "UNAVAILABLE"})
    with pytest.raises(PluggyError) as e:
        client.get_item("i1")
    assert e.value.status == 503 and e.value.code == "UNAVAILABLE"
    assert route.call_count == 3
    assert sleeps == [0.5, 1.0]
    assert "/items/i1" in str(e.value)


def test_retries_429(mock, client, sleeps):
    auth_route(mock)
    mock.get("/items/i1").mock(
        side_effect=[httpx.Response(429), httpx.Response(200, json=fixture("item.json"))]
    )
    assert client.get_item("i1")["id"]
    assert sleeps == [0.5]


def test_4xx_not_retried(mock, client, sleeps):
    auth_route(mock)
    route = mock.get("/items/i1").respond(404, json={"message": "nope"})
    with pytest.raises(PluggyError) as e:
        client.get_item("i1")
    assert e.value.status == 404 and route.call_count == 1 and sleeps == []


def test_transport_error_wrapped_without_body(mock, client, caplog):
    mock.post("/auth").mock(side_effect=httpx.ConnectError("boom"))
    caplog.set_level(logging.DEBUG)
    with pytest.raises(PluggyError) as e:
        client.get_item("i1")
    assert e.value.status is None
    assert SECRET not in str(e.value) and SECRET not in repr(e.value)
    assert e.value.__cause__ is None and e.value.__context__ is None
    assert SECRET not in caplog.text


def test_error_never_contains_secret(mock, client, caplog):
    caplog.set_level(logging.DEBUG)
    mock.post("/auth").mock(
        side_effect=lambda req: httpx.Response(
            401, json={"code": "BAD", "message": "invalid", "echo": req.content.decode()}
        )
    )
    with pytest.raises(PluggyError) as e:
        client.get_item("i1")
    assert e.value.status == 401
    assert SECRET not in str(e.value)
    assert SECRET not in repr(e.value)
    assert SECRET not in caplog.text


def test_code_echoing_secret_is_dropped(mock, client):
    mock.post("/auth").respond(401, json={"code": SECRET})
    with pytest.raises(PluggyError) as e:
        client.get_item("i1")
    assert e.value.code is None and SECRET not in str(e.value)


@pytest.mark.parametrize(
    "method,args,path",
    [
        ("list_accounts", ("i1",), "/accounts"),
        ("list_bills", ("acc",), "/bills"),
        ("list_investments", ("i1",), "/investments"),
        ("list_investment_transactions", ("inv1",), "/investments/inv1/transactions"),
    ],
)
def test_paginate_merges_pages(mock, client, method, args, path):
    auth_route(mock)
    route = mock.get(path).mock(
        side_effect=[
            httpx.Response(200, json={"page": 1, "total": 3, "totalPages": 2, "results": [{"id": 1}, {"id": 2}]}),
            httpx.Response(200, json={"page": 2, "total": 3, "totalPages": 2, "results": [{"id": 3}]}),
        ]
    )
    out = getattr(client, method)(*args)
    assert [r["id"] for r in out] == [1, 2, 3]
    assert [c.request.url.params["page"] for c in route.calls] == ["1", "2"]
    assert all(c.request.url.params["pageSize"] == "500" for c in route.calls)


@pytest.mark.parametrize(
    "nxt",
    [
        "?accountId=acc&after=c1",
        "/v2/transactions?accountId=acc&after=c1",
        "https://api.pluggy.ai/v2/transactions?accountId=acc&after=c1",
    ],
)
def test_next_cursor_formats(mock, client, nxt):
    auth_route(mock)
    route = mock.get("/v2/transactions").mock(
        side_effect=[
            httpx.Response(200, json={"results": [{"id": "a"}], "next": nxt}),
            httpx.Response(200, json={"results": [{"id": "b"}], "next": None}),
        ]
    )
    out = client.list_transactions("acc", date(2026, 10, 1), date(2026, 10, 2))
    assert [t["id"] for t in out] == ["a", "b"]
    assert route.calls[1].request.url.params["after"] == "c1"


def test_next_without_after_is_cursor_error(mock, client):
    auth_route(mock)
    mock.get("/v2/transactions").respond(200, json={"results": [], "next": "?accountId=acc"})
    with pytest.raises(PluggyError, match="cursor inválido"):
        client.list_transactions("acc", date(2026, 10, 1), date(2026, 10, 2))


def test_repeated_cursor_is_cursor_error(mock, client):
    auth_route(mock)
    route = mock.get("/v2/transactions").respond(200, json={"results": [{"id": "a"}], "next": "?after=c1"})
    with pytest.raises(PluggyError, match="cursor inválido"):
        client.list_transactions("acc", date(2026, 10, 1), date(2026, 10, 2))
    assert route.call_count == 2
