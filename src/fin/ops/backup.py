"""Backup diário do banco (E9.0 T3).

Roda em processo separado, no fim do run-sync (`fin backup --diario`); não trava o bot:

1. Confere o destino: caminho absoluto, unidade presente e, depois do primeiro backup, a mesma
   pasta com o mesmo marcador `.fin-backup-id` (GUID também guardado em `app_state`). Pasta ou
   marcador sumido/diferente = "disco E: não é o do backup": não cria pasta nem copia.
   Na primeira vez cria a pasta e, só nesse caso, restringe o acesso (icacls, best-effort).
2. Se o arquivo de hoje já existe e passa na conferência (tamanho, cabeçalho, quick_check), não
   copia de novo. Se reprova, vira `.bad` (fora da retenção) e a cópia é refeita.
3. `PRAGMA wal_checkpoint(TRUNCATE)`. Se devolve "ocupado", segue: a API de backup copia o que
   ainda está no WAL do mesmo jeito.
4. Copia pela API de backup do SQLite (nunca cópia do arquivo: o WAL ficaria de fora) para um
   temporário; a cópia fica em journal_mode=DELETE (um arquivo só, sem -wal/-shm).
5. Confere a cópia: `quick_check` = ok e `MAX(started_at)` de `sync_runs` >= o lido no banco
   antes da cópia. Só então renomeia para `fin-AAAA-MM-DD.db`; cópia reprovada é apagada.
6. Aplica a retenção e grava `app_state.last_backup_at` (apaga erro e avisos anteriores).

RPO: até ~24 h. É 1 cópia por dia, feita no fim do primeiro sync do dia; o que entrar no banco
depois dela só vai para o backup do dia seguinte (e se o PC ficar desligado, a perda cresce até
o próximo sync).

Nunca levanta: disco ausente ou cheio, volume trocado, cópia reprovada e até falha ao gravar o
estado no banco viram `backup_error`/log, com no máximo 1 aviso por semana na `outbox`. O vigia
também chama `check_stale`: backup parado há mais de 48 h avisa mesmo se `fin backup` não roda.
Texto que vai ao usuário leva só tipo do erro e motivo, sem caminho, até ~200 caracteres; o
detalhe fica no log.
"""
from __future__ import annotations

import errno
import getpass
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from fin.db import connect
from fin.normalize import LOCAL_TZ

log = logging.getLogger(__name__)

DAILY_KEEP = 7
WEEKLY_KEEP = 4
WARN_EVERY = timedelta(days=7)
STALE_AFTER = timedelta(hours=48)
TMP_MAX_AGE_S = 24 * 3600
BAD_KEEP = 3  # .bad são cópias inteiras do banco: no máximo 3, e nenhum com mais de 30 dias
BAD_MAX_AGE = timedelta(days=30)
REASON_MAX = 200
CHECKPOINT_TIMEOUT_MS = 2000  # o checkpoint segura escritores do bot; não passa disso esperando
STATE_RETRY_S = 0.5
LAST_KEY = "last_backup_at"
ERROR_KEY = "backup_error"
WARNED_KEY = "backup_error_warned_at"
STALE_WARNED_KEY = "backup_stale_warned_at"
WATCH_KEY = "backup_watch_since"
VOLUME_KEY = "backup_volume_id"
NOTE_KEY = "backup_note"
MARKER = ".fin-backup-id"
_NAME_RE = re.compile(r"fin-(\d{4}-\d{2}-\d{2})\.db")
_TMP_RE = re.compile(r"\.fin-\d{4}-\d{2}-\d{2}\.db\.\d+\.tmp")
_BAD_RE = re.compile(r"fin-\d{4}-\d{2}-\d{2}\.db\.(\d{8}T\d{6})\.bad")  # carimbo UTC da separação
_HEADER = b"SQLite format 3\x00"
_GUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_ADMINS_SID = "*S-1-5-32-544"  # Administradores, sem depender do idioma do Windows
_SYSTEM_SID = "*S-1-5-18"  # SYSTEM ("SISTEMA" em algumas instalações), idem


class BackupFailed(Exception):
    """Falha esperada (disco, volume, espaço, conferência): vira `backup_error`."""


@dataclass
class BackupResult:
    status: str  # 'ok' | 'ja_feito' | 'falhou'
    path: Path | None = None
    error: str | None = None
    checkpoint_busy: bool = False
    warned: bool = False  # aviso enfileirado agora (no máximo 1 por semana)
    pruned: list[str] = field(default_factory=list)
    prune_failures: int = 0
    notes: list[str] = field(default_factory=list)
    state_saved: bool = True  # False: app_state não foi gravado (banco travado); ver o log


