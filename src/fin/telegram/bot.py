"""Laço do bot: long polling, handlers, resumo diário e entrega da outbox."""
from __future__ import annotations

import contextlib
import logging
import sqlite3
import time
from collections.abc import Callable, Sequence
from datetime import datetime, timezone

from fin.chat import history, proposals
from fin.config import TelegramSettings
from fin.db import connect, migrate
from fin.ops import heartbeat
from fin.telegram.client import TelegramClient, TelegramError
from fin.report import service as report_service
from fin.telegram.delivery import build_digest, flush_outbox
from fin.telegram.handlers import handle_update
from fin.vigia.config import VigiaConfig
from fin.vigia.runner import _TZ

log = logging.getLogger("fin.bot")

_OFFSET_KEY = "telegram_offset"
_BACKOFF_MIN = 5
_BACKOFF_MAX = 300
# 5 min: o fin sync segura o lock de escrita durante as chamadas à Pluggy (o padrão é 5 s)
_BUSY_TIMEOUT_MS = 300_000


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _read_offset(conn) -> int | None:
    row = conn.execute("SELECT value FROM app_state WHERE key = ?", (_OFFSET_KEY,)).fetchone()
    return int(row[0]) if row else None


def _write_offset(conn, offset: int) -> None:
    conn.execute(
        "INSERT INTO app_state(key, value) VALUES (?, ?)"
        " ON CONFLICT(key) DO UPDATE SET value = excluded.value", (_OFFSET_KEY, str(offset)))


def bot_iteration(conn, client, chat_id: int, now_utc: datetime,
                  cfg: VigiaConfig = VigiaConfig(), poll_timeout: int = 25, ai=None,
                  market=None, transcriber=None, pdf_passwords: Sequence[str] = (),
                  catchup: heartbeat.Catchup | None = None) -> None:
    """Uma rodada: batimento e catch-up, updates, offset e entrega da outbox.

    Update com erro inesperado é descartado (rollback) e pulado: o offset avança mesmo assim,
    para não travar o bot. `TelegramError` do get_updates propaga para o laço.
    Nenhuma escrita fica pendente durante chamada HTTP: commit antes de cada uma.
    """
    today = now_utc.astimezone(_TZ).date()
    try:  # batimento (1x/min) e catch-up do fin-sync: nunca derrubam a rodada
        heartbeat.beat(conn, now_utc)
        if catchup is not None:
            heartbeat.maybe_catchup(conn, now_utc, catchup.runner,
                                    sync_running=catchup.sync_running, cfg=cfg)
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        log.error("batimento/catch-up falhou: %s", type(exc).__name__)
    proposals.expire_due(conn, now_utc)  # propostas vencidas (24 h) deixam de valer
    history.purge_old(conn, now_utc)  # conversa guardada por 30 dias
    conn.commit()
    if market is not None:  # dados de mercado: 1x/dia, com timeout; nunca derruba a rodada
        try:
            market(conn, now_utc, today)
        except Exception as exc:  # noqa: BLE001
            conn.rollback()
            log.error("atualização de mercado falhou: %s", type(exc).__name__)
    updates = client.get_updates(_read_offset(conn), poll_timeout)
    for update in updates:
        update_id = update["update_id"]
        try:
            handle_update(conn, client, chat_id, update, today, now_utc, conn.commit, ai=ai,
                          transcriber=transcriber, pdf_passwords=pdf_passwords)
        except Exception as exc:  # noqa: BLE001 - log só com tipo e id, nunca o conteúdo
            conn.rollback()
            log.error("update %s descartado: %s", update_id, type(exc).__name__)
        _write_offset(conn, update_id + 1)
        conn.commit()
    build_digest(conn, now_utc, cfg)
    conn.commit()
    flush_outbox(conn, client, chat_id, now_utc, conn.commit, cfg)
    conn.commit()
    report_service.deliver(conn, client, chat_id, now_utc, conn.commit, cfg)  # fechamento mensal
    conn.commit()
    if transcriber is not None:
        transcriber.release_if_idle()  # o modelo de áudio não fica na memória à toa


def run_bot(settings: TelegramSettings, client=None,
            clock: Callable[[], datetime] = _utc_now,
            sleep: Callable[[float], None] = time.sleep,
            max_iterations: int | None = None, ai=None, market=None,
            transcriber=None, pdf_passwords: Sequence[str] = (),
            catchup: heartbeat.Catchup | None = None) -> None:
    """Laço infinito (ou `max_iterations` rodadas).

    Qualquer erro de uma rodada (API do Telegram, SQLite travado pelo sync, inesperado) vira
    rollback, log sem token nem conteúdo e backoff; o laço segue. Ctrl+C (KeyboardInterrupt)
    encerra. A migração roda dentro do laço para sobreviver a um lock já no logon.
    Logo depois dela, uma vez por subida, `heartbeat.on_start` enfileira o "voltei" (se o bot
    ficou fora mais de 30 min). Banco travado ali repete na próxima rodada; outro erro só vira
    log, para um bug no aviso nunca impedir o bot de subir.
    """
    logging.getLogger("httpx").setLevel(logging.WARNING)  # a URL do httpx contém o token
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    client = client or TelegramClient(settings.token)
    conn = connect(settings.db_path)
    try:
        conn.execute(f"PRAGMA busy_timeout = {int(_BUSY_TIMEOUT_MS)}")
        migrated = False
        announced = False
        backoff = _BACKOFF_MIN
        done = 0
        while max_iterations is None or done < max_iterations:
            done += 1
            try:
                if not migrated:
                    migrate(conn)
                    migrated = True
                if not announced:
                    try:
                        heartbeat.on_start(conn, clock())
                    except sqlite3.Error:
                        raise  # banco ocupado: tenta de novo na próxima rodada
                    except Exception as exc:  # noqa: BLE001
                        log.error("aviso de volta falhou: %s", type(exc).__name__)
                    announced = True
                bot_iteration(conn, client, settings.chat_id, clock(), ai=ai, market=market,
                              transcriber=transcriber, pdf_passwords=pdf_passwords,
                              catchup=catchup)
            except TelegramError as err:  # o texto do TelegramError não tem token
                wait = err.retry_after or backoff
                log.error("erro do Telegram (%s); nova tentativa em %ss", err, wait)
            except Exception as exc:  # noqa: BLE001 - só o tipo: a mensagem pode ter conteúdo
                wait = backoff
                log.error("erro na rodada (%s); nova tentativa em %ss", type(exc).__name__, wait)
            else:
                backoff = _BACKOFF_MIN
                continue
            with contextlib.suppress(sqlite3.Error):
                conn.rollback()
            sleep(wait)
            backoff = min(backoff * 2, _BACKOFF_MAX)
    finally:
        conn.close()
