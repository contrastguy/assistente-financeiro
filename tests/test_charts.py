import struct
import zlib

from fin import charts


def decode(png: bytes):
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    pos, idat, ihdr = 8, b"", None
    while pos < len(png):
        (n,) = struct.unpack(">I", png[pos:pos + 4])
        tag, data = png[pos + 4:pos + 8], png[pos + 8:pos + 8 + n]
        (crc,) = struct.unpack(">I", png[pos + 8 + n:pos + 12 + n])
        assert crc == zlib.crc32(tag + data) & 0xFFFFFFFF, tag
        if tag == b"IHDR":
            ihdr = struct.unpack(">IIBBBBB", data)
        elif tag == b"IDAT":
            idat += data
        pos += 12 + n
    w, h = ihdr[0], ihdr[1]
    raw = zlib.decompress(idat)
    assert ihdr[2:] == (8, 2, 0, 0, 0) and len(raw) == h * (1 + w * 3)
    rows = [raw[y * (1 + w * 3) + 1:(y + 1) * (1 + w * 3)] for y in range(h)]
    return w, h, lambda x, y: tuple(rows[y][x * 3:x * 3 + 3])


def test_png_is_valid_and_has_requested_size():
    c = charts.Canvas(30, 20)
    c.rect(2, 2, 6, 6, (255, 0, 0))
    w, h, px = decode(c.png())
    assert (w, h) == (30, 20) and px(3, 3) == (255, 0, 0) and px(10, 10) == (255, 255, 255)


def test_glyph_drawing_matches_bitmap_and_unknown_chars_are_safe():
    c = charts.Canvas(40, 20)
    c.text(0, 0, "A", color=(0, 0, 0), scale=1)
    row0 = "".join("#" if c.get(x, 0) == (0, 0, 0) else "." for x in range(5))
    assert row0 == ".###." and c.get(0, 3) == (0, 0, 0)  # base do A: linha cheia
    c.text(0, 10, "ação ✓", scale=1)  # acento sai sem acento, símbolo fora do ASCII some
    assert charts._clean("ação ✓") == "ACAO "
    assert set(charts._clean("Reserva 12,5%")) <= set(charts.GLYPHS)


def test_money_label():
    assert charts.money_label(95_000) == "R$ 950"
    assert charts.money_label(1_250_000) == "R$ 12,5 MIL"
    assert charts.money_label(5_000_000) == "R$ 50 MIL"
    assert charts.money_label(150_000_000) == "R$ 1,5 MI"


def fan():
    return [(m, 100_000 * m * 0.9, 100_000 * m, 100_000 * m * 1.1) for m in (12, 24, 36, 48, 60)]


def test_fan_chart_draws_band_median_target_and_compare():
    png = charts.fan_chart(fan(), target=5_000_000, compare=[(0, 0.0), (60, 3_000_000.0)],
                           title="E SE")
    w, h, px = decode(png)
    colors = {px(x, y) for x in range(w) for y in range(h)}
    assert {charts.BAND, charts.LINE, charts.TARGET, charts.ALT, charts.GRID} <= colors
    assert (w, h) == (720, 405)
    assert png == charts.fan_chart(fan(), target=5_000_000, compare=[(0, 0.0), (60, 3_000_000.0)],
                                   title="E SE")  # determinístico


def test_progress_chart_fill_width_follows_percentage():
    png = charts.progress_chart([("VIAGEM", 50, "50%"), ("RESERVA", 100, "100%"), ("X", 0, "0%")])
    w, h, px = decode(png)
    row = lambda y: [px(x, y) for x in range(w)]  # noqa: E731
    bar = lambda i: 14 + i * 44 + 25  # noqa: E731
    assert row(bar(0)).count(charts.BAR) == round((w - 24) * 0.5)
    assert row(bar(1)).count(charts.BAR) == w - 24
    assert row(bar(2)).count(charts.BAR) == 0
    assert charts.progress_chart([]) and decode(charts.progress_chart([]))


def test_returns_chart_and_column_chart_are_valid_small_pngs():
    png = charts.returns_chart(["1 mes", "12 meses"], [("PETR4", [3.2, -8.5]), ("IVV", [1.0, None])],
                               "VARIACAO")
    w, h, _ = decode(png)
    assert w == 720 and 150 < h < 700 and len(png) < 60_000
    w2, h2, _ = decode(charts.column_chart([("JAN", 10000), ("FEV", 25000)], "PARCELAS"))
    assert (w2, h2) == (720, 380)
