from datetime import date, timedelta

from factories import add_account, add_bill, add_item, add_tx

from fin.vigia import rules
from fin.vigia.config import VigiaConfig
from fin.vigia.merchant import merchant_key, short_desc

TODAY = date(2026, 11, 10)
CFG = VigiaConfig()


def d(n: int) -> str:
    return (TODAY - timedelta(days=n)).isoformat()


def test_merchant_key():
    assert merchant_key("WIX.COM 1266763209     SANTDOPARNAIB BRA") == "wix com santdoparnaib bra"
    assert merchant_key(
        "PIX ENVIADO - DES  Bruno Roriz Spinelli  28/09 - DOCTO: 2315542"
    ) == "pix enviado des bruno roriz spinelli"
    assert merchant_key("EBN SPOTIFY            CURITIBA      BRA") == "ebn spotify curitiba bra"


def test_short_desc():
    assert short_desc("a  b\n c") == "a b c"
    out = short_desc("x" * 200)
    assert len(out) == 80 and out.endswith("…")


def test_item_accounts_label(conn):
    add_item(conn)
    assert rules.item_accounts_label(conn, "it1") == "MeuPluggy"
    add_account(conn, name="Banco Bradesco")
    add_account(conn, name="VISA SIGNATURE")
    add_account(conn, name="VISA SIGNATURE")
    assert rules.item_accounts_label(conn, "it1") == "Banco Bradesco / VISA SIGNATURE"


def test_connection_error_is_urgent_not_silenceable(conn):
    add_item(conn, level="ERRO", message="login falhou")
    add_account(conn, name="Banco Bradesco")
    add_account(conn, name="VISA SIGNATURE")
    out = rules.rule_connection(conn, TODAY, CFG, None)
    assert len(out) == 1
    c = out[0]
    assert c.urgency == "urgent" and c.silenceable is False
    assert c.key.endswith(TODAY.isoformat())
    assert c.text == "⚠️ Conexão com o banco (Banco Bradesco / VISA SIGNATURE): login falhou"


def test_connection_ok_and_inactive(conn):
    add_item(conn, "a", level="OK")
    add_item(conn, "b", level="ERRO", active=0)
    assert rules.rule_connection(conn, TODAY, CFG, None) == []


def test_connection_warning_weekly(conn):
    add_item(conn, level="AVISO", message="lento")
    (c,) = rules.rule_connection(conn, TODAY, CFG, None)
    iso = TODAY.isocalendar()
    assert c.key == f"connwarn:it1:{iso[0]}-{iso[1]}"
    assert c.urgency == "immediate" and c.silenceable is False


def test_renewal_warning(conn):
    add_item(conn, "old", active=0)
    acc = add_account(conn, item_id="old")
    add_tx(conn, acc, d(5), "X", -100)
    (c,) = rules.rule_connection(conn, TODAY, CFG, None)
    assert c.key.startswith(f"renew:{acc}:") and c.text.startswith("⚠️ conta '")
    assert c.urgency == "immediate" and c.silenceable is False


def test_bill_due_window(conn):
    add_item(conn)
    acc = add_account(conn, name="VISA", type="CREDIT", subtype="CREDIT_CARD")
    a = add_bill(conn, acc, TODAY.isoformat(), 10000)
    b = add_bill(conn, acc, (TODAY + timedelta(days=3)).isoformat(), 20000)
    add_bill(conn, acc, (TODAY + timedelta(days=4)).isoformat(), 30000)
    add_bill(conn, acc, (TODAY + timedelta(days=1)).isoformat(), 0)
    out = rules.rule_bill_due(conn, TODAY, CFG, None)
    assert {c.key for c in out} == {f"bill:{a}", f"bill:{b}"}
    by = {c.key: c for c in out}
    assert by[f"bill:{a}"].text == "💳 Fatura VISA vence 10/11/2026 (hoje): R$ 100,00"
    assert by[f"bill:{b}"].text == "💳 Fatura VISA vence 13/11/2026 (em 3 dias): R$ 200,00"
    assert by[f"bill:{a}"].target == f"account:{acc}"
    assert by[f"bill:{a}"].urgency == "immediate"


