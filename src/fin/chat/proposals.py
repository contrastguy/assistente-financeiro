"""Propostas confirmáveis: a IA sugere, o código valida, o usuário confirma com um botão.

A IA nunca grava. Ela devolve um dict cru; `parse_proposal` aceita só um conjunto fechado de
tipos e campos, e todo nome de categoria é checado contra o banco. O texto mostrado ao usuário
(`summary`) é gerado aqui, pelo código, a partir do payload já validado. Só `apply` grava, e
só se a proposta ainda está pendente e não venceu. Sem commit aqui: quem chama commita.
"""
from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from fin import queries
from fin.categories import add_rule
from fin.chat.mask import clean_description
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
    "set_account_share": {"account", "weight_pct"},
    "set_card_share": {"account", "card", "weight_pct"},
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
    if kind == "set_account_share":
        return _parse_share(conn, raw)
    if kind == "set_card_share":
        return _parse_card_share(conn, raw)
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


def resolve_account(conn: sqlite3.Connection, name: object) -> tuple[int | None, str]:
    """(id, rótulo) da conta visível citada, ou (None, motivo). Nome repetido é ambíguo: a IA
    precisa citar o rótulo completo (ex.: 'Banco X (poupança)')."""
    if not isinstance(name, str) or not name.strip():
        return None, "conta não informada"
    target = fold(name.strip())
    labels = queries.account_labels(conn)
    exact = [i for i, label in labels.items() if fold(label) == target]
    if len(exact) == 1:
        return exact[0], labels[exact[0]]
    same_name = [i for i, label in labels.items() if fold(label).startswith(target)]
    if len(same_name) > 1:
        return None, "conta ambígua (" + "; ".join(labels[i] for i in same_name) + ")"
    return None, "conta desconhecida"


def _parse_share(conn: sqlite3.Connection, raw: dict) -> ValidProposal | ProposalError:
    pct = raw["weight_pct"]
    if type(pct) is not int or not 0 <= pct <= 100:
        return ProposalError("percentual inválido (0 a 100)")
    account_id, label = resolve_account(conn, raw["account"])
    if account_id is None:
        return ProposalError(label)
    current = queries.account_weights(conn).get(account_id, 100)
    if current == pct:
        return ProposalError(f"{label} já está assim ({pct}% é seu)")
    return ValidProposal("set_account_share", {"account": label, "weight_pct": pct})


_CARD_TAIL_RE = re.compile(r"(?:final\s*)?(\d{2,8})")
_CARD_ALIAS_RE = re.compile(r"cartao\s*(\d{1,2})")


def _card_current(conn: sqlite3.Connection, account_id: int, tail: str) -> int:
    return queries.card_weights(conn).get(
        (account_id, tail), queries.account_weights(conn).get(account_id, 100))


def _parse_card_share(conn: sqlite3.Connection, raw: dict) -> ValidProposal | ProposalError:
    pct, card = raw["weight_pct"], raw["card"]
    if type(pct) is not int or not 0 <= pct <= 100:
        return ProposalError("percentual inválido (0 a 100)")
    account_id, label = resolve_account(conn, raw["account"])
    if account_id is None:
        return ProposalError(label)
    kind = conn.execute("SELECT type FROM accounts WHERE id = ?", (account_id,)).fetchone()[0]
    if kind != "CREDIT":
        return ProposalError(f"{label} não é um cartão")
    if not isinstance(card, str) or not card.strip():
        return ProposalError("cartão não informado")
    text = fold(card.strip())
    tails = queries.card_tails(conn, account_id)
    if not tails:
        return ProposalError("ainda não identifiquei os cartões dessa conta")
    alias = _CARD_ALIAS_RE.fullmatch(text)
    digits = _CARD_TAIL_RE.fullmatch(text)
    if alias is not None:
        n = int(alias.group(1))
        tail = tails[n - 1] if 1 <= n <= len(tails) else None
    else:
        tail = digits.group(1) if digits is not None and digits.group(1) in tails else None
    if tail is None:
        return ProposalError("cartão desconhecido nessa conta")
    if account_id in queries.account_weights(conn) and queries.account_weights(conn)[account_id] == 0:
        return ProposalError(f"{label} inteira já está como 'não é minha'")
    own = queries.card_weights(conn).get((account_id, tail))
    if (pct == 100 and own is None) or own == pct or (own is None and pct == _card_current(
            conn, account_id, tail)):
        return ProposalError("esse cartão já está assim")
    return ValidProposal("set_card_share", {"account": label, "card": tail, "weight_pct": pct})


