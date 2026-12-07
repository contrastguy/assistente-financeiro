"""Plano de aportes: montar, mostrar, guardar, aprovar, checklist e conferir pela Pluggy.

O bot nunca compra nada: "aprovado" libera o checklist, "feito" é o usuário avisando, e a coleta
da Pluggy confirma (ou avisa que não viu).
"""
from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from fin.calc import emergency
from fin.fmt import br_date, format_brl
from fin.invest import allocation as A
from fin.invest import portfolio as PF
from fin.invest import products
from fin.invest import profile as P
from fin.market import store
from fin.organizer import goals as G

MIN_CENTS, MAX_CENTS = 1_000, 1_000_000_000
EXPIRES = timedelta(days=7)       # preço e taxa mudam: plano velho não se aprova
WARN_AFTER = timedelta(days=7)    # tempo para a compra aparecer na coleta
STALE_DAYS = 7
DISCLAIMER = ("Sugestão automática para uso pessoal, não é recomendação de analista registrado na"
              " CVM. A decisão e a compra são suas.")


class PlanError(Exception):
    """Pedido que não dá para atender; a mensagem vai ao usuário."""


@dataclass(frozen=True)
class Reserve:
    target_cents: int
    have_cents: int
    gap_cents: int
    months: int


@dataclass(frozen=True)
class Situation:
    reserve: Reserve | None           # None: sem histórico para saber o custo de vida
    goals: list[tuple[str, int]]      # metas curtas: (nome, quanto por mês)
    held: dict[str, int]              # carteira de longo prazo por classe (sem a reserva)
    spare_cash_cents: int             # parado em conta além da reserva e das metas


@dataclass(frozen=True)
class Plan:
    amount_cents: int
    profile: P.Profile
    target: dict[str, int]
    situation: Situation
    lines: list[products.Line]
    notes: list[str]
    excluded: tuple[str, ...]
    data_dates: tuple[str | None, str | None]  # Tesouro, B3
    today: date

    @property
    def reserve(self) -> Reserve | None:
        return self.situation.reserve


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _bought(conn: sqlite3.Connection, statuses: tuple[str, ...],
            kind: str | None = None) -> dict[str, int]:
    """O que foi comprado pelos planos, por destino: 'done' = o usuário disse que fez e a Pluggy
    ainda não mostrou; 'verified' = já apareceu."""
    out: dict[str, int] = {}
    marks = ",".join("?" * len(statuses))
    for r in conn.execute("SELECT parts_json, match_json FROM invest_items"
                          f" WHERE status IN ({marks})", statuses):
        if kind and json.loads(r["match_json"])["kind"] != kind:
            continue
        for dest, cents in json.loads(r["parts_json"]).items():
            out[dest] = out.get(dest, 0) + cents
    return out


def situation(conn: sqlite3.Connection, today: date) -> Situation:
    progress = G.progress(conn, today)
    goals: list[tuple[str, int]] = []
    earmarked = 0
    invested = _bought(conn, ("done", "verified"))
    for g in G.list_goals(conn):
        saved = progress[g.id].saved_cents
        earmarked += saved
        if g.deadline is None:
            continue
        months = G.deadline_months(g.deadline, today)
        left = g.target_cents - saved - invested.get(f"meta:{g.name}", 0)
        if months <= A.SHORT_GOAL_MONTHS and left > 0:
            goals.append((g.name, math.ceil(left / max(months, 1))))
    held = PF.holdings(conn)
    pending = _bought(conn, ("done",))
    for dest, cents in pending.items():
        if dest in A.CLASSES:
            held[dest] = held.get(dest, 0) + cents
    e = emergency.compute(conn, today)
    if e is None:
        return Situation(None, goals, held, 0)
    target = e.target_months * e.cost_cents
    cash = max(e.liquid_cents - earmarked, 0)
    missing = max(target - cash, 0)  # o que a conta não cobre pode estar aplicado com liquidez
    rows = PF.assets(conn)
    selic = sum(x["balance_cents"] for x in rows if PF.is_selic(x))
    cdb = sum(x["balance_cents"] for x in rows
              if x["subtype"] == "CDB" and PF.classify(x) == "pos")
    # CDB só conta como reserva se foi comprado para isso por um plano
    liquid = selic + min(_bought(conn, ("verified",), "cdb").get("reserva", 0), cdb)
    covered = min(liquid, missing)
    if covered:  # o que cobre a reserva não conta como carteira de longo prazo
        held["pos"] -= covered
        if held["pos"] <= 0:
            del held["pos"]
    gap = max(missing - covered - pending.get("reserva", 0), 0)
    return Situation(Reserve(target, target - gap if missing else cash, gap, e.target_months),
                     goals, held, max(cash - target, 0))


