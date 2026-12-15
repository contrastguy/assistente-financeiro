"""Formato único das respostas do Telegram: escape, tabelas, dobra em 'Ver detalhes', limites."""
import re

from fin.telegram import details, view


def test_esc_and_tags_never_leak_from_user_text():
    assert view.esc("a<b>&c") == "a&lt;b&gt;&amp;c"
    card = view.card("Lucro < 5% & <script>", view.block("Itens", view.table([("a<b", "1,00")])))
    assert "<script>" not in card and "&lt;script&gt;" in card and "a&lt;b" in card
    assert isinstance(card, view.Html) and card.startswith("<b>Lucro")


def test_strip_tags_returns_plain_text():
    assert view.strip_tags("<b>Oi</b> &lt;x&gt;\n<pre>1  2</pre>") == "Oi <x>\n1  2"


def test_short_name():
    assert view.short_name("Banco Bradesco (conta corrente)") == "Bradesco corrente"
    assert view.short_name("VISA SIGNATURE") == "VISA SIGNATURE"


def test_table_aligns_numbers_right_and_truncates_long_labels():
    t = view.table([("Mercado", "1.234,56", "10%"), ("Restaurantes", "99,00", "5%")])
    body = re.sub(r"</?pre>", "", t).split("\n")
    assert [len(x) for x in body] == [len(body[0])] * 2  # mesma largura = colunas alinhadas
    assert body[0].endswith("10%") and body[1].endswith(" 5%")
    long = view.table([("x" * 80, "1,00")])
    line = re.sub(r"</?pre>", "", long)
    assert len(line) <= view.TABLE_WIDTH and "…" in line and line.endswith("1,00")
    assert view.table([]) == ""


def test_from_ai_escapes_first_then_formats_known_markdown():
    out = view.from_ai("Você gastou **R$ 10** <b>não</b>\n\n- um\n- dois\n\n`x`")
    assert "<b>R$ 10</b>" in out and "&lt;b&gt;não&lt;/b&gt;" in out
    assert "• um\n• dois" in out and "<code>x</code>" in out
    assert "**" not in out


def test_from_ai_bolds_the_conclusion_sentence_only_when_short_and_alone():
    out = view.from_ai("Gastou pouco.\n\nDetalhe um.\n\nDetalhe dois.")
    assert out.startswith("<b>Gastou pouco.</b>\n\nDetalhe um.")
    assert view.from_ai("Só uma linha.") == "Só uma linha."


def test_fold_cuts_between_paragraphs_only():
    paras = [f"Parágrafo {i} " + "x" * 300 for i in range(6)]
    head, rest = view.fold(view.Html("\n\n".join(paras)), limit=900)
    assert head and rest and head.count("\n\n") + rest.count("\n\n") == 4
    assert all(p in "\n\n".join(paras) for p in head.split("\n\n") + rest.split("\n\n"))
    short, none = view.fold(view.Html("curto"))
    assert short == "curto" and none is None


def test_split_html_respects_limit_and_keeps_tags_balanced():
    big = "<pre>" + "\n".join(f"linha {i:04d} {'y' * 40}" for i in range(400)) + "</pre>"
    parts = view.split_html(big)
    assert len(parts) > 1 and all(len(p) <= 4096 for p in parts)
    for p in parts:
        assert p.count("<pre>") == p.count("</pre>")
    blocks = view.split_html("\n\n".join(f"<b>B{i}</b>\n" + "z" * 900 for i in range(10)))
    assert len(blocks) > 1 and all(len(p) <= view.LIMIT for p in blocks)
    assert view.split_html("<b>oi</b>") == ["<b>oi</b>"]


def test_details_store_roundtrip_expiry_and_cap():
    details.clear()
    data = details.put("texto", now=1000.0)
    assert data.startswith(details.PREFIX) and details.get(data, now=1001.0) == "texto"
    assert details.get(data, now=1000.0 + details.TTL_SECONDS + 1) is None
    assert details.get("dt:inexistente") is None
    for i in range(details.MAX_ITEMS + 20):
        details.put(str(i), now=2000.0 + i)
    assert len(details._STORE) <= details.MAX_ITEMS
    details.clear()
