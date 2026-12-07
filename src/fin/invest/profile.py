"""Perfil de investidor: 5 perguntas, 0 a 3 pontos cada (a ordem da opção é o ponto).

0–5 conservador, 6–10 moderado, 11–15 arrojado. Travas: quem venderia tudo numa queda, ou vai usar
o dinheiro em menos de 2 anos, é conservador; prazo de 2 a 5 anos é no máximo moderado.
"""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone

LEVELS = ("conservador", "moderado", "arrojado")


@dataclass(frozen=True)
class Question:
    key: str
    text: str
    options: tuple[str, str, str, str]


QUESTIONS = (
    Question("prazo", "Quando você pretende usar a maior parte desse dinheiro?",
             ("Em menos de 2 anos", "De 2 a 5 anos", "De 5 a 10 anos", "Daqui a mais de 10 anos")),
    Question("objetivo", "O que você mais quer com ele?",
             ("Não perder", "Ganhar um pouco mais com pouco risco", "Crescer, aceitando oscilar",
              "Crescer o máximo, mesmo oscilando muito")),
    Question("queda", "Se parte dele cair 15% em um mês, o que você faz?",
             ("Vendo tudo", "Vendo uma parte", "Espero recuperar", "Compro mais")),
    Question("experiencia", "O que você já investiu?",
             ("Só poupança ou nada", "CDB, Tesouro ou fundos de renda fixa",
              "Já tive ações, FIIs ou ETFs", "Invisto em renda variável há anos")),
    Question("liquidez", "Qual a chance de precisar desse dinheiro de repente?",
             ("Alta", "Média", "Baixa", "Nenhuma: tenho outra reserva")),
)


@dataclass(frozen=True)
class Result:
    level: str
    score: int
    cap: str | None  # por que o nível ficou abaixo do que a nota daria


@dataclass(frozen=True)
class Profile:
    level: str
    score: int
    answers: tuple[int, ...]
    created_at: str

    @property
    def horizon(self) -> int:
        return self.answers[0]


def evaluate(answers: Sequence[int]) -> Result:
    if len(answers) != len(QUESTIONS) or any(a not in (0, 1, 2, 3) for a in answers):
        raise ValueError("respostas inválidas")
    score = sum(answers)
    rank = 0 if score <= 5 else 1 if score <= 10 else 2
    cap = None
    if answers[2] == 0 and rank > 0:
        rank, cap = 0, "você disse que iria vender tudo numa queda"
    elif answers[0] == 0 and rank > 0:
        rank, cap = 0, "o prazo é de menos de 2 anos"
    elif answers[0] == 1 and rank > 1:
        rank, cap = 1, "o prazo é de até 5 anos"
    return Result(LEVELS[rank], score, cap)


def save(conn: sqlite3.Connection, answers: Sequence[int], now_utc: datetime) -> Profile:
    result = evaluate(answers)
    stamp = now_utc.astimezone(timezone.utc).isoformat(timespec="seconds")
    conn.execute("INSERT INTO investor_profiles(created_at, level, score, answers_json)"
                 " VALUES (?, ?, ?, ?)", (stamp, result.level, result.score, json.dumps(list(answers))))
    return Profile(result.level, result.score, tuple(answers), stamp)


def current(conn: sqlite3.Connection) -> Profile | None:
    row = conn.execute("SELECT level, score, answers_json, created_at FROM investor_profiles"
                       " ORDER BY id DESC LIMIT 1").fetchone()
    if row is None:
        return None
    return Profile(row["level"], row["score"], tuple(json.loads(row["answers_json"])),
                   row["created_at"])