def build(conn: sqlite3.Connection, amount_cents: int, today: date,
          exclude: Collection[str] = ()) -> Plan:
    profile = P.current(conn)
    if profile is None:
        raise PlanError("Antes preciso do seu perfil: mande /perfil (são 5 perguntas).")
    if not MIN_CENTS <= amount_cents <= MAX_CENTS:
        raise PlanError(f"Informe um valor entre {format_brl(MIN_CENTS)} e {format_brl(MAX_CENTS)}.")
    excluded = tuple(c for c in A.CLASSES if c in exclude and c != "pos")
    target = A.target(profile.level, profile.horizon, excluded)
    now = situation(conn, today)
    if now.reserve is None:  # sem saber o custo de vida, nada de risco
        target = A.target(profile.level, 0)
    amounts = A.split(amount_cents, now.held, target,
                      now.reserve.gap_cents if now.reserve else 0, now.goals)
    rows = store.tesouro_rows(conn)
    quotes = store.quotes(conn)
    lines, notes = products.build(amounts, rows, quotes, today, profile.horizon)
    if now.reserve is None:
        notes.append("Ainda não tenho 3 meses de gastos para medir sua reserva: por enquanto só"
                     " pós-fixado.")
    dates = (max((r.base_date for r in rows), default=None),
             max((q.date for q in quotes.values()), default=None))
    return Plan(amount_cents, profile, target, now, lines, notes, excluded, dates, today)


def target_line(target: dict[str, int]) -> str:
    return " · ".join(f"{A.LABELS[c]} {target[c]}%" for c in A.CLASSES if target[c])


def _destinations(parts: dict[str, int]) -> str:
    names = [A.LABELS.get(k, k.replace("meta:", "meta ")) for k in parts]
    return ", ".join(dict.fromkeys(names))


def render(plan: Plan) -> str:
    p = plan.profile
    lines = [f"💼 Plano para investir {format_brl(plan.amount_cents)} · perfil {p.level}"
             f" ({p.score}/15)", f"Alvo de longo prazo: {target_line(plan.target)}"]
    r = plan.reserve
    if r is not None:
        state = ("completa" if r.gap_cents == 0
                 else f"incompleta, faltam {format_brl(r.gap_cents)}: ela vem primeiro")
        lines.append(f"Reserva de {r.months} meses ({format_brl(r.target_cents)}): {state}.")
    if plan.situation.goals:
        lines.append("Metas curtas: " + "; ".join(
            f"{name} pede {format_brl(need)}/mês" for name, need in plan.situation.goals))
    if plan.excluded:
        lines.append("Sem, a seu pedido: " + ", ".join(A.LABELS[c] for c in plan.excluded))
    lines.append("")
    for i, item in enumerate(plan.lines, 1):
        lines.append(f"{i}. {item.product}: {format_brl(item.amount_cents)}"
                     f" [{_destinations(item.parts)}]\n   {item.detail}")
    if plan.notes:
        lines += ["", *(f"• {n}" for n in plan.notes)]
    tesouro_date, b3_date = plan.data_dates
    old = [d for d in (tesouro_date, b3_date)
           if d and (plan.today - date.fromisoformat(d)).days > STALE_DAYS]
    lines += ["", "Premissas: o aporte cobre o que está abaixo do alvo, sem vender nada; sobras de"
                  " frações e cotas vão para o CDB. Tesouro e CDB pagam IR; ETFs oscilam, podem dar"
                  " perda, não têm FGC e a corretora pode cobrar taxa.",
              f"Dados: Tesouro de {br_date(tesouro_date) if tesouro_date else '—'},"
              f" B3 de {br_date(b3_date) if b3_date else '—'}."
              + (" ⚠ Dados desatualizados: confira o preço antes." if old else "")]
    if plan.situation.spare_cash_cents:
        lines.append(f"Fora este plano, há {format_brl(plan.situation.spare_cash_cents)} em conta"
                     " além da reserva.")
    lines.append(DISCLAIMER)
    return "\n".join(lines)


