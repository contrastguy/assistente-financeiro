"""Gráficos PNG gerados localmente, só com a biblioteca padrão (zlib + struct).

Sem Pillow/matplotlib de propósito: são extensões compiladas não assinadas (o Smart App Control do
Windows pode bloqueá-las) e mexeriam no .venv. O texto usa uma fonte bitmap 5x7 própria (maiúsculas,
dígitos e alguns símbolos; o resto vira espaço).
"""
from __future__ import annotations

import struct
import unicodedata
import zlib

from fin.fmt import format_brl

WHITE, GRID, AXIS = (255, 255, 255), (228, 228, 228), (60, 60, 60)
BAND, LINE, ALT, TARGET, BAR_BG, BAR = ((198, 219, 239), (31, 78, 121), (130, 130, 130),
                                        (200, 40, 40), (232, 232, 232), (46, 125, 50))

_GLYPHS = {
    "A": ".###.|#...#|#...#|#####|#...#|#...#|#...#", "B": "####.|#...#|#...#|####.|#...#|#...#|####.",
    "C": ".###.|#...#|#....|#....|#....|#...#|.###.", "D": "####.|#...#|#...#|#...#|#...#|#...#|####.",
    "E": "#####|#....|#....|####.|#....|#....|#####", "F": "#####|#....|#....|####.|#....|#....|#....",
    "G": ".###.|#...#|#....|#.###|#...#|#...#|.####", "H": "#...#|#...#|#...#|#####|#...#|#...#|#...#",
    "I": ".###.|..#..|..#..|..#..|..#..|..#..|.###.", "J": "..###|...#.|...#.|...#.|...#.|#..#.|.##..",
    "K": "#...#|#..#.|#.#..|##...|#.#..|#..#.|#...#", "L": "#....|#....|#....|#....|#....|#....|#####",
    "M": "#...#|##.##|#.#.#|#.#.#|#...#|#...#|#...#", "N": "#...#|##..#|#.#.#|#..##|#...#|#...#|#...#",
    "O": ".###.|#...#|#...#|#...#|#...#|#...#|.###.", "P": "####.|#...#|#...#|####.|#....|#....|#....",
    "Q": ".###.|#...#|#...#|#...#|#.#.#|#..#.|.##.#", "R": "####.|#...#|#...#|####.|#.#..|#..#.|#...#",
    "S": ".####|#....|#....|.###.|....#|....#|####.", "T": "#####|..#..|..#..|..#..|..#..|..#..|..#..",
    "U": "#...#|#...#|#...#|#...#|#...#|#...#|.###.", "V": "#...#|#...#|#...#|#...#|#...#|.#.#.|..#..",
    "W": "#...#|#...#|#...#|#.#.#|#.#.#|##.##|#...#", "X": "#...#|#...#|.#.#.|..#..|.#.#.|#...#|#...#",
    "Y": "#...#|#...#|.#.#.|..#..|..#..|..#..|..#..", "Z": "#####|....#|...#.|..#..|.#...|#....|#####",
    "0": ".###.|#...#|#..##|#.#.#|##..#|#...#|.###.", "1": "..#..|.##..|..#..|..#..|..#..|..#..|.###.",
    "2": ".###.|#...#|....#|...#.|..#..|.#...|#####", "3": "#####|...#.|..#..|...#.|....#|#...#|.###.",
    "4": "...#.|..##.|.#.#.|#..#.|#####|...#.|...#.", "5": "#####|#....|####.|....#|....#|#...#|.###.",
    "6": "..##.|.#...|#....|####.|#...#|#...#|.###.", "7": "#####|....#|...#.|..#..|.#...|.#...|.#...",
    "8": ".###.|#...#|#...#|.###.|#...#|#...#|.###.", "9": ".###.|#...#|#...#|.####|....#|...#.|.##..",
    ".": ".....|.....|.....|.....|.....|.##..|.##..", ",": ".....|.....|.....|.....|..#..|..#..|.#...",
    "%": "##..#|##.#.|...#.|..#..|.#...|.#.##|#..##", "$": "..#..|.####|#.#..|.###.|..#.#|####.|..#..",
    "-": ".....|.....|.....|#####|.....|.....|.....", "/": "....#|...#.|...#.|..#..|.#...|.#...|#....",
    "?": ".###.|#...#|....#|...#.|..#..|.....|..#..", " ": ".....|.....|.....|.....|.....|.....|.....",
}
GLYPHS = {k: v.split("|") for k, v in _GLYPHS.items()}


def _clean(text: str) -> str:
    base = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().upper()
    return "".join(c if c in GLYPHS else "?" if c.isprintable() and not c.isspace() else " "
                   for c in base)


