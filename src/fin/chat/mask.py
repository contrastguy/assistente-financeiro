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


# Documentos (PDF, planilha...) trazem número de cartão e de conta formatados, que não aparecem
# em descrição de transação. Vêm antes das regras gerais para não sobrar um pedaço.
_DOCUMENT_RULES: list[tuple[re.Pattern, str]] = [
    (re.compile(r"(?:(?:[*•]{2,}|[xX]{4})[ .-]?){1,4}\d{3,6}(?!\d)"), "[cartao]"),
    (re.compile(r"(?<![\d,.])(?:\d{4}[ .-]?){3}\d{1,7}(?![\d,])"), "[cartao]"),
    (re.compile(r"(?i)\b(final)(\s*:?\s*)\d{4}(?!\d|[.,]\d)"), r"\1\2[num]"),
    (re.compile(r"(?<![\d,./])\d{3,}-[\dxX](?![\w,.]?\d)(?!\w)"), "[conta]"),
]


def mask_document(text: str) -> str:
    """`mask_text` mais cartão e agência/conta formatados, para o conteúdo de arquivos."""
    for pattern, repl in _DOCUMENT_RULES:
        text = pattern.sub(repl, text)
    return mask_text(text)


def clean_description(text: str, limit: int = 70) -> str:
    """Uma linha só, sem dado pessoal em padrão conhecido, cortada em `limit` caracteres."""
    one_line = " ".join(mask_text(text or "").split())
    return one_line[:limit]
