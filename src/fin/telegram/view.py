"""Formato único das respostas do Telegram (HTML do Telegram), num só lugar.

Receita de toda resposta: UMA frase de conclusão em negrito, depois poucos blocos (rótulo em
negrito + números alinhados em fonte monoespaçada), uma linha em branco entre blocos e o que é
detalhe ou fonte em itálico ou atrás do botão "Ver detalhes". Os handlers montam dados; só este
módulo sabe de tags, escape e limite de tamanho.

`Html` é um `str` marcado: o cliente do Telegram manda `parse_mode=HTML` só para ele. Texto comum
continua sendo texto puro (nada é interpretado por engano).
"""
from __future__ import annotations

import html as _html
import re
from collections.abc import Iterable, Sequence

LIMIT = 3500          # o Telegram aceita 4096 caracteres de texto; sobra folga para as tags
TABLE_WIDTH = 36      # largura máxima de uma tabela monoespaçada sem rolar na tela do celular
FOLD_AT = 900         # resposta da IA maior que isso: o resto vai para "Ver detalhes"
DETAILS_LABEL = "Ver detalhes"


class Html(str):
    """Texto já em HTML do Telegram (tags b, i, code, pre)."""
    __slots__ = ()


def esc(value: object) -> str:
    return _html.escape(str(value), quote=False)


def bold(value: object) -> str:
    return f"<b>{esc(value)}</b>"


def italic(value: object) -> str:
    return f"<i>{esc(value)}</i>"


def strip_tags(text: str) -> str:
    """HTML do Telegram -> texto puro (plano B quando o Telegram recusa a formatação)."""
    return _html.unescape(re.sub(r"</?(?:b|i|u|s|code|pre|a)(?:\s[^>]*)?>", "", text))


def short_name(name: str) -> str:
    """'Banco Bradesco (conta corrente)' -> 'Bradesco corrente' (cabe numa tabela do celular)."""
    out = re.sub(r"^Banco\s+", "", name.strip(), flags=re.I)
    out = re.sub(r"\s*\((?:conta )?([^)]*)\)", r" \1", out)
    return " ".join(out.split())


def table(rows: Iterable[Sequence[str]], width: int = TABLE_WIDTH, gap: int = 2) -> str:
    """Linhas (rótulo, valor[, ...]) em fonte monoespaçada: rótulo à esquerda, números à direita."""
    data = [tuple(str(c) for c in r) for r in rows]
    if not data:
        return ""
    cols = max(len(r) for r in data)
    data = [r + ("",) * (cols - len(r)) for r in data]
    right = [max(len(r[c]) for r in data) for c in range(1, cols)]
    label_w = min(max(len(r[0]) for r in data), max(width - sum(right) - gap * len(right), 8))
    lines = []
    for r in data:
        label = r[0] if len(r[0]) <= label_w else r[0][:label_w - 1] + "…"
        cells = [label.ljust(label_w)] + [v.rjust(w) for v, w in zip(r[1:], right)]
        lines.append((" " * gap).join(cells).rstrip())
    return "<pre>" + esc("\n".join(lines)) + "</pre>"


def block(title: str, body: str) -> str:
    """Bloco com rótulo em negrito e o corpo logo abaixo (`body` já é HTML)."""
    return f"{bold(title)}\n{body}"


def card(headline: str, *blocks: str, note: str | None = None) -> Html:
    """Conclusão em negrito, blocos separados por linha em branco e nota em itálico no fim."""
    parts = [bold(headline)] if headline else []
    parts += [b.strip("\n") for b in blocks if b]
    if note:
        parts.append(italic(note))
    return Html("\n\n".join(parts))


def plain(text: str) -> Html:
    """Texto puro de comando (várias linhas) -> HTML com escape, parágrafos e marcadores."""
    return from_ai(text, bold_lead=False)


