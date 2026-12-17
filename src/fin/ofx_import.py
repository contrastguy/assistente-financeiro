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
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ofxtools.Parser import OFXTree

from fin.normalize import LOCAL_TZ, to_cents
from fin.reconcile import reconcile
from fin.sync_accounts import save_account_snapshot


@dataclass(frozen=True)
class ImportReport:
    inserted: int
    skipped: int
    duplicates: int


@dataclass(frozen=True)
class Statement:
    txs: list[tuple]            # (fitid|None, data, centavos, descrição)
    balance_cents: int | None
    acct_id: str | None         # número da conta ou cartão escrito no arquivo
    card: bool                  # fatura de cartão (CCSTMTRS)
    balance_date: str | None = None  # LEDGERBAL/DTASOF (AAAA-MM-DD local), data do saldo
    balance_at: str | None = None    # instante do saldo em UTC ISO; só a data (AAAA-MM-DD) = hora
                                     # não informada no arquivo


_DTASOF_RE = re.compile(
    r"(\d{8})(?:(\d{6})(?:\.\d+)?)?\s*(?:\[\s*([+-]?\d{1,2}(?:\.\d+)?)(?::[^\]]*)?\])?")


def _asof(raw: str) -> tuple[str, str] | None:
    """(data local, instante) de um DTASOF. Com fuso explícito ([-3:BRT], [0:GMT]), converte
    para America/Sao_Paulo antes de tirar a data. Sem fuso, a hora é local, como em DTPOSTED.
    Só data, ou meia-noite exata, não diz a hora do saldo (00:00 pode ser 'início' ou 'fim' do
    dia, depende do banco): fica a data escrita e o instante vira só essa data."""
    m = _DTASOF_RE.fullmatch(raw.strip())
    if not m:
        return None
    day = datetime.strptime(m[1], "%Y%m%d")
    if not m[2] or m[2] == "000000":
        return day.date().isoformat(), day.date().isoformat()
    naive = datetime.strptime(m[1] + m[2], "%Y%m%d%H%M%S")
    tz = timezone(timedelta(hours=float(m[3]))) if m[3] else LOCAL_TZ
    at = naive.replace(tzinfo=tz)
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
    bal = None
    bal_text = _text(root, ".//LEDGERBAL/BALAMT") if root.find(".//LEDGERBAL/BALAMT") is not None else None
    if bal_text:
        try:
            bal = to_cents(bal_text.replace(",", "."))
        except Exception:
            bal = None
    bal_date = bal_at = None
    raw_asof = _text(root, ".//LEDGERBAL/DTASOF") if root.find(".//LEDGERBAL/DTASOF") is not None else None
    if bal is not None and raw_asof:
        try:
            bal_date, bal_at = _asof(raw_asof) or (None, None)
        except ValueError:
            bal_date = bal_at = None
    card = root.find(".//CCSTMTRS") is not None
    source = root.find(".//CCACCTFROM" if card else ".//BANKACCTFROM")
    return Statement(out, bal, _text(source, "ACCTID") if source is not None else None, card,
                     bal_date, bal_at)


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
    return import_statement(conn, statement, account_id)


def preview(conn: sqlite3.Connection, statement: Statement, account_id: int) -> ImportReport:
    """O que a importação faria, sem gravar nada."""
    conn.execute("SAVEPOINT ofx_preview")
    try:
        return import_statement(conn, statement, account_id)
    finally:
        conn.execute("ROLLBACK TO ofx_preview")
        conn.execute("RELEASE ofx_preview")


def import_statement(conn: sqlite3.Connection, statement: Statement,
                     account_id: int) -> ImportReport:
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

    # E9.0: saldo do extrato vira foto do dia dele (sem LEDGERBAL com data, sem foto). Fatura de
    # cartão (CCSTMTRS) não vira foto: o sinal do LEDGERBAL de cartão varia por banco e o valor é
    # dívida, não saldo de conta. captured_at = instante do DTASOF (ou só a data, se sem hora).
    if statement.balance_cents is not None and statement.balance_date and not statement.card:
        save_account_snapshot(conn, account_id, statement.balance_date, statement.balance_cents,
                              statement.balance_at or statement.balance_date, "ofx")
    reconcile(conn, account_id)
    duplicates = 0
    if new_ids:
        marks = ",".join("?" * len(new_ids))
        duplicates = conn.execute(
            f"SELECT count(*) FROM transactions WHERE duplicate_of IS NOT NULL AND id IN ({marks})",
            new_ids,
        ).fetchone()[0]
    return ImportReport(inserted, skipped, duplicates)
