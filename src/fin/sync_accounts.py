"""Sincronização de item, contas e faturas."""
from __future__ import annotations

import sqlite3
from datetime import date

from fin.health import Health
from fin.normalize import fold, local_date, number_tail, to_cents


def upsert_item(conn: sqlite3.Connection, item: dict, health: Health, now: str) -> None:
    connector = item.get("connector") or {}
    conn.execute(
        """INSERT INTO items(id, connector_id, connector_name, active, status, error_code,
               consent_expires_at, last_updated_at, health_level, health_message, checked_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET connector_id=excluded.connector_id,
               connector_name=excluded.connector_name, active=excluded.active,
               status=excluded.status, error_code=excluded.error_code,
               consent_expires_at=excluded.consent_expires_at,
               last_updated_at=excluded.last_updated_at, health_level=excluded.health_level,
               health_message=excluded.health_message, checked_at=excluded.checked_at""",
        (item["id"], connector.get("id"), connector.get("name"), 1, item.get("status"),
         (item.get("error") or {}).get("code"), item.get("consentExpiresAt"),
         item.get("lastUpdatedAt"), health.level, health.message, now),
    )


def _account_keys(connector_id: int, accounts: list[dict]) -> list[str]:
    """Chaves estáveis; colisões desempatam por nome e depois pelo id Pluggy."""
    keys = [f"{connector_id}:{a['subtype']}:{number_tail(a.get('number'))}" for a in accounts]
    for suffix in (lambda a: fold(a.get("name")), lambda a: a["id"]):
        counts = {k: keys.count(k) for k in keys}
        keys = [k + ":" + suffix(a) if counts[k] > 1 else k for k, a in zip(keys, accounts)]
    return keys


def resolve_key_clash(conn: sqlite3.Connection, table: str, key_col: str, key: str,
                      item_id: str, suffixes: list) -> str:
    """Desempata chave igual entre items ATIVOS diferentes (R44: MeuPluggy, connector.id igual).

    Se a chave pertence a outro item ativo (ativo = configurado nesta rodada), tenta
    `key:fold(sufixo)` na ordem dada (campo do banco, depois o item id). Chave de item inativo
    (renovação) ou sem dono é reaproveitada como está.
    """
    candidate = key
    for suffix in [None, *(s for s in suffixes if s)]:
        if suffix is not None:
            candidate = f"{key}:{fold(str(suffix))}"
        row = conn.execute(
            f"SELECT t.item_id, i.active FROM {table} t LEFT JOIN items i ON i.id = t.item_id"
            f" WHERE t.{key_col} = ?", (candidate,)).fetchone()
        if row is None or row[0] == item_id or not row[1]:
            return candidate
    return candidate


def save_account_snapshot(conn: sqlite3.Connection, account_id: int, day: str,
                          balance_cents: int, captured_at: str, source: str) -> None:
    """Foto do saldo da conta no dia (`account_snapshots`, E9.0). Na mesma data, a coleta mais
    recente vence (fica mais perto do fim do dia); OFX nunca substitui uma foto da Pluggy."""
    conn.execute(
        """INSERT INTO account_snapshots(account_id, date, balance_cents, captured_at, source)
           VALUES (?,?,?,?,?)
           ON CONFLICT(account_id, date) DO UPDATE SET balance_cents=excluded.balance_cents,
               captured_at=excluded.captured_at, source=excluded.source
           WHERE excluded.source = 'pluggy' OR account_snapshots.source = 'ofx'""",
        (account_id, day, balance_cents, captured_at, source),
    )


def sync_accounts(conn: sqlite3.Connection, client, item: dict, now: str,
                  today: date | None = None) -> list[int]:
    """Grava as contas do item e a foto do saldo do dia (`today`; padrão: data local de `now`).
    Conta sem saldo informado (NULL) não ganha foto."""
    day = (today or date.fromisoformat(local_date(now))).isoformat()
    connector_id = item["connector"]["id"]
    ids: list[int] = []
    accounts = client.list_accounts(item["id"])
    for acc, key in zip(accounts, _account_keys(connector_id, accounts)):
        # a conta da Pluggy não traz nome da instituição: bankData.transferNumber (agência/
        # conta completa) quando existe, senão o item id
        bank = (acc.get("bankData") or {}).get("transferNumber")
        key = resolve_key_clash(conn, "accounts", "account_key", key, item["id"],
                                [bank, item["id"]])
        tail = number_tail(acc.get("number"))
        conn.execute(
            "UPDATE accounts SET pluggy_account_id = NULL WHERE pluggy_account_id = ? AND account_key <> ?",
            (acc["id"], key),
        )
        credit = acc.get("creditData") or {}
        balance = to_cents(acc.get("balance"))
        row = conn.execute(
            """INSERT INTO accounts(account_key, pluggy_account_id, item_id, type, subtype, name,
                   number_tail, balance_cents, credit_limit_cents, available_limit_cents, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(account_key) DO UPDATE SET pluggy_account_id=excluded.pluggy_account_id,
                   item_id=excluded.item_id, type=excluded.type, subtype=excluded.subtype,
                   name=excluded.name, number_tail=excluded.number_tail,
                   balance_cents=excluded.balance_cents,
                   credit_limit_cents=excluded.credit_limit_cents,
                   available_limit_cents=excluded.available_limit_cents,
                   updated_at=excluded.updated_at
               RETURNING id""",
            (key, acc["id"], item["id"], acc["type"], acc["subtype"], acc.get("name") or "",
             tail, balance, to_cents(credit.get("creditLimit")),
             to_cents(credit.get("availableCreditLimit")), now),
        ).fetchone()
        if balance is not None:
            save_account_snapshot(conn, row[0], day, balance, now, "pluggy")
        ids.append(row[0])
    return ids


def sync_bills(conn: sqlite3.Connection, client, account_id: int, pluggy_account_id: str) -> int:
    bills = client.list_bills(pluggy_account_id)
    for bill in bills:
        conn.execute(
            """INSERT INTO bills(pluggy_bill_id, account_id, due_date, total_cents, minimum_cents)
               VALUES (?,?,?,?,?)
               ON CONFLICT(pluggy_bill_id) DO UPDATE SET account_id=excluded.account_id,
                   due_date=excluded.due_date, total_cents=excluded.total_cents,
                   minimum_cents=excluded.minimum_cents""",
            (bill["id"], account_id, local_date(bill["dueDate"]),
             to_cents(bill.get("totalAmount")), to_cents(bill.get("minimumPaymentAmount"))),
        )
    return len(bills)