@dataclass
class PruneResult:
    removed: list[str] = field(default_factory=list)
    failures: int = 0  # iterdir/unlink que falharam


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


def _delete(conn: sqlite3.Connection, *keys: str) -> None:
    conn.executemany("DELETE FROM app_state WHERE key = ?", [(k,) for k in keys])


def _parse(iso: str | None) -> datetime | None:
    try:
        dt = datetime.fromisoformat(iso) if iso else None
    except ValueError:
        return None
    if dt is not None and dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _disk(dest_dir: Path) -> str:
    return f"disco {dest_dir.drive}" if dest_dir.drive else "pasta de destino"


def _short(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= REASON_MAX else text[:REASON_MAX - 1] + "…"


def _exc_reason(exc: BaseException) -> str:
    """Tipo + motivo, sem caminho (o `str` de OSError traz o arquivo; o strerror não)."""
    if isinstance(exc, OSError):
        return f"{type(exc).__name__}: {exc.strerror}" if exc.strerror else type(exc).__name__
    return f"{type(exc).__name__}: {exc}"


def _outbox(conn: sqlite3.Connection, text: str, now_utc: datetime) -> None:
    when = _iso(now_utc)
    # texto puro, sem validade: não usa format='html' nem expires_at (o flush ainda não os filtra)
    conn.execute("INSERT INTO outbox(text, not_before, created_at, urgency, source)"
                 " VALUES (?, ?, ?, 'immediate', 'sistema')", (text, when, when))


def _recent(conn: sqlite3.Connection, key: str, now_utc: datetime) -> bool:
    at = _parse(_get(conn, key))
    return at is not None and now_utc - at < WARN_EVERY


# ---------------------------------------------------------------- destino

def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)


def _restrict_acl(path: Path) -> list[str]:
    """Só na pasta que este código acabou de criar: tira a herança e deixa o usuário atual,
    SYSTEM e Administradores. Falha vira nota (e log), nunca erro do backup."""
    if os.name != "nt":
        return []
    user = os.environ.get("USERNAME") or getpass.getuser()
    domain = os.environ.get("USERDOMAIN")
    who = f"{domain}\\{user}" if domain else user
    cmd = ["icacls", str(path), "/inheritance:r", "/grant:r", f"{who}:(OI)(CI)F",
           f"{_SYSTEM_SID}:(OI)(CI)F", f"{_ADMINS_SID}:(OI)(CI)F"]
    try:
        proc = _run(cmd)
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("backup: icacls não rodou em %s: %r", path, exc)
        return [f"acesso à pasta de backup não restringido ({type(exc).__name__})"]
    if proc.returncode != 0:
        log.warning("backup: icacls saiu com %s em %s: %s", proc.returncode, path,
                    ((proc.stdout or "") + (proc.stderr or "")).strip()[:500])
        return [f"acesso à pasta de backup não restringido (icacls código {proc.returncode})"]
    return []


def _read_marker(marker: Path) -> str | None:
    try:
        text = marker.read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return None
    return text if _GUID_RE.fullmatch(text) else None


