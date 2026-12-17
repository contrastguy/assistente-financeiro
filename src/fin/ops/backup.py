"""Backup diário do banco (E9.0 T3).

Roda em processo separado, no fim do run-sync (`fin backup --diario`); não trava o bot:

1. `PRAGMA wal_checkpoint(TRUNCATE)`. Se devolve "ocupado" (outro processo lendo), segue: a API
   de backup copia o que ainda está no WAL do mesmo jeito.
2. Copia pela API de backup do SQLite (nunca cópia do arquivo: o WAL ficaria de fora) para um
   arquivo temporário na pasta de destino. A cópia fica em journal_mode=DELETE (um arquivo só,
   sem -wal/-shm ao lado).
3. Confere a cópia: `quick_check` = ok e `MAX(started_at)` de `sync_runs` igual ao do banco. Só
   então renomeia para `fin-AAAA-MM-DD.db`; cópia reprovada é apagada.
4. Grava `app_state.last_backup_at`, apaga `app_state.backup_error` e aplica a retenção.

Um por dia: se o arquivo de hoje já existe, não copia de novo. Disco ausente ou cheio e cópia
reprovada não levantam exceção: viram `app_state.backup_error` e no máximo 1 aviso por semana na
`outbox`. No banco, só escreve essas chaves de `app_state` e esse aviso.
"""
from __future__ import annotations

import errno
import json
import os
import re
import shutil
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from fin.db import connect
from fin.normalize import LOCAL_TZ

DAILY_KEEP = 7
WEEKLY_KEEP = 4
WARN_EVERY = timedelta(days=7)
CHECKPOINT_TIMEOUT_MS = 2000  # o checkpoint segura escritores do bot; não passa disso esperando
LAST_KEY = "last_backup_at"
ERROR_KEY = "backup_error"
WARNED_KEY = "backup_error_warned_at"
_NAME_RE = re.compile(r"fin-(\d{4}-\d{2}-\d{2})\.db")


class BackupFailed(Exception):
    """Falha esperada (disco, espaço, conferência): vira `backup_error`, não erro do comando."""


@dataclass
class BackupResult:
    status: str  # 'ok' | 'ja_feito' | 'falhou'
    path: Path | None = None
    error: str | None = None
    checkpoint_busy: bool = False
    warned: bool = False  # aviso enfileirado agora (no máximo 1 por semana)
    pruned: list[str] = field(default_factory=list)