def save(conn: sqlite3.Connection, plan: Plan, now_utc: datetime, origin: str = "manual") -> int:
    pid = conn.execute(
        "INSERT INTO invest_plans(created_at, amount_cents, excluded_json, origin, status)"
        " VALUES (?, ?, ?, ?, 'proposed')",
        (_iso(now_utc), plan.amount_cents, json.dumps(list(plan.excluded)), origin)).lastrowid
    conn.executemany(
        "INSERT INTO invest_items(plan_id, seq, product, institution, amount_cents, detail,"
        " parts_json, match_json, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending')",
        [(pid, i, l.product, l.institution, l.amount_cents, l.detail, json.dumps(l.parts),
          json.dumps(l.match)) for i, l in enumerate(plan.lines, 1)])
    return pid


def buttons(plan_id: int) -> list[list[tuple[str, str]]]:
    return [[("Aprovar plano ✅", f"pl:ok:{plan_id}")],
            [("Ajustar", f"pl:adj:{plan_id}"), ("Cancelar", f"pl:no:{plan_id}")]]


def get(conn: sqlite3.Connection, plan_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM invest_plans WHERE id = ?", (plan_id,)).fetchone()


def approve(conn: sqlite3.Connection, plan_id: int, now_utc: datetime) -> str | None:
    """None se aprovou agora; senão o motivo."""
    row = get(conn, plan_id)
    if row is None:
        return "Não achei esse plano."
    if row["status"] != "proposed":
        return ("Esse plano já estava aprovado." if row["status"] == "approved"
                else "Esse plano foi cancelado.")
    if now_utc - datetime.fromisoformat(row["created_at"]) > EXPIRES:
        return "Esse plano venceu (preços mudaram). Mande /investir de novo."
    conn.execute("UPDATE invest_plans SET status = 'approved', decided_at = ? WHERE id = ?",
                 (_iso(now_utc), plan_id))
    return None


def cancel(conn: sqlite3.Connection, plan_id: int, now_utc: datetime) -> str:
    done = conn.execute("UPDATE invest_plans SET status = 'cancelled', decided_at = ?"
                        " WHERE id = ? AND status = 'proposed'", (_iso(now_utc), plan_id))
    return "Plano cancelado." if done.rowcount else "Esse plano já tinha sido decidido."


def items(conn: sqlite3.Connection, plan_id: int) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM invest_items WHERE plan_id = ? ORDER BY seq",
                        (plan_id,)).fetchall()


_STEPS = {
    "treasury": "No app do {inst}, na área de investimentos, Tesouro Direto: comprar. Se esse"
                " vencimento não aparecer, use o mais próximo.",
    "cdb": "No app do {inst}, na área de investimentos, renda fixa: aplicar num CDB que atenda o"
           " critério.",
    "etf": "No app da corretora, área de ações/ETF: ordem de compra da quantidade de cotas acima;"
           " confira o preço antes de confirmar.",
}


def checklist(conn: sqlite3.Connection, plan_id: int) -> tuple[str, list[list[tuple[str, str]]]]:
    rows = items(conn, plan_id)
    lines = ["📝 Checklist do plano aprovado (quem compra é você)"]
    buttons_: list[list[tuple[str, str]]] = []
    by_inst: dict[str, list[sqlite3.Row]] = {}
    for r in rows:
        by_inst.setdefault(r["institution"], []).append(r)
    for inst, group in by_inst.items():
        lines += ["", f"▸ {inst}"]
        for r in group:
            kind = json.loads(r["match_json"])["kind"]
            mark = {"pending": "☐", "done": "☑", "verified": "✔"}[r["status"]]
            lines.append(f"{mark} {r['seq']}. {r['product']}: {format_brl(r['amount_cents'])}\n"
                         f"   {r['detail']}\n   {_STEPS[kind].format(inst=inst)}")
            if r["status"] == "pending":
                buttons_.append([(f"Feito {r['seq']} ✅", f"pl:done:{r['id']}")])
    lines += ["", "Toque em Feito depois de comprar; confiro na próxima coleta. Os nomes dos menus"
                  " podem variar."]
    return "\n".join(lines), buttons_


