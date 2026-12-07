"""B3: arquivo diário de cotações (COTAHIST), público e sem cadastro.

Texto de largura fixa dentro de um ZIP; usamos só o preço de fechamento dos ETFs que o plano de
aportes sugere.
"""
from __future__ import annotations

import io
import zipfile
from dataclasses import dataclass
from datetime import date, timedelta

TICKERS = ("BOVA11", "ACWI11", "XFIX11")
URL = "https://bvmf.bmfbovespa.com.br/InstDados/SerHist/COTAHIST_D{:%d%m%Y}.ZIP"
LOOKBACK_DAYS = 8  # fim de semana e feriado: volta até achar o último pregão
_MAX_BYTES = 50_000_000


@dataclass(frozen=True)
class Quote:
    ticker: str
    date: str  # AAAA-MM-DD
    close_cents: int


def parse(raw: bytes, tickers: tuple[str, ...] = TICKERS) -> list[Quote]:
    """Mercado à vista dos `tickers`. ValueError se o arquivo não é um COTAHIST."""
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            info = z.infolist()[0]
            if info.file_size > _MAX_BYTES:
                raise ValueError("arquivo da B3 grande demais")
            lines = z.read(info).decode("latin-1").splitlines()
    except (zipfile.BadZipFile, IndexError):
        raise ValueError("a B3 não devolveu um arquivo de cotações") from None
    if not lines or not lines[0].startswith("00COTAHIST"):
        raise ValueError("formato do COTAHIST mudou")
    out = []
    for line in lines:
        if len(line) < 245 or line[:2] != "01" or line[24:27] != "010":
            continue
        ticker = line[12:24].strip()
        if ticker not in tickers:
            continue
        d, price = line[2:10], line[108:121]
        if d.isdigit() and price.isdigit() and int(price) > 0:
            out.append(Quote(ticker, f"{d[:4]}-{d[4:6]}-{d[6:]}", int(price)))
    return out


def fetch(http, today: date) -> list[Quote]:
    """Cotações do pregão mais recente publicado até `today`."""
    last_error: Exception | None = None
    for back in range(LOOKBACK_DAYS):
        day = today - timedelta(days=back)
        if day.weekday() >= 5:
            continue
        try:
            quotes = parse(http(URL.format(day)))
        except Exception as err:  # noqa: BLE001 - dia sem arquivo (404) ou formato ruim
            last_error = err
            continue
        if quotes:
            return quotes
    raise ValueError(f"sem cotações da B3 ({type(last_error).__name__ if last_error else 'vazio'})")
