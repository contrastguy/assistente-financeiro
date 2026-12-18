"""Batimento do bot, aviso "voltei" e catch-up do fin-sync (E9.0 T5; spec §c, E11 e E12).

- `beat`: grava `app_state.bot_heartbeat` (UTC), no máximo 1 vez por minuto.
- `on_start`: na subida do bot, se o último batimento tem mais de 30 min, enfileira (source
  'sistema', texto puro, sem validade) "Fiquei fora das 18:15 às 06:47." e já grava o batimento
  novo na mesma transação: 1 aviso por subida, e um reinício logo depois não repete o aviso.
  No silêncio (22h–7h) o `not_before` vai para o fim do silêncio (07:00).
- `maybe_catchup`: última coleta boa há mais de 26 h, fora do silêncio, sem `fin sync` rodando e
  sem disparo nas últimas 6 h (`app_state.sync_catchup_at`) -> dispara a tarefa `fin-sync` pelo
  executor injetado (nos testes, falso). O carimbo é gravado e commitado ANTES do disparo:
  nenhuma transação fica aberta durante o subprocess, e um disparo que falha também conta para
  as 6 h (não vira um disparo por rodada).

Nunca chama a rede. Erros de banco sobem (o laço do bot faz rollback e backoff).
"""
from __future__ import annotations

import logging
import os
import sqlite3
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

from fin.normalize import LOCAL_TZ
from fin.singleton import AlreadyRunning, InstanceLock, read_pid
from fin.vigia.config import VigiaConfig

log = logging.getLogger(__name__)

HEARTBEAT_KEY = "bot_heartbeat"
CATCHUP_KEY = "sync_catchup_at"
BEAT_EVERY = timedelta(minutes=1)
AWAY_AFTER = timedelta(minutes=30)
STALE_SYNC_AFTER = timedelta(hours=26)
CATCHUP_EVERY = timedelta(hours=6)
TASK_NAME = "fin-sync"
SCHTASKS_TIMEOUT_S = 30

Runner = Callable[[], bool]


@dataclass(frozen=True)
class Catchup:
    """O que o bot precisa para o catch-up: disparar a tarefa e saber se o sync já roda."""
    runner: Runner
    sync_running: Callable[[], bool]


def _utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _iso(dt: datetime) -> str:
    return _utc(dt).isoformat(timespec="seconds")