def _card_alias(conn: sqlite3.Connection, account_id: int, tail: str) -> str:
    return f"cartão {queries.card_tails(conn, account_id).index(tail) + 1}"


def _card_share_summary(conn: sqlite3.Connection, pl: dict, today: date) -> str:
    account_id, label = resolve_account(conn, pl["account"])
    alias = _card_alias(conn, account_id, pl["card"])
    info = next(c for c in queries.cards(conn, today)
                if c["account_id"] == account_id and c["tail"] == pl["card"])
    current, pct = _card_current(conn, account_id, pl["card"]), pl["weight_pct"]
    new = pct if pct < 100 else queries.account_weights(conn).get(account_id, 100)
    raw = info["month_cents"]
    mine = lambda w: format_brl(max(round(raw * w / 100), 0))  # noqa: E731
    shops = ", ".join(info["merchants"]) or "sem compras recentes"
    if pct == 0:
        what = "passa a NÃO SER SEU: fica fora de gastos, orçamento e avisos"
    elif pct == 100:
        what = "volta a seguir o peso da conta"
    else:
        what = f"passa a contar só {pct}% como seu"
    return (f"{label}, {alias} (compras recentes: {shops}): hoje conta {current}% como seu;"
            f" {what}. Gasto dele neste mês: {format_brl(max(raw, 0))} no total; contava"
            f" {mine(current)}, passa a contar {mine(new)}. A fatura continua aparecendo inteira.")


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
    if p.kind == "set_account_share":
        return _share_summary(conn, pl, today)
    if p.kind == "set_card_share":
        return _card_share_summary(conn, pl, today)
    if p.kind == "add_watch_rule":
        rule = watch.WatchRule(0, pl["target_kind"], pl["target"], pl["limit_cents"], pl["period"])
        spent = watch.spent_cents(conn, rule, today)
        unit = "mês" if rule.period == "month" else "semana"
        return (f"Vigia: avisar quando {watch.label(rule)} passar de {format_brl(rule.limit_cents)}"
                f" {watch.period_text(rule.period)}. Até agora: {format_brl(spent)}"
                f" ({spent * 100 // rule.limit_cents}%). O aviso sai depois da próxima coleta,"
                f" uma vez por {unit}. Remova quando quiser em /vigias.")
    return _rule_summary(conn, pl, today)


def _share_summary(conn: sqlite3.Connection, pl: dict, today: date) -> str:
    account_id, label = resolve_account(conn, pl["account"])
    pct = pl["weight_pct"]
    current = queries.account_weights(conn).get(account_id, 100)
    raw = conn.execute(
        "SELECT COALESCE(SUM(CASE WHEN a.type = 'CREDIT' OR v.amount_cents < 0"
        " THEN -v.amount_cents ELSE 0 END), 0) FROM v_transactions v"
        " JOIN accounts a ON a.id = v.account_id"
        " WHERE v.account_id = ? AND substr(v.date, 1, 7) = ?",
        (account_id, today.strftime("%Y-%m"))).fetchone()[0]
    mine = lambda w: format_brl(max(round(raw * w / 100), 0))  # noqa: E731
    if pct == 0:
        what = "passa a NÃO SER SUA: fica fora de gastos, orçamento, avisos e faturas a vencer"
    elif pct == 100:
        what = "volta a contar 100% como sua"
    else:
        what = (f"passa a ser compartilhada: só {pct}% dos gastos contam como seus"
                " (a fatura continua aparecendo inteira)")
    return (f"Conta {label}: hoje conta {current}% como sua; {what}. Gasto dela neste mês:"
            f" {format_brl(max(raw, 0))} no total; contava {mine(current)}, passa a contar {mine(pct)}.")