class Canvas:
    def __init__(self, width: int, height: int, bg: tuple[int, int, int] = WHITE):
        self.w, self.h = width, height
        self.px = bytearray(bytes(bg) * (width * height))

    def set(self, x: int, y: int, color: tuple[int, int, int]) -> None:
        if 0 <= x < self.w and 0 <= y < self.h:
            i = (y * self.w + x) * 3
            self.px[i:i + 3] = bytes(color)

    def get(self, x: int, y: int) -> tuple[int, int, int]:
        i = (y * self.w + x) * 3
        return (self.px[i], self.px[i + 1], self.px[i + 2])

    def rect(self, x0: int, y0: int, x1: int, y1: int, color: tuple[int, int, int]) -> None:
        for y in range(max(y0, 0), min(y1, self.h)):
            for x in range(max(x0, 0), min(x1, self.w)):
                self.set(x, y, color)

    def line(self, x0: int, y0: int, x1: int, y1: int, color: tuple[int, int, int],
             thick: int = 1, dash: int = 0) -> None:
        dx, dy = abs(x1 - x0), -abs(y1 - y0)
        sx, sy = (1 if x0 < x1 else -1), (1 if y0 < y1 else -1)
        err, n = dx + dy, 0
        while True:
            if not dash or (n // dash) % 2 == 0:
                self.rect(x0 - thick // 2, y0 - thick // 2, x0 - thick // 2 + thick,
                          y0 - thick // 2 + thick, color)
            if x0 == x1 and y0 == y1:
                break
            e2 = 2 * err
            if e2 >= dy:
                err += dy
                x0 += sx
            if e2 <= dx:
                err += dx
                y0 += sy
            n += 1

    def text(self, x: int, y: int, text: str, color: tuple[int, int, int] = AXIS,
             scale: int = 2, anchor: str = "l") -> None:
        text = _clean(text)
        width = len(text) * 6 * scale - scale
        if anchor == "r":
            x -= width
        elif anchor == "c":
            x -= width // 2
        for ci, ch in enumerate(text):
            for ry, row in enumerate(GLYPHS[ch]):
                for rx, bit in enumerate(row):
                    if bit == "#":
                        self.rect(x + (ci * 6 + rx) * scale, y + ry * scale,
                                  x + (ci * 6 + rx + 1) * scale, y + (ry + 1) * scale, color)

    def png(self) -> bytes:
        stride = self.w * 3
        raw = b"".join(b"\x00" + bytes(self.px[y * stride:(y + 1) * stride]) for y in range(self.h))

        def chunk(tag: bytes, data: bytes) -> bytes:
            return (struct.pack(">I", len(data)) + tag + data
                    + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

        return (b"\x89PNG\r\n\x1a\n"
                + chunk(b"IHDR", struct.pack(">IIBBBBB", self.w, self.h, 8, 2, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def money_label(cents: float) -> str:
    """Rótulo curto de eixo: R$ 950 | R$ 12,5 MIL | R$ 1,2 MI."""
    r = cents / 100
    if abs(r) >= 1_000_000:
        return f"R$ {r / 1_000_000:.1f} MI".replace(".", ",").replace(",0 ", " ")
    if abs(r) >= 1_000:
        return f"R$ {r / 1_000:.1f} MIL".replace(".", ",").replace(",0 ", " ")
    return f"R$ {r:.0f}"


def _nice_top(value: float) -> float:
    if value <= 0:
        return 1.0
    mag = 10 ** (len(str(int(value))) - 1)
    for step in (1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10):
        if value <= step * mag:
            return step * mag
    return 10 * mag


def fan_chart(fan: list[tuple[int, float, float, float]], *, target: float | None = None,
              compare: list[tuple[int, float]] | None = None, start: float = 0.0, title: str = "",
              width: int = 720, height: int = 405) -> bytes:
    """Leque otimista/mediana/pessimista (centavos, reais de hoje) por mês, partindo de `start`
    (saldo de hoje); `compare` = outra mediana (cinza); `target` = linha da meta (vermelha)."""
    c = Canvas(width, height)
    left, right, top, bottom = 130, 56, 40, 52
    pw, ph = width - left - right, height - top - bottom
    xmax = max(m for m, *_ in fan)
    ymax = _nice_top(max([f[3] for f in fan] + [target or 0] + [v for _, v in (compare or [])]))

    def X(m: float) -> int:
        return left + round(m / xmax * pw)

    def Y(v: float) -> int:
        return top + ph - round(max(v, 0) / ymax * ph)

    for i in range(5):
        v = ymax * i / 4
        c.line(left, Y(v), left + pw, Y(v), GRID)
        c.text(left - 8, Y(v) - 7, money_label(v), anchor="r")
    years = xmax / 12
    step = 1 if years <= 6 else 2 if years <= 12 else 5
    for yr in range(0, int(years) + 1, step):
        c.line(X(yr * 12), top + ph, X(yr * 12), top + ph + 5, AXIS)
        c.text(X(yr * 12), top + ph + 10, f"{yr} ANOS" if yr else "HOJE", anchor="c")
    pts = [(0, start, start, start)] + list(fan)
    for x in range(X(pts[0][0]), X(pts[-1][0]) + 1):  # faixa p10..p90 coluna a coluna
        m = (x - left) / pw * xmax
        lo, hi = _interp(pts, m, 1), _interp(pts, m, 3)
        c.line(x, Y(hi), x, Y(lo), BAND)
    if compare:
        for (m0, v0), (m1, v1) in zip(compare, compare[1:]):
            c.line(X(m0), Y(v0), X(m1), Y(v1), ALT, thick=2)
    for a, b in zip(pts, pts[1:]):
        c.line(X(a[0]), Y(a[2]), X(b[0]), Y(b[2]), LINE, thick=3)
    if target is not None:
        c.line(left, Y(target), left + pw, Y(target), TARGET, thick=2, dash=8)
    c.line(left, top, left, top + ph, AXIS)
    c.line(left, top + ph, left + pw, top + ph, AXIS)
    if title:
        c.text(left, 12, title)
    return c.png()


def _interp(pts: list[tuple], m: float, idx: int) -> float:
    for a, b in zip(pts, pts[1:]):
        if a[0] <= m <= b[0]:
            span = (b[0] - a[0]) or 1
            return a[idx] + (b[idx] - a[idx]) * (m - a[0]) / span
    return pts[-1][idx]


def progress_chart(items: list[tuple[str, int, str]], width: int = 720) -> bytes:
    """Barras de progresso: (nome, porcentagem 0-100, rótulo à direita). Uma linha por meta."""
    row_h = 44
    c = Canvas(width, 20 + row_h * max(len(items), 1))
    for i, (name, pct, label) in enumerate(items):
        y = 14 + i * row_h
        c.text(12, y, name[:30])
        c.rect(12, y + 18, width - 12, y + 32, BAR_BG)
        c.rect(12, y + 18, 12 + round((width - 24) * max(min(pct, 100), 0) / 100), y + 32, BAR)
        c.text(width - 12, y, label, anchor="r")
    return c.png()


_MONTHS = ("JAN", "FEV", "MAR", "ABR", "MAI", "JUN", "JUL", "AGO", "SET", "OUT", "NOV", "DEZ")


def _axis(top: float, parts: int = 4) -> tuple[float, float]:
    """(degrau, teto) com degrau redondo (1, 2, 2,5, 5 x 10^k) e no máximo ~`parts` degraus."""
    raw = max(top, 1) / parts
    mag = 10 ** (len(str(int(raw))) - 1) if raw >= 1 else 1
    step = next(k * mag for k in (1, 2, 2.5, 5, 10) if k * mag >= raw)
    return step, step * -(-max(top, 1) // step)


def flow_chart(series: list[tuple[str, int, int]], title: str = "",
               width: int = 720, height: int = 405) -> bytes:
    """Entradas x saídas por mês: barras pareadas (verde = entradas, azul = saídas).

    `series` = [("2026-11", entradas_centavos, saídas_centavos), ...] do mais antigo ao mais novo;
    o último mês (o fechado) leva um traço de destaque embaixo do rótulo."""
    c = Canvas(width, height)
    left, right, top, bottom = 150, 20, 70, 44
    pw, ph = width - left - right, height - top - bottom
    step, ymax = _axis(max([max(i, o) for _, i, o in series] + [1]))
    for k in range(int(round(ymax / step)) + 1):
        v = step * k
        y = top + ph - round(v / ymax * ph)
        c.line(left, y, left + pw, y, GRID)
        c.text(left - 8, y - 7, money_label(v), anchor="r")
    n = max(len(series), 1)
    slot = pw // n
    bar = max(slot // 3, 6)
    for k, (month, inc, out) in enumerate(series):
        x0 = left + k * slot + (slot - 2 * bar - 4) // 2
        for j, (val, color) in enumerate(((inc, BAR), (out, LINE))):
            h = round(max(val, 0) / ymax * ph)
            c.rect(x0 + j * (bar + 4), top + ph - h, x0 + j * (bar + 4) + bar, top + ph, color)
        c.text(left + k * slot + slot // 2, top + ph + 10, _MONTHS[int(month[5:7]) - 1], anchor="c")
        if k == n - 1:
            c.line(left + k * slot + 8, top + ph + 30, left + (k + 1) * slot - 8, top + ph + 30, AXIS, thick=2)
    c.line(left, top, left, top + ph, AXIS)
    c.line(left, top + ph, left + pw, top + ph, AXIS)
    if title:
        c.text(12, 10, title)
    c.rect(left, 38, left + 12, 50, BAR)
    c.text(left + 18, 38, "ENTRADAS")
    c.rect(left + 150, 38, left + 162, 50, LINE)
    c.text(left + 168, 38, "SAIDAS")
    return c.png()


def budget_chart(rows: list[tuple[str, int, int | None, bool]], title: str = "",
                 width: int = 900) -> bytes:
    """Gasto por categoria contra o orçamento: (categoria, gasto, orçamento ou None, estourou).

    Barra verde = gasto (vermelha se estourou); traço escuro = orçamento. Rótulo à direita."""
    row_h, head = 36, 44
    c = Canvas(width, head + row_h * max(len(rows), 1) + 10)
    if title:
        c.text(12, 12, title)
    x0, x1 = 300, width - 330
    top = max([max(s, b or 0) for _, s, b, _ in rows] + [1])
    for i, (name, spent, budget, over) in enumerate(rows):
        y = head + i * row_h
        c.text(12, y + 6, name[:24])
        c.rect(x0, y + 4, x1, y + 24, BAR_BG)
        c.rect(x0, y + 4, x0 + round((x1 - x0) * spent / top), y + 24, TARGET if over else BAR)
        if budget:
            bx = x0 + round((x1 - x0) * budget / top)
            c.line(bx, y, bx, y + 28, AXIS, thick=3)
        label = format_brl(spent) + (f" / {format_brl(budget)}" if budget else "")
        c.text(width - 12, y + 6, label, anchor="r")
    return c.png()


SERIES = ((31, 78, 121), (230, 126, 34), (46, 125, 50))   # azul, laranja, verde (ativo 1, 2, 3)
LOSS = (200, 40, 40)


def _pct_label(v: float) -> str:
    return f"{v:.1f}%".replace(".", ",")


def returns_chart(periods: list[str], series: list[tuple[str, list[float | None]]],
                  title: str = "", width: int = 720) -> bytes:
    """Variação de preço por período: uma barra horizontal por ativo, a partir de uma linha de zero.

    `series` = [(ticker, [valor % de cada período ou None]), ...] (até 3). Texto grande: a imagem
    aparece pequena no celular."""
    scale = 3
    bar_h, gap, top = 24, 22, 96
    group_h = len(series) * (bar_h + 4) + gap
    height = top + group_h * max(len(periods), 1) + 10
    c = Canvas(width, height)
    vals = [v for _, vs in series for v in vs if v is not None] or [1.0]
    pos, neg = max(max(vals), 0.0), -min(min(vals), 0.0)
    left, right = 190, 120
    span = max(pos + neg, 1.0)
    pw = width - left - right
    zero = left + round(neg / span * pw)
    if title:
        c.text(12, 12, title, scale=scale)
    x = 12
    for k, (name, _) in enumerate(series):
        c.rect(x, 54, x + 18, 72, SERIES[k % len(SERIES)])
        c.text(x + 26, 52, name, scale=scale)
        x += 26 + len(_clean(name)) * 6 * scale + 24
    for g, label in enumerate(periods):
        y0 = top + g * group_h
        c.text(12, y0 + 4, label, scale=scale)
        for k, (_, vs) in enumerate(series):
            v = vs[g] if g < len(vs) else None
            if v is None:
                continue
            y = y0 + k * (bar_h + 4)
            end = zero + round(v / span * pw)
            c.rect(min(zero, end), y, max(zero, end) + (1 if end == zero else 0), y + bar_h,
                   SERIES[k % len(SERIES)] if v >= 0 else LOSS)
            if v >= 0:
                c.text(end + 8, y + 2, _pct_label(v), scale=scale)
            else:
                c.text(end - 8, y + 2, _pct_label(v), scale=scale, anchor="r")
    c.line(zero, top - 8, zero, height - 8, AXIS, thick=2)
    return c.png()


def column_chart(rows: list[tuple[str, int]], title: str = "", width: int = 720,
                 height: int = 380) -> bytes:
    """Colunas simples: (rótulo, centavos) com o valor em cima de cada coluna. Texto grande."""
    scale = 3
    c = Canvas(width, height)
    top, bottom, left = 96, 56, 16
    if title:
        c.text(12, 12, title, scale=scale)
    ymax = max([v for _, v in rows] + [1])
    n = max(len(rows), 1)
    slot = (width - 2 * left) // n
    bar = max(slot - 24, 12)
    ph = height - top - bottom
    for k, (label, v) in enumerate(rows):
        x0 = left + k * slot + (slot - bar) // 2
        h = round(max(v, 0) / ymax * ph)
        c.rect(x0, top + ph - h, x0 + bar, top + ph, LINE)
        c.text(x0 + bar // 2, top + ph - h - 26, money_label(v), scale=2, anchor="c")
        c.text(left + k * slot + slot // 2, top + ph + 14, label, scale=2, anchor="c")
    c.line(left, top + ph, width - left, top + ph, AXIS, thick=2)
    return c.png()
