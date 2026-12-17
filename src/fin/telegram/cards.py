"""Montagem das respostas dos comandos do Telegram: dados -> `Card` (texto curto, detalhes, gráfico).

Toda resposta segue a mesma receita (ver `view`): uma frase de conclusão, poucos blocos com números
alinhados e o resto atrás do botão "Ver detalhes". Aqui só se escolhe o que mostrar; tags, escape e
limite de tamanho ficam em `view`.
"""
from __future__ import annotations

import calendar as _cal
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime

from fin import charts, queries
from fin.calc import installments
from fin.fmt import br_date, format_brl, pct
from fin.market import report as market_report
from fin.market.alphavantage import AssetStats
from fin.normalize import local_date
from fin.organizer.budget import budget_status
from fin.telegram import view
from fin.telegram.view import Html, bold, esc, italic
from fin.vigia.rules import item_accounts_label

TOP = 6  # linhas por tabela na mensagem principal; o resto fica nos detalhes
MAX_CAPTION = 200


@dataclass(frozen=True)
class Card:
    text: Html
    details: Html | None = None
    chart: bytes | None = None
    caption: str | None = None
    buttons: list[list[tuple[str, str]]] | None = None


def _n(cents: int | None) -> str:
    """Valor sem o 'R$ ' (as tabelas dizem a moeda no título; economiza largura no celular)."""
    return format_brl(cents).replace("R$ ", "")


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def text_card(text: str) -> Card:
    """Mensagem curta de uma linha (aviso, erro, vazio): sem tabela, só o texto escapado."""
    return Card(Html(esc(text)))


# ---------------------------------------------------------------- saldo / faturas

def saldo(conn: sqlite3.Connection) -> Card:
    rows = queries.balances(conn)
    if not rows:
        return text_card("Nenhuma conta.")
    labels = queries.account_labels(conn)
    weights = queries.account_weights(conn)
    banks, cards = [], []
    shared = False
    for r in rows:
        w = weights.get(r["id"])
        name = view.short_name(labels.get(r["id"], r["name"]))
        if w is not None and w < 100:
            name += "*"
            shared = True
        (cards if r["type"] == "CREDIT" else banks).append((r, name, w))

    def mine(r, w):  # a parte do usuário (conta compartilhada conta só a fração dele)
        return r["balance_cents"] * (100 if w is None else w) // 100

    total = sum(mine(r, w) for r, _, w in banks)
    owed = sum(abs(mine(r, w)) for r, _, w in cards)  # a fatura é dívida, venha o sinal como vier
    head = f"Você tem {format_brl(total)} em contas"
    if cards:
        head += f" e {format_brl(owed)} em faturas de cartão"
    blocks = []
    if banks:
        blocks.append(view.block("Contas", view.table((n, _n(r["balance_cents"]))
                                                      for r, n, _ in banks)))
    if cards:
        blocks.append(view.block("Cartões (fatura atual)", view.table(
            (n, _n(abs(r["balance_cents"]))) for r, n, _ in cards)))
        lim = [(n, r) for r, n, _ in cards
               if r["available_limit_cents"] is not None and r["credit_limit_cents"]]
        if lim:
            blocks.append(view.block("Limite livre", view.table(
                (n, _n(r["available_limit_cents"]),
                 f"{r['available_limit_cents'] * 100 // r['credit_limit_cents']}%")
                for n, r in lim)))
    note = "* compartilhada ou fora da sua conta: só a sua parte entra no total." if shared else None
    return Card(view.card(head + ".", *blocks, note=note))


def faturas(conn: sqlite3.Connection, today: date) -> Card:
    rows = queries.upcoming_bills(conn, today)
    if not rows:
        return text_card("Nenhuma fatura a vencer.")
    first = rows[0]
    days = (date.fromisoformat(first["due_date"][:10]) - today).days
    when = "hoje" if days == 0 else f"em {_plural(days, 'dia', 'dias')}"
    total = sum(r["total_cents"] or 0 for r in rows)
    if len(rows) == 1:
        head = (f"Fatura {view.short_name(first['account_name'])}: {format_brl(first['total_cents'])},"
                f" vence {when}.")
    else:
        head = (f"{len(rows)} faturas somam {format_brl(total)}; a primeira vence {when}"
                f" ({br_date(first['due_date'])[:5]}).")
    body = view.table((view.short_name(r["account_name"]), br_date(r["due_date"])[:5],
                       _n(r["total_cents"])) for r in rows[:TOP])
    more = f"\n+ {_plural(len(rows) - TOP, 'fatura', 'faturas')} nos detalhes" if len(rows) > TOP else ""
    with_min = [r for r in rows if r["minimum_cents"] is not None]
    details = view.card("Pagamento mínimo (R$)", view.table(
        (view.short_name(r["account_name"]), br_date(r["due_date"])[:5], _n(r["minimum_cents"]))
        for r in with_min)) if with_min else None
    return Card(view.card(head, view.block("Vencimentos (R$)", body) + more), details)