def mark_done(conn: sqlite3.Connection, item_id: int, now_utc: datetime) -> str:
    row = conn.execute("SELECT i.*, p.status AS plan_status FROM invest_items i JOIN invest_plans p"
                       " ON p.id = i.plan_id WHERE i.id = ?", (item_id,)).fetchone()
    if row is None:
        return "Não achei esse item."
    if row["plan_status"] != "approved":
        return "Primeiro aprove o plano."
    if row["status"] != "pending":
        return "Esse item já estava marcado."
    baseline = PF.matched_value(conn, json.loads(row["match_json"]))
    conn.execute("UPDATE invest_items SET status = 'done', done_at = ?, baseline_cents = ?"
                 " WHERE id = ?", (_iso(now_utc), baseline, item_id))
    return f"Anotado: {row['product']}. Confiro na próxima coleta."


def verify(conn: sqlite3.Connection, now_utc: datetime) -> list[str]:
    """Confere os itens "feitos" contra a carteira; devolve os avisos (cada um sai uma vez)."""
    messages: list[str] = []
    claimed: dict[str, int] = {}  # por produto: quanto do aumento já foi atribuído
    rows = conn.execute("SELECT * FROM invest_items WHERE status = 'done' ORDER BY done_at, id"
                        ).fetchall()
    for r in rows:
        key = r["match_json"]
        grown = PF.matched_value(conn, json.loads(key)) - r["baseline_cents"] - claimed.get(key, 0)
        if grown >= r["amount_cents"] * 0.9:  # preço e taxa fazem o valor variar um pouco
            claimed[key] = claimed.get(key, 0) + r["amount_cents"]
            conn.execute("UPDATE invest_items SET status = 'verified', verified_at = ? WHERE id = ?",
                         (_iso(now_utc), r["id"]))
            messages.append(f"✔ {r['product']} ({format_brl(r['amount_cents'])}) apareceu na sua"
                            " carteira.")
        elif r["warned_at"] is None and now_utc - datetime.fromisoformat(r["done_at"]) >= WARN_AFTER:
            conn.execute("UPDATE invest_items SET warned_at = ? WHERE id = ?",
                         (_iso(now_utc), r["id"]))
            messages.append(f"⚠ {r['product']} ({format_brl(r['amount_cents'])}), marcado como"
                            " feito, ainda não apareceu na coleta. Confira se a compra foi"
                            " concluída; se foi em outra corretora, conecte-a no Meu Pluggy.")
    return messages


def portfolio_text(conn: sqlite3.Connection, today: date) -> str:
    """`/carteira`: alvo do perfil e, se a Pluggy trouxe investimentos, o raio-X."""
    profile = P.current(conn)
    if profile is None:
        return "Antes preciso do seu perfil: mande /perfil (são 5 perguntas)."
    target = A.target(profile.level, profile.horizon)
    lines = [f"🎯 Carteira sugerida · perfil {profile.level} ({profile.score}/15)",
             f"Alvo de longo prazo: {target_line(target)}"]
    now = situation(conn, today)
    r = now.reserve
    if r is not None:
        lines.append(f"Antes dela, a reserva de {r.months} meses ({format_brl(r.target_cents)}): "
                     + ("completa." if not r.gap_cents else f"faltam {format_brl(r.gap_cents)}."))
    lines.append("")
    lines += PF.xray(conn, target) or ["Ainda não há investimentos na coleta da Pluggy; o raio-X e o"
                                       " rebalanceamento começam quando o primeiro aparecer."]
    if now.spare_cash_cents:
        lines += ["", f"Em conta além da reserva e das metas: {format_brl(now.spare_cash_cents)}."]
    lines += ["", "Para ver o que comprar: /investir 1000 (troque o valor).", DISCLAIMER]
    return "\n".join(lines)