def backup_name(day: date) -> str:
    return f"fin-{day.isoformat()}.db"


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _get(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def _set(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT INTO app_state(key, value) VALUES (?, ?)"
                 " ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))


def _parse(iso: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(iso) if iso else None
    except ValueError:
        return None


def _disk(dest_dir: Path) -> str:
    return f"disco {dest_dir.drive}" if dest_dir.drive else "pasta de destino"


# ---------------------------------------------------------------- cópia

def _checkpoint(conn: sqlite3.Connection) -> bool:
    """True se ficou "ocupado" (leitor ou escritor em outro processo); a cópia segue mesmo assim."""
    try:
        return bool(conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0])
    except sqlite3.OperationalError:  # travado além do busy_timeout
        return True


def _free_bytes(path: Path) -> int:
    return shutil.disk_usage(path).free


def _needed_bytes(conn: sqlite3.Connection) -> int:
    size = (conn.execute("PRAGMA page_count").fetchone()[0]
            * conn.execute("PRAGMA page_size").fetchone()[0])
    return size + max(size // 10, 1 << 20)  # folga de 10% (mínimo 1 MiB)


def _last_sync(conn: sqlite3.Connection) -> str | None:
    return conn.execute("SELECT MAX(started_at) FROM sync_runs").fetchone()[0]


def _quick_check(conn: sqlite3.Connection) -> str:
    rows = [str(r[0]) for r in conn.execute("PRAGMA quick_check")]
    return "ok" if rows == ["ok"] else "; ".join(rows[:3])


def _is_full(exc: BaseException) -> bool:
    return getattr(exc, "errno", None) == errno.ENOSPC or "full" in str(exc).lower()


def _copy(src: sqlite3.Connection, dest_dir: Path, day: date) -> Path:
    disk = _disk(dest_dir)
    if dest_dir.anchor and not Path(dest_dir.anchor).exists():
        raise BackupFailed(f"{disk} indisponível")
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
        free = _free_bytes(dest_dir)
    except OSError as exc:
        raise BackupFailed(f"{disk} indisponível ({exc.strerror or type(exc).__name__})") from None
    if free < _needed_bytes(src):
        raise BackupFailed(f"{disk} cheio")
    final = dest_dir / backup_name(day)
    tmp = dest_dir / f".{final.name}.{os.getpid()}.tmp"  # fora do padrão: a retenção não o vê
    try:
        copy = sqlite3.connect(tmp)
        try:
            src.backup(copy)
            copy.execute("PRAGMA journal_mode=DELETE")
            check, copied = _quick_check(copy), _last_sync(copy)
        finally:
            copy.close()
        if check != "ok":
            raise BackupFailed(f"a cópia não passou no quick_check ({check})")
        if copied != _last_sync(src):
            raise BackupFailed("a cópia não confere com o banco (último sync diferente)")
        os.replace(tmp, final)
    except (sqlite3.Error, OSError) as exc:
        raise BackupFailed(f"{disk} cheio" if _is_full(exc)
                           else f"erro ao copiar ({type(exc).__name__}: {exc})") from None
    finally:
        try:
            tmp.unlink(missing_ok=True)  # depois do replace já não existe
        except OSError:
            pass
    return final


# ---------------------------------------------------------------- estado e aviso

def _mark_done(conn: sqlite3.Connection, when: datetime, today: date) -> None:
    last = _parse(_get(conn, LAST_KEY))
    if last is None or last.astimezone(LOCAL_TZ).date() < today:
        _set(conn, LAST_KEY, _iso(when))
    conn.execute("DELETE FROM app_state WHERE key = ?", (ERROR_KEY,))


def _record_failure(conn: sqlite3.Connection, reason: str, today: date, now_utc: datetime) -> bool:
    """Grava `backup_error`; enfileira o aviso se o último foi há 7 dias ou mais. True se avisou."""
    _set(conn, ERROR_KEY, json.dumps({"at": _iso(now_utc), "day": today.isoformat(),
                                      "reason": reason}, ensure_ascii=False))
    warned = _parse(_get(conn, WARNED_KEY))
    if warned is not None and now_utc - warned < WARN_EVERY:
        return False
    when = _iso(now_utc)
    text = (f"⚠️ O backup de hoje falhou: {reason}.\n"
            "O sync e o bot seguem normais. Se continuar falhando, aviso de novo daqui a 7 dias;"
            " o detalhe aparece em /status.")
    # texto puro, sem validade: não usa format='html' nem expires_at (o flush ainda não os filtra)
    conn.execute("INSERT INTO outbox(text, not_before, created_at, urgency, source)"
                 " VALUES (?, ?, ?, 'immediate', 'sistema')", (text, when, when))
    _set(conn, WARNED_KEY, when)
    return True


def daily_backup(db_path: Path, dest_dir: Path, today: date, *, now_utc: datetime | None = None,
                 checkpoint_timeout_ms: int = CHECKPOINT_TIMEOUT_MS) -> BackupResult:
    """Backup do dia em `dest_dir/fin-AAAA-MM-DD.db`. Nunca levanta por disco ou conferência."""
    now_utc = now_utc or datetime.now(timezone.utc)
    dest_dir = Path(dest_dir)
    final = dest_dir / backup_name(today)
    conn = connect(db_path)
    try:
        if final.is_file():  # o segundo sync do dia não copia de novo
            done = datetime.fromtimestamp(final.stat().st_mtime, timezone.utc)
            _mark_done(conn, done, today)
            result = BackupResult("ja_feito", final)
        else:
            conn.execute(f"PRAGMA busy_timeout={int(checkpoint_timeout_ms)}")
            busy = _checkpoint(conn)
            conn.execute("PRAGMA busy_timeout=5000")
            try:
                path = _copy(conn, dest_dir, today)
            except BackupFailed as exc:
                warned = _record_failure(conn, str(exc), today, now_utc)
                conn.commit()
                return BackupResult("falhou", error=str(exc), checkpoint_busy=busy, warned=warned)
            _mark_done(conn, now_utc, today)
            result = BackupResult("ok", path, checkpoint_busy=busy)
        conn.commit()
    finally:
        conn.close()
    result.pruned = prune(dest_dir, today)
    return result


# ---------------------------------------------------------------- retenção

def prune(dest_dir: Path, today: date) -> list[str]:
    """Retenção: os 7 backups mais recentes + o último de cada uma das 4 semanas ISO anteriores
    (o de domingo, quando existe). Só olha arquivos `fin-AAAA-MM-DD.db` com data válida e não
    futura; o resto da pasta não é tocado. Devolve os nomes apagados."""
    try:
        entries = list(Path(dest_dir).iterdir())
    except OSError:
        return []
    dated: dict[date, Path] = {}
    for p in entries:
        m = _NAME_RE.fullmatch(p.name)
        if m is None or not p.is_file():
            continue
        try:
            day = date.fromisoformat(m.group(1))
        except ValueError:
            continue
        if day <= today:  # data no futuro: relógio errado ou cópia manual; não mexe
            dated[day] = p
    days = sorted(dated, reverse=True)
    keep = set(days[:DAILY_KEEP])
    latest_of_week: dict[tuple[int, int], date] = {}
    for day in days:  # do mais novo para o mais velho: o primeiro de cada semana é o último dela
        latest_of_week.setdefault(day.isocalendar()[:2], day)
    weekly = [d for d in latest_of_week.values() if d not in keep][:WEEKLY_KEEP]
    keep.update(weekly)
    removed = []
    for day in days:
        if day in keep:
            continue
        try:
            dated[day].unlink()
        except OSError:
            continue
        removed.append(dated[day].name)
    return sorted(removed)


# ---------------------------------------------------------------- leitura (status)

def backup_status(conn: sqlite3.Connection) -> dict:
    raw = _get(conn, ERROR_KEY)
    try:
        error = json.loads(raw) if raw else None
    except ValueError:
        error = None
    if raw and not isinstance(error, dict):
        error = {"reason": raw}
    return {"last_backup_at": _get(conn, LAST_KEY), "error": error}


def _local(iso: str | None) -> str:
    dt = _parse(iso)
    if dt is None:
        return iso or "-"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(LOCAL_TZ).strftime("%d/%m/%Y %H:%M")


def describe(conn: sqlite3.Connection) -> list[str]:
    """Linhas em texto puro para `fin status` e /status."""
    st = backup_status(conn)
    last = st["last_backup_at"]
    lines = [f"Último backup: {_local(last)}" if last else "Último backup: nenhum ainda"]
    if st["error"]:
        err = st["error"]
        try:
            when = date.fromisoformat(err["day"]).strftime("%d/%m/%Y")
        except (KeyError, TypeError, ValueError):
            when = _local(err.get("at"))
        lines.append(f"O backup de {when} falhou: {err.get('reason', '?')}")
    return lines