# ---------------------------------------------------------------- gastos / orçamento

def gastos(conn: sqlite3.Connection, month: str) -> Card:
    rows = queries.spending(conn, month)
    label = f"{month[5:]}/{month[:4]}"
    total = sum(r["total_cents"] for r in rows)
    if not rows:
        return text_card(f"Sem gastos em {label}.")
    top = rows[0]
    share = top["total_cents"] * 100 // total if total else 0
    head = (f"Você gastou {format_brl(total)} em {label}; a maior parte foi "
            f"{top['category']} ({share}%).")
    table = view.table((r["category"], _n(r["total_cents"]),
                        f"{r['total_cents'] * 100 // total}%") for r in rows[:TOP])
    rest = rows[TOP:]
    more = ""
    if rest:
        more = (f"\n+ {_plural(len(rest), 'categoria', 'categorias')}: "
                f"{format_brl(sum(r['total_cents'] for r in rest))}")
    details = None
    if rest:
        details = view.card(f"Todas as categorias de {label}", view.table(
            (r["category"], _n(r["total_cents"]), f"{r['total_cents'] * 100 // total}%")
            for r in rows))
    biggest = rows[0]["total_cents"]
    chart = charts.progress_chart([(r["category"], r["total_cents"] * 100 // biggest,
                                    format_brl(r["total_cents"])) for r in rows[:TOP]])
    return Card(view.card(head, view.block("Por categoria (R$)", table + more)), details, chart,
                f"Maiores gastos de {label}")


def orcamento(conn: sqlite3.Connection, month: str, today: date) -> Card:
    ref = date(int(month[:4]), int(month[5:]), 1)
    st = budget_status(conn, month, ref)
    if not st.lines:
        return text_card("Ainda não tenho histórico suficiente para sugerir orçamento.")
    label = f"{month[5:]}/{month[:4]}"
    over = [r for r in st.lines if r["pct"] >= 100]
    ok = [r for r in st.lines if r["pct"] < 100]
    when = ""
    if month == today.strftime("%Y-%m"):
        days = _cal.monthrange(today.year, today.month)[1]
        when = f" (dia {today.day} de {days})"
    head = (f"{_plural(len(over), 'categoria estourou', 'categorias estouraram')} o orçamento de "
            f"{label}{when}." if over else f"Tudo dentro do orçamento de {label}{when}.")

    def line(r):
        tag = "*" if r["source"] == "manual" else ""
        return (r["category"] + tag, _n(r["spent_cents"]), _n(r["budget_cents"]), f"{r['pct']}%")

    blocks = []
    if over:
        blocks.append(view.block("Estouraram (gasto · orçamento, R$ · %)",
                                 view.table(map(line, over[:TOP]))
                                 + (f"\n+ {len(over) - TOP} nos detalhes" if len(over) > TOP else "")))
    near = [r for r in ok if r["pct"] >= 75]
    if near:
        blocks.append(view.block("Perto do limite", view.table(
            (r["category"], f"{r['pct']}%") for r in near[:TOP])))
    rest = len(ok) - len(near)
    tail = f"Dentro do orçamento: {_plural(len(ok), 'categoria', 'categorias')}."
    tail += f" Sem orçamento: {format_brl(st.unbudgeted_cents)}."
    blocks.append(esc(tail))
    full = view.card(f"Orçamento de {label}", view.table(map(line, st.lines)),
                     note="* ajustado por você. Valores em R$.")
    chart_rows = [(r["category"], r["spent_cents"], r["budget_cents"], r["pct"] >= 100)
                  for r in st.lines[:8]]
    chart = charts.budget_chart(chart_rows, title=f"ORCAMENTO {label}")
    return Card(view.card(head, *blocks), full, chart,
                f"Gasto contra o orçamento, {label}")


