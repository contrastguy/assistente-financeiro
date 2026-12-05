"""Texto do fechamento (o "Relator"): só formata os números de `closing.compute` e, se houver, a
análise da IA já validada. Não calcula nada novo (exceto somas triviais de exibição)."""
from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

from fin.fmt import format_brl

_TZ = ZoneInfo("America/Sao_Paulo")
_RULE_NAMES = {"connection": "conexão", "bill_due": "fatura a vencer", "duplicate": "cobrança duplicada",
               "outlier": "gasto fora do padrão", "subscription": "assinatura nova",
               "fee": "tarifa", "refund": "crédito sem compra", "budget": "orçamento",
               "watch": "vigia seu"}
AI_UNAVAILABLE = "(Análise por IA indisponível agora; seguem só os números.)"


def _dm(iso: str) -> str:
    d = date.fromisoformat(iso[:10])
    return f"{d.day:02d}/{d.month:02d}"


def _signed(cents: int) -> str:
    return ("+" if cents > 0 else "") + format_brl(cents)


def _delta(now: int, before: int, pct: int | None, noun: str, prev_label: str) -> str:
    if before == 0 and now == 0:
        return f"{noun}: sem movimento em {prev_label}"
    diff = f"{_signed(now - before)} ({pct:+d}%)" if pct is not None else _signed(now - before)
    return f"{noun} vs {prev_label}: {diff}"


def _month_name(month: str) -> str:
    from fin.report.closing import month_label
    return month_label(month).split("/")[0]


def _last_sync(iso: str | None) -> str:
    if not iso:
        return "sem coleta registrada"
    dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    return dt.astimezone(_TZ).strftime("%d/%m às %H:%M")


