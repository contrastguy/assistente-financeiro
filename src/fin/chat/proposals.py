"""Propostas confirmáveis: a IA sugere, o código valida, o usuário confirma com um botão.

A IA nunca grava. Ela devolve um dict cru; `parse_proposal` aceita só um conjunto fechado de
tipos e campos, e todo nome de categoria é checado contra o banco. O texto mostrado ao usuário
(`summary`) é gerado aqui, pelo código, a partir do payload já validado. Só `apply` grava, e
só se a proposta ainda está pendente e não venceu. Sem commit aqui: quem chama commita.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from fin.categories import add_rule
from fin.fmt import format_brl
from fin.normalize import fold
from fin.organizer import budget as bud
from fin.organizer import watch

TTL = timedelta(hours=24)
MAX_BUDGET_CENTS = 10_000_000  # R$ 100.000,00: teto de sanidade
PATTERN_MIN, PATTERN_MAX = 4, 60

_FIELDS = {
    "set_budget": {"category", "amount_cents"},
    "clear_budget": {"category"},
    "add_category_rule": {"pattern", "category"},
    "add_watch_rule": {"target_kind", "target", "limit_cents", "period"},
}
MIN_WATCH_CENTS = 1_000  # R$ 10,00


@dataclass(frozen=True)
class ValidProposal:
    kind: str
    payload: dict


@dataclass(frozen=True)
class ProposalError:
    reason: str


@dataclass(frozen=True)
class ApplyResult:
    status: str  # applied | expired | already_decided | unknown | invalid
    message: str


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_proposal(conn: sqlite3.Connection, raw: object) -> ValidProposal | ProposalError:
    """Valida o dict cru da IA. Nunca levanta com entrada hostil."""
    if not isinstance(raw, dict):
        return ProposalError("formato inválido")
    kind = raw.get("kind")
    if not isinstance(kind, str) or kind not in _FIELDS:
        return ProposalError("tipo de alteração desconhecido")
    if set(raw) - {"kind"} != _FIELDS[kind]:
        return ProposalError("campos inesperados ou faltando")
    if kind == "set_budget":
        cents = raw["amount_cents"]
        if type(cents) is not int or not 0 <= cents <= MAX_BUDGET_CENTS:
            return ProposalError("valor do orçamento inválido")
        cat = bud.resolve_category(conn, raw["category"], budgetable=True)
        if cat is None:
            return ProposalError("categoria desconhecida")
        return ValidProposal(kind, {"category": cat, "amount_cents": cents})
    if kind == "clear_budget":
        target = fold(raw["category"]) if isinstance(raw["category"], str) else None
        cat = next((c for c in bud.overrides(conn) if fold(c) == target), None)
        if cat is None:
            return ProposalError("essa categoria não tem ajuste manual")
        return ValidProposal(kind, {"category": cat})
    if kind == "add_watch_rule":
        return _parse_watch(conn, raw)
    pattern, category = raw["pattern"], raw["category"]
    if not isinstance(pattern, str):
        return ProposalError("texto da regra inválido")
    pattern = pattern.strip()
    if not PATTERN_MIN <= len(pattern) <= PATTERN_MAX or any(
            ord(ch) < 32 or ord(ch) == 127 for ch in pattern):
        return ProposalError("texto da regra deve ter de 4 a 60 caracteres, numa linha só")
    cat = bud.resolve_category(conn, category)
    if cat is None:
        return ProposalError("categoria desconhecida")
    if conn.execute("SELECT 1 FROM category_rules WHERE category = ? AND lower(pattern) = ?",
                    (cat, pattern.lower())).fetchone() or any(
            fold(r["pattern"]) == fold(pattern) and r["category"] == cat
            for r in conn.execute("SELECT pattern, category FROM category_rules")):
        return ProposalError("essa regra já existe")
    return ValidProposal(kind, {"pattern": pattern, "category": cat})


def _parse_watch(conn: sqlite3.Connection, raw: dict) -> ValidProposal | ProposalError:
    kind, target, limit, period = (raw["target_kind"], raw["target"], raw["limit_cents"],
                                   raw["period"])
    if kind not in watch.KINDS or period not in watch.PERIODS:
        return ProposalError("tipo ou período do vigia inválido")
    if type(limit) is not int or not MIN_WATCH_CENTS <= limit <= MAX_BUDGET_CENTS:
        return ProposalError("limite do vigia inválido (de R$ 10,00 a R$ 100.000,00)")
    if kind == "category":
        target = bud.resolve_category(conn, target, budgetable=True)
        if target is None:
            return ProposalError("categoria desconhecida")
    else:
        if not isinstance(target, str):
            return ProposalError("texto do vigia inválido")
        target = target.strip()
        if not 3 <= len(target) <= PATTERN_MAX or any(
                ord(ch) < 32 or ord(ch) == 127 for ch in target):
            return ProposalError("texto do estabelecimento deve ter de 3 a 60 caracteres, numa linha só")
    rules = watch.list_rules(conn)
    if len(rules) >= watch.MAX_RULES:
        return ProposalError(f"já existem {watch.MAX_RULES} vigias (remova algum em /vigias)")
    if any(r.kind == kind and r.period == period and fold(r.target) == fold(target)
           for r in rules):
        return ProposalError("esse vigia já existe (veja /vigias)")
    return ValidProposal("add_watch_rule", {"target_kind": kind, "target": target,
                                            "limit_cents": limit, "period": period})


def _effective_label(line: bud.BudgetLine | None) -> str:
    if line is None:
        return "sem orçamento"
    tag = "ajuste manual" if line.source == "manual" else "automático"
    return f"{format_brl(line.amount_cents)} ({tag})"


def render_summary(conn: sqlite3.Connection, p: ValidProposal, today: date) -> str:
    """Texto exato do que será gravado, gerado pelo código."""
    pl = p.payload
    if p.kind == "set_budget":
        before = bud.effective_budget(conn, today).get(pl["category"])
        after = ("sem orçamento nessa categoria" if pl["amount_cents"] == 0
                 else f"{format_brl(pl['amount_cents'])} (ajuste manual)")
        return (f"Orçamento de {pl['category']}: de {_effective_label(before)} para {after}."
                " Vale todo mês até você desfazer.")
    if p.kind == "clear_budget":
        manual = bud.overrides(conn)[pl["category"]]
        auto = bud.auto_budget(conn, today).get(pl["category"])
        back = f"{format_brl(auto)} (automático)" if auto else "sem orçamento (não há base automática)"
        return (f"Remover o ajuste manual de {pl['category']} ({format_brl(manual)}):"
                f" volta para {back}.")
    if p.kind == "add_watch_rule":
        rule = watch.WatchRule(0, pl["target_kind"], pl["target"], pl["limit_cents"], pl["period"])
        spent = watch.spent_cents(conn, rule, today)
        unit = "mês" if rule.period == "month" else "semana"
        return (f"Vigia: avisar quando {watch.label(rule)} passar de {format_brl(rule.limit_cents)}"
                f" {watch.period_text(rule.period)}. Até agora: {format_brl(spent)}"
                f" ({spent * 100 // rule.limit_cents}%). O aviso sai depois da próxima coleta,"
                f" uma vez por {unit}. Remova quando quiser em /vigias.")
    since = (today - timedelta(days=365)).isoformat()
    rows = conn.execute(
        "SELECT v.category, v.amount_cents, EXISTS (SELECT 1 FROM category_rules r"
        " WHERE r.pattern <> '' AND instr(fold(v.description), fold(r.pattern)) > 0) AS covered"
        " FROM v_transactions v WHERE v.date >= ? AND instr(fold(v.description), fold(?)) > 0",
        (since, pl["pattern"])).fetchall()
    head = f"Regra: descrição contendo '{pl['pattern']}' → categoria {pl['category']}."
    if not rows:
        return head + " Nenhum lançamento dos últimos 12 meses casa com esse texto (vale daqui pra frente)."
    spent = sum(-r["amount_cents"] for r in rows if r["amount_cents"] < 0)
    by_cat: dict[str, int] = {}
    for r in rows:
        by_cat[r["category"]] = by_cat.get(r["category"], 0) + 1
    where = ", ".join(f"{c} ({n})" for c, n in sorted(by_cat.items(), key=lambda kv: -kv[1])[:3])
    text = (f"{head} Afeta {len(rows)} lançamentos dos últimos 12 meses"
            f" ({format_brl(spent)} em gastos); hoje estão em: {where}.")
    covered = sum(1 for r in rows if r["covered"])
    if covered:
        text += (f" Atenção: {covered} deles já são cobertos por outra regra, que continua"
                 " valendo (vale a regra mais antiga).")
    return text


def _target_key(kind: str, payload: dict) -> str:
    """O que a proposta altera: pendentes do mesmo alvo se substituem."""
    if kind == "add_category_rule":
        return payload["pattern"]
    if kind == "add_watch_rule":
        return f"{payload['target_kind']}:{payload['target']}:{payload['period']}"
    return payload["category"]


def create(conn: sqlite3.Connection, p: ValidProposal, now_utc: datetime, today: date) -> int:
    """Grava a proposta pendente (24 h). Pendentes do mesmo alvo são canceladas."""
    key = _target_key(p.kind, p.payload)
    for row in conn.execute("SELECT id, payload_json FROM proposals WHERE kind = ?"
                            " AND status = 'pending'", (p.kind,)).fetchall():
        if _target_key(p.kind, json.loads(row["payload_json"])) == key:
            conn.execute("UPDATE proposals SET status='cancelled', decided_at=? WHERE id=?",
                         (_iso(now_utc), row["id"]))
    cur = conn.execute(
        "INSERT INTO proposals(kind, payload_json, summary, status, created_at, expires_at)"
        " VALUES (?, ?, ?, 'pending', ?, ?)",
        (p.kind, json.dumps(p.payload, sort_keys=True, ensure_ascii=False),
         render_summary(conn, p, today), _iso(now_utc), _iso(now_utc + TTL)))
    return cur.lastrowid


def set_message_id(conn: sqlite3.Connection, proposal_id: int, message_id: int) -> None:
    conn.execute("UPDATE proposals SET telegram_message_id = ? WHERE id = ?",
                 (message_id, proposal_id))


def apply(conn: sqlite3.Connection, proposal_id: int, now_utc: datetime) -> ApplyResult:
    """Confirma: transição atômica pending → applied e só então grava (no máximo uma vez)."""
    row = conn.execute(
        "UPDATE proposals SET status = 'applied', decided_at = ?"
        " WHERE id = ? AND status = 'pending' AND expires_at > ? RETURNING kind, payload_json",
        (_iso(now_utc), proposal_id, _iso(now_utc))).fetchone()
    if row is None:
        cur = conn.execute("SELECT status FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
        if cur is None:
            return ApplyResult("unknown", "Não encontrei essa proposta.")
        if cur["status"] == "pending":  # venceu e ainda não tinha sido varrida
            conn.execute("UPDATE proposals SET status='expired', decided_at=? WHERE id=?",
                         (_iso(now_utc), proposal_id))
            return ApplyResult("expired", "Essa proposta expirou — peça de novo.")
        if cur["status"] == "expired":
            return ApplyResult("expired", "Essa proposta expirou — peça de novo.")
        return ApplyResult("already_decided", "Essa proposta já foi decidida.")
    again = parse_proposal(conn, {"kind": row["kind"], **json.loads(row["payload_json"])})
    if isinstance(again, ProposalError):  # o banco mudou desde a proposta
        conn.execute("UPDATE proposals SET status='cancelled' WHERE id=?", (proposal_id,))
        return ApplyResult("invalid", f"Não deu para salvar: {again.reason}.")
    pl = again.payload
    if again.kind == "set_budget":
        bud.set_override(conn, pl["category"], pl["amount_cents"], now_utc)
        msg = (f"Salvo: {pl['category']} sem orçamento." if pl["amount_cents"] == 0
               else f"Salvo: orçamento de {pl['category']} em {format_brl(pl['amount_cents'])}.")
    elif again.kind == "clear_budget":
        bud.clear_override(conn, pl["category"])
        msg = f"Salvo: {pl['category']} voltou ao orçamento automático."
    elif again.kind == "add_watch_rule":
        watch.add_rule(conn, pl["target_kind"], pl["target"], pl["limit_cents"], pl["period"],
                       now_utc)
        rule = watch.WatchRule(0, pl["target_kind"], pl["target"], pl["limit_cents"], pl["period"])
        msg = (f"Salvo: aviso quando {watch.label(rule)} passar de {format_brl(rule.limit_cents)}"
               f" {watch.period_text(rule.period)}.")
    else:
        add_rule(conn, pl["pattern"], pl["category"])
        msg = f"Salvo: '{pl['pattern']}' agora é {pl['category']}."
    return ApplyResult("applied", msg)


def cancel(conn: sqlite3.Connection, proposal_id: int, now_utc: datetime) -> bool:
    return conn.execute(
        "UPDATE proposals SET status = 'cancelled', decided_at = ?"
        " WHERE id = ? AND status = 'pending'", (_iso(now_utc), proposal_id)).rowcount > 0


def expire_due(conn: sqlite3.Connection, now_utc: datetime) -> int:
    return conn.execute(
        "UPDATE proposals SET status = 'expired', decided_at = ?"
        " WHERE status = 'pending' AND expires_at <= ?", (_iso(now_utc), _iso(now_utc))).rowcount