def _prepare_dest(conn: sqlite3.Connection, dest_dir: Path, new_volume: bool) -> tuple[str, list[str]]:
    """Confere/cria a pasta e o marcador; devolve (GUID, notas)."""
    disk = _disk(dest_dir)
    if not dest_dir.is_absolute():
        raise BackupFailed("o destino do backup não é um caminho absoluto")
    if dest_dir.anchor and not Path(dest_dir.anchor).exists():
        raise BackupFailed(f"{disk} indisponível")
    known = None if new_volume else _get(conn, VOLUME_KEY)
    had_backup = not new_volume and (known is not None or _get(conn, LAST_KEY) is not None)
    exists = dest_dir.is_dir()
    marker = dest_dir / MARKER
    found = _read_marker(marker) if exists else None
    hint = " (se trocou de disco de propósito: fin backup --diario --novo-disco)"
    if had_backup and not exists:
        log.warning("backup: a pasta %s sumiu depois de já ter tido backup", dest_dir)
        raise BackupFailed(f"{disk} não é o do backup: a pasta de backup sumiu{hint}")
    if known is not None and found != known:
        log.warning("backup: marcador %s ausente ou diferente do guardado no banco", marker)
        raise BackupFailed(f"{disk} não é o do backup: marcador ausente ou diferente{hint}")
    notes: list[str] = []
    if not exists:
        try:
            dest_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            log.warning("backup: não criou %s: %r", dest_dir, exc)
            raise BackupFailed(f"{disk} indisponível ({_exc_reason(exc)})") from None
        notes += _restrict_acl(dest_dir)
    # sem GUID no banco: adota o marcador da pasta (backup anterior a ele) ou cria um novo
    guid = str(uuid.uuid4()) if new_volume else (known or found or str(uuid.uuid4()))
    if new_volume and found is not None:  # pasta já era de outro backup: fica registrado
        log.warning("backup: --novo-disco substitui o marcador %s… de %s", found[:8], dest_dir)
        notes.append(f"marcador anterior substituído ({found[:8]}…)")
    if found != guid:
        try:
            marker.write_text(guid, encoding="ascii")
        except OSError as exc:
            log.warning("backup: não gravou o marcador %s: %r", marker, exc)
            raise BackupFailed(f"{disk} indisponível ({_exc_reason(exc)})") from None
    # --novo-disco: o GUID novo vai já para o banco; se a cópia falhar, os backups agendados
    # seguem neste disco em vez de falhar com "marcador diferente"
    if new_volume and not _save(conn, "backup_volume_id", lambda c: _set(c, VOLUME_KEY, guid)):
        raise BackupFailed("o banco não gravou o disco novo; rode de novo com --novo-disco")
    return guid, notes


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


def _invalid(path: Path) -> str | None:
    """None se o arquivo é um backup bom; senão o motivo."""
    try:
        if path.stat().st_size == 0:
            return "arquivo vazio"
        with path.open("rb") as f:
            if f.read(len(_HEADER)) != _HEADER:
                return "cabeçalho não é de SQLite"
        copy = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
        try:
            check = _quick_check(copy)
        finally:
            copy.close()
    except (OSError, sqlite3.Error) as exc:
        log.warning("backup: não deu para conferir %s: %r", path, exc)
        return f"não abriu ({type(exc).__name__})"
    return None if check == "ok" else f"quick_check: {check}"


def _quarantine(path: Path, reason: str, now_utc: datetime) -> str:
    bad = path.with_name(f"{path.name}.{now_utc:%Y%m%dT%H%M%S}.bad")  # fora do padrão da retenção
    try:
        os.replace(path, bad)
    except OSError as exc:
        log.warning("backup: não renomeou %s para .bad: %r", path, exc)
        raise BackupFailed(f"o backup de hoje está inválido ({reason}) e não deu para"
                           f" separá-lo ({_exc_reason(exc)})") from None
    log.warning("backup: %s inválido (%s); renomeado para %s e refeito", path, reason, bad.name)
    return f"o backup de hoje estava inválido ({reason}); foi separado como .bad e refeito"


def _copy(src: sqlite3.Connection, dest_dir: Path, day: date) -> Path:
    disk = _disk(dest_dir)
    try:
        free = _free_bytes(dest_dir)
    except OSError as exc:
        log.warning("backup: não leu o espaço livre de %s: %r", dest_dir, exc)
        raise BackupFailed(f"{disk} indisponível ({_exc_reason(exc)})") from None
    if free < _needed_bytes(src):
        raise BackupFailed(f"{disk} cheio")
    final = dest_dir / backup_name(day)
    tmp = dest_dir / f".{final.name}.{os.getpid()}.tmp"  # a retenção só o apaga depois de 1 dia
    before = _last_sync(src)  # antes da cópia: um sync no meio só pode deixar a cópia mais nova
    try:
        copy = sqlite3.connect(tmp)
        try:
            src.backup(copy)
            copy.execute("PRAGMA journal_mode=DELETE")
            check, copied = _quick_check(copy), _last_sync(copy)
        finally:
            copy.close()
        if check != "ok":
            raise BackupFailed(_short(f"a cópia não passou no quick_check ({check})"))
        if before is not None and (copied is None or copied < before):
            raise BackupFailed("a cópia não confere com o banco (último sync mais antigo)")
        os.replace(tmp, final)
    except (sqlite3.Error, OSError) as exc:
        log.warning("backup: falha ao copiar para %s: %r", tmp, exc)
        raise BackupFailed(f"{disk} cheio" if _is_full(exc)
                           else f"erro ao copiar ({_exc_reason(exc)})") from None
    finally:
        try:
            tmp.unlink(missing_ok=True)  # depois do replace já não existe
        except OSError:
            pass
    return final


