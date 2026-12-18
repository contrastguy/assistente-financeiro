"""Import OFX de exceção: caminho manual de último recurso quando a conexão Pluggy quebra.

Não faz commit: o chamador (CLI) é dono da transação.

Decisões:
- Bancos brasileiros exportam OFX v1 (SGML) em cp1252. O ofxtools não aplica o
  CHARSET do cabeçalho de forma confiável, então decodificamos nós mesmos e
  reescrevemos ENCODING/CHARSET antes do parse. OFX v2 (XML) vai direto ao ofxtools.
- A data é a data local escrita no arquivo (AAAAMMDD de DTPOSTED); offset
  como [-3:BRT] é ignorado de propósito, sem conversão para UTC.
- Descrição: MEMO, com NAME como reserva.
- FITID ausente (alguns exports do Bradesco): id fallback determinístico
  "FB-" + sha1(data|centavos|descrição|ordinal)[:16], onde ordinal conta as
  ocorrências da mesma tupla (data, centavos, descrição) dentro do arquivo, na ordem.
- FITID repetido no mesmo arquivo: 2ª+ ocorrência vira FITID#n (n=2,3..), reimport segue idempotente.
- Mais de um STMTRS/CCSTMTRS no arquivo: ValueError (uma conta por arquivo).
- duplicates: conta só as linhas desta importação marcadas por reconcile (não o retorno
  bruto dele, que também pode marcar linhas OFX de importações anteriores).
"""
from __future__ import annotations

import hashlib
import io
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ofxtools.Parser import OFXTree

from fin.normalize import LOCAL_TZ, to_cents
from fin.reconcile import reconcile
from fin.sync_accounts import capture_instant, describe_capture, save_account_snapshot


@dataclass(frozen=True)
class ImportReport:
    inserted: int
    skipped: int
    duplicates: int
    # o que aconteceu com o saldo do arquivo (LEDGERBAL): 'gravado' | 'substituido' | 'igual' |
    # 'ignorado' | 'sem_saldo', e a explicação para mostrar ao usuário (nunca silencioso)
    balance: str | None = field(default=None, compare=False)
    balance_note: str | None = field(default=None, compare=False)


@dataclass(frozen=True)
class Statement:
    txs: list[tuple]            # (fitid|None, data, centavos, descrição)
    balance_cents: int | None
    acct_id: str | None         # número da conta ou cartão escrito no arquivo
    card: bool                  # fatura de cartão (CCSTMTRS)
    balance_date: str | None = None  # LEDGERBAL/DTASOF (AAAA-MM-DD local), data do saldo
    balance_at: str | None = None    # instante do saldo em UTC ISO; só a data (AAAA-MM-DD) = hora
                                     # não informada no arquivo
    balance_warning: str | None = None  # por que o saldo do arquivo não pode virar foto


# AAAAMMDD[HHMM[SS][.XXX]][ [±H[.MM][:NOME]] ]; HHMM sem segundos aparece em alguns bancos.
_DTASOF_RE = re.compile(
    r"(\d{8})(?:(\d{4}|\d{6})(?:\.\d{1,6})?)?\s*(?:\[\s*([+-]?\d{1,2}(?:\.\d+)?)\s*(?::[^\]]*)?\])?")
_DTASOF_SHAPE = "use AAAAMMDD[HHMMSS][[fuso]]"


