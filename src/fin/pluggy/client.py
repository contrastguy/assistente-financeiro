"""Cliente HTTP somente-leitura da Pluggy (POST /auth e GET)."""
from __future__ import annotations

import re
import time
from urllib.parse import parse_qs, urlparse
from collections.abc import Callable
from datetime import date
from typing import Any

import httpx

BASE_URL = "https://api.pluggy.ai"
PAGE_SIZE = 500
MAX_ATTEMPTS = 3
BACKOFF_BASE = 0.5
_CODE_RE = re.compile(r"[A-Za-z0-9_]{1,64}")


class PluggyError(Exception):
    """Erro da API Pluggy. A mensagem traz só status, code e path."""

    def __init__(
        self, path: str, status: int | None = None, code: str | None = None, detail: str | None = None
    ):
        self.path = path
        self.status = status
        self.code = code
        parts = [f"status={status}" if status is not None else "sem resposta"]
        if code:
            parts.append(f"code={code}")
        parts.append(f"path={path}")
        if detail:
            parts.append(detail)
        super().__init__("Erro Pluggy: " + ", ".join(parts))


def _safe_code(response: httpx.Response, secret: str) -> str | None:
    try:
        body = response.json()
    except ValueError:
        return None
    code = body.get("code") if isinstance(body, dict) else None
    if isinstance(code, str) and _CODE_RE.fullmatch(code) and secret not in code:
        return code
    return None


class PluggyClient:
    def __init__(
        self,
        client_id: str,
        client_secret: str,
        http: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self._client_id = client_id
        self._client_secret = client_secret
        self._http = http or httpx.Client(timeout=30)
        self._sleep = sleep
        self._api_key: str | None = None

    def __repr__(self) -> str:
        return f"PluggyClient(client_id={self._client_id!r}, client_secret='***')"

    def _send(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        """Uma requisição com retry em 429/5xx/erro de transporte."""
        for attempt in range(MAX_ATTEMPTS):
            last = attempt == MAX_ATTEMPTS - 1
            transport_failed = False
            resp = None
            try:
                resp = self._http.request(method, BASE_URL + path, **kwargs)
            except httpx.HTTPError:
                transport_failed = True
            # raise fora do except: nada do httpx (request.content com o secret) fica em __context__
            if transport_failed:
                if last:
                    raise PluggyError(path)
            else:
                if resp.status_code != 429 and resp.status_code < 500:
                    return resp
                if last:
                    raise PluggyError(path, resp.status_code, _safe_code(resp, self._client_secret))
            self._sleep(BACKOFF_BASE * 2**attempt)
        raise AssertionError("inalcançável")

    def _authenticate(self) -> None:
        path = "/auth"
        resp = self._send(
            "POST", path, json={"clientId": self._client_id, "clientSecret": self._client_secret}
        )
        if resp.status_code != 200:
            raise PluggyError(path, resp.status_code, _safe_code(resp, self._client_secret))
        try:
            key = resp.json()["apiKey"]
        except (ValueError, KeyError, TypeError):
            raise PluggyError(path, resp.status_code) from None
        self._api_key = key

    def _get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        for reauthed in (False, True):
            if self._api_key is None:
                self._authenticate()
            resp = self._send(
                "GET", path, params=params, headers={"X-API-KEY": self._api_key or ""}
            )
            if resp.status_code == 401 and not reauthed:
                self._api_key = None
                continue
            break
        if resp.status_code >= 400:
            raise PluggyError(path, resp.status_code, _safe_code(resp, self._client_secret))
        try:
            return resp.json()
        except ValueError:
            raise PluggyError(path, resp.status_code) from None

    def _paginate(self, path: str, params: dict[str, Any]) -> list[dict]:
        results: list[dict] = []
        page = 1
        while True:
            data = self._get(path, {**params, "pageSize": PAGE_SIZE, "page": page})
            results.extend(data.get("results", []))
            if page >= int(data.get("totalPages", 1)):
                return results
            page += 1

    def get_item(self, item_id: str) -> dict:
        return self._get(f"/items/{item_id}")

    def list_accounts(self, item_id: str) -> list[dict]:
        return self._paginate("/accounts", {"itemId": item_id})

    def list_transactions(self, account_id: str, date_from: date, date_to: date) -> list[dict]:
        """GET /v2/transactions, paginação por cursor (`next` -> `after`)."""
        path = "/v2/transactions"
        base = {
            "accountId": account_id,
            "dateFrom": date_from.isoformat(),
            "dateTo": date_to.isoformat(),
        }
        results: list[dict] = []
        params = dict(base)
        seen: set[str] = set()
        while True:
            data = self._get(path, params)
            results.extend(data.get("results", []))
            nxt = data.get("next")
            if not nxt:
                return results
            after = parse_qs(urlparse(str(nxt)).query).get("after", [None])[0]
            if not after or after in seen:
                raise PluggyError(path, detail="cursor inválido")
            seen.add(after)
            params = {**base, "after": after}

    def list_bills(self, account_id: str) -> list[dict]:
        return self._paginate("/bills", {"accountId": account_id})

    def list_investments(self, item_id: str) -> list[dict]:
        return self._paginate("/investments", {"itemId": item_id})

    def list_investment_transactions(self, investment_id: str) -> list[dict]:
        return self._paginate(f"/investments/{investment_id}/transactions", {})

    def get_investment(self, investment_id: str) -> dict:
        return self._get(f"/investments/{investment_id}")