def _parse(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return _utc(datetime.fromisoformat(value))
    except ValueError:
        return None


def _get(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def _set(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT INTO app_state(key, value) VALUES (?, ?)"
                 " ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))


def is_quiet(now: datetime, cfg: VigiaConfig = VigiaConfig()) -> bool:
    """Silêncio 22h–7h, a mesma regra de `telegram/delivery.is_quiet` (fin/quiet.py é da P1)."""
    return not (cfg.quiet_end <= _utc(now).astimezone(LOCAL_TZ).hour < cfg.quiet_start)


def next_allowed(now: datetime, cfg: VigiaConfig = VigiaConfig()) -> datetime:
    """`now` fora do silêncio; no silêncio, o próximo `quiet_end` (07:00 local), em UTC."""
    if not is_quiet(now, cfg):
        return _utc(now)
    local = _utc(now).astimezone(LOCAL_TZ)
    day = local.date() if local.hour < cfg.quiet_end else local.date() + timedelta(days=1)
    return datetime.combine(day, time(cfg.quiet_end), tzinfo=LOCAL_TZ).astimezone(timezone.utc)


def beat(conn: sqlite3.Connection, now: datetime) -> bool:
    """Grava o batimento se o último tem 1 min ou mais (ou está no futuro: o relógio voltou)."""
    last = _parse(_get(conn, HEARTBEAT_KEY))
    now = _utc(now)
    if last is not None and timedelta(0) <= now - last < BEAT_EVERY:
        return False
    _set(conn, HEARTBEAT_KEY, _iso(now))
    conn.commit()
    return True


def away_text(since: datetime, until: datetime) -> str:
    a, b = _utc(since).astimezone(LOCAL_TZ), _utc(until).astimezone(LOCAL_TZ)
    if b - a < timedelta(hours=24):   # "das 18:15 às 06:47" não é ambíguo abaixo de 24 h
        return f"Fiquei fora das {a:%H:%M} às {b:%H:%M}."
    return f"Fiquei fora das {a:%H:%M} de {a:%d/%m} às {b:%H:%M} de {b:%d/%m}."


def on_start(conn: sqlite3.Connection, now: datetime,
             cfg: VigiaConfig = VigiaConfig()) -> str | None:
    """Na subida: devolve o texto do "voltei" enfileirado (ou None) e grava o batimento.

    Uma transação só (BEGIN IMMEDIATE): o aviso e o batimento novo entram juntos ou nenhum.
    Sem batimento anterior (banco novo) ou batimento no futuro: nenhum aviso.
    """
    now = _utc(now)
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        last = _parse(_get(conn, HEARTBEAT_KEY))
        text = None
        if last is not None and now - last > AWAY_AFTER:
            text = away_text(last, now)
            # texto puro e sem expires_at: não depende do filtro do R6 no flush_outbox
            conn.execute(
                "INSERT INTO outbox(text, not_before, created_at, urgency, source)"
                " VALUES (?, ?, ?, 'immediate', 'sistema')",
                (text, _iso(next_allowed(now, cfg)), _iso(now)))
        _set(conn, HEARTBEAT_KEY, _iso(now))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    if text:
        log.info("bot voltou depois de %s min fora", int((now - last).total_seconds() // 60))
    return text


def last_good_sync(conn: sqlite3.Connection) -> tuple[bool, datetime | None]:
    """(há alguma coleta registrada, fim da última coleta boa de qualquer item)."""
    any_run, last_ok = conn.execute(
        "SELECT EXISTS(SELECT 1 FROM sync_runs),"
        " (SELECT MAX(finished_at) FROM sync_runs WHERE ok = 1)").fetchone()
    return bool(any_run), _parse(last_ok)


def maybe_catchup(conn: sqlite3.Connection, now: datetime, runner: Runner, *,
                  sync_running: Callable[[], bool] = lambda: False,
                  cfg: VigiaConfig = VigiaConfig()) -> bool:
    """Dispara o fin-sync se a coleta está velha. Devolve True se disparou (ou tentou)."""
    now = _utc(now)
    if is_quiet(now, cfg):
        return False
    any_run, last_ok = last_good_sync(conn)
    if not any_run:   # banco sem nenhuma coleta (instalação nova): a tarefa agendada cuida
        return False
    if last_ok is not None and now - last_ok <= STALE_SYNC_AFTER:
        return False
    stamp = _parse(_get(conn, CATCHUP_KEY))
    if stamp is not None and timedelta(0) <= now - stamp < CATCHUP_EVERY:
        return False   # carimbo no futuro (relógio voltou) não segura o catch-up
    if sync_running():
        return False
    _set(conn, CATCHUP_KEY, _iso(now))
    conn.commit()   # nada pendente durante o subprocess
    try:
        ok = bool(runner())
    except Exception as err:  # noqa: BLE001 - o disparo nunca derruba o bot
        log.warning("catch-up do fin-sync falhou (%s)", type(err).__name__)
        return True
    age = "nunca" if last_ok is None else f"{int((now - last_ok).total_seconds() // 3600)} h"
    if ok:
        log.info("catch-up do fin-sync disparado (última coleta boa: %s)", age)
    else:   # o executor já registrou o código de saída; aqui só o contexto
        log.warning("catch-up do fin-sync não disparou (última coleta boa: %s)", age)
    return True


def schtasks_runner(task: str = TASK_NAME) -> Runner:
    """Executor real: `schtasks /Run /TN fin-sync` (caminho absoluto, sem shell, com timeout).

    O bot só dispara se `sync_running` diz que não há `fin sync` vivo; se mesmo assim dois
    coincidirem, o segundo sai com código 3 pela trava `sync.lock` (não coleta em dobro).
    """
    exe = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "schtasks.exe"

    def run() -> bool:
        done = subprocess.run([str(exe), "/Run", "/TN", task], capture_output=True,
                              timeout=SCHTASKS_TIMEOUT_S, check=False)
        if done.returncode != 0:   # só o código: stdout/stderr do schtasks não vão para o log
            log.warning("schtasks /Run /TN %s falhou (código %s)", task, done.returncode)
        return done.returncode == 0

    return run


def sync_running(db_path: Path | str) -> bool:
    """`fin sync` vivo segura `<pasta do banco>/sync.lock` (singleton.py).

    Trava solta zera o arquivo, então arquivo vazio = não está rodando, sem tocar na trava.
    Só com PID no arquivo (sync vivo ou morto à força) testa a trava, e a solta na hora.
    """
    path = Path(db_path).parent / "sync.lock"
    if read_pid(path) is None:
        return False
    probe = InstanceLock(path)
    try:
        probe.acquire()
    except AlreadyRunning:
        return True
    probe.release()
    return False
