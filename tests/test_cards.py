"""Cartões de resposta (Telegram): conclusão primeiro, poucos itens, detalhes e gráfico à parte."""
from datetime import date, datetime, timedelta, timezone

from fin.calc import installments
from fin.calc import requests as rq
from fin.market import alphavantage as av
from fin.telegram import cards, view
from tests.factories import add_account, add_bill, add_item, add_tx
from tests.test_market_alphavantage import FakeHttp, client, use_fake_http

TODAY = date(2026, 11, 10)


def _plain(text):
    return view.strip_tags(text)


def test_faturas_headline_has_total_and_days_and_minimum_goes_to_details(conn):
    add_item(conn)
    visa = add_account(conn, "VISA", type="CREDIT", subtype="CREDIT_CARD")
    gold = add_account(conn, "GOLD", type="CREDIT", subtype="CREDIT_CARD")
    add_bill(conn, visa, "2026-11-20", 123456)
    add_bill(conn, gold, "2026-11-25", 50000)
    card = cards.faturas(conn, TODAY)
    first = card.text.split("\n\n")[0]
    assert first == "<b>2 faturas somam R$ 1.734,56; a primeira vence em 10 dias (20/11).</b>"
    assert "1.234,56" in card.text and "500,00" in card.text and "20/11" in card.text
    assert len(card.text) < 700 and card.chart is None


def test_faturas_details_only_when_minimum_is_known(conn):
    add_item(conn)
    visa = add_account(conn, "VISA", type="CREDIT", subtype="CREDIT_CARD")
    add_bill(conn, visa, "2026-11-20", 123456)
    assert cards.faturas(conn, TODAY).details is None  # sem mínimo informado, nada a mostrar
    conn.execute("update bills set minimum_cents = 18518")
    details = cards.faturas(conn, TODAY).details
    assert "185,18" in details and "Pagamento mínimo" in details


def test_gastos_top_items_and_chart_with_short_caption(conn):
    add_item(conn)
    a = add_account(conn)
    for i, (cat, v) in enumerate([("Mercado", 50000), ("Lazer", 20000), ("Saúde", 10000)] +
                                 [(f"Cat{n}", 1000) for n in range(8)]):
        add_tx(conn, a, "2026-11-03", f"t{i}", -v, category=cat)
    card = cards.gastos(conn, "2026-11")
    assert card.text.startswith("<b>Você gastou R$ 880,00 em 11/2026")
    assert "Mercado  500,00  57%" in card.text.replace("   ", "  ")[:400] or "Mercado" in card.text
    assert "+ " in card.text and "categorias" in card.text      # o resto está nos detalhes
    assert "Cat7" in card.details and "Cat7" not in card.text
    assert card.chart[:4] == b"\x89PNG" and len(card.caption) < 60


def test_parcelas_headline_table_and_chart(conn):
    items = [installments.Installment("LOJA X", "VISA", 2, 6, 10000, 4, "2026-11-06"),
             installments.Installment("CELULAR", "VISA", 9, 12, 25000, 3, "2026-11-02")]
    card = cards.parcelas(items, TODAY)
    assert card.text.startswith("<b>2 compras parceladas: R$ 350,00 por mês, faltam R$ 1.150,00")
    assert "2/6" in card.text and "9/12" in card.text and "Próximos meses" in card.text
    assert "LOJA X" in card.details and card.chart[:4] == b"\x89PNG"
    assert cards.parcelas([], TODAY).text == "Nenhuma compra parcelada em andamento."


def test_status_marks_each_connection_with_a_symbol(conn):
    add_item(conn, "it1", level="OK", message="ok")
    add_account(conn, "Banco Bradesco")
    text = cards.status(conn).text
    assert "✅" in text and "Bradesco" in text and text.startswith("<b>")


def test_ajuda_is_grouped_and_short():
    text = cards.AJUDA
    for group in ("Dia a dia", "Planejar", "Mercado e investir"):
        assert group in text
    assert "/saldo" in text and "/gastos" in text and len(text) < 1800


def test_cartoes_shows_state_per_card_and_merchants_in_details(conn):
    add_item(conn)
    card_acc = add_account(conn, name="Cartão", type="CREDIT", subtype="CREDIT_CARD")
    t = add_tx(conn, card_acc, "2026-11-05", "NETFLIX", -5000, category="Compras")
    conn.execute("INSERT INTO transaction_cards VALUES (?, ?)", (t, "1234"))
    card = cards.cartoes(conn, date(2026, 11, 20))
    assert card.text.startswith("<b>1 cartão em 1 conta; gasto do mês R$ 50,00.</b>")
    assert "cartão 1 · 1234" in card.text and "NETFLIX" in card.details


def test_ativos_card_is_short_and_has_chart_and_source_note(conn):
    stats, errors = av.collect(["PETR4", "IVV"], client(FakeHttp(), conn))
    card = cards.ativos(stats, errors)
    plain = _plain(card.text)
    assert "PETR4" in plain and "IVV" in plain and "Alpha Vantage" in plain
    assert len(card.text) < 1800 and card.chart[:4] == b"\x89PNG" and card.caption
    assert "52" in _plain(card.details or "")
    only_error = cards.ativos([], ["Não consegui consultar a bolsa: limite."])
    assert only_error.chart is None and "limite" in only_error.text


def test_collect_returns_stats_and_errors_without_raising(conn):
    stats, errors = av.collect(["PETR4", "não é ticker!"], client(FakeHttp(), conn))
    assert [s.ticker for s in stats] == ["PETR4"] and len(errors) == 1


def test_calc_ativo_returns_card_caption_and_chart(conn, monkeypatch):
    use_fake_http(monkeypatch, FakeHttp())
    res = rq.run(conn, rq.CalcRequest("ativo", {"tickers": ["BOVA11"]}), date(2026, 12, 15))
    assert res.card and res.card.startswith("<b>") and res.caption and res.chart[:4] == b"\x89PNG"
    assert "BOVA11 (BRL)" in res.body  # texto cheio continua indo para a IA
