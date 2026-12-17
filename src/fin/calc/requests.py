"""Pedidos de cálculo que a IA pode fazer (conjunto fechado) e a execução pelo código.

A IA nunca calcula nem inventa número de mercado: ela devolve `calc` (tipo + parâmetros), o código
valida, busca o cache de mercado, calcula e devolve o resultado com as premissas; a IA só escreve
a resposta em cima desse resultado, e o código anexa as premissas à mensagem.
"""
from __future__ import annotations

import sqlite3
import statistics
from dataclasses import dataclass
from datetime import date

from fin import queries
from fin.calc import compare as cmp
from fin.calc import emergency, goalproj, installments, whatif
from fin.calc.montecarlo import MAX_MONTHS
from fin.calc.scenarios import MissingMarketData
from fin.fmt import format_brl
from fin.market import alphavantage as av
from fin.market import store
from fin.normalize import fold
from fin.organizer import budget as bud
from fin.organizer import goals as G

_FIELDS = {
    "compare": {"amount_cents", "months", "cdb_pct", "lci_pct"},
    "retro": {"amount_cents", "months"},
    "what_if": {"mode", "amount_cents", "category", "from_product", "to_product", "pct_cdi",
                "years"},
    "emergency": {"target_months"},
    "goals": set(),
    "ativo": {"tickers"},
}
MAX_AMOUNT_CENTS = 100_000_000_000  # R$ 1 bilhão: teto de sanidade
MARKER = "Premissas"


@dataclass(frozen=True)
class CalcRequest:
    kind: str
    params: dict


@dataclass(frozen=True)
class CalcError:
    reason: str


@dataclass(frozen=True)
class CalcResult:
    body: str          # o que a IA lê (números calculados)
    premises: str      # o que o código anexa à resposta ("" se não há)
    chart: bytes | None = None   # PNG opcional ("e se"); a resposta já é completa sem ele
    card: str | None = None      # texto pronto para o usuário (HTML do Telegram), se a IA falhar
    caption: str | None = None   # legenda curta do gráfico


def _money(v: object) -> bool:
    return type(v) is int and 1 <= v <= MAX_AMOUNT_CENTS


def _pct(v: object) -> bool:
    return v is None or (type(v) in (int, float) and 1 <= v <= 300)


