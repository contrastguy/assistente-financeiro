"""Consultas somente leitura do painel, em cima de fin.queries.

Mesma regra de gasto do `fin gastos` (queries.spending): cartão soma -amount (estorno abate),
demais contas só saídas, categorias de EXCLUDED_FROM_SPENDING fora, todas as contas.
O painel agrupa pelo nome exibido em português (fin.web.categorias.nome).
Valores sempre em centavos (int); None = a Pluggy não informou.
"""
from __future__ import annotations

import sqlite3
from datetime import date, timedelta

from fin import queries
from fin.normalize import fold
from fin.queries import _VISIBLE, EXCLUDED_FROM_SPENDING
from fin.vigia.config import VigiaConfig
from fin.vigia.merchant import short_desc
from fin.vigia.rules import recurrences
from fin.web.categorias import nome

_EXCLUDED = frozenset(fold(c) for c in EXCLUDED_FROM_SPENDING)
# Entradas que não são renda: dinheiro que só mudou de lugar.
_NOT_INCOME = _EXCLUDED | {fold("Transfer - Internal")}

MESES = ("janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto",
         "setembro", "outubro", "novembro", "dezembro")


def mes_extenso(month: str) -> str:
    """'2026-11' -> 'novembro de 2026'."""
    return f"{MESES[int(month[5:7]) - 1]} de {month[:4]}"


def month_of(d: date) -> str:
    return d.strftime("%Y-%m")


def shift_month(month: str, delta: int) -> str:
    y, m = int(month[:4]), int(month[5:7]) - 1 + delta
    y += m // 12
    return f"{y:04d}-{m % 12 + 1:02d}"