# ---------------------------------------------------------------- parcelas

def parcelas(items: list[installments.Installment], today: date) -> Card:
    if not items:
        return text_card("Nenhuma compra parcelada em andamento.")
    per_month = sum(i.amount_cents for i in items)
    total = sum(i.remaining_cents for i in items)
    head = (f"{_plural(len(items), 'compra parcelada', 'compras parceladas')}: {format_brl(per_month)}"
            f" por mês, faltam {format_brl(total)} no total.")
    top = view.table((i.description, f"{i.number}/{i.total}", _n(i.amount_cents))
                     for i in items[:TOP])
    more = f"\n+ {len(items) - TOP} nos detalhes" if len(items) > TOP else ""
    cal = installments.calendar(items, today)
    months = view.table((m, _n(v)) for m, v in cal)
    full_rows = []
    for i in items:
        end = installments.add_months(date.fromisoformat(i.last_date), i.remaining)
        full_rows.append((i.description, f"até {end[1]:02d}/{end[0] % 100:02d}", _n(i.remaining_cents)))
    details = view.card("Quanto falta em cada compra (R$)", view.table(full_rows),
                        note="Estimativa pela última parcela vista de cada compra.")
    chart = charts.column_chart([(m[:5], v) for m, v in cal], title="PARCELAS POR MES")
    return Card(view.card(head, view.block("Em andamento (parcela · valor, R$)", top + more),
                          view.block("Próximos meses (R$)", months),
                          note="Estimativa: mesmo valor nas próximas parcelas."),
                details, chart, "Parcelas previstas nos próximos meses")


# ---------------------------------------------------------------- status

def status(conn: sqlite3.Connection) -> Card:
    active = {i for (i,) in conn.execute("SELECT id FROM items WHERE active = 1")}
    rows = [r for r in queries.status(conn) if r["item_id"] in active]
    if not rows:
        return text_card("Nenhuma conexão ativa.")
    bad = [r for r in rows if r["health_level"] != "OK"]
    head = ("Todas as conexões estão OK." if not bad else
            f"{_plural(len(bad), 'conexão precisa', 'conexões precisam')} de atenção.")
    lines = []
    for r in rows:
        mark = "✅" if r["health_level"] == "OK" else ("⚠️" if r["health_level"] == "AVISO" else "❌")
        consent = br_date(local_date(r["consent_expires_at"])) if r["consent_expires_at"] else "-"
        line = f"{mark} {bold(item_accounts_label(conn, r['item_id']))}\n   {esc('consentimento até ' + consent)}"
        if r["health_level"] != "OK":
            line += f"\n   {esc(r['health_message'])}"
        lines.append(line)
    from fin.ops.backup import describe
    backup = describe(conn)
    tail = "💾 " + esc(backup[0]) + "".join("\n⚠️ " + esc(b) for b in backup[1:])
    return Card(Html(bold(head) + "\n\n" + "\n\n".join(lines) + "\n\n" + tail))


# ---------------------------------------------------------------- ajuda

AJUDA = Html("\n\n".join([
    bold("Posso responder por comando ou conversa. Os principais:"),
    bold("Dia a dia") + "\n/saldo – saldo de cada conta\n/gastos [AAAA-MM] – gastos por categoria\n"
    "/faturas – faturas de cartão a vencer\n/orcamento [AAAA-MM] – gasto contra o orçamento\n"
    "/parcelas – compras parceladas em andamento\n/status – saúde das conexões",
    bold("Planejar") + "\n/metas – metas, aporte e data provável\n"
    "/fechamento [AAAA-MM] – fechamento do mês com gráficos\n"
    "/vigias – avisos de limite criados na conversa\n"
    "/cartoes – cartões de cada conta (marcar adicional como não seu)",
    bold("Mercado e investir") + "\n/mercado – CDI, Selic, IPCA, Focus e Tesouro\n"
    "/perfil – perfil de investidor (5 perguntas)\n/carteira – carteira sugerida e raio-X\n"
    "/investir 1000 – plano de onde aplicar; você aprova e compra",
    esc("Também vale mandar um áudio com a pergunta, ou um arquivo (PDF, foto, OFX, CSV, XLSX,"
        " TXT); a legenda vira a pergunta. Para ver uma lista de novo: /ajuda."),
]))


# ---------------------------------------------------------------- mercado / metas / cartões / vigias

