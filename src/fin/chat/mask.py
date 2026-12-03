"""Máscara de dados pessoais em texto de transação antes de ir para a IA.

Cobre CPF/CNPJ (formatado, parcial com asteriscos e só dígitos), e-mail, telefone, chave PIX
aleatória (UUID/hex) e sequências longas de dígitos (conta/cartão). Nomes de pessoas e de
estabelecimentos ficam (decisão do usuário: a IA vê descrição e estabelecimento).
"""
from __future__ import annotations

import re

_RULES: list[tuple[re.Pattern, str]] = [
    (re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"), "[email]"),
    (re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"),
     "[chave]"),
    (re.compile(r"\b[0-9a-f]{32}\b"), "[chave]"),
    (re.compile(r"\b\d{2}\.\d{3}\.\d{3}/\d{4}-\d{2}\b"), "[cnpj]"),
    (re.compile(r"\b\d{3}\.\d{3}\.\d{3}-\d{2}\b"), "[cpf]"),
    (re.compile(r"[*•x]{3}\.\d{3}\.\d{3}-[*•x]{2}", re.IGNORECASE), "[cpf]"),
    (re.compile(r"(?<!\d)(?:\+?55[\s-]?)?\(?\d{2}\)?[\s-]?9?\d{4}[\s-]?\d{4}(?!\d)"), "[tel]"),
    (re.compile(r"\d{9,}"), "[num]"),
]


def mask_text(text: str) -> str:
    for pattern, repl in _RULES:
        text = pattern.sub(repl, text)
    return text


def clean_description(text: str, limit: int = 70) -> str:
    """Uma linha só, sem dado pessoal em padrão conhecido, cortada em `limit` caracteres."""
    one_line = " ".join(mask_text(text or "").split())
    return one_line[:limit]