# ---------------------------------------------------------------- estado e aviso

def _save(conn: sqlite3.Connection, what: str, write: Callable[[sqlite3.Connection], None]) -> bool:
    """Grava e faz commit; 1 nova tentativa curta se o banco recusar. Nunca levanta."""
    for attempt in (1, 2):
        try:
            write(conn)
            conn.commit()
            return True
        except sqlite3.Error as exc:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            log.warning("backup: não gravou %s no banco (tentativa %d de 2): %r", what, attempt, exc)
            if attempt == 1:
                time.sleep(STATE_RETRY_S)
    log.error("backup: %s ficou sem gravar no banco; o arquivo de backup não depende disso", what)
    return False


def _mark_done(conn: sqlite3.Connection, when: datetime, today: date, guid: str,
               note: str | None, copied: bool) -> None:
    """`copied`: cópia nova agora (status ok); False = o arquivo do dia já existia (ja_feito)."""
    last = _parse(_get(conn, LAST_KEY))
    if copied or last is None or last.astimezone(LOCAL_TZ).date() < today:
        _set(conn, LAST_KEY, _iso(when))
    _set(conn, VOLUME_KEY, guid)
    _delete(conn, ERROR_KEY, WARNED_KEY, STALE_WARNED_KEY)  # nova falha volta a avisar na hora
    if note:
        _set(conn, NOTE_KEY, note)
    elif copied:  # só um backup novo sem nota limpa a anterior; ja_feito e falha a preservam
        _delete(conn, NOTE_KEY)


def _keep_note(conn: sqlite3.Connection, note: str | None) -> None:
    if note:
        _set(conn, NOTE_KEY, note)


def _record_failure(conn: sqlite3.Connection, reason: str, today: date, now_utc: datetime) -> bool:
    """Grava `backup_error`; enfileira o aviso se o último foi há 7 dias ou mais. True se avisou."""
    _set(conn, ERROR_KEY, json.dumps({"at": _iso(now_utc), "day": today.isoformat(),
                                      "reason": reason}, ensure_ascii=False))
    if _recent(conn, WARNED_KEY, now_utc) or _recent(conn, STALE_WARNED_KEY, now_utc):
        return False
    _outbox(conn, f"⚠️ O backup de hoje falhou: {reason}.\n"
                  "O sync e o bot seguem normais. Se continuar falhando, aviso de novo daqui a 7"
                  " dias; o detalhe aparece em /status.", now_utc)
    _set(conn, WARNED_KEY, _iso(now_utc))
    return True


def daily_backup(db_path: Path, dest_dir: Path | str, today: date, *,
                 now_utc: datetime | None = None,
                 checkpoint_timeout_ms: int = CHECKPOINT_TIMEOUT_MS,
                 new_volume: bool = False) -> BackupResult:
    """Backup do dia em `dest_dir/fin-AAAA-MM-DD.db`. Nunca levanta.

    `new_volume=True` (`--novo-disco`) aceita uma pasta/disco novo: esquece o marcador antigo.
    """
    now_utc = now_utc or datetime.now(timezone.utc)
    dest_dir = Path(dest_dir)
    try:
        conn = connect(db_path)
    except sqlite3.Error as exc:
        log.error("backup: o banco não abriu: %r", exc)
        return BackupResult("falhou", error=_short(f"o banco não abriu ({_exc_reason(exc)})"),
                            state_saved=False)
    try:
        return _daily(conn, dest_dir, today, now_utc, checkpoint_timeout_ms, new_volume)
    finally:
        conn.close()


