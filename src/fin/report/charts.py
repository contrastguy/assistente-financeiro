"""Os 3 gráficos do fechamento (PNG locais, sem dependências), montados a partir do dict de
`closing.compute`. Devolve [(legenda, png)]; gráfico sem dado é omitido."""
from __future__ import annotations

from fin import charts
from fin.fmt import format_brl


def build(c: dict) -> list[tuple[str, bytes]]:
    out: list[tuple[str, bytes]] = []
    f = c["flow"]
    series = [(s["month"], s["income_cents"], s["spent_cents"]) for s in f["series"]]
    if any(i or o for _, i, o in series):
        out.append((f"Entradas × saídas, 6 meses até {c['label']}",
                    charts.flow_chart(series, title=f"FLUXO ATE {c['label'].upper()}",
                                      subtitle=f"ENTRADAS {format_brl(f['income_cents'])}"
                                               f"  SAIDAS {format_brl(f['spent_cents'])}")))
    cats = c["categories"]["top"]
    if cats:
        budget = {r["category"]: r for r in (c["budget"] or {}).get("lines", [])}
        rows = [(t["category"], t["cents"],
                 budget[t["category"]]["budget_cents"] if t["category"] in budget else None,
                 bool(t["category"] in budget and budget[t["category"]]["over"])) for t in cats]
        out.append((f"Gastos por categoria × orçamento, {c['label']} (traço = orçamento, vermelho = acima do limite)",
                    charts.budget_chart(rows, title=f"GASTOS POR CATEGORIA {c['label'].upper()}")))
    if c["goals"]:
        out.append((f"Metas (posição em {c['generated_on'][8:10]}/{c['generated_on'][5:7]})",
                    charts.progress_chart([
                        (g["name"], g["pct"],
                         f"{format_brl(g['saved_cents'])} DE {format_brl(g['target_cents'])}")
                        for g in c["goals"]])))
    return out