def _rows(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> list[dict]:
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def _tx_rows(conn: sqlite3.Connection, start: str, end: str) -> list[dict]:
    """Transações (sem duplicatas) com data em [start, end] (AAAA-MM-DD).

    Todas as contas, como `fin gastos` (queries.spending), para os totais baterem.
    """
    return _rows(conn, """
        SELECT v.id, v.date, v.description, v.amount_cents, v.category, v.status,
               v.installment_number, v.total_installments, v.account_id,
               a.name AS account_name, a.type AS account_type
          FROM v_transactions v JOIN accounts a ON a.id = v.account_id
         WHERE substr(v.date, 1, 10) BETWEEN ? AND ?
         ORDER BY v.date DESC, v.id DESC""", (start, end))


def spend_of(tx: dict) -> int | None:
    """Quanto a transação conta como gasto (pode ser negativo: estorno no cartão), ou None."""
    if fold(tx["category"]) in _EXCLUDED:
        return None
    if tx["account_type"] == "CREDIT":
        return -tx["amount_cents"]
    return -tx["amount_cents"] if tx["amount_cents"] < 0 else None


def income_of(tx: dict) -> int | None:
    """Quanto a transação conta como entrada (só contas que não são cartão), ou None."""
    if tx["account_type"] == "CREDIT" or tx["amount_cents"] <= 0:
        return None
    if fold(tx["category"]) in _NOT_INCOME:
        return None
    return tx["amount_cents"]


def _month_range(month: str) -> tuple[str, str]:
    return f"{month}-01", f"{shift_month(month, 1)}-01"


def _by_category(txs: list[dict], value) -> list[dict]:
    groups: dict[str, dict] = {}
    for t in txs:
        v = value(t)
        if v is None:
            continue
        name = nome(t["category"])
        g = groups.setdefault(name, {"categoria": name, "total_cents": 0, "quantidade": 0})
        g["total_cents"] += v
        g["quantidade"] += 1
    out = [g for g in groups.values() if g["total_cents"] > 0]
    out.sort(key=lambda g: (-g["total_cents"], fold(g["categoria"])))
    total = sum(g["total_cents"] for g in out)
    for g in out:
        g["percentual"] = round(100 * g["total_cents"] / total, 1) if total else 0.0
    return out


def month_transactions(conn: sqlite3.Connection, month: str,
                       until: str | None = None) -> list[dict]:
    start, end = _month_range(month)
    last = (date.fromisoformat(end) - timedelta(days=1)).isoformat()
    if until is not None:
        last = min(last, until)
    return _tx_rows(conn, start, last)


def spending(conn: sqlite3.Connection, month: str, until: str | None = None) -> dict:
    """Gasto do mês por categoria (nome exibido); `until` (AAAA-MM-DD) corta o mês nesse dia."""
    cats = _by_category(month_transactions(conn, month, until), spend_of)
    return {"mes": month, "mes_extenso": mes_extenso(month), "categorias": cats,
            "total_cents": sum(c["total_cents"] for c in cats)}


def income(conn: sqlite3.Connection, month: str) -> dict:
    cats = _by_category(month_transactions(conn, month), income_of)
    return {"mes": month, "categorias": cats, "total_cents": sum(c["total_cents"] for c in cats)}


def history(conn: sqlite3.Connection, today: date, months: int = 12) -> list[dict]:
    """Gasto e entradas de cada um dos últimos `months` meses (o atual por último)."""
    cur = month_of(today)
    first = shift_month(cur, -(months - 1))
    txs = _tx_rows(conn, f"{first}-01", today.isoformat())
    out = {shift_month(first, i): {"mes": shift_month(first, i), "gasto_cents": 0,
                                   "entrada_cents": 0} for i in range(months)}
    for t in txs:
        row = out.get(t["date"][:7])
        if row is None:
            continue
        s, i = spend_of(t), income_of(t)
        if s is not None:
            row["gasto_cents"] += s
        if i is not None:
            row["entrada_cents"] += i
    return list(out.values())


def _tx_view(t: dict) -> dict:
    parcela = None
    if t["total_installments"] and t["total_installments"] > 1:
        parcela = f"{t['installment_number'] or '?'}/{t['total_installments']}"
    return {"id": t["id"], "data": t["date"][:10], "descricao": short_desc(t["description"]),
            "valor_cents": t["amount_cents"], "gasto_cents": spend_of(t),
            "categoria": nome(t["category"]), "conta": t["account_name"],
            "cartao": t["account_type"] == "CREDIT", "parcela": parcela,
            "pendente": t["status"] != "POSTED"}


def transactions(conn: sqlite3.Connection, today: date, month: str | None = None,
                 category: str | None = None, query: str | None = None,
                 limit: int = 300) -> list[dict]:
    """Lançamentos (mais novos primeiro). Com `category`, só os que contam como gasto dela.

    Sem mês e com busca: procura nos últimos 12 meses.
    """
    if month:
        txs = month_transactions(conn, month)
    else:
        start = f"{shift_month(month_of(today), -11)}-01"
        txs = _tx_rows(conn, start, today.isoformat())
    if category:
        key = fold(category)
        txs = [t for t in txs if fold(nome(t["category"])) == key and spend_of(t) is not None]
    if query:
        q = fold(query.strip())
        txs = [t for t in txs if q in fold(t["description"]) or q in fold(nome(t["category"]))]
    return [_tx_view(t) for t in txs[:limit]]


def accounts(conn: sqlite3.Connection) -> list[dict]:
    out = []
    for r in queries.balances(conn):
        out.append({"id": r["id"], "nome": r["name"], "tipo": r["type"], "subtipo": r["subtype"],
                    "saldo_cents": r["balance_cents"],
                    "limite_cents": r["credit_limit_cents"],
                    "limite_disponivel_cents": r["available_limit_cents"]})
    return out


def bills(conn: sqlite3.Connection, today: date) -> list[dict]:
    return [{"conta": r["account_name"], "vencimento": r["due_date"][:10],
             "dias": (date.fromisoformat(r["due_date"][:10]) - today).days,
             "total_cents": r["total_cents"], "minimo_cents": r["minimum_cents"]}
            for r in queries.upcoming_bills(conn, today)]


def installments(conn: sqlite3.Connection, today: date) -> dict:
    """Parcelas que ainda vão cair, a partir da parcela mais recente de cada compra.

    Estimativa: a compra é a mesma descrição + conta + valor + total de parcelas; as parcelas
    restantes (total - número) caem uma por mês depois da última vista.
    """
    since = (today - timedelta(days=62)).isoformat()
    rows = _rows(conn, f"""
        SELECT v.description, v.amount_cents, v.installment_number, v.total_installments,
               v.date, a.name AS account_name, a.type AS account_type, v.category
          FROM v_transactions v JOIN accounts a ON a.id = v.account_id
         WHERE {_VISIBLE} AND v.total_installments > 1 AND v.installment_number IS NOT NULL
           AND v.installment_number < v.total_installments AND v.amount_cents < 0
           AND substr(v.date, 1, 10) >= ?
         ORDER BY v.date DESC""", (since,))
    latest: dict[tuple, dict] = {}
    for r in rows:
        key = (fold(r["description"].split(" - docto")[0]), r["account_name"],
               r["amount_cents"], r["total_installments"])
        if key not in latest or r["installment_number"] > latest[key]["installment_number"]:
            latest[key] = r
    compras, por_mes = [], {}
    for r in latest.values():
        restantes = r["total_installments"] - r["installment_number"]
        valor = -r["amount_cents"]
        compras.append({"descricao": short_desc(r["description"]), "conta": r["account_name"],
                        "parcela_cents": valor, "restantes": restantes,
                        "total_restante_cents": valor * restantes,
                        "parcela": f"{r['installment_number']}/{r['total_installments']}"})
        base = r["date"][:7]
        for i in range(1, restantes + 1):
            m = shift_month(base, i)
            por_mes[m] = por_mes.get(m, 0) + valor
    compras.sort(key=lambda c: -c["total_restante_cents"])
    meses = [{"mes": m, "total_cents": v} for m, v in sorted(por_mes.items())]
    return {"compras": compras, "por_mes": meses,
            "total_cents": sum(c["total_restante_cents"] for c in compras)}


def investments(conn: sqlite3.Connection) -> dict:
    data = queries.investments_summary(conn)
    return {
        "por_tipo": [{"tipo": t["type"], "saldo_cents": t["balance_cents"],
                      "aplicado_cents": t["invested_cents"], "quantidade": t["count"]}
                     for t in data["by_type"]],
        "ativos": [{"nome": a["name"], "tipo": a["type"], "subtipo": a["subtype"],
                    "saldo_cents": a["balance_cents"], "aplicado_cents": a["invested_cents"],
                    "vencimento": a["due_date"], "emissor": a["issuer"]}
                   for a in data["assets"]],
        "total_cents": sum(t["balance_cents"] for t in data["by_type"]),
    }


def subscriptions(conn: sqlite3.Connection, today: date) -> dict:
    """Cobranças recorrentes vistas nos últimos 45 dias (mesma regra do inventário do Vigia)."""
    cutoff = (today - timedelta(days=45)).isoformat()
    items = [{"nome": r["label"], "mensal_cents": r["monthly_cents"],
              "anual_cents": r["annual_cents"], "ultima": r["last_date"][:10]}
             for r in recurrences(conn, today, VigiaConfig()) if r["last_date"][:10] >= cutoff]
    return {"itens": items, "mensal_cents": sum(i["mensal_cents"] for i in items),
            "anual_cents": sum(i["anual_cents"] for i in items)}


def alerts(conn: sqlite3.Connection, limit: int = 30) -> list[dict]:
    """Avisos do Vigia que não são da base inicial nem silenciados (mais novos primeiro)."""
    return _rows(conn, """
        SELECT id, rule AS regra, urgency AS urgencia, text AS texto, created_at AS criado_em,
               silenceable AS silenciavel
          FROM alerts WHERE status NOT IN ('baseline', 'suppressed')
         ORDER BY created_at DESC, id DESC LIMIT ?""", (limit,))


def connections(conn: sqlite3.Connection, today: date) -> dict:
    active = {i for (i,) in conn.execute("SELECT id FROM items WHERE active = 1")}
    itens = []
    for r in queries.status(conn):
        if r["item_id"] not in active:
            continue
        names = [n for (n,) in conn.execute(
            "SELECT DISTINCT name FROM accounts WHERE item_id = ? ORDER BY id", (r["item_id"],))]
        itens.append({"nome": " / ".join(names) or r["connector_name"],
                      "nivel": r["health_level"], "mensagem": r["health_message"],
                      "consentimento_ate": r["consent_expires_at"],
                      "ultimo_sync_ok": r["last_ok_sync"]})
    avisos = [w["message"] for w in queries.renewal_warnings(conn, today)]
    syncs = [i["ultimo_sync_ok"] for i in itens if i["ultimo_sync_ok"]]
    return {"itens": itens, "avisos": avisos, "atualizado_em": max(syncs) if syncs else None}


def overview(conn: sqlite3.Connection, today: date) -> dict:
    """Tela de início: saldo em contas, gasto do mês vs. mesmo ponto do mês passado, etc."""
    month = month_of(today)
    prev = shift_month(month, -1)
    prev_last = date.fromisoformat(f"{month}-01") - timedelta(days=1)
    same_day = min(today.day, prev_last.day)
    accs = accounts(conn)
    bank = [a for a in accs if a["tipo"] != "CREDIT"]
    known = [a["saldo_cents"] for a in bank if a["saldo_cents"] is not None]
    gasto = spending(conn, month)
    prev_until = spending(conn, prev, f"{prev}-{same_day:02d}")
    prev_full = spending(conn, prev)
    upcoming = bills(conn, today)
    return {
        "hoje": today.isoformat(),
        "mes": month,
        "mes_extenso": mes_extenso(month),
        "saldo_contas_cents": sum(known) if known else None,
        "contas_sem_saldo": len(bank) - len(known),
        "gasto_mes_cents": gasto["total_cents"],
        "gasto_mes_anterior_mesmo_dia_cents": prev_until["total_cents"],
        "gasto_mes_anterior_cents": prev_full["total_cents"],
        "mes_anterior_extenso": mes_extenso(prev),
        "categorias": gasto["categorias"][:6],
        "entradas_mes_cents": income(conn, month)["total_cents"],
        "proxima_fatura": upcoming[0] if upcoming else None,
        "avisos": alerts(conn, 3),
        "conexoes": connections(conn, today),
    }
