"""Orquestração do sync: um SAVEPOINT por item, saúde da conexão, sync_runs e reconciliação.

run_sync é o dono da transação (os sync_* não fazem commit): abre BEGIN se preciso, isola
cada item num SAVEPOINT e faz um único COMMIT no fim. Um item que falha é desfeito por
inteiro (ROLLBACK TO) e não impede os outros; a saúde ERRO e o sync_runs dele são gravados
fora do savepoint desfeito.
"""
from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timezone

from fin.health import Health, evaluate_health
from fin.normalize import local_date
from fin.pluggy.client import PluggyError
from fin.reconcile import reconcile
from fin.sync_accounts import sync_accounts, sync_bills, upsert_item
from fin.sync_investments import sync_investments
from fin.sync_transactions import sync_transactions

log = logging.getLogger(__name__)

_REAUTH_STATUS = {"LOGIN_ERROR", "WAITING_USER_INPUT"}


@dataclass(frozen=True)
class ItemResult:
    item_id: str
    ok: bool
    message: str


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def needs_reauth(item: dict, today: date) -> bool:
    """ERRO de consentimento/login (R33): coletar não adianta até o usuário renovar."""
    code = (item.get("error") or {}).get("code") or ""
    if code.startswith("USER_AUTHORIZATION") or item.get("status") in _REAUTH_STATUS:
        return True
    consent = item.get("consentExpiresAt")
    return bool(consent) and date.fromisoformat(local_date(consent)) < today


def _error_text(exc: Exception) -> str:
    if isinstance(exc, PluggyError):
        return str(exc)  # só status, code e path: nunca o secret
    # outras exceções podem carregar qualquer coisa no texto: só o nome da classe
    return f"falha inesperada na coleta ({type(exc).__name__})."


def _record_error(conn: sqlite3.Connection, item_id: str, item: dict | None, error: str,
                  now: str) -> str:
    """Grava saúde ERRO do item (fora do savepoint desfeito) e devolve a mensagem."""
    if item is not None:
        name = (item.get("connector") or {}).get("name") or "Conector"
        msg = f"{name}: {error}"
        try:
            upsert_item(conn, item, Health("ERRO", msg), now)
            return msg
        except (sqlite3.Error, KeyError, TypeError, AttributeError):
            pass  # item malformado: cai no registro mínimo abaixo
    row = conn.execute("SELECT connector_name FROM items WHERE id=?", (item_id,)).fetchone()
    msg = f"{row[0] if row else 'Conector'}: {error}"
    if row:
        conn.execute(
            "UPDATE items SET active=1, health_level='ERRO', health_message=?, checked_at=?"
            " WHERE id=?", (msg, now, item_id))
    else:
        conn.execute(
            "INSERT INTO items(id, connector_id, connector_name, active, status, health_level,"
            " health_message, checked_at) VALUES (?, 0, 'Desconhecido', 1, 'DESCONHECIDO',"
            " 'ERRO', ?, ?)", (item_id, msg, now))
    return msg


_SKIP_LABELS = (  # chave de stats -> (singular, plural)
    ("transacoes_ignoradas", "transação ignorada", "transações ignoradas"),
    ("investimentos_ignorados", "investimento ignorado", "investimentos ignorados"),
    ("movimentacoes_ignoradas", "movimentação de investimento ignorada",
     "movimentações de investimento ignoradas"),
    ("fotos_saldo_ignoradas",
     "foto de saldo ignorada (o dia já tinha uma foto lida mais tarde; ficou ela)",
     "fotos de saldo ignoradas (o dia já tinha fotos lidas mais tarde; ficaram elas)"),
)


def _skips_text(stats: dict[str, int]) -> str:
    parts = [f"{stats[k]} {one if stats[k] == 1 else many}"
             for k, one, many in _SKIP_LABELS if stats.get(k)]
    return f" ({', '.join(parts)})" if parts else ""


def _collect(conn: sqlite3.Connection, client, item: dict, today: date, now: str) -> str:
    stats: dict[str, int] = {}
    ids = sync_accounts(conn, client, item, now, today, stats=stats)
    accounts = [
        tuple(conn.execute("SELECT id, pluggy_account_id, type FROM accounts WHERE id=?",
                           (i,)).fetchone())
        for i in ids
    ]
    accounts = [a for a in accounts if a[1] is not None]
    bills = sum(sync_bills(conn, client, acc_id, pid)
                for acc_id, pid, typ in accounts if typ == "CREDIT")  # R2
    txs =sum(sync_transactions(conn, client, acc_id, pid, item["id"], today, now, stats=stats)
              for acc_id, pid, _ in accounts)
    invs = sync_investments(conn, client, item, today, now, stats=stats)
    return (f"{len(ids)} contas, {bills} faturas, {txs} transações, "
            f"{invs} investimentos{_skips_text(stats)}.")


def _sync_item(conn: sqlite3.Connection, client, item_id: str, n: int, today: date,
               now: str) -> ItemResult:
    sp = f"item_{n}"
    conn.execute(f"SAVEPOINT {sp}")
    item = None
    try:
        item = client.get_item(item_id)
        health = evaluate_health(item, today)
        upsert_item(conn, item, health, now)
        if health.level == "ERRO" and needs_reauth(item, today):
            result = ItemResult(item_id, False, f"{health.message} Coleta não executada.")
        else:
            result = ItemResult(item_id, True, f"{health.message} {_collect(conn, client, item, today, now)}")
    except Exception as exc:
        conn.execute(f"ROLLBACK TO {sp}")
        conn.execute(f"RELEASE {sp}")
        msg = _record_error(conn, item_id, item, _error_text(exc), now)
        log.warning("Sync do item %s falhou: %s", item_id, msg)
        return ItemResult(item_id, False, msg)
    conn.execute(f"RELEASE {sp}")
    return result


def run_sync(
    conn: sqlite3.Connection,
    client,
    item_ids: list[str],
    today: date,
    now: str,
    clock: Callable[[], str] = _utcnow,
) -> list[ItemResult]:
    """Sincroniza os itens configurados e faz COMMIT. `clock` dá o finished_at de cada item."""
    item_ids = list(dict.fromkeys(item_ids))
    if not conn.in_transaction:
        conn.execute("BEGIN")
    try:
        marks = ",".join("?" * len(item_ids))
        conn.execute(f"UPDATE items SET active = (id IN ({marks}))", item_ids)
        results = []
        for n, item_id in enumerate(item_ids):
            res = _sync_item(conn, client, item_id, n, today, now)
            conn.execute(
                "INSERT INTO sync_runs(item_id, started_at, finished_at, ok, message)"
                " VALUES (?,?,?,?,?)", (item_id, now, clock(), int(res.ok), res.message))
            results.append(res)
        for (account_id,) in conn.execute("SELECT id FROM accounts ORDER BY id").fetchall():
            reconcile(conn, account_id)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return results
