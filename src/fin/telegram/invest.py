"""/perfil, /carteira e /investir no Telegram, com os botões deles.

O questionário não guarda nada até o Salvar: as respostas viajam no próprio botão
(`pf:<respostas>`). Nenhum botão daqui compra nada.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections.abc import Callable
from datetime import date, datetime

from fin.fmt import format_brl
from fin.invest import allocation as A
from fin.invest import plan as PL
from fin.invest import profile as P
from fin.telegram.client import TelegramError
from fin.telegram.delivery import split_text
from fin.vigia.config import VigiaConfig
from fin.vigia.runner import _iso, schedule_time

log = logging.getLogger("fin.invest")

COMMANDS = ("/perfil", "/carteira", "/investir")
_AUTO_KEY, _AUTO_MONTH_KEY = "invest_auto_cents", "invest_auto_month"
_USAGE = ("Diga quanto: /investir 1000\n"
          "Todo mês, depois do fechamento: /investir auto 500 (desligar: /investir auto off)")


def _send(client, chat_id: int, text: str, buttons=None) -> None:
    parts = split_text(text)
    for i, part in enumerate(parts):
        client.send_message(chat_id, part, buttons if i == len(parts) - 1 else None)


def parse_money(text: str) -> int | None:
    """"1000", "1.000", "R$ 2.500,00", "1000.5" → centavos."""
    raw = text.strip().lower().removeprefix("r$").strip().replace(" ", "")
    if "," in raw:
        raw = raw.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"\d{1,3}(\.\d{3})+", raw):
        raw = raw.replace(".", "")
    if not re.fullmatch(r"\d{1,12}(\.\d{1,2})?", raw):
        return None
    return round(float(raw) * 100)


# --- envio mensal ---

def auto_amount(conn: sqlite3.Connection) -> int | None:
    row = conn.execute("SELECT value FROM app_state WHERE key = ?", (_AUTO_KEY,)).fetchone()
    return int(row[0]) if row else None


def set_auto(conn: sqlite3.Connection, cents: int | None) -> None:
    if cents is None:
        conn.execute("DELETE FROM app_state WHERE key = ?", (_AUTO_KEY,))
        return
    conn.execute("INSERT INTO app_state(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET"
                 " value = excluded.value", (_AUTO_KEY, str(cents)))


def monthly(conn: sqlite3.Connection, today: date, now_utc: datetime,
            cfg: VigiaConfig = VigiaConfig()) -> bool:
    """Enfileira o plano do mês (uma vez) se o envio está ligado. Chamado após o fechamento."""
    amount = auto_amount(conn)
    month = today.strftime("%Y-%m")
    done = conn.execute("SELECT value FROM app_state WHERE key = ?", (_AUTO_MONTH_KEY,)).fetchone()
    if amount is None or (done and done[0] == month) or P.current(conn) is None:
        return False
    plan = PL.build(conn, amount, today)
    pid = PL.save(conn, plan, now_utc, "mensal")
    conn.execute("INSERT INTO outbox(text, buttons_json, not_before, created_at, urgency)"
                 " VALUES (?, ?, ?, ?, 'immediate')",
                 (PL.render(plan), json.dumps(PL.buttons(pid)),
                  _iso(schedule_time(now_utc, "immediate", cfg)), _iso(now_utc)))
    conn.execute("INSERT INTO app_state(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET"
                 " value = excluded.value", (_AUTO_MONTH_KEY, month))
    return True


# --- questionário ---

def _question(client, chat_id: int, answers: str) -> None:
    q = P.QUESTIONS[len(answers)]
    _send(client, chat_id, f"Pergunta {len(answers) + 1}/{len(P.QUESTIONS)}: {q.text}",
          [[(option, f"pf:{answers}{i}")] for i, option in enumerate(q.options)])


def _describe(level: str, score: int, horizon: int) -> str:
    return (f"Perfil {level} ({score}/15). Alvo de longo prazo:"
            f" {PL.target_line(A.target(level, horizon))}")


def _result(client, chat_id: int, answers: str) -> None:
    values = [int(a) for a in answers]
    result = P.evaluate(values)
    text = _describe(result.level, result.score, values[0])
    if result.cap:
        text += f"\nFiquei em {result.level} porque {result.cap}."
    _send(client, chat_id, text + "\n\nSalvar?",
          [[("Salvar perfil ✅", f"pfs:{answers}")], [("Refazer", "pf:"), ("Cancelar", "pfx")]])


# --- comandos ---

def command(conn: sqlite3.Connection, client, chat_id: int, text: str, today: date,
            now_utc: datetime, commit: Callable[[], None]) -> None:
    words = text.split()
    name, args = words[0].split("@")[0].lower(), words[1:]
    if name == "/perfil":
        profile = P.current(conn)
        if profile is None:
            _question(client, chat_id, "")
        else:
            _send(client, chat_id, _describe(profile.level, profile.score, profile.horizon),
                  [[("Refazer o questionário", "pf:")]])
    elif name == "/carteira":
        _send(client, chat_id, PL.portfolio_text(conn, today))
    elif args and args[0].lower() == "auto":
        _auto(conn, client, chat_id, " ".join(args[1:]), commit)
    elif not args:
        pending = conn.execute(
            "SELECT p.id FROM invest_plans p WHERE p.status = 'approved' AND EXISTS (SELECT 1 FROM"
            " invest_items i WHERE i.plan_id = p.id AND i.status = 'pending')"
            " ORDER BY p.id DESC LIMIT 1").fetchone()
        if pending:
            body, buttons = PL.checklist(conn, pending[0])
            _send(client, chat_id, body, buttons)
        else:
            _send(client, chat_id, _USAGE)
    else:
        amount = parse_money(" ".join(args))
        if amount is None:
            _send(client, chat_id, _USAGE)
            return
        _propose(conn, client, chat_id, amount, today, now_utc, commit)


def _propose(conn, client, chat_id: int, amount: int, today: date, now_utc: datetime,
             commit: Callable[[], None], exclude=()) -> None:
    try:
        plan = PL.build(conn, amount, today, exclude)
    except PL.PlanError as err:
        _send(client, chat_id, str(err))
        return
    pid = PL.save(conn, plan, now_utc)
    commit()
    _send(client, chat_id, PL.render(plan), PL.buttons(pid))


def _auto(conn, client, chat_id: int, arg: str, commit: Callable[[], None]) -> None:
    if arg.lower() in ("off", "desligar"):
        set_auto(conn, None)
        commit()
        _send(client, chat_id, "Envio mensal do plano desligado.")
        return
    amount = parse_money(arg)
    if amount is None or not PL.MIN_CENTS <= amount <= PL.MAX_CENTS:
        current = auto_amount(conn)
        state = f"ligado, {format_brl(current)} por mês" if current else "desligado"
        _send(client, chat_id, f"Envio mensal: {state}.\n{_USAGE}")
        return
    _send(client, chat_id,
          f"Ligar o envio do plano de {format_brl(amount)} todo mês, depois do fechamento? Você"
          " ainda aprova cada plano.", [[("Ligar ✅", f"pl:auto:{amount}")]])


# --- botões ---

def callback(conn: sqlite3.Connection, client, chat_id: int, query: dict, today: date,
             now_utc: datetime, commit: Callable[[], None]) -> None:
    data = query.get("data") or ""
    message_id = query["message"].get("message_id")
    toast = ""
    keep: list | None = None  # botões que continuam na mensagem
    questionnaire = re.fullmatch(r"(pfs?):([0-3]{0,5})", data)
    plan_button = re.fullmatch(r"pl:(ok|no|adj|done|auto):(\d{1,12})", data)
    exclude_button = re.fullmatch(r"pl:x:(\d{1,12}):(-|[a-z]+)", data)
    if data == "pfx":
        _send(client, chat_id, "Certo, nada foi salvo.")
    elif questionnaire:
        kind, answers = questionnaire.groups()
        full = len(answers) == len(P.QUESTIONS)
        if kind == "pf" and not full:
            _question(client, chat_id, answers)
        elif kind == "pf":
            _result(client, chat_id, answers)
        elif full:
            profile = P.save(conn, [int(a) for a in answers], now_utc)
            commit()
            _send(client, chat_id, "Perfil salvo. " + _describe(profile.level, profile.score,
                                                               profile.horizon)
                  + "\n\nVeja /carteira ou peça um plano: /investir 1000")
    elif exclude_button:
        _adjust(conn, client, chat_id, int(exclude_button[1]), exclude_button[2], today, now_utc,
                commit)
    elif plan_button:
        action, number = plan_button[1], int(plan_button[2])
        if action == "ok":
            toast = PL.approve(conn, number, now_utc) or "Plano aprovado."
            commit()
            if toast == "Plano aprovado.":
                body, buttons = PL.checklist(conn, number)
                _send(client, chat_id, body, buttons)
        elif action == "no":
            toast = PL.cancel(conn, number, now_utc)
            commit()
            _send(client, chat_id, toast)
        elif action == "adj":
            _ask_adjust(conn, client, chat_id, number)
            keep = PL.buttons(number)
        elif action == "done":
            toast = PL.mark_done(conn, number, now_utc)
            commit()
            row = conn.execute("SELECT plan_id FROM invest_items WHERE id = ?", (number,)).fetchone()
            if row:
                keep = PL.checklist(conn, row[0])[1] or None
        elif action == "auto" and PL.MIN_CENTS <= number <= PL.MAX_CENTS:
            set_auto(conn, number)
            commit()
            toast = f"Ligado: {format_brl(number)} por mês."
            _send(client, chat_id, toast + " Desligar: /investir auto off")
    try:
        client.answer_callback(query["id"], toast[:200])
    except TelegramError as err:  # o que foi gravado já vale
        log.warning("answerCallbackQuery falhou (status=%s)", err.status)
    if message_id is not None:
        try:
            client.edit_message_reply_markup(chat_id, message_id, keep)
        except TelegramError:
            pass


def _ask_adjust(conn, client, chat_id: int, plan_id: int) -> None:
    row = PL.get(conn, plan_id)
    profile = P.current(conn)
    if row is None or row["status"] != "proposed" or profile is None:
        _send(client, chat_id, "Esse plano já foi decidido. Mande /investir de novo.")
        return
    target = A.target(profile.level, profile.horizon, json.loads(row["excluded_json"]))
    buttons = [[(f"Sem {A.LABELS[c]}", f"pl:x:{plan_id}:{c}")]
               for c in A.CLASSES if c != "pos" and target[c]]
    buttons.append([("Voltar ao alvo completo", f"pl:x:{plan_id}:-")])
    _send(client, chat_id, "O que ajustar? O que sair vai para o pós-fixado.\n"
                           "Para mudar o valor: /investir 1500", buttons)


def _adjust(conn, client, chat_id: int, plan_id: int, cls: str, today: date, now_utc: datetime,
            commit: Callable[[], None]) -> None:
    row = PL.get(conn, plan_id)
    if row is None or row["status"] != "proposed" or (cls != "-" and cls not in A.CLASSES):
        _send(client, chat_id, "Esse plano já foi decidido. Mande /investir de novo.")
        return
    exclude = set() if cls == "-" else {*json.loads(row["excluded_json"]), cls}
    PL.cancel(conn, plan_id, now_utc)
    _propose(conn, client, chat_id, row["amount_cents"], today, now_utc, commit, exclude)
