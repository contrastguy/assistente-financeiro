"""Consultas somente leitura usadas pela CLI.

Conexoes devem vir de fin.db.connect (registra `fold`, usada pela view v_transactions).
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from fin.fmt import format_brl
from fin.normalize import LOCAL_TZ, fold
from fin.sync_accounts import describe_capture

# Nomes legiveis; spending compara via fold (sem maiusculas/acentos) com a categoria efetiva.
# Pluggy (https://docs.pluggy.ai/docs/transaction-categories ; GET /categories):
#   "Credit card payment" (pagamento de fatura), "Same person transfer" (+ " - Cash/PIX/TED"),
#   e investimentos: "Investments", "Automatic investment", "Fixed income", "Mutual funds",
#   "Variable income", "Margin", "Pension". A doc nao tem categorias "application/redemption".
# Mais os nomes que o usuario usa em regras proprias.
EXCLUDED_FROM_SPENDING: frozenset[str] = frozenset({
    "Credit card payment",
    "Same person transfer",
    "Same person transfer - Cash",
    "Same person transfer - PIX",
    "Same person transfer - TED",
    "Investments",
    "Automatic investment",
    "Fixed income",
    "Mutual funds",
    "Variable income",
    "Margin",
    "Pension",
    "Transferência própria",
    "Pagamento de fatura",
})

# Contas visiveis (R30): manuais, ou da Pluggy com item ativo.
_VISIBLE = (
    "(a.account_key LIKE 'manual:%' OR "
    "(a.pluggy_account_id IS NOT NULL AND EXISTS "
    "(SELECT 1 FROM items i WHERE i.id = a.item_id AND i.active = 1)))"
)


# Conta marcada como "não meu" (peso 0): fora de faturas, gastos e avisos.
_NOT_EXCLUDED = ("NOT EXISTS (SELECT 1 FROM account_weights w"
                 " WHERE w.account_id = a.id AND w.weight_pct = 0)")

_SUBTYPE_PT = {"CHECKING_ACCOUNT": "conta corrente", "SAVINGS_ACCOUNT": "poupança",
               "CREDIT_CARD": "cartão"}


def account_labels(conn: sqlite3.Connection) -> dict[int, str]:
    """Nome de cada conta visível; se o nome repete (ex.: corrente e poupança do mesmo banco),
    acrescenta o tipo, e o id só se ainda houver empate. Nunca usa número/final de conta."""
    rows = conn.execute(f"SELECT a.id, a.name, a.subtype FROM accounts a WHERE {_VISIBLE}"
                        " ORDER BY a.id").fetchall()
    count: dict[str, int] = {}
    for r in rows:
        count[fold(r["name"])] = count.get(fold(r["name"]), 0) + 1
    labels = {r["id"]: (r["name"] if count[fold(r["name"])] == 1 else
                        f"{r['name']} ({_SUBTYPE_PT.get(r['subtype'], r['subtype'].lower())})")
              for r in rows}
    seen: dict[str, int] = {}
    for label in labels.values():
        seen[fold(label)] = seen.get(fold(label), 0) + 1
    return {i: (label if seen[fold(label)] == 1 else f"{label} #{i}") for i, label in labels.items()}


def account_weights(conn: sqlite3.Connection) -> dict[int, int]:
    return {r[0]: r[1] for r in conn.execute("SELECT account_id, weight_pct FROM account_weights")}


def weight_tag(weight: int | None) -> str:
    """Marca para texto: vazio quando a conta é 100% do usuário."""
    if weight is None or weight >= 100:
        return ""
    return " [não é meu: fora dos gastos]" if weight == 0 else f" [compartilhado: {weight}% é meu]"


def card_weights(conn: sqlite3.Connection) -> dict[tuple[int, str], int]:
    return {(r[0], r[1]): r[2] for r in conn.execute(
        "SELECT account_id, card_tail, weight_pct FROM card_weights")}


def _rows(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> list[dict]:
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def balances(conn: sqlite3.Connection) -> list[dict]:
    return _rows(conn, f"""
        SELECT a.id, a.name, a.type, a.subtype, a.balance_cents,
               a.available_limit_cents, a.credit_limit_cents
          FROM accounts a WHERE {_VISIBLE} ORDER BY a.type, a.name, a.id""")


# --- saldo numa data (E9.0, para o IR) -----------------------------------------------------

# Nenhum número daqui é "o saldo oficial do banco no fim do dia": a foto da Pluggy é lida numa
# hora do dia (captura parcial), o OFX traz a hora que o banco escreveu (ou nenhuma) e o resto é
# estimativa ou foto antiga. Cada valor sai com a hora da captura, a distância em dias e avisos.
STALE_DAYS = 7  # padrão de `fin saldo-em --max-dias`: foto mais distante que isso não vira valor


@dataclass(frozen=True)
class BalanceOn:
    cents: int | None        # None = sem valor confiável (ver range_cents e warnings)
    source: str              # 'foto' (do próprio dia) | 'conferido' | 'reconstruido' | 'anterior'
    as_of: str               # data da foto usada (AAAA-MM-DD)
    origin: str              # de onde veio a foto: 'pluggy' | 'ofx'
    captured_at: str         # como gravado: UTC ISO; só a data (AAAA-MM-DD) = hora desconhecida
    stale_days: int          # dias entre a data pedida e a da foto usada
    range_cents: tuple[int, int] | None = None  # (mín, máx) quando só dá para dar uma faixa
    warnings: tuple[str, ...] = ()
    snapshot_cents: int | None = None  # 'foto'/'conferido': o valor lido na captura, como veio
    # 'conferido': a faixa do dia foi estreitada pela foto desta data (AAAA-MM-DD) menos as
    # transações importadas entre as duas; só vale se essas transações estiverem completas
    checked_with: str | None = None
    diverges: bool = False   # a faixa do dia e a da foto seguinte não se cruzam (sem valor único)
    # 'conferido' que estreitou até um ponto: `cents` None e `range_cents` (x, x); o x é derivado
    # (foto seguinte menos transações), não lido
    point_is_derived: bool = False


# Só conta corrente e poupança: nelas o saldo anda junto com as transações. Cartão não.
_RECONSTRUCTABLE = ("CHECKING_ACCOUNT", "SAVINGS_ACCOUNT")


def _br(iso_day: str) -> str:
    return f"{iso_day[8:10]}/{iso_day[5:7]}/{iso_day[:4]}"


def captured_local(captured_at: str | None) -> str | None:
    """Hora local (AAAA-MM-DDTHH:MM, America/Sao_Paulo) da captura; None se a hora não é conhecida."""
    if not captured_at or len(captured_at) == 10:
        return None
    dt = datetime.fromisoformat(captured_at.replace("Z", "+00:00"))
    if dt.tzinfo is not None:
        dt = dt.astimezone(LOCAL_TZ)
    return dt.strftime("%Y-%m-%dT%H:%M")


def _capture_note(origin: str, as_of: str, captured_at: str) -> str:
    when = captured_local(captured_at)
    hour = f"às {when[11:]} de {_br(when[:10])}" if when else f"em {_br(as_of)}, hora não informada"
    if origin == "ofx":
        return f"saldo do extrato OFX {hour}" + (
            "" if when else " (pode ser o início ou o fim do dia, depende do banco)")
    return (f"captura parcial: saldo lido na Pluggy {hour}; movimentos depois desse horário"
            " não estão no valor")


def balance_on(conn: sqlite3.Connection, account_id: int, day: date | str,
               max_stale_days: int = STALE_DAYS) -> BalanceOn | None:
    """Saldo da conta na data `day`, sempre com a origem à vista:
    1. foto do próprio dia -> 'foto' (ver `_same_day`: o valor lido vira faixa de fim de dia
       quando há movimentos no dia, conferida com a foto seguinte se houver);
    2. senão (corrente/poupança), estimativa pela próxima foto (até `max_stale_days` depois):
       foto menos as transações POSTED sem duplicata dos dias entre as datas. As do próprio dia
       da foto não têm hora: se existirem, não dá para saber se entraram antes da captura, e o
       resultado vira uma faixa (`range_cents`, `cents` None) em vez de um número;
    3. senão, a última foto antes (até `max_stale_days` antes) -> 'anterior'; mais antiga que o
       limite, sai sem valor (`cents` None) e com o aviso;
    4. sem foto nenhuma -> None."""
    d_day = day if isinstance(day, date) else date.fromisoformat(day)
    d = d_day.isoformat()
    snap = ("SELECT date, balance_cents, source, captured_at FROM account_snapshots"
            " WHERE account_id = ? AND date {} ? ORDER BY date {} LIMIT 1")
    row = conn.execute(snap.format("=", "ASC"), (account_id, d)).fetchone()
    acc = conn.execute("SELECT subtype FROM accounts WHERE id = ?", (account_id,)).fetchone()
    reconstructable = acc is not None and acc[0] in _RECONSTRUCTABLE
    nxt = conn.execute(snap.format(">", "ASC"), (account_id, d)).fetchone()
    if row is not None:
        return _same_day(conn, account_id, d_day, row, nxt, reconstructable, max_stale_days)
    notes: list[str] = []
    if reconstructable:
        if nxt is not None:
            gap = (date.fromisoformat(nxt[0]) - d_day).days
            if gap > max_stale_days:
                notes.append(f"a foto seguinte ({_br(nxt[0])}) está {gap} dias depois, acima do"
                             f" limite de {max_stale_days}: não foi usada para estimar")
            else:
                return _reconstruct(conn, account_id, d, nxt, gap)
    prev = conn.execute(snap.format("<", "DESC"), (account_id, d)).fetchone()
    if prev is None:
        return None
    gap = (d_day - date.fromisoformat(prev[0])).days
    if gap > max_stale_days:
        notes.append(f"a última foto é de {_br(prev[0])}, {gap} dias antes da data (limite de"
                     f" {max_stale_days}): valor omitido")
        return BalanceOn(None, "anterior", prev[0], prev[2], prev[3], gap, warnings=tuple(notes))
    notes += [f"não é o saldo da data: é o último saldo conhecido antes dela, de {_br(prev[0])}"
              f" ({gap} dia(s) antes); movimentos depois dele não entram",
              _capture_note(prev[2], prev[0], prev[3])]
    return BalanceOn(prev[1], "anterior", prev[0], prev[2], prev[3], gap, warnings=tuple(notes))


_POSTED = "account_id = ? AND duplicate_of IS NULL AND status = 'POSTED'"


def _day_moves(conn: sqlite3.Connection, account_id: int, d: str) -> tuple[int, int]:
    """(soma das entradas, soma das saídas) POSTED sem duplicata no dia `d` (saídas negativas)."""
    return tuple(conn.execute(
        "SELECT COALESCE(SUM(CASE WHEN amount_cents > 0 THEN amount_cents END), 0),"
        "       COALESCE(SUM(CASE WHEN amount_cents < 0 THEN amount_cents END), 0)"
        f" FROM transactions WHERE {_POSTED} AND date = ?", (account_id, d)).fetchone())


def _pending(conn: sqlite3.Connection, account_id: int, after: str, until: str) -> int:
    return conn.execute(
        "SELECT count(*) FROM transactions WHERE account_id = ? AND duplicate_of IS NULL"
        " AND status = 'PENDING' AND date > ? AND date <= ?", (account_id, after, until)).fetchone()[0]


def _back_range(conn: sqlite3.Connection, account_id: int, d: str, nxt) -> tuple[int, int, int, int]:
    """Fim do dia `d` estimado pela foto seguinte `nxt`: (mín, máx, entradas e saídas do dia da
    foto). Foto menos as transações dos dias entre as datas; as do dia da foto não têm hora, então
    cada uma pode ter entrado antes ou depois da captura."""
    between = conn.execute(
        f"SELECT COALESCE(SUM(amount_cents), 0) FROM transactions WHERE {_POSTED}"
        " AND date > ? AND date < ?", (account_id, d, nxt[0])).fetchone()[0]
    pos, neg = _day_moves(conn, account_id, nxt[0])
    base = nxt[1] - between
    return base - pos, base - neg, pos, neg


def _same_day(conn: sqlite3.Connection, account_id: int, d_day: date, row, nxt,
              reconstructable: bool, max_stale_days: int) -> BalanceOn:
    """Foto do próprio dia. O valor lido (`snapshot_cents`) é de uma hora do dia, não do fim dele:
    - lida a partir de 23:59 locais: vale como fim do dia. Para OFX, o DTASOF 23:59 de um dia já
      passado na importação é confiado como carimbo do banco (o arquivo não tem como provar a
      hora); só hora/data posterior à importação é descartada, na gravação (`ofx_import`);
    - senão (ou sem hora), as transações do dia não têm hora e qualquer parte delas pode ter
      entrado depois da leitura: o fim do dia fica em [lido + saídas, lido + entradas]. Sem
      movimentos no dia, a faixa é um ponto (o valor lido), e o aviso diz o que ainda pode faltar;
    - `nxt` (foto seguinte, até `max_stale_days`, só corrente/poupança) dá uma segunda faixa,
      de trás para frente. Ela depende de as transações importadas entre as datas estarem
      completas, e todo aviso de conferência diz isso:
      - contém a faixa do dia: fica a faixa do dia ('foto'), conferida;
      - estreita a faixa do dia: origem 'conferido' (`checked_with` = data da foto usada); o
        número não é o lido, e o lido segue em `snapshot_cents`. Mesmo que estreite até um ponto,
        `cents` fica None (quem lê o JSON não confunde derivado com lido): `range_cents` = (x, x)
        e `point_is_derived`;
      - não se cruzam (falta transação, lançamento fora de ordem): `diverges`, sem valor único,
        e a faixa que cobre as duas, com aviso de divergência."""
    d = d_day.isoformat()
    read, origin, captured = row[1], row[2], row[3]
    notes = [_capture_note(origin, d, captured)]
    when = captured_local(captured)
    if when is not None and when[:10] == d and when[11:] >= "23:59":
        return BalanceOn(read, "foto", d, origin, captured, 0, warnings=(
            f"saldo lido às {when[11:]} de {_br(d)}: vale como saldo de fim do dia",),
            snapshot_cents=read)
    if not reconstructable:  # cartão etc.: o saldo não anda junto com as transações
        return BalanceOn(read, "foto", d, origin, captured, 0, warnings=tuple(notes),
                         snapshot_cents=read)
    reading = f"a leitura das {when[11:]}" if when else "a leitura (hora não informada)"
    pos, neg = _day_moves(conn, account_id, d)
    lo, hi = read + neg, read + pos
    if pos or neg:
        notes.append(f"há movimentos em {_br(d)} sem hora: não dá para saber quais vieram depois de"
                     f" {reading}, então o saldo de fim de dia é uma faixa a partir do valor lido")
    pending = _pending(conn, account_id, (d_day - timedelta(days=1)).isoformat(), d)
    if pending:
        notes.append(f"{pending} transação(ões) pendente(s) em {_br(d)} ficou(aram) fora da conta")
    source, checked, diverges = "foto", None, False
    if nxt is not None and (date.fromisoformat(nxt[0]) - d_day).days <= max_stale_days:
        blo, bhi, npos, nneg = _back_range(conn, account_id, d, nxt)
        ilo, ihi = max(lo, blo), min(hi, bhi)
        ref = (f"foto de {_br(nxt[0])} ({describe_capture(nxt[2], nxt[3])}) menos as"
               " transações importadas entre as datas")
        caveat = ("só vale se as transações importadas entre as datas estiverem completas;"
                  " uma que falte muda o resultado")
        if ilo > ihi:
            diverges = True
            notes.append(f"DIVERGÊNCIA: a faixa do próprio dia ({_span(lo, hi)}) e a calculada"
                         f" pela {ref} ({_span(blo, bhi)}) não se cruzam (falta transação, há"
                         " lançamento fora de ordem ou uma das fotos está errada): sem valor"
                         " único, mostrada a faixa que cobre as duas; confira no extrato")
            lo, hi = min(lo, blo), max(hi, bhi)
        elif (ilo, ihi) == (lo, hi):
            notes.append(f"conferido com a {ref}: fecha com a faixa do dia; {caveat}")
        else:
            source, checked = "conferido", nxt[0]
            notes.append(f"RECONSTRUÍDO/CONFERIDO: a faixa do dia ({_span(lo, hi)}) foi"
                         f" estreitada pela {ref}; o resultado não é um valor lido e {caveat}")
            lo, hi = ilo, ihi
    else:
        notes.append(f"sem foto seguinte (até {max_stale_days} dias) para conferir: movimento não"
                     f" importado depois de {reading} mudaria o saldo de fim de dia")
    if lo == hi and source == "foto":
        return BalanceOn(lo, source, d, origin, captured, 0, warnings=tuple(notes),
                         snapshot_cents=read)
    return BalanceOn(None, source, d, origin, captured, 0, (lo, hi), tuple(notes),
                     snapshot_cents=read, checked_with=checked, diverges=diverges,
                     point_is_derived=source == "conferido" and lo == hi)


def _span(lo: int, hi: int) -> str:
    return format_brl(lo) if lo == hi else f"{format_brl(lo)} a {format_brl(hi)}"


def _reconstruct(conn: sqlite3.Connection, account_id: int, d: str, nxt, gap: int) -> BalanceOn:
    lo, hi, pos, neg = _back_range(conn, account_id, d, nxt)
    pending = _pending(conn, account_id, d, nxt[0])
    notes = [f"estimativa, não é saldo do banco: foto de {_br(nxt[0])} menos as transações"
             " importadas dos dias entre as datas; transação faltando muda o valor",
             _capture_note(nxt[2], nxt[0], nxt[3])]
    if pending:
        notes.append(f"{pending} transação(ões) pendente(s) no período ficou(aram) fora da conta")
    if pos or neg:
        notes.append(f"há movimentos em {_br(nxt[0])}, o dia da foto, sem hora: não dá para saber"
                     " se vieram antes ou depois da captura, então o saldo é uma faixa")
        return BalanceOn(None, "reconstruido", nxt[0], nxt[2], nxt[3], gap, (lo, hi),
                         tuple(notes))
    return BalanceOn(lo, "reconstruido", nxt[0], nxt[2], nxt[3], gap, warnings=tuple(notes))


def balances_on(conn: sqlite3.Connection, day: date,
                max_stale_days: int = STALE_DAYS) -> list[dict]:
    """Saldo de cada conta em `day` (visíveis hoje ou com alguma foto), com origem e avisos.
    Cartão sai marcado (`is_card`): o valor é dívida, não saldo de conta. O valor é sempre o da
    conta inteira; `share_pct` é o peso de gastos cadastrado (`set_account_share`), que pode não
    ser a fração de propriedade para o IR: `share_cents` é só referência."""
    weights = account_weights(conn)
    rows = conn.execute(
        f"SELECT a.id, a.name, a.type, a.subtype FROM accounts a WHERE {_VISIBLE}"
        " OR EXISTS (SELECT 1 FROM account_snapshots s WHERE s.account_id = a.id)"
        " ORDER BY a.type, a.name, a.id").fetchall()
    out = []
    for r in rows:
        b = balance_on(conn, r["id"], day, max_stale_days)
        is_card = r["type"] == "CREDIT"
        warnings = list(b.warnings) if b else []
        if is_card:
            warnings.insert(0, "cartão de crédito: o valor é a dívida/fatura, não saldo de conta")
        share = weights.get(r["id"])
        share_cents = None
        if share == 0 and not is_card:
            warnings.append("conta marcada como não minha (peso 0%): o valor é o da conta inteira;"
                            " se ela não é sua, não entra na sua declaração (confirme)")
            if b:
                share_cents = 0
        elif share is not None and not is_card:
            warnings.append(f"conta marcada com peso de gastos {share}%: o valor é o da conta"
                            " inteira; confirme a sua fração de propriedade para o IR")
            if b and b.cents is not None:
                share_cents = round(b.cents * share / 100)
        out.append({
            "id": r["id"], "name": r["name"], "type": r["type"], "subtype": r["subtype"],
            "is_card": is_card,
            "balance_cents": b.cents if b else None,
            "range_cents": list(b.range_cents) if b and b.range_cents else None,
            "snapshot_cents": b.snapshot_cents if b else None,
            "checked_with": b.checked_with if b else None,
            "diverges": b.diverges if b else False,
            "point_is_derived": b.point_is_derived if b else False,
            "source": b.source if b else None, "as_of": b.as_of if b else None,
            "origin": b.origin if b else None,
            "captured_at": b.captured_at if b else None,
            "captured_at_local": captured_local(b.captured_at) if b else None,
            "stale_days": b.stale_days if b else None,
            "share_pct": share if not is_card else None, "share_cents": share_cents,
            "warnings": warnings,
        })
    return out


def investments_on(conn: sqlite3.Connection, day: date,
                   max_stale_days: int = STALE_DAYS) -> list[dict]:
    """Investimentos em `day`: a última foto de cada um até a data ('foto' se for do próprio
    dia, senão 'anterior', sem valor se passar de `max_stale_days`). Como em
    `investments_summary`, só entra o investimento cuja última foto é a mesma da última coleta do
    item até a data: o que foi resgatado antes some. A foto de investimento não guarda hora."""
    d = day.isoformat()
    rows = conn.execute("""
        SELECT v.id, v.name, v.type, v.subtype, s.date AS as_of, s.balance_cents
          FROM investments v
          JOIN investment_snapshots s ON s.investment_id = v.id
         WHERE s.date = (SELECT MAX(s2.date) FROM investment_snapshots s2
                          WHERE s2.investment_id = v.id AND s2.date <= :d)
           AND s.date = (SELECT MAX(s3.date) FROM investment_snapshots s3
                           JOIN investments w ON w.id = s3.investment_id
                          WHERE w.item_id = v.item_id AND s3.date <= :d)
         ORDER BY v.type, v.name, v.id""", {"d": d}).fetchall()
    out = []
    for r in rows:
        gap = (day - date.fromisoformat(r["as_of"])).days
        item = dict(r) | {"source": "foto" if gap == 0 else "anterior", "stale_days": gap,
                          "captured_at": None, "captured_at_local": None}
        if gap == 0:
            item["warnings"] = [f"foto da Pluggy de {_br(r['as_of'])}, sem hora: o valor de mercado"
                                " pode mudar ao longo do dia; confira no informe do banco"]
        elif gap > max_stale_days:
            item["balance_cents"] = None
            item["warnings"] = [f"a última foto é de {_br(r['as_of'])}, {gap} dias antes da data"
                                f" (limite de {max_stale_days}): valor omitido"]
        else:
            item["warnings"] = [f"não é o valor da data: é a última foto antes dela, de"
                                f" {_br(r['as_of'])} ({gap} dia(s) antes)"]
        out.append(item)
    return out


def spending(conn: sqlite3.Connection, month: str) -> list[dict]:
    """Gasto por categoria efetiva no mes 'YYYY-MM' (por `date`), todas as contas.

    Cartao (accounts.type = 'CREDIT'): soma -amount_cents (estornos reduzem a categoria).
    Demais contas: so as saidas (amount_cents < 0); entradas nao abatem gasto (R39: PIX
    recebido nao some com PIX enviado da mesma categoria). Categorias em EXCLUDED_FROM_SPENDING
    (comparadas via fold: sem diferenciar maiusculas/acentos/NFD, R31) e categorias com total
    liquido <= 0 (so estornos) ficam fora. Ordem decrescente.
    Transacoes PENDING contam (por desenho: sao saidas reais; reconcile/limpeza tratam a troca).
    """
    folded = sorted({fold(c) for c in EXCLUDED_FROM_SPENDING})
    marks = ",".join("?" * len(folded))
    rows = _rows(conn, f"""
        SELECT v.category,
               SUM(CASE WHEN a.type = 'CREDIT' OR v.amount_cents < 0
                        THEN -v.my_cents ELSE 0 END) AS total_cents
          FROM v_transactions v JOIN accounts a ON a.id = v.account_id
         WHERE substr(v.date, 1, 7) = ? AND fold(v.category) NOT IN ({marks})
         GROUP BY v.category""", (month, *folded))
    out = [r for r in rows if r["total_cents"] > 0]
    out.sort(key=lambda r: (-r["total_cents"], r["category"]))
    return out


def cards(conn: sqlite3.Connection, today: date) -> list[dict]:
    """Cartões identificados pelo final (Pluggy: creditCardMetadata.cardNumber), por conta de
    cartão visível. `alias` ("cartão 1", "cartão 2"...) é a forma que a IA enxerga: o final só
    aparece aqui, para o usuário. Gasto do mês com as mesmas exclusões de `spending`;
    `weight_pct` é o efetivo (peso do cartão, senão o da conta); `merchants` = maiores
    estabelecimentos dos últimos 90 dias."""
    from fin.chat.mask import clean_description  # evita ciclo no topo do módulo

    month = today.strftime("%Y-%m")
    since = (today - timedelta(days=90)).isoformat()
    folded = sorted({fold(c) for c in EXCLUDED_FROM_SPENDING})
    marks = ",".join("?" * len(folded))
    rows = _rows(conn, f"""
        SELECT a.id AS account_id, tc.card_tail AS tail, MIN(v.date) AS first_date,
               COALESCE(SUM(CASE WHEN substr(v.date, 1, 7) = ? AND fold(v.category) NOT IN ({marks})
                                 THEN -v.amount_cents END), 0) AS month_cents,
               COALESCE(SUM(CASE WHEN substr(v.date, 1, 7) = ? AND fold(v.category) NOT IN ({marks})
                                 THEN -v.my_cents END), 0) AS my_month_cents
          FROM transaction_cards tc
          JOIN v_transactions v ON v.id = tc.transaction_id
          JOIN accounts a ON a.id = v.account_id
         WHERE {_VISIBLE} AND a.type = 'CREDIT'
         GROUP BY a.id, tc.card_tail
         ORDER BY a.id, first_date, tc.card_tail""", (month, *folded, month, *folded))
    own, acct = card_weights(conn), account_weights(conn)
    seq: dict[int, int] = {}
    for r in rows:
        seq[r["account_id"]] = seq.get(r["account_id"], 0) + 1
        r["alias"] = f"cartão {seq[r['account_id']]}"
        r["weight_pct"] = own.get((r["account_id"], r["tail"]), acct.get(r["account_id"], 100))
        spent = conn.execute(
            f"""SELECT v.description, SUM(-v.amount_cents) AS total FROM transaction_cards tc
                  JOIN v_transactions v ON v.id = tc.transaction_id
                 WHERE v.account_id = ? AND tc.card_tail = ? AND v.date >= ?
                   AND v.amount_cents < 0 AND fold(v.category) NOT IN ({marks})
                 GROUP BY v.description ORDER BY total DESC, v.description LIMIT 3""",
            (r["account_id"], r["tail"], since, *folded)).fetchall()
        r["merchants"] = [clean_description(x["description"], 40) for x in spent]
    return rows


def card_tails(conn: sqlite3.Connection, account_id: int) -> list[str]:
    """Finais da conta de cartão, na ordem dos apelidos ("cartão 1" = o primeiro)."""
    return [r[0] for r in conn.execute(
        "SELECT tc.card_tail FROM transaction_cards tc JOIN transactions t"
        " ON t.id = tc.transaction_id WHERE t.account_id = ? AND t.duplicate_of IS NULL"
        " GROUP BY tc.card_tail ORDER BY MIN(t.date), tc.card_tail", (account_id,))]


def cards_untagged_cents(conn: sqlite3.Connection, today: date) -> int:
    """Gasto do mês em contas de cartão cujas transações ainda não trazem o final."""
    folded = sorted({fold(c) for c in EXCLUDED_FROM_SPENDING})
    marks = ",".join("?" * len(folded))
    return conn.execute(f"""
        SELECT COALESCE(SUM(-v.amount_cents), 0) FROM v_transactions v
          JOIN accounts a ON a.id = v.account_id
         WHERE {_VISIBLE} AND a.type = 'CREDIT' AND substr(v.date, 1, 7) = ?
           AND fold(v.category) NOT IN ({marks})
           AND NOT EXISTS (SELECT 1 FROM transaction_cards tc WHERE tc.transaction_id = v.id)
        """, (today.strftime("%Y-%m"), *folded)).fetchone()[0]


def upcoming_bills(conn: sqlite3.Connection, today: date) -> list[dict]:
    return _rows(conn, f"""
        SELECT b.pluggy_bill_id, a.name AS account_name, b.due_date,
               b.total_cents, b.minimum_cents
          FROM bills b JOIN accounts a ON a.id = b.account_id
         WHERE b.due_date >= ? AND {_VISIBLE} AND {_NOT_EXCLUDED}
         ORDER BY b.due_date, b.pluggy_bill_id""", (today.isoformat(),))


def investments_summary(conn: sqlite3.Connection) -> dict:
    """{"by_type": [{type, balance_cents, invested_cents, count}], "assets": [{name, type,
    subtype, balance_cents, invested_cents, due_date, issuer}]}.

    So ativos de item ativo (R40) cujo ultimo snapshot e o ultimo snapshot do seu item (R1);
    sumidos e de itens removidos/renovados ficam ocultos.
    invested_cents do tipo soma apenas os valores conhecidos (NULL conta como 0).
    """
    assets = _rows(conn, """
        SELECT v.name, v.type, v.subtype, v.balance_cents, v.invested_cents, v.due_date, v.issuer
          FROM investments v
         WHERE EXISTS (SELECT 1 FROM items i WHERE i.id = v.item_id AND i.active = 1)
           AND (SELECT MAX(s.date) FROM investment_snapshots s WHERE s.investment_id = v.id)
             = (SELECT MAX(s.date) FROM investment_snapshots s
                  JOIN investments w ON w.id = s.investment_id WHERE w.item_id = v.item_id)
         ORDER BY v.type, v.name, v.id""")
    by_type: dict[str, dict] = {}
    for a in assets:
        t = by_type.setdefault(a["type"], {"type": a["type"], "balance_cents": 0,
                                           "invested_cents": 0, "count": 0})
        t["balance_cents"] += a["balance_cents"]
        t["invested_cents"] += a["invested_cents"] or 0
        t["count"] += 1
    return {"by_type": list(by_type.values()), "assets": assets}


def status(conn: sqlite3.Connection) -> list[dict]:
    return _rows(conn, """
        SELECT i.id AS item_id, i.connector_id, i.connector_name, i.health_level, i.health_message,
               i.checked_at, i.consent_expires_at, i.last_updated_at,
               (SELECT MAX(r.finished_at) FROM sync_runs r
                 WHERE r.item_id = i.id AND r.ok = 1) AS last_ok_sync
          FROM items i ORDER BY i.active DESC, i.connector_name, i.id""")


RENEWAL_LOOKBACK_DAYS = 365


def renewal_warnings(conn: sqlite3.Connection, today: date) -> list[dict]:
    """Contas possivelmente duplicadas por uma renovação que trocou a chave (R41).

    Uma por conta de item INATIVO com transações nos últimos 365 dias e sem conta de item
    ATIVO com o mesmo subtipo e final: o histórico dela pode estar sendo recontado na conta nova.
    """
    since = (today - timedelta(days=RENEWAL_LOOKBACK_DAYS)).isoformat()
    rows = _rows(conn, """
        SELECT a.id AS account_id, a.item_id, a.name, a.subtype, a.number_tail
          FROM accounts a JOIN items i ON i.id = a.item_id AND i.active = 0
         WHERE EXISTS (SELECT 1 FROM transactions t WHERE t.account_id = a.id AND t.date >= ?)
           AND NOT EXISTS (
               SELECT 1 FROM accounts b JOIN items j ON j.id = b.item_id AND j.active = 1
                WHERE b.subtype = a.subtype AND b.number_tail = a.number_tail)
         ORDER BY a.item_id, a.id""", (since,))
    for r in rows:
        r["message"] = (
            f"conta '{r['name']}' ({r['subtype']} final {r['number_tail'] or '-'}) do item"
            f" inativo {r['item_id']} sem par em item ativo: se a conexão foi renovada, a conta"
            " pode ter sido duplicada. Compare `fin gastos --mes` e `fin saldo --json` de antes"
            " e depois (docs/dia-1.md#renovacao).")
    return rows