def render(c: dict, analysis: dict | None, ai_status: str, for_ai: bool = False) -> str:
    """Texto do fechamento. `for_ai=True` omite a seção de análise (são os FATOS que a IA lê)."""
    f = c["flow"]
    prev = _month_name(f["prev_month"])
    head = f"📊 Fechamento de {c['label']}"
    if c["partial"]:
        head += f" (PARCIAL, até {_dm(c['through'])}: o mês ainda não acabou)"
    out = [head,
           f"Entradas {format_brl(f['income_cents'])} · Saídas {format_brl(f['spent_cents'])}"
           f" · Saldo do mês {format_brl(f['net_cents'])}"]
    if f["prev_spent_cents"] or f["prev_income_cents"]:
        out.append(_delta(f["spent_cents"], f["prev_spent_cents"], f["spent_delta_pct"], "Saídas", prev))
        inc_pct = (round((f["income_cents"] - f["prev_income_cents"]) * 100 / f["prev_income_cents"])
                   if f["prev_income_cents"] > 0 else None)
        out.append(_delta(f["income_cents"], f["prev_income_cents"], inc_pct, "Entradas", prev))
    else:
        out.append(f"Sem dados de {prev} para comparar.")

    if not for_ai:
        out.append("")
        out.append("🧠 Análise")
        if analysis:
            out.append(analysis["summary"])
            out += [f"• {t}" for t in analysis["highlights"]]
            if analysis["attention"]:
                out.append("Para ficar de olho: " + " ".join(analysis["attention"]))
            if analysis.get("unverified"):
                out.append("⚠️ Confira: " + ", ".join(analysis["unverified"]) + " não aparecem nos"
                           " números deste relatório; trate como estimativa do assistente.")
        else:
            out.append(AI_UNAVAILABLE if ai_status == "failed" else "(Sem análise por IA neste relatório.)")

    cats = c["categories"]
    if cats["top"]:
        out += ["", "🏷️ Gastos por categoria"]
        for i, t in enumerate(cats["top"], 1):
            if t["prev_cents"] == 0:
                var = "novo"
            else:
                var = f"{_signed(t['cents'] - t['prev_cents'])}" + (
                    f" ({t['delta_pct']:+d}%)" if t["delta_pct"] is not None else "")
            out.append(f"{i}. {t['category']}: {format_brl(t['cents'])} ({t['share_pct']}%) · {var}")
        if cats["others_count"]:
            out.append(f"Outras {cats['others_count']} categorias: {format_brl(cats['others_cents'])}")
        if cats["movers"]:
            out.append("Em alta: " + ", ".join(
                f"{m['category']} ({_signed(m['cents'] - m['prev_cents'])})" for m in cats["movers"]))

    b = c["budget"]
    out += ["", "💸 Orçamento"]
    if b is None:
        out.append("Ainda não há histórico suficiente (3 meses completos) para o orçamento automático.")
    else:
        pct = round(b["total_spent_cents"] * 100 / b["total_budget_cents"]) if b["total_budget_cents"] else 0
        out.append(f"Nas categorias com orçamento: {format_brl(b['total_spent_cents'])} de"
                   f" {format_brl(b['total_budget_cents'])} ({pct}%). Fora do orçamento:"
                   f" {format_brl(b['unbudgeted_cents'])}.")
        over = [r for r in b["lines"] if r["over"]]
        for r in over:
            tag = " (ajustado)" if r["source"] == "manual" else ""
            out.append(f"⚠️ {r['category']}: {r['pct']}% ({format_brl(r['spent_cents'])} de"
                       f" {format_brl(r['budget_cents'])}){tag}")
        if not b["over"]:
            out.append("Nenhuma categoria passou do limite.")
        out.append("Orçamento automático = mediana dos 6 meses anteriores ao mês"
                   + (f"; {b['manual_count']} ajuste(s) manual(is) são os de hoje." if b["manual_count"]
                      else "."))

    if c["goals"]:
        out += ["", f"🎯 Metas (posição em {_dm(c['generated_on'])})"]
        for g in c["goals"]:
            since = ""
            if g["delta_cents"] is not None:
                since = f" · {_signed(g['delta_cents'])} desde o último fechamento"
            out.append(f"- {g['name']}: {format_brl(g['saved_cents'])} de {format_brl(g['target_cents'])}"
                       f" ({g['pct']}%){since}")

    r = c["reserve"]
    if r:
        months = f"{r['covered_months']:.1f}".replace(".", ",")
        out += ["", f"🛟 Reserva (posição em {_dm(c['generated_on'])}): liquidez {format_brl(r['liquid_cents'])}"
                    f" cobre {months} meses do custo de vida ({format_brl(r['cost_cents'])}/mês)."
                    f" Referência de {r['target_months']} meses; não é recomendação."]

    cards = c["cards"]
    lines = []
    if cards["spent"]:
        lines.append("Gasto no mês: " + "; ".join(f"{s['account']} {format_brl(s['cents'])}"
                                                 for s in cards["spent"]))
    if cards["bills"]:
        lines.append("Faturas a vencer: " + "; ".join(
            f"{b['account']} {format_brl(b['total_cents'])} ({_dm(b['due_date'])})" for b in cards["bills"]))
    ins = cards["installments"]
    if ins["count"]:
        lines.append(f"Parcelas: {ins['count']} {'compra' if ins['count'] == 1 else 'compras'},"
                     f" {format_brl(ins['per_month_cents'])} por mês, faltam {format_brl(ins['remaining_cents'])}."
                     " Próximos meses: " + "; ".join(f"{m['month']} {format_brl(m['cents'])}"
                                                   for m in ins["next_months"]))
    if lines:
        out += ["", "💳 Cartões e parcelas", *lines]

    if c["top_expenses"]:
        out += ["", "🔎 Maiores despesas"]
        out += [f"- {_dm(t['date'])} {t['description']}: {format_brl(t['cents'])} ({t['category']},"
                f" {t['account']})" for t in c["top_expenses"][:5]]

    a = c["alerts"]
    if a["total"]:
        names = ", ".join(f"{_RULE_NAMES.get(k, k)} {n}" for k, n in sorted(a["by_rule"].items()))
        out += ["", f"🔔 Avisos do Vigia no mês: {a['total']} ({names})"]
        out += [f"- {t}" for t in a["featured"][:4]]

    q = c["quality"]
    notes = [f"Última coleta com sucesso: {_last_sync(q['last_sync'])}."]
    notes += [f"Conexão com problema: {p}." for p in q["problems"]]
    if q["uncategorized_cents"]:
        notes.append(f"{format_brl(q['uncategorized_cents'])} ficaram sem categoria.")
    if q["rules_stale"]:
        notes.append(f"As regras tributárias do Calculista foram conferidas em {q['rules_checked_at']}"
                     f" (há {q['rules_age_days']} dias): vale reconferir se mudaram.")
    out += ["", "ℹ️ " + " ".join(notes)]
    return "\n".join(out)
