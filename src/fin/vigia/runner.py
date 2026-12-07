"""Execução do Vigia: roda as regras, deduplica por key e enfileira na outbox. Não faz commit."""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from fin.fmt import format_brl
from fin.invest import plan as invest_plan
from fin.vigia.config import VigiaConfig
from fin.vigia.rules import ALL_RULES, Candidate, recurrences

_TZ = ZoneInfo("America/Sao_Paulo")
_BASELINE_KEY = "vigia_baseline_at"
_INVENTORY_DAYS = 45
_BUTTON_LABEL = "Normal, não avisar mais"


@dataclass
class VigiaReport:
    baseline: bool
    new: int
    queued: int
    digest: int
    suppressed: int


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def schedule_time(now_utc: datetime, urgency: str, cfg: VigiaConfig) -> datetime:
    """Quando enviar (UTC): urgente sai já; o resto respeita o horário de silêncio local."""
    if urgency == "urgent":
        return now_utc
    local = now_utc.astimezone(_TZ)
    if cfg.quiet_end <= local.hour < cfg.quiet_start:
        return now_utc
    target = local.replace(hour=cfg.quiet_end, minute=0, second=0, microsecond=0)
    if local.hour >= cfg.quiet_start:
        target += timedelta(days=1)
    return target.astimezone(timezone.utc)


def _enqueue(conn: sqlite3.Connection, text: str, buttons: list | None, not_before: datetime,
             now_utc: datetime, urgency: str) -> int:
    cur = conn.execute(
        "INSERT INTO outbox(text, buttons_json, not_before, created_at, urgency)"
        " VALUES (?, ?, ?, ?, ?)",
        (text, json.dumps(buttons) if buttons is not None else None, _iso(not_before),
         _iso(now_utc), urgency))
    return cur.lastrowid


def _inventory_text(items: list[dict]) -> str:
    if not items:
        return ("👀 Vigia ligado. Não achei cobranças recorrentes."
                " Daqui pra frente só aviso o que for novo.")
    lines = ["👀 Vigia ligado. Cobranças recorrentes que você já tem:"]
    for r in items:
        lines.append(f"• {r['label']}: {format_brl(r['monthly_cents'])}/mês ·"
                     f" {format_brl(r['annual_cents'])} em 12 meses")
    total = sum(r["annual_cents"] for r in items)
    lines.append(f"Total: {format_brl(total)}/ano. Daqui pra frente só aviso o que for novo.")
    return "\n".join(lines)


def _insert_alert(conn: sqlite3.Connection, c: Candidate, status: str,
                  now_utc: datetime) -> sqlite3.Cursor:
    return conn.execute(
        "INSERT OR IGNORE INTO alerts(key, rule, target, urgency, text, status, silenceable,"
        " created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (c.key, c.rule, c.target, c.urgency, c.text, status, int(c.silenceable), _iso(now_utc)))


def _process_new(conn: sqlite3.Connection, c: Candidate, now_utc: datetime,
                 cfg: VigiaConfig, report: VigiaReport) -> None:
    """Grava um candidato novo (key inédita) já com o destino certo."""
    cur = _insert_alert(conn, c, 'pending_digest', now_utc)
    if cur.rowcount == 0:
        return
    alert_id = cur.lastrowid
    report.new += 1
    muted = c.silenceable and conn.execute(
        "SELECT 1 FROM alert_suppressions WHERE rule = ? AND target = ?",
        (c.rule, c.target)).fetchone()
    if muted:
        conn.execute("UPDATE alerts SET status = 'suppressed' WHERE id = ?", (alert_id,))
        report.suppressed += 1
    elif c.urgency in ("urgent", "immediate"):
        buttons = [[[_BUTTON_LABEL, f"sup:{alert_id}"]]] if c.silenceable else None
        outbox_id = _enqueue(conn, c.text, buttons, schedule_time(now_utc, c.urgency, cfg),
                             now_utc, c.urgency)
        conn.execute("UPDATE alerts SET status = 'queued', outbox_id = ? WHERE id = ?",
                     (outbox_id, alert_id))
        report.queued += 1
    else:
        report.digest += 1


def run_vigia(conn: sqlite3.Connection, now_utc: datetime,
              cfg: VigiaConfig = VigiaConfig()) -> VigiaReport:
    today = now_utc.astimezone(_TZ).date()
    for text in invest_plan.verify(conn, now_utc):  # compras marcadas como feitas (E7)
        _enqueue(conn, text, None, schedule_time(now_utc, "immediate", cfg), now_utc, "immediate")
    first = conn.execute("SELECT 1 FROM app_state WHERE key = ?",
                         (_BASELINE_KEY,)).fetchone() is None
    report = VigiaReport(baseline=first, new=0, queued=0, digest=0, suppressed=0)
    since = None if first else today - timedelta(days=cfg.recent_days)
    candidates = [c for rule in ALL_RULES for c in rule(conn, today, cfg, since)]
    if not first:
        for c in candidates:
            _process_new(conn, c, now_utc, cfg, report)
        return report

    # Base inicial: histórico vira baseline; conexão (erro, aviso, renovação) e fatura
    # vencendo são estado atual e saem.
    for c in candidates:
        if c.urgency == "urgent" or c.rule in ("connection", "bill_due"):
            _process_new(conn, c, now_utc, cfg, report)
        else:
            _insert_alert(conn, c, 'baseline', now_utc)
    cutoff = (today - timedelta(days=_INVENTORY_DAYS)).isoformat()
    items = [r for r in recurrences(conn, today, cfg) if r["last_date"][:10] >= cutoff]
    _enqueue(conn, _inventory_text(items), None, schedule_time(now_utc, "immediate", cfg),
             now_utc, "immediate")
    conn.execute("INSERT INTO app_state(key, value) VALUES (?, ?)", (_BASELINE_KEY, _iso(now_utc)))
    return report