def _rule_summary(conn: sqlite3.Connection, pl: dict, today: date) -> str:
    """Efeito REAL da regra nova (precedência: mais específica vence; empate, a mais recente)."""
    since = (today - timedelta(days=365)).isoformat()
    pattern, category = fold(pl["pattern"]), pl["category"]
    rows = [r for r in conn.execute(
        "SELECT v.description, v.category, v.amount_cents FROM v_transactions v"
        " WHERE v.date >= ? ORDER BY v.date DESC, v.id DESC", (since,)) if pattern in fold(r["description"])]
    head = f"Regra: descrição contendo '{pl['pattern']}' → categoria {category}."
    if not rows:
        return head + " Nenhum lançamento dos últimos 12 meses casa com esse texto (vale daqui pra frente)."
    others = [fold(r["pattern"]) for r in conn.execute(
        "SELECT pattern FROM category_rules WHERE pattern <> ''")]
    changed: dict[str, int] = {}
    same = blocked = 0
    for r in rows:
        desc = fold(r["description"])
        strongest = max((len(o) for o in others if o in desc), default=-1)
        if len(pattern) < strongest:
            blocked += 1  # outra regra mais específica já decide esse lançamento
        elif fold(r["category"]) == fold(category):
            same += 1
        else:
            changed[r["category"]] = changed.get(r["category"], 0) + 1
    spent = sum(-r["amount_cents"] for r in rows if r["amount_cents"] < 0)
    parts = [f"Casa com {len(rows)} lançamentos dos últimos 12 meses ({format_brl(spent)} em gastos)."]
    if changed:
        where = ", ".join(f"{c} ({n})" for c, n in sorted(changed.items(), key=lambda kv: -kv[1])[:3])
        parts.append(f"Mudam de categoria: {sum(changed.values())} (hoje em: {where}).")
    if same:
        parts.append(f"Já estão em {category}: {same}.")
    if blocked:
        parts.append(f"Continuam como estão por uma regra mais específica: {blocked}.")
    examples = list(dict.fromkeys(clean_description(r["description"], 40) for r in rows))[:3]
    parts.append("Exemplos: " + "; ".join(examples) + ".")
    if len(rows) > 50 or len({r["category"] for r in rows}) >= 5:
        parts.append("Atenção: texto muito amplo, confira os exemplos antes de salvar.")
    return head + " " + " ".join(parts)


def _target_key(kind: str, payload: dict) -> str:
    """O que a proposta altera: pendentes do mesmo alvo se substituem."""
    if kind == "add_category_rule":
        return payload["pattern"]
    if kind == "add_watch_rule":
        return f"{payload['target_kind']}:{payload['target']}:{payload['period']}"
    if kind == "set_account_share":
        return fold(payload["account"])
    if kind == "set_card_share":
        return f"{fold(payload['account'])}:{payload['card']}"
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
    elif again.kind == "set_account_share":
        account_id, label = resolve_account(conn, pl["account"])
        if pl["weight_pct"] == 100:
            conn.execute("DELETE FROM account_weights WHERE account_id = ?", (account_id,))
            msg = f"Salvo: {label} volta a contar 100% como sua."
        else:
            conn.execute(
                "INSERT INTO account_weights(account_id, weight_pct, created_at) VALUES (?, ?, ?)"
                " ON CONFLICT(account_id) DO UPDATE SET weight_pct = excluded.weight_pct,"
                " created_at = excluded.created_at",
                (account_id, pl["weight_pct"], _iso(now_utc)))
            msg = (f"Salvo: {label} agora não é sua (fora dos gastos)." if pl["weight_pct"] == 0
                   else f"Salvo: {label} compartilhada, {pl['weight_pct']}% é seu.")
    elif again.kind == "set_card_share":
        account_id, label = resolve_account(conn, pl["account"])
        alias = _card_alias(conn, account_id, pl["card"])
        if pl["weight_pct"] == 100:
            conn.execute("DELETE FROM card_weights WHERE account_id = ? AND card_tail = ?",
                         (account_id, pl["card"]))
            msg = f"Salvo: {alias} de {label} volta a seguir o peso da conta."
        else:
            conn.execute(
                "INSERT INTO card_weights(account_id, card_tail, weight_pct, created_at)"
                " VALUES (?, ?, ?, ?) ON CONFLICT(account_id, card_tail) DO UPDATE SET"
                " weight_pct = excluded.weight_pct, created_at = excluded.created_at",
                (account_id, pl["card"], pl["weight_pct"], _iso(now_utc)))
            msg = (f"Salvo: {alias} de {label} agora não é seu (fora dos gastos)."
                   if pl["weight_pct"] == 0
                   else f"Salvo: {alias} de {label}, {pl['weight_pct']}% é seu.")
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
