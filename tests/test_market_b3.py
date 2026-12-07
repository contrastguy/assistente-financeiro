"""Cotações de ETF pelo arquivo diário da B3."""
import io
import zipfile
from datetime import date, datetime, timezone

import pytest

from fin.market import b3, refresh, store

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)


def line(ticker, price_cents, day="20261204", market="010"):
    row = list(" " * 245)

    def put(start, text):
        row[start:start + len(text)] = text

    put(0, "01")
    put(2, day)
    put(10, "14")
    put(12, ticker.ljust(12))
    put(24, market)
    put(108, f"{price_cents:013d}")
    return "".join(row)


def cotahist(*lines, header="00COTAHIST.2026BOVESPA 20261204"):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("COTAHIST_D04122026.TXT", "\r\n".join([header.ljust(245), *lines]) + "\r\n")
    return out.getvalue()


def test_parses_close_price_of_the_spot_market_only():
    raw = cotahist(line("BOVA11", 16755), line("BOVA11", 999, market="070"), line("PETR4", 4260),
                   line("ACWI11", 1816))
    assert b3.parse(raw) == [b3.Quote("BOVA11", "2026-12-04", 16755),
                             b3.Quote("ACWI11", "2026-12-04", 1816)]


@pytest.mark.parametrize("raw", [b"<html>erro</html>", cotahist(header="outra coisa")])
def test_wrong_file_is_refused(raw):
    with pytest.raises(ValueError):
        b3.parse(raw)


def test_fetch_walks_back_to_the_last_session():
    asked = []

    def http(url):
        asked.append(url)
        if "04122026" in url:
            return cotahist(line("XFIX11", 1267))
        raise OSError("404")

    assert b3.fetch(http, date(2026, 12, 7))[0].close_cents == 1267
    assert [u.split("_D")[1][:8] for u in asked] == ["07122026", "04122026"]  # pula o fim de semana


def test_fetch_gives_up_with_a_clear_error():
    with pytest.raises(ValueError, match="B3"):
        b3.fetch(lambda url: (_ for _ in ()).throw(OSError("x")), date(2026, 12, 7))


def test_daily_refresh_stores_the_quotes(conn):
    def http(url):
        if "COTAHIST" in url:
            return cotahist(line("BOVA11", 16755))
        raise OSError("outras fontes fora do ar")

    report = refresh.refresh(conn, NOW, date(2026, 12, 7), http)
    assert report["b3"] == "ok"
    assert store.quotes(conn) == {"BOVA11": b3.Quote("BOVA11", "2026-12-04", 16755)}