def _daily(conn: sqlite3.Connection, dest_dir: Path, today: date, now_utc: datetime,
           checkpoint_timeout_ms: int, new_volume: bool) -> BackupResult:
    result = BackupResult("falhou")
    verified = False  # destino conferido (é o disco do backup): só aí mexe em arquivos dele
    try:
        guid, result.notes = _prepare_dest(conn, dest_dir, new_volume)
        verified = True
        final = dest_dir / backup_name(today)
        done_at, status = now_utc, "ok"
        if final.is_file():  # o segundo sync do dia não copia de novo, se o arquivo está bom
            bad = _invalid(final)
            if bad is None:
                done_at = datetime.fromtimestamp(final.stat().st_mtime, timezone.utc)
                status = "ja_feito"
            else:
                result.notes.append(_quarantine(final, bad, now_utc))
        if status == "ok":
            conn.execute(f"PRAGMA busy_timeout={int(checkpoint_timeout_ms)}")
            result.checkpoint_busy = _checkpoint(conn)
            conn.execute("PRAGMA busy_timeout=5000")
            _copy(conn, dest_dir, today)
    except (BackupFailed, sqlite3.Error, OSError) as exc:
        if not isinstance(exc, BackupFailed):
            log.warning("backup: erro inesperado: %r", exc)
        reason = _short(str(exc) if isinstance(exc, BackupFailed) else _exc_reason(exc))
        log.warning("backup do dia falhou: %s", reason)
        if verified:  # temporário velho de um backup interrompido sai mesmo com falha
            _apply_prune(result, _safe_prune(dest_dir, today, now_utc.timestamp(), only_tmp=True))
        note = _note(result)
        warned: list[bool] = []
        result.error = reason

        def write(c: sqlite3.Connection) -> None:
            warned.append(_record_failure(c, reason, today, now_utc))
            _keep_note(c, note)

        result.state_saved = _save(conn, "backup_error", write)
        result.warned = result.state_saved and bool(warned) and warned[-1]
        return result
    result.status, result.path = status, final
    _apply_prune(result, _safe_prune(dest_dir, today, now_utc.timestamp()))
    note = _note(result)
    result.state_saved = _save(conn, "last_backup_at", lambda c: _mark_done(
        c, done_at, today, guid, note, copied=status == "ok"))
    return result


def _apply_prune(result: BackupResult, pruned: PruneResult) -> None:
    result.pruned, result.prune_failures = pruned.removed, pruned.failures
    if pruned.failures:
        result.notes.append(f"a retenção não conseguiu ler ou apagar {pruned.failures}"
                            " arquivo(s) na pasta de backup")


def _safe_prune(dest_dir: Path, today: date, now_ts: float, *, only_tmp: bool = False) -> PruneResult:
    """A retenção nunca derruba o backup: erro de acesso/E/S vira falha contada (e nota)."""
    try:
        return prune(dest_dir, today, now_ts, only_tmp=only_tmp)
    except OSError as exc:
        log.warning("backup: retenção interrompida em %s: %r", dest_dir, exc)
        return PruneResult(failures=1)


def _note(result: BackupResult) -> str | None:
    """Notas desta execução, numa linha (ficam no status até um backup novo sem nota)."""
    return _short("; ".join(result.notes)) if result.notes else None


# ---------------------------------------------------------------- retenção

def _is_file(p: Path, out: PruneResult) -> bool:
    """is_file() que não levanta: acesso negado/E/S conta como falha e o arquivo fica."""
    try:
        return p.is_file()
    except OSError as exc:
        log.warning("backup: retenção não leu %s: %r", p, exc)
        out.failures += 1
        return False