def mercado(snap, now_utc: datetime) -> Card:
    if not market_report.market_lines(snap):
        return text_card("Sem dados de mercado no cache. Rode `fin mercado`.")
    month = market_report._month
    bits = [f"{n} {pct(p.value)} a.a." for n, p in (("CDI", snap.cdi_aa), ("Selic", snap.selic)) if p]
    head = " e ".join(bits) if bits else "Dados de mercado."
    rates, src = [], []
    if snap.cdi_aa:
        rates.append(("CDI", f"{pct(snap.cdi_aa.value)} a.a."))
        src.append(f"CDI {br_date(snap.cdi_aa.date)[:5]}")
    if snap.selic:
        rates.append(("Selic meta", f"{pct(snap.selic.value)} a.a."))
        src.append(f"Selic {br_date(snap.selic.date)[:5]}")
    if snap.ipca_last:
        rates.append((f"IPCA {month(snap.ipca_last.date)}", pct(snap.ipca_last.value)))
    if snap.ipca_12m is not None:
        rates.append(("IPCA 12 meses", pct(snap.ipca_12m)))
    if snap.tr_month:
        rates.append(("TR do mês", pct(snap.tr_month.value, 4)))
    note = "Fonte: BCB/SGS (" + ", ".join(src) + ")." if src else None
    stale = market_report.stale_note(snap, now_utc)
    text = view.card(head, view.block("Taxas de hoje", view.table(rates)), note=note)
    if stale:
        text = Html(f"{text}\n\n{esc(stale)}")
    blocks = []
    years = sorted(set(snap.focus_selic) | set(snap.focus_ipca))
    if years and snap.focus_date:
        blocks.append(view.block(f"Projeção Focus (pesquisa de {br_date(snap.focus_date)[:5]})",
                                 view.table([("Ano", "Selic", "IPCA")] + [
                                     (str(y), pct(snap.focus_selic[y][0]) if y in snap.focus_selic else "-",
                                      pct(snap.focus_ipca[y][0]) if y in snap.focus_ipca else "-")
                                     for y in years])))
    kinds: dict[str, list[tuple[str, str]]] = {}
    for r in snap.tesouro:
        if r.kind in market_report.USED_KINDS and r.buy_rate is not None:
            kinds.setdefault(r.kind, []).append((r.maturity[:4], pct(r.buy_rate)))
    for kind, rows in sorted(kinds.items()):
        blocks.append(view.block(f"{kind} (taxa de compra a.a.)", view.table(rows[:8])))
    details = view.card("Projeções e Tesouro", *blocks,
                        note=f"Fontes: BCB/Olinda (Focus) e Tesouro Transparente "
                             f"({br_date(snap.tesouro_date)[:5] if snap.tesouro_date else '-'})."
                        ) if blocks else None
    return Card(text, details)


def _weight_label(weight: int | None) -> str:
    if weight is None or weight >= 100:
        return ""
    return " (não é meu)" if weight == 0 else f" ({weight}% meu)"


def cartoes(conn: sqlite3.Connection, today: date) -> Card:
    tails = queries.cards(conn, today)
    untagged = queries.cards_untagged_cents(conn, today)
    if not tails:
        return text_card("Ainda não identifiquei o final dos cartões (a Pluggy informa a cada"
                         " sincronização; aparece nas próximas coletas).")
    labels = queries.account_labels(conn)
    by_account: dict[int, list] = {}
    for c in tails:
        by_account.setdefault(c["account_id"], []).append(c)
    total = sum(c["month_cents"] for c in tails)
    head = (f"{_plural(len(tails), 'cartão', 'cartões')} em {_plural(len(by_account), 'conta', 'contas')};"
            f" gasto do mês {format_brl(total)}.")
    blocks, shops = [], []
    for acc, rows in by_account.items():
        name = view.short_name(labels.get(acc, "?"))
        blocks.append(view.block(name + " (final · gasto do mês, R$)", view.table(
            (f"{c['alias']} · {c['tail']}{_weight_label(c['weight_pct'])}",
             _n(c["month_cents"])) for c in rows)))
        shops.append(view.block(name, "\n".join(
            f"• {esc(c['alias'])}: {esc(', '.join(c['merchants'][:3]) or 'sem compras recentes')}"
            for c in rows)))
    if untagged:
        blocks.append(esc(f"Ainda sem final identificado neste mês: {format_brl(untagged)}."))
    note = ("Para marcar um adicional como não seu, diga na conversa, por exemplo: \"o cartão final "
            "1234 não é meu\".")
    return Card(view.card(head, *blocks, note=note),
                view.card("Onde cada cartão comprou", *shops))


