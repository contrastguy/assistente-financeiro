"""Metas do usuário: cadastro, saldo disponível, progresso por prioridade e rendimento observado.

Criadas e removidas só por proposta confirmada (`chat/proposals.py`) ou pelo botão do `/metas`.
Sem commit aqui.

Progresso: as metas são atendidas por ordem de prioridade (1 primeiro); cada uma toma o saldo
DISPONÍVEL das suas contas que as metas anteriores ainda não consumiram. Disponível = saldo de
conta corrente menos as faturas em aberto (descontadas das correntes na proporção do saldo, porque
os dados não ligam cartão a conta) e saldo de poupança; contas "não meu" não entram e as
compartilhadas entram só na parte do usuário.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timezone

from fin import queries
from fin.normalize import fold

MAX_GOALS = 10
GOAL_SUBTYPES = ("CHECKING_ACCOUNT", "SAVINGS_ACCOUNT")
_YIELD_WORDS = ("rendimento", "rentab", "rend pago", "rend.")


@dataclass(frozen=True)
class Goal:
    id: int
    name: str
    target_cents: int
    deadline: str | None        # AAAA-MM
    monthly_cents: int | None
    priority: int
    account_ids: tuple[int, ...]


def list_goals(conn: sqlite3.Connection) -> list[Goal]:
    accs: dict[int, list[int]] = {}
    for r in conn.execute("SELECT goal_id, account_id FROM goal_accounts ORDER BY account_id"):
        accs.setdefault(r[0], []).append(r[1])
    return [Goal(r["id"], r["name"], r["target_cents"], r["deadline"], r["monthly_cents"],
                 r["priority"], tuple(accs.get(r["id"], ())))
            for r in conn.execute("SELECT * FROM goals ORDER BY priority, id")]


def find(conn: sqlite3.Connection, name: str) -> Goal | None:
    target = fold(name.strip())
    return next((g for g in list_goals(conn) if fold(g.name) == target), None)


def upsert(conn: sqlite3.Connection, name: str, target_cents: int, deadline: str | None,
           monthly_cents: int | None, priority: int, account_ids: list[int],
           now_utc: datetime | None = None) -> int:
    """Cria a meta ou atualiza a de mesmo nome (sem diferenciar maiúsculas/acentos)."""
    now = (now_utc or datetime.now(timezone.utc)).isoformat(timespec="seconds")
    current = find(conn, name)
    if current is None:
        gid = conn.execute(
            "INSERT INTO goals(name, target_cents, deadline, monthly_cents, priority, created_at)"
            " VALUES (?,?,?,?,?,?)",
            (name.strip(), target_cents, deadline, monthly_cents, priority, now)).lastrowid
    else:
        gid = current.id
        conn.execute("UPDATE goals SET name=?, target_cents=?, deadline=?, monthly_cents=?,"
                     " priority=? WHERE id=?",
                     (name.strip(), target_cents, deadline, monthly_cents, priority, gid))
        conn.execute("DELETE FROM goal_accounts WHERE goal_id = ?", (gid,))
    conn.executemany("INSERT INTO goal_accounts(goal_id, account_id) VALUES (?, ?)",
                     [(gid, a) for a in dict.fromkeys(account_ids)])
    return gid


def remove(conn: sqlite3.Connection, goal_id: int) -> bool:
    conn.execute("DELETE FROM goal_accounts WHERE goal_id = ?", (goal_id,))
    return conn.execute("DELETE FROM goals WHERE id = ?", (goal_id,)).rowcount > 0


def eligible_accounts(conn: sqlite3.Connection) -> dict[int, str]:
    """Contas que podem alimentar uma meta (corrente e poupança, visíveis, com peso > 0)."""
    weights = queries.account_weights(conn)
    labels = queries.account_labels(conn)
    return {b["id"]: labels[b["id"]] for b in queries.balances(conn)
            if b["subtype"] in GOAL_SUBTYPES and weights.get(b["id"], 100) > 0}


def available_balances(conn: sqlite3.Connection, today: date) -> dict[int, int]:
    """Saldo disponível por conta elegível (centavos, a parte do usuário, sem faturas em aberto)."""
    weights = queries.account_weights(conn)
    elig = eligible_accounts(conn)
    rows = {b["id"]: b for b in queries.balances(conn) if b["id"] in elig}
    mine = {i: max(round((b["balance_cents"] or 0) * weights.get(i, 100) / 100), 0)
            for i, b in rows.items()}
    bills = sum(b["total_cents"] or 0 for b in queries.upcoming_bills(conn, today))
    checking = {i: v for i, v in mine.items() if rows[i]["subtype"] == "CHECKING_ACCOUNT"}
    total = sum(checking.values())
    out = dict(mine)
    if bills > 0 and total > 0:
        cut = min(bills, total)
        for i, v in checking.items():
            out[i] = v - round(cut * v / total)
    return out


@dataclass(frozen=True)
class Progress:
    saved_cents: int
    pct: int


def progress(conn: sqlite3.Connection, today: date,
             goals: list[Goal] | None = None) -> dict[int, Progress]:
    """Progresso de cada meta (`goals` permite simular uma lista alternativa, ex.: com a nova)."""
    remaining = available_balances(conn, today)
    out: dict[int, Progress] = {}
    for g in sorted(list_goals(conn) if goals is None else goals, key=lambda x: (x.priority, x.id)):
        got = 0
        for acc in g.account_ids:
            take = min(remaining.get(acc, 0), g.target_cents - got)
            remaining[acc] = remaining.get(acc, 0) - take
            got += take
        out[g.id] = Progress(got, min(got * 100 // g.target_cents, 100))
    return out


@dataclass(frozen=True)
class ObservedYield:
    monthly_cents: int        # média mensal dos créditos de rendimento
    balance_cents: int        # saldo disponível das contas
    annual_pct: float         # equivalente a.a. sobre esse saldo (0 se não há dado)


def observed_yield(conn: sqlite3.Connection, account_ids: tuple[int, ...] | list[int],
                   today: date, months: int = 3) -> ObservedYield:
    """Rendimento OBSERVADO: créditos de rendimento dos últimos `months` meses completos, por mês,
    sobre o saldo disponível atual. Não supõe produto nenhum: é o que a conta de fato pagou."""
    if not account_ids:
        return ObservedYield(0, 0, 0.0)
    first = today.replace(day=1)
    start = date((first.year * 12 + first.month - 1 - months) // 12,
                 (first.year * 12 + first.month - 1 - months) % 12 + 1, 1)
    marks = ",".join("?" * len(account_ids))
    total = 0
    for r in conn.execute(
            f"SELECT description, amount_cents FROM v_transactions WHERE account_id IN ({marks})"
            " AND amount_cents > 0 AND date >= ? AND date < ?",
            (*account_ids, start.isoformat(), first.isoformat())):
        if any(w in fold(r["description"]) for w in _YIELD_WORDS):
            total += r["amount_cents"]
    avail = available_balances(conn, today)
    balance = sum(avail.get(a, 0) for a in account_ids)
    monthly_c = round(total / months)
    annual = (((1 + monthly_c / balance) ** 12 - 1) * 100) if balance > 0 and monthly_c > 0 else 0.0
    return ObservedYield(monthly_c, balance, annual)


def deadline_months(deadline: str, today: date) -> int:
    """Meses de hoje até o fim do mês do prazo (AAAA-MM); 0 se já passou."""
    y, m = int(deadline[:4]), int(deadline[5:7])
    return max((y * 12 + m) - (today.year * 12 + today.month), 0)

