"""A carteira real, como a Pluggy a traz: classe de cada investimento, totais e raio-X.

Só entram ativos de item ativo que apareceram na última coleta do item (mesma regra do
`queries.investments_summary`).
"""
from __future__ import annotations

import sqlite3
from collections.abc import Mapping

from fin import queries
from fin.fmt import format_brl
from fin.invest import allocation as A
from fin.normalize import fold

_FOREIGN_ETFS = {"ACWI11", "IVVB11", "SPXI11", "SPXB11", "WRLD11", "NASD11"}
_FII_ETFS = {"XFIX11"}
_BANK_PAPER = {"CDB", "LC", "LCI", "LCA", "LF", "LIG"}
_FIXED = _BANK_PAPER | {"TREASURY", "CRI", "CRA", "DEBENTURES", "CORPORATE_DEBT"}
_FGC = {"CDB", "LC", "LCI", "LCA"}  # LF e LIG ficam fora da garantia
FGC_LIMIT_CENTS = 25_000_000


def assets(conn: sqlite3.Connection) -> list[dict]:
    return [dict(r) for r in conn.execute("""
        SELECT v.type, v.subtype, v.name, v.code, v.isin, v.issuer, v.balance_cents,
               v.invested_cents, v.due_date, v.rate_type
          FROM investments v
         WHERE EXISTS (SELECT 1 FROM items i WHERE i.id = v.item_id AND i.active = 1)
           AND (SELECT MAX(s.date) FROM investment_snapshots s WHERE s.investment_id = v.id)
             = (SELECT MAX(s.date) FROM investment_snapshots s
                  JOIN investments w ON w.id = s.investment_id WHERE w.item_id = v.item_id)
         ORDER BY v.balance_cents DESC, v.id""")]


def classify(a: Mapping) -> str:
    kind, sub = a["type"], a["subtype"] or ""
    name = fold(a["name"] or "")
    code = (a["code"] or "").upper()
    if kind == "ETF" or sub == "ETF":
        return "exterior" if code in _FOREIGN_ETFS else "fii" if code in _FII_ETFS else "acoes"
    if kind == "EQUITY":
        return {"STOCK": "acoes", "BDR": "exterior", "REAL_ESTATE_FUND": "fii"}.get(sub, "outros")
    if kind == "MUTUAL_FUND":
        return {"FIXED_INCOME_FUND": "pos", "STOCK_FUND": "acoes",
                "OFFSHORE_FUND": "exterior"}.get(sub, "outros")
    if kind == "FIXED_INCOME" or sub in _FIXED:
        rate = fold(a["rate_type"] or "")
        if "ipca" in name or "ipca" in rate or "renda+" in name or "educa+" in name:
            return "ipca"
        if "prefixado" in name or rate.startswith("pre"):
            return "pre"
        return "pos"
    return "outros"


def is_selic(a: Mapping) -> bool:
    return (a["subtype"] == "TREASURY") and "selic" in fold(a["name"] or "")


def holdings(conn: sqlite3.Connection) -> dict[str, int]:
    out: dict[str, int] = {}
    for a in assets(conn):
        cls = classify(a)
        out[cls] = out.get(cls, 0) + a["balance_cents"]
    return out


def matched_value(conn: sqlite3.Connection, match: Mapping) -> int:
    """Saldo na Pluggy do que um item do checklist compra."""
    total = 0
    for a in assets(conn):
        if match["kind"] == "etf":
            hit = (a["code"] or "").upper() == match["code"]
        elif match["kind"] == "treasury":
            hit = (a["subtype"] == "TREASURY" and match["word"] in fold(a["name"] or "")
                   and ((a["due_date"] or a["name"] or "").find(str(match["year"])) >= 0))
        else:
            hit = a["subtype"] in ("CDB", "LC", "LCI", "LCA")
        if hit:
            total += a["balance_cents"]
    return total


def _share(value: int, total: int) -> str:
    return f"{round(value * 100 / total)}%"


def xray(conn: sqlite3.Connection, target: Mapping[str, int]) -> list[str]:
    """Linhas do raio-X; vazio se não há investimento."""
    rows = assets(conn)
    total = sum(a["balance_cents"] for a in rows)
    if not rows or total <= 0:
        return []
    held = holdings(conn)
    lines = [f"Carteira hoje (coleta da Pluggy): {format_brl(total)} em {len(rows)}"
             f" {'investimento' if len(rows) == 1 else 'investimentos'}", "",
             "Por classe (hoje · alvo):"]
    for cls in (*A.CLASSES, "outros"):
        if held.get(cls) or target.get(cls):
            lines.append(f"• {A.LABELS[cls]}: {_share(held.get(cls, 0), total)}"
                         f" ({format_brl(held.get(cls, 0))}) · {target.get(cls, 0)}%")
    issuers: dict[str, int] = {}
    for a in rows:
        name = a["issuer"] or ("Tesouro Nacional" if a["subtype"] == "TREASURY" else "emissor não informado")
        issuers[name] = issuers.get(name, 0) + a["balance_cents"]
    lines += ["", "Por emissor: " + "; ".join(
        f"{k} {_share(v, total)}" for k, v in sorted(issuers.items(), key=lambda x: -x[1])[:5])]
    due: dict[str, int] = {}
    for a in rows:
        year = (a["due_date"] or "")[:4] or "sem vencimento"
        due[year] = due.get(year, 0) + a["balance_cents"]
    lines.append("Por vencimento: " + "; ".join(f"{k} {format_brl(v)}" for k, v in sorted(due.items())))
    known = [a for a in rows if a["invested_cents"]]
    if known:
        gain = sum(a["balance_cents"] - a["invested_cents"] for a in known)
        lines.append(f"Ganho sobre o aplicado (onde a Pluggy informa o aplicado): {format_brl(gain)}")
    covered: dict[str, int] = {}
    for a in rows:
        if a["subtype"] in _FGC:
            name = a["issuer"] or "emissor não informado"
            covered[name] = covered.get(name, 0) + a["balance_cents"]
    if covered:
        parts = "; ".join(f"{k} {format_brl(v)}" + (" ⚠ acima do limite" if v > FGC_LIMIT_CENTS else "")
                          for k, v in sorted(covered.items(), key=lambda x: -x[1]))
        lines.append(f"FGC (CDB/LCI/LCA/LC, limite de {format_brl(FGC_LIMIT_CENTS)} por instituição,"
                     f" contando também conta e poupança nela): {parts}")
    return lines


def cash_by_account(conn: sqlite3.Connection) -> list[tuple[str, int]]:
    labels = queries.account_labels(conn)
    return [(labels[b["id"]], b["balance_cents"] or 0) for b in queries.balances(conn)
            if b["subtype"] in ("CHECKING_ACCOUNT", "SAVINGS_ACCOUNT")]