def parse_calc(raw: object) -> CalcRequest | CalcError | None:
    """None se a IA não pediu cálculo (null). Qualquer outra coisa inválida -> CalcError."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        return CalcError("pedido de cálculo inválido")
    kind = raw.get("kind")
    if not isinstance(kind, str) or kind not in _FIELDS:
        return CalcError("tipo de cálculo desconhecido")
    if set(raw) - {"kind"} != _FIELDS[kind]:
        return CalcError("campos inesperados ou faltando no pedido de cálculo")
    p = {k: v for k, v in raw.items() if k != "kind"}
    if kind == "compare":
        if p["amount_cents"] is not None and not _money(p["amount_cents"]):
            return CalcError("valor inválido")
        if type(p["months"]) is not int or not 1 <= p["months"] <= 120:
            return CalcError("prazo deve ser de 1 a 120 meses")
        if not _pct(p["cdb_pct"]) or not _pct(p["lci_pct"]):
            return CalcError("percentual do CDI inválido (1 a 300)")
    elif kind == "retro":
        if p["amount_cents"] is not None and not _money(p["amount_cents"]):
            return CalcError("valor inválido")
        if type(p["months"]) is not int or not 3 <= p["months"] <= 24:
            return CalcError("o retrospectivo cobre de 3 a 24 meses")
    elif kind == "what_if":
        err = _parse_what_if(p)
        if err:
            return CalcError(err)
    elif kind == "emergency":
        if p["target_months"] is not None and (type(p["target_months"]) is not int
                                               or not 1 <= p["target_months"] <= 36):
            return CalcError("alvo da reserva deve ser de 1 a 36 meses")
    elif kind == "ativo":
        t = p["tickers"]
        if (not isinstance(t, list) or not 1 <= len(t) <= av.MAX_TICKERS
                or any(av.normalize_ticker(x) is None for x in t)):
            return CalcError(f"informe de 1 a {av.MAX_TICKERS} tickers válidos (ex.: PETR4, BOVA11, IVV)")
        p = {"tickers": list(dict.fromkeys(av.normalize_ticker(x)[0] for x in t))}
    return CalcRequest(kind, p)


def _parse_what_if(p: dict) -> str | None:
    mode = p["mode"]
    if mode not in ("aporte", "corte", "mover"):
        return "modo do e se deve ser aporte, corte ou mover"
    if not _money(p["amount_cents"]):
        return "valor inválido"
    for key in ("from_product", "to_product"):
        if p[key] is not None and p[key] not in whatif.PRODUCTS:
            return f"produto inválido ({', '.join(whatif.PRODUCTS)})"
    if p["to_product"] is None:
        return "informe o produto de destino (poupanca, tesouro_selic, cdb ou lci)"
    if mode == "mover" and p["from_product"] is None:
        return "informe de onde o dinheiro sai (poupanca, tesouro_selic, cdb ou lci)"
    if mode == "corte" and (not isinstance(p["category"], str) or not p["category"].strip()):
        return "informe a categoria cortada"
    if not _pct(p["pct_cdi"]):
        return "percentual do CDI inválido (1 a 300)"
    years = p["years"]
    if years is not None and (not isinstance(years, list) or not 1 <= len(years) <= 4 or any(
            type(y) is not int or not 1 <= y <= MAX_MONTHS // 12 for y in years)):
        return "horizontes devem ser de 1 a 30 anos (até 4 valores)"
    return None


def split_premises(text: str) -> tuple[str, str]:
    """Separa o corpo do bloco de premissas (começa em 'Premissas')."""
    i = text.find(MARKER)
    return (text[:i].rstrip(), text[i:]) if i >= 0 else (text, "")


def _monthly_category_cost(conn: sqlite3.Connection, today: date,
                           category: str) -> tuple[str, int] | None:
    """(nome da categoria, mediana mensal do gasto nos 6 meses completos) ou None."""
    target = fold(category.strip())
    name = next((c for c in bud.known_categories(conn) if fold(c) == target), None)
    if name is None:
        return None
    vals = [sum(r["total_cents"] for r in queries.spending(conn, m) if fold(r["category"]) == target)
            for m in bud.previous_months(today, 6)]
    med = round(statistics.median(vals))
    return (name, med) if med > 0 else None


def run(conn: sqlite3.Connection, req: CalcRequest, today: date) -> CalcResult:
    """Executa o cálculo pedido. Faltou dado de mercado -> texto que diz o que fazer."""
    if req.kind == "ativo":  # não depende do cache diário: busca sob demanda na Alpha Vantage
        stats, errors = av.collect(req.params["tickers"], av.default_client(conn, "user"))
        body, premises = av.render(stats, errors)
        from fin.telegram import cards  # texto do usuário (a IA lê só o `body`)
        card = cards.ativos(stats, errors)
        return CalcResult(body, premises, card.chart, card.text, card.caption)
    try:
        snap = store.load_snapshot(conn, today)
        return _run(conn, snap, req, today)
    except MissingMarketData as err:
        return CalcResult(f"Não consegui calcular: {err}. Rode `fin mercado` no PC.", "")
    except ValueError as err:
        return CalcResult(f"Não consegui calcular: {err}.", "")


def _liquid(conn: sqlite3.Connection, today: date) -> int:
    return sum(G.available_balances(conn, today).values())


def _run(conn, snap, req: CalcRequest, today: date) -> CalcResult:
    p = req.params
    if req.kind == "compare":
        amount = p["amount_cents"] or _liquid(conn, today)
        if amount <= 0:
            return CalcResult("Não há saldo disponível para comparar; informe um valor.", "")
        c = cmp.compare(snap, amount, p["months"], cdb_pct=p["cdb_pct"], lci_pct=p["lci_pct"])
        return CalcResult(*split_premises(cmp.render(snap, c)))
    if req.kind == "retro":
        amount = p["amount_cents"] or _liquid(conn, today)
        r = cmp.retro(conn, amount, today, p["months"])
        if r is None:
            return CalcResult("O cache de mercado não cobre esse período; rode `fin mercado`.", "")
        return CalcResult(cmp.render_retro(r), "")
    if req.kind == "emergency":
        return CalcResult(*split_premises(emergency.render(emergency.compute(
            conn, today, p["target_months"] or emergency.DEFAULT_TARGET_MONTHS))))
    if req.kind == "goals":
        return CalcResult(*split_premises(goalproj.render_all(conn, snap, today)))
    return _run_what_if(conn, snap, p, today)


def _run_what_if(conn, snap, p: dict, today: date) -> CalcResult:
    mode, amount = p["mode"], p["amount_cents"]
    years = tuple(p["years"]) if p["years"] else whatif.DEFAULT_YEARS
    to_spec, to_label = whatif.product_spec(snap, p["to_product"], p["pct_cdi"])
    notes: list[str] = []
    if mode == "mover":
        from_spec, from_label = whatif.product_spec(snap, p["from_product"], p["pct_cdi"])
        a = whatif.Plan(from_label, amount, 0, from_spec)
        b = whatif.Plan(to_label, amount, 0, to_spec)
        title = f"eu mover {format_brl(amount)} de {from_label} para {to_label}"
    else:
        monthly = amount
        if mode == "corte":
            info = _monthly_category_cost(conn, today, p["category"])
            if info is None:
                return CalcResult(f"Não achei gasto mensal em '{p['category']}' nos últimos 6 meses.", "")
            name, usual = info
            if amount > usual:
                notes.append(f"Você gasta em média {format_brl(usual)}/mês em {name}; limitei o corte"
                             f" a esse valor (pediu {format_brl(amount)}).")
                monthly = usual
            title = f"eu cortar {format_brl(monthly)}/mês de {name} e investir em {to_label}"
        else:
            title = f"eu aportar {format_brl(monthly)}/mês em {to_label}"
        none_spec, _ = whatif.product_spec(snap, "poupanca")
        a = whatif.Plan("não investir esse valor", 0, 0, none_spec)
        b = whatif.Plan(to_label, 0, monthly, to_spec)
    cache: dict = {}
    rows = whatif.run(snap, a, b, years, cache)
    body, premises = split_premises(whatif.render(snap, title, a, b, rows, notes))
    try:
        png = whatif.chart(snap, a, b, years, "E SE " + title.upper()[:44], cache)
    except Exception:  # noqa: BLE001 - o gráfico é opcional: a resposta em texto já está completa
        png = None
    return CalcResult(body, premises, png)
