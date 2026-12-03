from datetime import date

import pytest

from fin.chat import context as cx
from fin.chat.mask import clean_description, mask_text
from tests.factories import add_account, add_bill, add_history, add_item, add_tx

TODAY = date(2026, 12, 2)


@pytest.mark.parametrize("raw, expected", [
    ("PIX JOAO 123.456.789-00", "PIX JOAO [cpf]"),
    ("PIX CPF ***.456.789-** MARIA", "PIX CPF [cpf] MARIA"),
    ("EMPRESA 12.345.678/0001-90 LTDA", "EMPRESA [cnpj] LTDA"),
    ("PIX 12345678901 JOSE", None),  # 11 dígitos: [tel] ou [num]; só não pode sobrar o número
    ("PIX 12345678000190", None),
    ("contato fulano.silva+x@gmail.com ok", "contato [email] ok"),
    ("TEL (21) 99876-5432", "TEL [tel]"),
    ("TEL +55 21 99876-5432", "TEL [tel]"),
    ("chave 123e4567-e89b-12d3-a456-426614174000", "chave [chave]"),
    ("chave 0123456789abcdef0123456789abcdef", "chave [chave]"),
    ("CARTAO 5555444433332222", "CARTAO [num]"),
    ("IFOOD *PEDIDO 1 PARC 02/12", "IFOOD *PEDIDO 1 PARC 02/12"),
    ("UBER *TRIP R$ 23,50", "UBER *TRIP R$ 23,50"),
])
def test_mask_text(raw, expected):
    out = mask_text(raw)
    if expected is None:
        assert "[" in out and not any(run.isdigit() and len(run) >= 9 for run in out.split())
    else:
        assert out == expected


def test_clean_description_one_line_and_cut():
    out = clean_description("<b>OI</b>\n  *x*\t" + "A" * 300)
    assert "\n" not in out and len(out) <= 70 and out.startswith("<b>OI</b> *x*")


def _db(conn):
    add_item(conn, "item-secreto-xyz")
    acc = add_account(conn, name="Inter / GOLD", type="CREDIT", subtype="CREDIT_CARD",
                      tail="9876", item_id="item-secreto-xyz")
    conn.execute("UPDATE accounts SET balance_cents = 123456 WHERE id = ?", (acc,))
    add_history(conn, acc, {m: {"Restaurantes": 64000} for m in
                            ["2026-05", "2026-06", "2026-07", "2026-08", "2026-09", "2026-10"]})
    add_tx(conn, acc, "2026-11-20", "PIX JOAO 123.456.789-00 joao@x.com", -3000,
           category="Restaurantes")
    add_tx(conn, acc, "2026-11-25", "IFOOD *PEDIDO", -4000, category="Restaurantes")
    add_tx(conn, acc, "2026-06-03", "FARMACIA ANTIGA", -9900, category="Saúde")
    add_bill(conn, acc, "2026-12-10", 250000)
    return acc


def test_snapshot_has_aggregates_and_recent_transactions(conn):
    _db(conn)
    s = cx.build_snapshot(conn, TODAY)
    assert "Inter / GOLD: R$ 1.234,56" in s
    assert "2026-12-10 Inter / GOLD: R$ 2.500,00" in s
    assert "2026-10: Restaurantes R$ 640,00" in s
    assert "2026-11-25 | Inter / GOLD | -R$ 40,00 | Restaurantes | IFOOD *PEDIDO" in s
    assert "FARMACIA ANTIGA" not in s  # fora dos últimos 30 dias (vem por consulta)
    assert "CATEGORIAS EXISTENTES:" in s and "Restaurantes" in s


def test_snapshot_never_has_secrets_or_identifiers_or_unmasked_pii(conn):
    acc = _db(conn)
    s = cx.build_snapshot(conn, TODAY)
    for forbidden in ("item-secreto-xyz", "9876", "pluggy:acc", "acc1", "MeuPluggy",
                      "123.456.789-00", "joao@x.com", "TELEGRAM", "token"):
        assert forbidden not in s, forbidden
    assert "[cpf]" in s and "[email]" in s
    assert acc  # a conta existe e entra pelo nome


def test_snapshot_caps_recent_transactions(conn):
    acc = _db(conn)
    for i in range(cx.RECENT_LIMIT + 40):
        add_tx(conn, acc, "2026-11-30", f"LOJA {i}", -100, category="Restaurantes")
    s = cx.build_snapshot(conn, TODAY)
    assert s.count("| LOJA ") == cx.RECENT_LIMIT


def test_parse_query_is_closed_and_defensive():
    assert cx.parse_query(None) is None and cx.parse_query("x") is None
    q = cx.parse_query({"date_from": "2026-06-01", "date_to": "ontem", "category": "  Saúde ",
                        "account": 5, "text": "farm", "limit": 5000, "sql": "drop"})
    assert q == cx.TxQuery("2026-06-01", None, "Saúde", None, "farm", cx.QUERY_MAX_LIMIT)
    assert cx.parse_query({"limit": True}).limit == cx.QUERY_DEFAULT_LIMIT


def test_query_transactions_filters(conn):
    _db(conn)
    rows = cx.query_transactions(conn, cx.parse_query({"category": "saude"}))
    assert [r["description"] for r in rows] == ["FARMACIA ANTIGA"]
    rows = cx.query_transactions(conn, cx.parse_query(
        {"date_from": "2026-11-01", "date_to": "2026-11-20", "account": "gold"}))
    assert [r["date"] for r in rows] == ["2026-11-20"]
    rows = cx.query_transactions(conn, cx.parse_query({"text": "ifood", "limit": 1}))
    assert len(rows) == 1 and rows[0]["amount_cents"] == -4000


def test_format_transactions_masks_and_marks_pending(conn):
    acc = _db(conn)
    add_tx(conn, acc, "2026-11-28", "PIX 98765432101", -100, category="Outros", status="PENDING")
    text = cx.format_transactions(cx.query_transactions(conn, cx.TxQuery(text="PIX 9876")))
    assert "98765432101" not in text and "(pendente)" in text


def test_prompt_sections_and_history():
    p = cx.build_prompt("SNAP", [{"role": "user", "text": "oi"},
                                 {"role": "assistant", "text": "olá"}], "quanto gastei?")
    assert "=== DADOS ===\nSNAP" in p and "Matheus: oi" in p and "Assistente: olá" in p
    assert p.rstrip().endswith("quanto gastei?")
    assert "=== CONSULTA" in cx.build_prompt("S", [], "q", query_result="R")


def test_snapshot_lists_watch_rules_and_schema_knows_the_type(conn):
    from fin.organizer import watch
    _db(conn)
    watch.add_rule(conn, "category", "Restaurantes", 50000, "month")
    s = cx.build_snapshot(conn, TODAY)
    assert "VIGIAS DO USUÁRIO" in s and "- Restaurantes: R$ 0,00 de R$ 500,00 no mês" in s
    assert "add_watch_rule" in cx.RESPONSE_SCHEMA["properties"]["proposal"]["description"]
    assert "me avise se delivery passar de R$ 300" in cx.SYSTEM_PROMPT


def test_system_prompt_teaches_category_correction_to_propagate():
    assert "corrigir a categoria de uma compra" in cx.SYSTEM_PROMPT
    assert "trecho ESTÁVEL" in cx.SYSTEM_PROMPT
