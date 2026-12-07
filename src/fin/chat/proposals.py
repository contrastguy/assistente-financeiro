"""Propostas confirmáveis: a IA sugere, o código valida, o usuário confirma com um botão.

A IA nunca grava. Ela devolve um dict cru; `parse_proposal` aceita só um conjunto fechado de
tipos e campos, e todo nome de categoria é checado contra o banco. O texto mostrado ao usuário
(`summary`) é gerado aqui, pelo código, a partir do payload já validado. Só `apply` grava, e
só se a proposta ainda está pendente e não venceu. Sem commit aqui: quem chama commita.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from fin import queries
from fin.categories import add_rule
from fin.chat.mask import clean_description, mask_document
from fin.fmt import br_date, format_brl
from fin.normalize import fold
from fin.organizer import budget as bud
from fin.organizer import goals as goals_mod
from fin.organizer import watch
from fin.reconcile import MAX_DAYS, reconcile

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
    "set_goal": {"name", "target_cents", "deadline", "monthly_cents", "priority", "accounts"},
    "remove_goal": {"name"},
    "add_transaction": {"account", "date", "amount_cents", "direction", "description"},
}
_TZ = ZoneInfo("America/Sao_Paulo")
MIN_GOAL_CENTS, MAX_GOAL_CENTS = 1_000, 1_000_000_000      # R$ 10,00 a R$ 10.000.000,00
MAX_GOAL_MONTHLY_CENTS = 10_000_000                         # R$ 100.000,00 por mês
MAX_GOAL_YEARS = 50
_DEADLINE_RE = re.compile(r"\d{4}-(0[1-9]|1[0-2])")
MIN_WATCH_CENTS = 1_000  # R$ 10,00
MAX_TX_CENTS = 100_000_000  # R$ 1.000.000,00
MAX_TX_AGE_DAYS = 365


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


def parse_proposal(conn: sqlite3.Connection, raw: object,
                   today: date | None = None) -> ValidProposal | ProposalError:
    """Valida o dict cru da IA. Nunca levanta com entrada hostil. `today` só pesa no prazo das metas."""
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
    if kind == "add_transaction":
        return _parse_transaction(conn, raw, today or datetime.now(_TZ).date())
    if kind == "set_account_share":
        return _parse_share(conn, raw)
    if kind == "set_card_share":
        return _parse_card_share(conn, raw)
    if kind == "set_goal":
        return _parse_goal(conn, raw, today or datetime.now(_TZ).date())
    if kind == "remove_goal":
        goal = goals_mod.find(conn, raw["name"]) if isinstance(raw["name"], str) else None
        if goal is None:
            return ProposalError("meta desconhecida")
        return ValidProposal(kind, {"name": goal.name})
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


def _account_by_tail(conn: sqlite3.Connection, card: object) -> tuple[int, str] | ProposalError:
    """Conta de cartão que tem o final citado (sem informar a conta). Ambíguo ou ausente = erro."""
    m = _CARD_TAIL_RE.fullmatch(fold(card.strip())) if isinstance(card, str) else None
    if m is None:
        return ProposalError("sem a conta, informe o final do cartão (só dígitos)")
    labels = queries.account_labels(conn)
    hits = [i for i in labels if m.group(1) in queries.card_tails(conn, i)]
    if not hits:
        return ProposalError("não achei um cartão com esse final")
    if len(hits) > 1:
        return ProposalError("esse final aparece em mais de uma conta; diga qual é a conta ("
                             + "; ".join(labels[i] for i in hits) + ")")
    return hits[0], labels[hits[0]]


def _card_current(conn: sqlite3.Connection, account_id: int, tail: str) -> int:
    return queries.card_weights(conn).get(
        (account_id, tail), queries.account_weights(conn).get(account_id, 100))


def _parse_card_share(conn: sqlite3.Connection, raw: dict) -> ValidProposal | ProposalError:
    pct, card = raw["weight_pct"], raw["card"]
    if type(pct) is not int or not 0 <= pct <= 100:
        return ProposalError("percentual inválido (0 a 100)")
    if raw["account"] is None:  # só com o final digitado pelo usuário: o código acha a conta
        found = _account_by_tail(conn, card)
        if isinstance(found, ProposalError):
            return found
        account_id, label = found
    else:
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


def _one_line(text: object, lo: int, hi: int) -> str | None:
    if not isinstance(text, str):
        return None
    text = text.strip()
    if not lo <= len(text) <= hi or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        return None
    return text


def _parse_goal(conn: sqlite3.Connection, raw: dict, today: date) -> ValidProposal | ProposalError:
    name = _one_line(raw["name"], 2, 40)
    if name is None:
        return ProposalError("nome da meta deve ter de 2 a 40 caracteres, numa linha só")
    target = raw["target_cents"]
    if type(target) is not int or not MIN_GOAL_CENTS <= target <= MAX_GOAL_CENTS:
        return ProposalError("valor da meta inválido (de R$ 10,00 a R$ 10.000.000,00)")
    deadline = raw["deadline"]
    if deadline is not None:
        if not isinstance(deadline, str) or not _DEADLINE_RE.fullmatch(deadline):
            return ProposalError("prazo deve ser AAAA-MM ou vazio")
        months = goals_mod.deadline_months(deadline, today)
        if not 1 <= months <= MAX_GOAL_YEARS * 12:
            return ProposalError("prazo deve estar entre o próximo mês e 50 anos")
    monthly = raw["monthly_cents"]
    if monthly is not None and (type(monthly) is not int
                                or not 0 <= monthly <= MAX_GOAL_MONTHLY_CENTS):
        return ProposalError("aporte mensal inválido (até R$ 100.000,00)")
    priority = raw["priority"]
    if type(priority) is not int or not 1 <= priority <= goals_mod.MAX_GOALS:
        return ProposalError(f"prioridade deve ser de 1 a {goals_mod.MAX_GOALS}")
    names = raw["accounts"]
    if not isinstance(names, list) or not 1 <= len(names) <= 5:
        return ProposalError("informe de 1 a 5 contas")
    eligible = goals_mod.eligible_accounts(conn)
    ids: list[int] = []
    for n in names:
        account_id, label = resolve_account(conn, n)
        if account_id is None:
            return ProposalError(label)
        if account_id not in eligible:
            return ProposalError(f"{label} não pode alimentar metas (só corrente e poupança suas)")
        if account_id not in ids:
            ids.append(account_id)
    current = goals_mod.find(conn, name)
    others = [g for g in goals_mod.list_goals(conn) if current is None or g.id != current.id]
    if current is None and len(others) >= goals_mod.MAX_GOALS:
        return ProposalError(f"já existem {goals_mod.MAX_GOALS} metas (remova alguma em /metas)")
    clash = next((g for g in others if g.priority == priority), None)
    if clash is not None:
        return ProposalError(f"a prioridade {priority} já é da meta '{clash.name}'; escolha outra")
    labels = queries.account_labels(conn)
    return ValidProposal("set_goal", {
        "name": name, "target_cents": target, "deadline": deadline, "monthly_cents": monthly,
        "priority": priority, "accounts": [labels[i] for i in ids]})


def _goal_from_payload(conn: sqlite3.Connection, pl: dict) -> goals_mod.Goal:
    ids = tuple(resolve_account(conn, a)[0] for a in pl["accounts"])
    current = goals_mod.find(conn, pl["name"])
    return goals_mod.Goal(current.id if current else 0, pl["name"], pl["target_cents"],
                          pl["deadline"], pl["monthly_cents"], pl["priority"], ids)


def _goal_summary(conn: sqlite3.Connection, pl: dict, today: date) -> str:
    from fin.calc import goalproj
    from fin.calc.scenarios import MissingMarketData
    from fin.market import store

    goal = _goal_from_payload(conn, pl)
    exists = goals_mod.find(conn, pl["name"]) is not None
    others = [g for g in goals_mod.list_goals(conn) if g.id != goal.id]
    prog = goals_mod.progress(conn, today, others + [goal])[goal.id]
    parts = [f"Meta {'atualiza' if exists else 'nova'} '{pl['name']}': {format_brl(pl['target_cents'])}"]
    if pl["deadline"]:
        parts[0] += f" até {pl['deadline'][5:]}/{pl['deadline'][:4]}"
    if pl["monthly_cents"] is not None:
        parts[0] += f", aporte planejado {format_brl(pl['monthly_cents'])}/mês"
    parts[0] += f", prioridade {pl['priority']}, contas: {', '.join(pl['accounts'])}."
    parts.append(f"Hoje essas contas dão {format_brl(prog.saved_cents)} para ela ({prog.pct}%),"
                 " já descontadas as faturas em aberto e as metas de prioridade maior.")
    try:
        proj = goalproj.project(conn, store.load_snapshot(conn, today), goal, prog.saved_cents,
                                prog.pct, today)
        base = proj.results[0]
        if base.required is not None and prog.saved_cents < pl["target_cents"]:
            parts.append(f"Para chegar no prazo, com o rendimento observado das contas, o aporte"
                         f" base é {format_brl(base.required[1])}/mês em reais de hoje"
                         f" (de {format_brl(base.required[0])} a {format_brl(base.required[2])}"
                         " entre o cenário otimista e o pessimista).")
    except MissingMarketData:
        parts.append("(Sem dados de mercado no cache para projetar o aporte agora.)")
    return " ".join(parts)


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


def _parse_transaction(conn: sqlite3.Connection, raw: dict,
                       today: date) -> ValidProposal | ProposalError:
    cents = raw["amount_cents"]
    if type(cents) is not int or not 1 <= cents <= MAX_TX_CENTS:
        return ProposalError("valor do lançamento inválido")
    if raw["direction"] not in ("saida", "entrada"):
        return ProposalError("não sei se é gasto ou recebimento")
    try:
        day = date.fromisoformat(raw["date"])
    except (TypeError, ValueError):
        return ProposalError("data do lançamento inválida")
    if not today - timedelta(days=MAX_TX_AGE_DAYS) <= day <= today:
        return ProposalError("a data precisa ser de hoje para trás, no máximo 12 meses")
    text = _one_line(raw["description"], 2, 60)
    if text is None:
        return ProposalError("descrição deve ter de 2 a 60 caracteres, numa linha só")
    account_id, label = resolve_account(conn, raw["account"])
    if account_id is None:
        return ProposalError(label)
    return ValidProposal("add_transaction", {
        "account": label, "date": day.isoformat(), "amount_cents": cents,
        "direction": raw["direction"], "description": mask_document(text)})


def _signed(pl: dict) -> int:
    return -pl["amount_cents"] if pl["direction"] == "saida" else pl["amount_cents"]


def _transaction_summary(conn: sqlite3.Connection, pl: dict) -> str:
    account_id, label = resolve_account(conn, pl["account"])
    what = "gasto" if pl["direction"] == "saida" else "recebimento"
    out = (f"Lançamento novo: {what} de {format_brl(pl['amount_cents'])} em {br_date(pl['date'])},"
           f" '{pl['description']}', em {label}.")
    day = date.fromisoformat(pl["date"])
    same = conn.execute(
        "SELECT date, description FROM v_transactions WHERE account_id = ? AND amount_cents = ?"
        " AND substr(date, 1, 10) BETWEEN ? AND ? ORDER BY date DESC LIMIT 1",
        (account_id, _signed(pl), (day - timedelta(days=MAX_DAYS)).isoformat(),
         (day + timedelta(days=MAX_DAYS)).isoformat())).fetchone()
    if same is not None:
        return (out + f" Atenção: já existe um lançamento desse valor em {br_date(same['date'])}"
                f" ('{clean_description(same['description'], 40)}'). Se for o mesmo, cancele.")
    return (out + f" Se o banco trouxer o mesmo valor em até {MAX_DAYS} dias, não conta duas vezes."
            " O saldo continua sendo o que o banco informa.")


def _add_transaction(conn: sqlite3.Connection, pl: dict, proposal_id: int,
                     now_utc: datetime) -> str:
    """Grava como origem manual ('ofx'): a reconciliação marca como duplicata se o banco trouxer."""
    account_id, label = resolve_account(conn, pl["account"])
    digest = hashlib.sha1(f"{proposal_id}|{pl['date']}|{_signed(pl)}|{pl['description']}|"
                          f"{_iso(now_utc)}".encode()).hexdigest()[:16]
    tx = conn.execute(
        "INSERT INTO transactions (account_id,source,external_id,date,description,amount_cents,"
        "pluggy_category,status,imported_at) VALUES (?,'ofx',?,?,?,?,NULL,'POSTED',?)",
        (account_id, f"{account_id}:REC-{digest}", pl["date"], pl["description"], _signed(pl),
         _iso(now_utc))).lastrowid
    reconcile(conn, account_id)
    if conn.execute("SELECT duplicate_of FROM transactions WHERE id = ?", (tx,)).fetchone()[0]:
        return "Esse lançamento já tinha vindo pelo banco; registrei, mas não conta de novo."
    return (f"Salvo: {format_brl(pl['amount_cents'])} em {label} no dia {br_date(pl['date'])}"
            f" ('{pl['description']}').")


def _effective_label(line: bud.BudgetLine | None) -> str:
    if line is None:
        return "sem orçamento"
    tag = "ajuste manual" if line.source == "manual" else "automático"
    return f"{format_brl(line.amount_cents)} ({tag})"


def render_summary(conn: sqlite3.Connection, p: ValidProposal, today: date) -> str:
    """Texto exato do que será gravado, gerado pelo código."""
    pl = p.payload
    if p.kind == "add_transaction":
        return _transaction_summary(conn, pl)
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
    if p.kind == "set_goal":
        return _goal_summary(conn, pl, today)
    if p.kind == "remove_goal":
        goal = goals_mod.find(conn, pl["name"])
        saved = goals_mod.progress(conn, today)[goal.id].saved_cents
        return (f"Remover a meta '{goal.name}' (alvo {format_brl(goal.target_cents)}, hoje"
                f" {format_brl(saved)}). Não mexe em dinheiro nem em transações.")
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
    if kind in ("set_goal", "remove_goal"):
        return fold(payload["name"])
    if kind == "add_transaction":
        return (f"{fold(payload['account'])}:{payload['date']}:{payload['amount_cents']}:"
                f"{payload['direction']}")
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
    again = parse_proposal(conn, {"kind": row["kind"], **json.loads(row["payload_json"])},
                           now_utc.astimezone(_TZ).date())
    if isinstance(again, ProposalError):  # o banco mudou desde a proposta
        conn.execute("UPDATE proposals SET status='cancelled' WHERE id=?", (proposal_id,))
        return ApplyResult("invalid", f"Não deu para salvar: {again.reason}.")
    pl = again.payload
    if again.kind == "add_transaction":
        msg = _add_transaction(conn, pl, proposal_id, now_utc)
    elif again.kind == "set_budget":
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
    elif again.kind == "set_goal":
        ids = [resolve_account(conn, a)[0] for a in pl["accounts"]]
        goals_mod.upsert(conn, pl["name"], pl["target_cents"], pl["deadline"], pl["monthly_cents"],
                         pl["priority"], ids, now_utc)
        msg = f"Salvo: meta '{pl['name']}' de {format_brl(pl['target_cents'])}. Veja em /metas."
    elif again.kind == "remove_goal":
        goals_mod.remove(conn, goals_mod.find(conn, pl["name"]).id)
        msg = f"Salvo: meta '{pl['name']}' removida."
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