def plain_card(text: str, split_at: str | None = None) -> Card:
    """Texto de comando já pronto (metas, cartões, vigias): mesmo visual, sem mexer no conteúdo.

    Com `split_at`, tudo a partir dessa linha (premissas e fontes) vai para "Ver detalhes"."""
    details = None
    if split_at and split_at in text:
        text, rest = text.split(split_at, 1)
        details = view.plain((split_at + rest).strip())
    return Card(view.plain(text.strip()), details)


# ---------------------------------------------------------------- ativos (bolsa)

def _price(v: float, currency: str) -> str:
    sym = "R$" if currency == "BRL" else "US$"
    return f"{sym} {v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _p(v: float) -> str:
    return f"{v:+.1f}%".replace(".", ",")


def _ref_period(s: AssetStats) -> tuple[str, float] | None:
    for k in ("12 meses", "3 meses", "1 mês"):
        if k in s.returns:
            return k, s.returns[k]
    return None


def ativos(stats: list[AssetStats], errors: list[str]) -> Card:
    if not stats:
        return Card(Html("\n".join(esc(e) for e in errors) or esc("Sem dados do ativo.")))
    parts = []
    for s in stats:
        day = f" ({_p(s.change_1d)} no dia)" if s.change_1d is not None else ""
        block = [f"{bold(s.ticker)}  {esc(_price(s.last_close, s.currency))}{esc(day)}"]
        if s.returns:
            block.append(view.table((k, _p(v)) for k, v in s.returns.items()))
        risk = []
        if s.max_drawdown_1y is not None:
            risk.append(f"maior queda em 12 meses {_p(s.max_drawdown_1y)}")
        if s.vol_1y is not None:
            risk.append(f"oscilação {s.vol_1y:.0f}% ao ano".replace(".", ","))
        if risk:
            block.append(esc("Risco: " + ", ".join(risk) + "."))
        if s.sma_50 is not None and s.sma_50:
            diff = (s.last_close / s.sma_50 - 1) * 100
            block.append(esc(f"Preço {abs(diff):.1f}% {'acima' if diff >= 0 else 'abaixo'} da média"
                             " de 50 pregões.".replace(".", ",", 1)))
        if s.weeks < 52:
            block.append(italic(f"Histórico curto: {s.weeks} semanas."))
        parts.append("\n".join(block))
    first = stats[0]
    if len(stats) == 1:
        ref = _ref_period(first)
        head = (f"{first.ticker} fechou a {_price(first.last_close, first.currency)}"
                + (f", {_p(ref[1])} em {ref[0]}." if ref else "."))
    else:
        refs = [(s.ticker, _ref_period(s)) for s in stats]
        best = max((r for r in refs if r[1]), key=lambda r: r[1][1], default=None)
        head = (f"Comparação de {', '.join(s.ticker for s in stats)}"
                + (f": {best[0]} rendeu mais ({_p(best[1][1])} em {best[1][0]})." if best else "."))
    dates = ", ".join(br_date(d)[:5] for d in sorted({s.last_date for s in stats}))
    note = (f"Fonte: Alpha Vantage, fechamento de {dates}. Só variação de preço, sem dividendos."
            " Informação, não recomendação.")
    tail = [esc(e) for e in errors]
    details_rows = []
    for s in stats:
        if s.high_52w is not None and s.low_52w is not None:
            details_rows.append((s.ticker, _price(s.low_52w, s.currency),
                                 _price(s.high_52w, s.currency)))
    details = view.card("Faixa de 52 semanas (mínima · máxima)", view.table(details_rows)) \
        if details_rows else None
    chart = charts_returns(stats)
    return Card(view.card(head, *parts, *tail, note=note), details, chart,
                "Variação de preço por período")


def charts_returns(stats: list[AssetStats]) -> bytes | None:
    periods = [p for p in ("1 mês", "3 meses", "12 meses", "3 anos", "5 anos")
               if any(p in s.returns for s in stats)]
    if not periods:
        return None
    return charts.returns_chart(periods, [(s.ticker, [s.returns.get(p) for p in periods])
                                          for s in stats[:3]], title="VARIACAO DO PRECO")