_BOLD = re.compile(r"\*\*(.+?)\*\*", re.S)
_CODE = re.compile(r"`([^`\n]+)`")
_HEAD = re.compile(r"^#{1,6}\s*(.+?)\s*#*$", re.M)
_BULLET = re.compile(r"^[ \t]*[-*•]\s+", re.M)


def from_ai(text: str, bold_lead: bool = True) -> Html:
    """Resposta da IA (texto puro, às vezes com markdown) -> HTML limpo e respirável.

    Escapa tudo primeiro, depois só os marcadores conhecidos viram tags: nada que a IA escreva
    vira tag por engano. Com `bold_lead`, a 1ª frase curta (a conclusão) fica em negrito.
    """
    out = esc(text.replace("\r\n", "\n").strip())
    out = _HEAD.sub(lambda m: f"<b>{m.group(1)}</b>", out)
    out = _BOLD.sub(lambda m: f"<b>{m.group(1)}</b>", out)
    out = _CODE.sub(lambda m: f"<code>{m.group(1)}</code>", out)
    out = _BULLET.sub("• ", out)
    out = re.sub(r"[ \t]+\n", "\n", out)
    out = re.sub(r"\n{3,}", "\n\n", out)
    if bold_lead and "<b>" not in out:
        first, sep, rest = out.partition("\n\n")
        if sep and 0 < len(first) <= 220 and "\n" not in first:
            out = f"<b>{first}</b>{sep}{rest}"
    return Html(out)


def fold(text: str, limit: int = FOLD_AT) -> tuple[Html, Html | None]:
    """Resposta longa: (início legível, resto). O corte é sempre entre parágrafos."""
    text = Html(text)
    if len(text) <= limit:
        return text, None
    paras = text.split("\n\n")
    head: list[str] = []
    size = 0
    for p in paras:
        if head and size + len(p) > limit:
            break
        head.append(p)
        size += len(p) + 2
    rest = paras[len(head):]
    if not rest:
        return text, None
    return Html("\n\n".join(head)), Html("\n\n".join(rest))


def _open_tags(chunk: str) -> list[str]:
    stack: list[str] = []
    for m in re.finditer(r"<(/?)(b|i|code|pre)>", chunk):
        if m.group(1):
            if stack and stack[-1] == m.group(2):
                stack.pop()
        else:
            stack.append(m.group(2))
    return stack


def _pieces(block_text: str, limit: int) -> list[str]:
    """Quebra um bloco maior que o limite por linha, refechando e reabrindo as tags."""
    pieces: list[str] = []
    cur = ""
    reopen = ""
    for line in block_text.split("\n"):
        while len(line) > limit:
            line, extra = line[:limit], line[limit:]
            if cur:
                pieces.append(cur)
                cur = ""
            pieces.append(line)
            line = extra
        if cur and len(cur) + 1 + len(line) > limit:
            pieces.append(cur)
            cur = ""
        cur = f"{cur}\n{line}" if cur else line
    if cur:
        pieces.append(cur)
    # cada pedaço fecha o que abriu e o seguinte reabre
    fixed: list[str] = []
    for p in pieces:
        p = reopen + p
        stack = _open_tags(p)
        reopen = "".join(f"<{t}>" for t in stack)
        fixed.append(p + "".join(f"</{t}>" for t in reversed(stack)))
    return fixed


def split_html(text: str, limit: int = LIMIT) -> list[Html]:
    """Divide em mensagens pelos limites dos blocos (linha em branco); nunca no meio de uma tabela
    pequena. Bloco maior que o limite é quebrado por linha com as tags refeitas."""
    if len(text) <= limit:
        return [Html(text)]
    parts: list[str] = []
    cur = ""
    for blk in text.split("\n\n"):
        for piece in (_pieces(blk, limit) if len(blk) > limit else [blk]):
            if cur and len(cur) + 2 + len(piece) > limit:
                parts.append(cur)
                cur = ""
            cur = f"{cur}\n\n{piece}" if cur else piece
    if cur:
        parts.append(cur)
    return [Html(p) for p in parts]