def _asof(raw: str) -> tuple[str, str]:
    """(data local, instante) de um DTASOF. Com fuso explícito ([-3:BRT], [0:GMT]), converte
    para America/Sao_Paulo antes de tirar a data. Sem fuso, a hora é local, como em DTPOSTED.
    Só data não diz a hora do saldo: fica a data escrita e o instante vira só essa data. Meia-noite
    exata no fuso local (ou sem fuso) também: 00:00 pode ser 'início' ou 'fim' do dia, depende do
    banco. Meia-noite em outro fuso é um instante de verdade e é convertida (00:00 GMT = 21:00 do
    dia anterior em SP).
    ValueError, com o motivo e sem o conteúdo do campo, para formato não suportado."""
    m = _DTASOF_RE.fullmatch(raw.strip())
    if not m:
        raise ValueError(f"data/hora do saldo (DTASOF) em formato não suportado ({_DTASOF_SHAPE})")
    try:
        day = datetime.strptime(m[1], "%Y%m%d")
    except ValueError:
        raise ValueError("data do saldo (DTASOF) inválida") from None
    tz = None
    if m[3] is not None:
        hours = float(m[3])
        if not -12 <= hours <= 14:
            raise ValueError("fuso do saldo (DTASOF) fora do intervalo -12 a +14")
        tz = timezone(timedelta(hours=hours))
    clock = m[2] + "00" if m[2] and len(m[2]) == 4 else m[2]
    if not clock:
        return day.date().isoformat(), day.date().isoformat()
    try:
        naive = datetime.strptime(m[1] + clock, "%Y%m%d%H%M%S")
    except ValueError:
        raise ValueError("hora do saldo (DTASOF) inválida") from None
    local_offset = naive.replace(tzinfo=LOCAL_TZ).utcoffset()
    if clock == "000000" and (tz is None or tz.utcoffset(None) == local_offset):
        return day.date().isoformat(), day.date().isoformat()
    at = naive.replace(tzinfo=tz or LOCAL_TZ)
    return (at.astimezone(LOCAL_TZ).date().isoformat(),
            at.astimezone(timezone.utc).isoformat(timespec="seconds"))


