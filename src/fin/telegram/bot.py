"""Laço do bot: long polling, handlers, resumo diário e entrega da outbox."""
from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import datetime, timezone

from fin.config import TelegramSettings
from fin.db import connect, migrate
from fin.telegram.client import TelegramClient, TelegramError
from fin.telegram.delivery import build_digest, flush_outbox
from fin.telegram.handlers import handle_update
from fin.vigia.config import VigiaConfig
from fin.vigia.runner import _TZ

log = logging.getLogger("fin.bot")

_OFFSET_KEY = "telegram_offset"
_BACKOFF_MIN = 5
_BACKOFF_MAX = 300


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
                  cfg: VigiaConfig = VigiaConfig(), poll_timeout: int = 25) -> None:
    """Uma rodada: busca updates, trata cada um, avança o offset e entrega a outbox.

    Update com erro inesperado é descartado (rollback) e pulado: o offset avança mesmo assim,
    para não travar o bot. `TelegramError` do get_updates propaga para o laço.
    """
    today = now_utc.astimezone(_TZ).date()
    updates = client.get_updates(_read_offset(conn), poll_timeout)
    for update in updates:
        update_id = update["update_id"]
        try:
            handle_update(conn, client, chat_id, update, today, now_utc)
        except Exception as exc:  # noqa: BLE001 - log só com tipo e id, nunca o conteúdo
            conn.rollback()
            log.error("update %s descartado: %s", update_id, type(exc).__name__)
        _write_offset(conn, update_id + 1)
        conn.commit()
    build_digest(conn, now_utc, cfg)
    flush_outbox(conn, client, chat_id, now_utc)
    conn.commit()


def run_bot(settings: TelegramSettings, client=None,
            clock: Callable[[], datetime] = _utc_now,
            sleep: Callable[[float], None] = time.sleep,
            max_iterations: int | None = None) -> None:
    """Laço infinito (ou `max_iterations` rodadas). Erro da API: log sem token e backoff."""
    logging.getLogger("httpx").setLevel(logging.WARNING)  # a URL do httpx contém o token
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    client = client or TelegramClient(settings.token)
    conn = connect(settings.db_path)
    try:
        migrate(conn)
        backoff = _BACKOFF_MIN
        done = 0
        while max_iterations is None or done < max_iterations:
            done += 1
            try:
                bot_iteration(conn, client, settings.chat_id, clock())
            except TelegramError as err:
                conn.rollback()
                wait = err.retry_after or backoff
                log.error("erro do Telegram (%s); nova tentativa em %ss", err, wait)
                sleep(wait)
                backoff = min(backoff * 2, _BACKOFF_MAX)
            else:
                backoff = _BACKOFF_MIN
    finally:
        conn.close()