def test_bill_tomorrow(conn):
    add_item(conn)
    acc = add_account(conn, name="VISA", type="CREDIT")
    add_bill(conn, acc, (TODAY + timedelta(days=1)).isoformat(), 5000)
    (c,) = rules.rule_bill_due(conn, TODAY, CFG, None)
    assert "(amanhã)" in c.text


def test_duplicate_pair(conn):
    add_item(conn)
    acc = add_account(conn)
    a = add_tx(conn, acc, "2026-11-01", "NETFLIX", -5590)
    b = add_tx(conn, acc, "2026-11-03", "NETFLIX", -5590)
    (c,) = rules.rule_duplicate(conn, TODAY, CFG, None)
    assert c.key == f"dup:{a}:{b}" and c.urgency == "immediate"
    assert c.target == "merchant:netflix"
    assert c.text == "🔁 Cobrança repetida? NETFLIX R$ 55,90 em Conta, dias 01/11 e 03/11"


def test_duplicate_negatives(conn):
    add_item(conn)
    acc = add_account(conn)
    add_tx(conn, acc, "2026-11-01", "FAR", -5590)
    add_tx(conn, acc, "2026-11-05", "FAR", -5590)
    add_tx(conn, acc, "2026-11-01", "PEND", -5590)
    add_tx(conn, acc, "2026-11-02", "PEND", -5590, status="PENDING")
    add_tx(conn, acc, "2026-11-01", "PARC", -5590, total_installments=10)
    add_tx(conn, acc, "2026-11-02", "PARC", -5590, total_installments=10)
    add_tx(conn, acc, "2026-11-01", "FAT", -5590, category="Credit card payment")
    add_tx(conn, acc, "2026-11-02", "FAT", -5590, category="Credit card payment")
    assert rules.rule_duplicate(conn, TODAY, CFG, None) == []


def _history(conn, acc, n=6, cents=-10000):
    for i in range(n):
        add_tx(conn, acc, d(30 * (i + 1) + 20), "LOJA", cents, category="Shopping")


def test_outlier_thresholds(conn):
    add_item(conn)
    acc = add_account(conn)
    _history(conn, acc)
    t1 = add_tx(conn, acc, d(1), "TV NOVA", -35000, category="Shopping")
    t2 = add_tx(conn, acc, d(2), "JOIA", -120000, category="Shopping")
    add_tx(conn, acc, d(3), "MEIA", -25000, category="Shopping")
    out = {c.key: c for c in rules.rule_outlier(conn, TODAY, CFG, None)}
    assert set(out) == {f"out:{t1}", f"out:{t2}"}
    assert out[f"out:{t1}"].urgency == "digest"
    assert out[f"out:{t2}"].urgency == "immediate"
    assert out[f"out:{t1}"].target == "category:Shopping"
    assert out[f"out:{t1}"].text == (
        "📈 Gasto acima do normal: TV NOVA R$ 350,00 em Shopping (Conta, "
        f"{(TODAY - timedelta(days=1)).strftime('%d/%m')}). Normal nessa categoria: ~R$ 100,00")


def test_outlier_min_samples_and_future_sample(conn):
    add_item(conn)
    acc = add_account(conn)
    _history(conn, acc, n=4)
    add_tx(conn, acc, d(1), "TV", -35000, category="Shopping")
    assert rules.rule_outlier(conn, TODAY, CFG, None) == []
    # quinta amostra e posterior a transacao: nao conta
    add_tx(conn, acc, TODAY.isoformat(), "DEPOIS", -10000, category="Shopping")
    assert [c for c in rules.rule_outlier(conn, TODAY, CFG, None) if "TV" in c.text] == []


def test_since_limits_scan(conn):
    add_item(conn)
    acc = add_account(conn)
    _history(conn, acc)
    add_tx(conn, acc, d(50), "TV NOVA", -35000, category="Shopping")
    since = TODAY - timedelta(days=40)
    assert rules.rule_outlier(conn, TODAY, CFG, since) == []
    assert len(rules.rule_outlier(conn, TODAY, CFG, None)) == 1