def _decode_sgml(raw: bytes) -> bytes:
    """Decodifica SGML (cp1252, ou utf-8 se válido e não-ASCII) e normaliza o cabeçalho."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")
    text = re.sub(r"(?im)^ENCODING:[^\r\n]*", "ENCODING:UTF-8", text)
    text = re.sub(r"(?im)^CHARSET:[^\r\n]*", "CHARSET:NONE", text)
    return text.encode("utf-8")


def _parse(raw: bytes, name: str) -> OFXTree:
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    if not raw.lstrip()[:5].lower() == b"<?xml":
        raw = _decode_sgml(raw)
    tree = OFXTree()
    try:
        tree.parse(io.BytesIO(raw))
    except Exception as exc:  # ofxtools levanta tipos variados; não vazar conteúdo
        raise ValueError(f"Arquivo OFX inválido ou ilegível: {name}") from exc
    return tree


def _text(el, tag: str) -> str | None:
    child = el.find(tag)
    if child is None or child.text is None:
        return None
    return child.text.strip() or None


def parse_statement(raw: bytes, name: str = "arquivo.ofx") -> Statement:
    """Lê um extrato OFX (bytes). ValueError se for ilegível ou tiver mais de uma conta."""
    root = _parse(raw, name).getroot()
    if len(root.findall(".//STMTRS")) + len(root.findall(".//CCSTMTRS")) > 1:
        raise ValueError(
            f"O arquivo OFX contém mais de um extrato: {name}. "
            "Exporte uma conta por arquivo."
        )
    stmts = root.findall(".//STMTTRN")
    out = []
    for st in stmts:
        raw_date = _text(st, "DTPOSTED")
        raw_amt = _text(st, "TRNAMT")
        if not raw_date or not raw_amt:
            raise ValueError(f"Transação OFX sem data ou valor: {name}")
        try:
            day = datetime.strptime(raw_date[:8], "%Y%m%d").date().isoformat()
            cents = to_cents(raw_amt.replace(",", "."))
        except Exception as exc:
            raise ValueError(f"Data ou valor OFX inválido: {name}") from exc
        desc = _text(st, "MEMO") or _text(st, "NAME") or ""
        out.append((_text(st, "FITID"), day, cents, desc))
    if root.find(".//BANKTRANLIST") is None and not stmts:
        raise ValueError(f"Arquivo OFX sem lista de transações: {name}")
    bal = bal_date = bal_at = warning = None
    ledger = root.find(".//LEDGERBAL")
    if ledger is not None:
        bal_text = _text(ledger, "BALAMT")
        if not bal_text:
            warning = "o saldo do extrato (LEDGERBAL) veio sem valor (BALAMT)"
        else:
            try:
                bal = to_cents(bal_text.replace(",", "."))
            except Exception:
                warning = "o valor do saldo do extrato (BALAMT) é ilegível"
        raw_asof = _text(ledger, "DTASOF")
        if bal is not None and not raw_asof:
            warning = "o saldo do extrato veio sem data (DTASOF)"
        elif bal is not None:
            try:
                bal_date, bal_at = _asof(raw_asof)
            except ValueError as exc:
                warning = str(exc)
    card = root.find(".//CCSTMTRS") is not None
    source = root.find(".//CCACCTFROM" if card else ".//BANKACCTFROM")
    return Statement(out, bal, _text(source, "ACCTID") if source is not None else None, card,
                     bal_date, bal_at, warning)


def _external_ids(account_id: int, txs) -> list[str]:
    seen: dict[tuple, int] = {}
    fitid_count: dict[str, int] = {}
    ids = []
    for fitid, day, cents, desc in txs:
        if fitid:
            n = fitid_count.get(fitid, 0) + 1
            fitid_count[fitid] = n
            # FITID repetido no mesmo arquivo: 2ª+ ocorrência ganha sufixo #n (ordem do arquivo)
            ids.append(f"{account_id}:{fitid}" + (f"#{n}" if n > 1 else ""))
            continue
        key = (day, cents, desc)
        ordinal = seen.get(key, 0)
        seen[key] = ordinal + 1
        digest = hashlib.sha1(f"{day}|{cents}|{desc}|{ordinal}".encode()).hexdigest()[:16]
        ids.append(f"{account_id}:FB-{digest}")
    return ids


def import_ofx(
    conn: sqlite3.Connection,
    path: Path,
    account_id: int | None = None,
    new_account_name: str | None = None,
    at: datetime | None = None,
) -> ImportReport:
    if (account_id is None) == (new_account_name is None):
        raise ValueError("Informe exatamente um: account_id ou new_account_name.")
    path = Path(path)
    statement = parse_statement(path.read_bytes(), path.name)  # antes de tocar no banco

    now = datetime.now().isoformat(timespec="seconds")
    if account_id is None:
        key = f"manual:{new_account_name}"
        row = conn.execute("SELECT id FROM accounts WHERE account_key = ?", (key,)).fetchone()
        if row:
            account_id = row[0]
        else:
            account_id = conn.execute(
                "INSERT INTO accounts (account_key,type,subtype,name,number_tail,balance_cents,updated_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (key, "BANK", "CHECKING_ACCOUNT", new_account_name, "", statement.balance_cents, now),
            ).lastrowid
    return import_statement(conn, statement, account_id, at)


def preview(conn: sqlite3.Connection, statement: Statement, account_id: int,
            at: datetime | None = None) -> ImportReport:
    """O que a importação faria, sem gravar nada."""
    conn.execute("SAVEPOINT ofx_preview")
    try:
        return import_statement(conn, statement, account_id, at)
    finally:
        conn.execute("ROLLBACK TO ofx_preview")
        conn.execute("RELEASE ofx_preview")


def import_statement(conn: sqlite3.Connection, statement: Statement,
                     account_id: int, at: datetime | None = None) -> ImportReport:
    """`at`: instante da importação (padrão: agora); o DTASOF não pode passar dele."""
    if conn.execute("SELECT 1 FROM accounts WHERE id = ?", (account_id,)).fetchone() is None:
        raise ValueError(f"Conta {account_id} não encontrada.")
    txs = statement.txs
    now = datetime.now().isoformat(timespec="seconds")
    inserted = skipped = 0
    new_ids: list[int] = []
    for ext_id, (_fitid, day, cents, desc) in zip(_external_ids(account_id, txs), txs):
        cur = conn.execute(
            "INSERT OR IGNORE INTO transactions (account_id,source,external_id,date,description,"
            "amount_cents,pluggy_category,status,imported_at) VALUES (?,?,?,?,?,?,NULL,'POSTED',?)",
            (account_id, "ofx", ext_id, day, desc, cents, now),
        )
        if cur.rowcount:
            inserted += 1
            new_ids.append(cur.lastrowid)
        else:
            skipped += 1

    balance, balance_note = _save_balance(conn, statement, account_id, at)
    reconcile(conn, account_id)
    duplicates = 0
    if new_ids:
        marks = ",".join("?" * len(new_ids))
        duplicates = conn.execute(
            f"SELECT count(*) FROM transactions WHERE duplicate_of IS NOT NULL AND id IN ({marks})",
            new_ids,
        ).fetchone()[0]
    return ImportReport(inserted, skipped, duplicates, balance, balance_note)


def _save_balance(conn: sqlite3.Connection, statement: Statement, account_id: int,
                  at: datetime | None = None) -> tuple[str, str | None]:
    """E9.0: saldo do extrato vira foto do dia dele. Fatura de cartão (CCSTMTRS) não vira foto: o
    sinal do LEDGERBAL de cartão varia por banco e o valor é dívida, não saldo de conta.
    captured_at = instante do DTASOF (ou só a data, se sem hora). Todo caso sai explicado.
    DTASOF depois do instante da importação (`at`) não é confiável: data futura é recusada;
    hora futura no dia vira "hora não informada", então não vale como fim de dia nem vence uma
    captura Pluggy com hora. Hora já passada na importação é confiada como carimbo do banco,
    inclusive 23:59 de um dia anterior (vale como fim de dia em `queries._same_day`): o arquivo
    não tem como provar a hora, e um banco que carimba errado não é detectável aqui."""
    if statement.card:
        if statement.balance_cents is None and statement.balance_warning is None:
            return "sem_saldo", None
        return "ignorado", ("fatura de cartão: o saldo do arquivo não vira foto de saldo"
                            " (é dívida, não saldo de conta)")
    if statement.balance_warning:
        return "ignorado", f"{statement.balance_warning}: o saldo do arquivo não virou foto"
    if statement.balance_cents is None:
        return "sem_saldo", "o extrato não traz saldo (LEDGERBAL): nenhuma foto de saldo gravada"
    at = at or datetime.now(timezone.utc)
    if at.tzinfo is None:
        at = at.replace(tzinfo=LOCAL_TZ)
    day = statement.balance_date
    today = at.astimezone(LOCAL_TZ).date().isoformat()
    if day > today:
        return "ignorado", (f"a data do saldo no arquivo (DTASOF {_br(day)}) é posterior à"
                            f" importação ({_br(today)}): o saldo do arquivo não virou foto")
    captured = statement.balance_at or day
    future = ""
    instant = capture_instant(captured)
    if instant is not None and instant > at:
        captured = day
        local = instant.astimezone(LOCAL_TZ)
        future = (f"; a hora do saldo no arquivo (DTASOF {local:%H:%M} de {_br(day)}) é"
                  " posterior à importação: tratada como hora não informada")
    write = save_account_snapshot(conn, account_id, day, statement.balance_cents, captured, "ofx")
    mine = f"saldo de {_br(day)} ({describe_capture('ofx', captured)})"
    if write.outcome == "gravado":
        return "gravado", f"{mine} gravado como foto do dia{future}"
    if write.outcome == "igual":
        return "igual", f"{mine} já estava gravado{future}"
    old = describe_capture(write.previous[2], write.previous[1])
    if write.outcome == "substituido":
        return "substituido", f"{mine} substituiu a foto anterior ({old}): {write.reason}{future}"
    return "ignorado", (f"{mine} não foi gravado; ficou a foto que já existia ({old}):"
                        f" {write.reason}{future}")


def _br(iso_day: str) -> str:
    return f"{iso_day[8:10]}/{iso_day[5:7]}/{iso_day[:4]}"