def prune(dest_dir: Path, today: date, now_ts: float | None = None, *,
          only_tmp: bool = False) -> PruneResult:
    """Retenção: os 7 backups mais recentes + o último de cada uma das 4 semanas ISO anteriores
    (o de domingo, quando existe). Só olha arquivos `fin-AAAA-MM-DD.db` com data válida e não
    futura. Também apaga temporários `.fin-*.tmp` com mais de 1 dia e `.bad` além dos 3 mais
    novos ou com mais de 30 dias (pelo carimbo no nome); o resto da pasta não é tocado.

    `only_tmp=True` (backup que falhou): só os temporários velhos."""
    now_ts = time.time() if now_ts is None else now_ts
    out = PruneResult()
    try:
        entries = list(Path(dest_dir).iterdir())
    except OSError as exc:
        log.warning("backup: retenção não listou %s: %r", dest_dir, exc)
        out.failures += 1
        return out
    dated: dict[date, Path] = {}
    stale_tmp: list[Path] = []
    bad: list[tuple[datetime, Path]] = []
    for p in entries:
        if _TMP_RE.fullmatch(p.name):
            try:
                if p.is_file() and now_ts - p.stat().st_mtime > TMP_MAX_AGE_S:
                    stale_tmp.append(p)
            except OSError as exc:
                log.warning("backup: retenção não leu %s: %r", p, exc)
                out.failures += 1
            continue
        if only_tmp:
            continue
        b = _BAD_RE.fullmatch(p.name)
        if b is not None:
            try:
                stamp = datetime.strptime(b.group(1), "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            if _is_file(p, out):
                bad.append((stamp, p))
            continue
        m = _NAME_RE.fullmatch(p.name)
        if m is None or not _is_file(p, out):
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
    keep.update([d for d in latest_of_week.values() if d not in keep][:WEEKLY_KEEP])
    bad.sort(reverse=True)
    now = datetime.fromtimestamp(now_ts, timezone.utc)
    old_bad = [p for i, (stamp, p) in enumerate(bad) if i >= BAD_KEEP or now - stamp > BAD_MAX_AGE]
    for p in [dated[d] for d in days if d not in keep] + stale_tmp + old_bad:
        try:
            p.unlink()
        except OSError as exc:
            log.warning("backup: retenção não apagou %s: %r", p, exc)
            out.failures += 1
            continue
        out.removed.append(p.name)
    out.removed.sort()
    return out


# ---------------------------------------------------------------- backup parado (vigia)

def _has_data(conn: sqlite3.Connection) -> bool:
    return bool(conn.execute("SELECT EXISTS(SELECT 1 FROM sync_runs)"
                             " OR EXISTS(SELECT 1 FROM accounts)").fetchone()[0])


def stale_reason(conn: sqlite3.Connection, now_utc: datetime) -> str | None:
    """Motivo do alarme de backup parado (None = em dia, ou banco ainda vazio)."""
    last = _parse(_get(conn, LAST_KEY))
    if last is None:
        return "nenhum backup feito ainda" if _has_data(conn) else None
    if now_utc - last > STALE_AFTER:
        return f"o último é de {_local(_iso(last))}, há mais de 48 h"
    return None


def check_stale(conn: sqlite3.Connection, now_utc: datetime) -> bool:
    """Chamado pelo vigia (roda mesmo se o sync ou o `fin backup` falham ou nem rodam).

    Enfileira "backup parado" no máximo 1 vez a cada 7 dias, e não repete se o aviso de falha
    do backup saiu nesse período. Banco com dados e nenhum backup: espera 48 h a partir da
    primeira vez que viu isso (o primeiro backup roda logo depois do vigia). Não faz commit.
    """
    reason = stale_reason(conn, now_utc)
    if reason is None:
        return False
    if _get(conn, LAST_KEY) is None:
        since = _parse(_get(conn, WATCH_KEY))
        if since is None:
            _set(conn, WATCH_KEY, _iso(now_utc))
            return False
        if now_utc - since < STALE_AFTER:
            return False
    if _recent(conn, STALE_WARNED_KEY, now_utc) or _recent(conn, WARNED_KEY, now_utc):
        return False
    _outbox(conn, f"⚠️ O backup do banco está parado: {reason}.\n"
                  "Confira o disco do backup e rode fin backup --diario no PC; o detalhe aparece"
                  " em /status. Aviso de novo daqui a 7 dias se continuar assim.", now_utc)
    _set(conn, STALE_WARNED_KEY, _iso(now_utc))
    return True


# ---------------------------------------------------------------- leitura (status)

def backup_status(conn: sqlite3.Connection, now_utc: datetime | None = None) -> dict:
    now_utc = now_utc or datetime.now(timezone.utc)
    raw = _get(conn, ERROR_KEY)
    try:
        error = json.loads(raw) if raw else None
    except ValueError:
        error = None
    if raw and not isinstance(error, dict):
        error = {"reason": raw}
    return {"last_backup_at": _get(conn, LAST_KEY), "error": error,
            "stale": stale_reason(conn, now_utc), "note": _get(conn, NOTE_KEY)}


def _local(iso: str | None) -> str:
    dt = _parse(iso)
    if dt is None:
        return iso or "-"
    return dt.astimezone(LOCAL_TZ).strftime("%d/%m/%Y %H:%M")


def describe(conn: sqlite3.Connection, now_utc: datetime | None = None) -> list[str]:
    """Linhas em texto puro para `fin status` e /status: a 1ª é informativa, as outras avisos."""
    st = backup_status(conn, now_utc)
    last = st["last_backup_at"]
    lines = [f"Último backup: {_local(last)}" if last else "Último backup: nenhum ainda"]
    if st["stale"]:
        lines.append(f"Backup parado: {st['stale']}")
    if st["error"]:
        err = st["error"]
        try:
            when = date.fromisoformat(err["day"]).strftime("%d/%m/%Y")
        except (KeyError, TypeError, ValueError):
            when = _local(err.get("at"))
        lines.append(f"O backup de {when} falhou: {err.get('reason', '?')}")
    if st["note"]:
        lines.append(f"Nota do backup: {st['note']}")
    return lines
