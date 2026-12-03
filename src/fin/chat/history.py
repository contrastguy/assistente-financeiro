"""Conversa do dia (SQLite local, limpeza automática) e limite de perguntas à IA."""
from __future__ import annotations

import math
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from fin.vigia.runner import _TZ

KEEP_DAYS = 30
PER_HOUR = 15
PER_DAY = 60
PROMPT_MESSAGE_CHARS = 500


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def local_day(now_utc: datetime) -> str:
    return now_utc.astimezone(_TZ).date().isoformat()


def save_message(conn: sqlite3.Connection, role: str, text: str, now_utc: datetime) -> None:
    conn.execute("INSERT INTO chat_messages(day, role, text, created_at) VALUES (?, ?, ?, ?)",
                 (local_day(now_utc), role, text, _iso(now_utc)))


def todays_messages(conn: sqlite3.Connection, now_utc: datetime, limit: int = 10) -> list[dict]:
    """Últimas `limit` mensagens de HOJE (o dia seguinte começa do zero), em ordem cronológica."""
    rows = conn.execute(
        "SELECT role, text FROM chat_messages WHERE day = ? ORDER BY id DESC LIMIT ?",
        (local_day(now_utc), limit)).fetchall()
    return [{"role": r["role"], "text": r["text"][:PROMPT_MESSAGE_CHARS]} for r in reversed(rows)]


def purge_old(conn: sqlite3.Connection, now_utc: datetime, keep_days: int = KEEP_DAYS) -> int:
    cutoff = (now_utc.astimezone(_TZ).date() - timedelta(days=keep_days)).isoformat()
    return conn.execute("DELETE FROM chat_messages WHERE day < ?", (cutoff,)).rowcount


@dataclass(frozen=True)
class RateDecision:
    ok: bool
    retry_in_minutes: int = 0
    reason: str = ""


def check_rate(conn: sqlite3.Connection, now_utc: datetime, per_hour: int = PER_HOUR,
               per_day: int = PER_DAY) -> RateDecision:
    """Conta perguntas (ai_calls.kind='chat', inclusive as que falharam) na última hora e no dia."""
    hour_ago = _iso(now_utc - timedelta(hours=1))
    recent = [r[0] for r in conn.execute(
        "SELECT at FROM ai_calls WHERE kind = 'chat' AND at > ? ORDER BY at", (hour_ago,))]
    if len(recent) >= per_hour:
        oldest = datetime.fromisoformat(recent[len(recent) - per_hour])
        wait = math.ceil((oldest + timedelta(hours=1) - now_utc).total_seconds() / 60)
        return RateDecision(False, max(wait, 1), f"{per_hour} perguntas por hora")
    local = now_utc.astimezone(_TZ)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    today_count = conn.execute(
        "SELECT COUNT(*) FROM ai_calls WHERE kind = 'chat' AND at >= ?",
        (_iso(midnight),)).fetchone()[0]
    if today_count >= per_day:
        wait = math.ceil((midnight + timedelta(days=1) - local).total_seconds() / 60)
        return RateDecision(False, wait, f"{per_day} perguntas por dia")
    return RateDecision(True)


def record_call(conn: sqlite3.Connection, now_utc: datetime, kind: str, ok: bool,
                duration_ms: int, prompt_chars: int, reply_chars: int,
                input_tokens: int | None = None, output_tokens: int | None = None,
                cost_usd: float | None = None, error: str | None = None) -> None:
    """Registra o uso. Sem conteúdo de prompt/resposta; `error` é só o nome do tipo do erro."""
    conn.execute(
        "INSERT INTO ai_calls(at, kind, ok, duration_ms, prompt_chars, reply_chars,"
        " input_tokens, output_tokens, cost_usd, error) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (_iso(now_utc), kind, int(ok), duration_ms, prompt_chars, reply_chars, input_tokens,
         output_tokens, cost_usd, error))
