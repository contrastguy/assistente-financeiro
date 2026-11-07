"""Reconciliação de duplicatas entre fontes (OFX x Pluggy, item aposentado x ativo).

Não faz commit: o chamador é dono da transação.
"""
from datetime import date
import sqlite3

MAX_DAYS = 2


def _days(a: str, b: str) -> int:
    return abs((date.fromisoformat(a) - date.fromisoformat(b)).days)


def reconcile(conn: sqlite3.Connection, account_id: int) -> int:
    """Marca duplicate_of nas secundárias que casam com uma primária. Retorna quantas marcou.

    Primárias: source='pluggy' com item ativo. Secundárias: source='ofx' ou pluggy de item
    inativo. Pluggy sem linha em items (ou item_id NULL) não é primária nem secundária:
    fica intocada. Casamento por valor exato e data com tolerância de 2 dias; a descrição
    é ignorada. Cada primária casa com no máximo uma secundária.
    """
    primaries = conn.execute(
        "SELECT t.id, t.date, t.amount_cents FROM transactions t "
        "JOIN items i ON i.id = t.item_id "
        "WHERE t.account_id = ? AND t.source = 'pluggy' AND i.active = 1 "
        "AND t.duplicate_of IS NULL",
        (account_id,),
    ).fetchall()
    secondaries = conn.execute(
        "SELECT t.id, t.date, t.amount_cents FROM transactions t "
        "WHERE t.account_id = ? AND t.duplicate_of IS NULL AND ("
        " t.source = 'ofx' OR (t.source = 'pluggy' AND EXISTS ("
        "  SELECT 1 FROM items i WHERE i.id = t.item_id AND i.active = 0))) "
        "ORDER BY t.date, t.id",
        (account_id,),
    ).fetchall()
    used = {
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT duplicate_of FROM transactions "
            "WHERE account_id = ? AND duplicate_of IS NOT NULL",
            (account_id,),
        )
    }
    marked = 0
    for sid, sdate, cents in secondaries:
        best = None
        for pid, pdate, pcents in primaries:
            if pid in used or pcents != cents:
                continue
            diff = _days(pdate, sdate)
            if diff > MAX_DAYS:
                continue
            if best is None or (diff, pid) < best:
                best = (diff, pid)
        if best:
            conn.execute("UPDATE transactions SET duplicate_of = ? WHERE id = ?", (best[1], sid))
            used.add(best[1])
            marked += 1
    return marked
