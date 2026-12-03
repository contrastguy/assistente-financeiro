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


SPOT = "EBN SPOTIFY CURITIBA BRA"


def test_recurrence_two_consecutive_months(conn):
    add_item(conn)
    acc = add_account(conn)
    add_tx(conn, acc, "2026-09-05", SPOT, -2190)
    add_tx(conn, acc, "2026-10-05", SPOT, -2190)
    (r,) = rules.recurrences(conn, TODAY, CFG)
    assert r["monthly_cents"] == 2190 and r["merchant"] == "ebn spotify curitiba bra"
    assert r["first_pair"] == ("2026-09", "2026-10") and r["last_date"][:10] == "2026-10-05"
    assert r["annual_cents"] == 4380 and r["label"] == SPOT


def test_recurrence_negatives(conn):
    add_item(conn)
    acc = add_account(conn)
    add_tx(conn, acc, "2026-08-05", "A LOJA", -2190)
    add_tx(conn, acc, "2026-10-05", "A LOJA", -2190)
    add_tx(conn, acc, "2026-09-05", "B LOJA", -2190)
    add_tx(conn, acc, "2026-10-05", "B LOJA", -3000)
    assert rules.recurrences(conn, TODAY, CFG) == []


def test_recurrences_sorted_by_annual_cost(conn):
    add_item(conn)
    acc = add_account(conn)
    for m in ("2026-09-05", "2026-10-05"):
        add_tx(conn, acc, m, "BARATA", -1000)
        add_tx(conn, acc, m, "CARA", -9000)
    assert [r["merchant"] for r in rules.recurrences(conn, TODAY, CFG)] == ["cara", "barata"]


def test_new_subscription_since(conn):
    add_item(conn)
    acc = add_account(conn)
    add_tx(conn, acc, "2026-09-05", SPOT, -2190)
    add_tx(conn, acc, "2026-10-05", SPOT, -2190)
    assert rules.rule_new_subscription(conn, TODAY, CFG, date(2026, 10, 6)) == []
    (c,) = rules.rule_new_subscription(conn, TODAY, CFG, date(2026, 10, 5))
    assert c.key == "sub:ebn spotify curitiba bra" and c.urgency == "digest"
    assert c.target == "merchant:ebn spotify curitiba bra"
    assert c.text == f"🆕 Assinatura nova? {SPOT} ~R$ 21,90/mês"
    assert len(rules.rule_new_subscription(conn, TODAY, CFG, None)) == 1


def test_fees_and_iof(conn):
    add_item(conn)
    acc = add_account(conn)
    t = add_tx(conn, acc, "2026-11-02", "IOF S/ TRANS INTER REAIS", -123,
               category="Tax on financial operations")
    add_tx(conn, acc, "2026-11-02", "MERCADO", -5000, category="Groceries")
    (c,) = rules.rule_fees(conn, TODAY, CFG, None)
    assert c.key == f"fee:{t}" and c.urgency == "digest"
    assert c.target == "category:Tax on financial operations"
    assert c.text == "🏦 Tarifa/juros/IOF: IOF S/ TRANS INTER REAIS R$ 1,23 (Conta, 02/11)"
    assert rules.rule_fees(conn, TODAY, CFG, date(2026, 11, 3)) == []


def test_refund_without_purchase(conn):
    add_item(conn)
    card = add_account(conn, name="VISA", type="CREDIT")
    r1 = add_tx(conn, card, d(1), "LOJA X", 5000, category="Shopping")
    add_tx(conn, card, d(1), "PAGTO DEBITO AUTOMATICO", 5000, category="Transfer - Internal")
    (c,) = rules.rule_refund_without_purchase(conn, TODAY, CFG, None)
    assert c.key == f"ref:{r1}" and c.urgency == "digest" and c.target == "merchant:loja x"
    assert c.text == (f"↩️ Crédito sem compra correspondente: LOJA X R$ 50,00 (VISA, "
                      f"{(TODAY - timedelta(days=1)).strftime('%d/%m')})")
    add_tx(conn, card, d(11), "LOJA X", -5000, category="Shopping")
    assert rules.rule_refund_without_purchase(conn, TODAY, CFG, None) == []


def test_hostile_description_is_plain_and_short(conn):
    add_item(conn)
    acc = add_account(conn)
    _history(conn, acc)
    add_tx(conn, acc, d(1), "<b>OI</b> *x*\n" + "A" * 300, -35000, category="Shopping")
    (c,) = rules.rule_outlier(conn, TODAY, CFG, None)
    assert "<b>OI</b> *x*" in c.text and "\n" not in c.text
    desc = c.text.split("Gasto acima do normal: ", 1)[1].split(" R$ ", 1)[0]
    assert len(desc) <= 80


def test_all_rules_order():
    assert [f.__name__ for f in rules.ALL_RULES] == [
        "rule_connection", "rule_bill_due", "rule_duplicate", "rule_outlier",
        "rule_new_subscription", "rule_fees", "rule_refund_without_purchase", "rule_budget",
        "rule_watch"]


# --- I3: PENDING não é candidato (ao postar ganha outro id e re-alertaria) ---

def test_outlier_ignores_pending_until_posted(conn):
    add_item(conn)
    acc = add_account(conn)
    _history(conn, acc)
    add_tx(conn, acc, d(1), "TV NOVA", -35000, category="Shopping", status="PENDING")
    assert rules.rule_outlier(conn, TODAY, CFG, None) == []
    posted = add_tx(conn, acc, d(1), "TV NOVA", -35000, category="Shopping")
    assert [c.key for c in rules.rule_outlier(conn, TODAY, CFG, None)] == [f"out:{posted}"]


def test_fees_ignore_pending(conn):
    add_item(conn)
    acc = add_account(conn)
    add_tx(conn, acc, "2026-11-02", "IOF", -123, category="Tax on financial operations",
           status="PENDING")
    assert rules.rule_fees(conn, TODAY, CFG, None) == []
    posted = add_tx(conn, acc, "2026-11-02", "IOF", -123, category="Tax on financial operations")
    assert [c.key for c in rules.rule_fees(conn, TODAY, CFG, None)] == [f"fee:{posted}"]


def test_refund_ignores_pending_credit(conn):
    add_item(conn)
    card = add_account(conn, name="VISA", type="CREDIT")
    add_tx(conn, card, d(1), "LOJA X", 5000, category="Shopping", status="PENDING")
    assert rules.rule_refund_without_purchase(conn, TODAY, CFG, None) == []
    posted = add_tx(conn, card, d(1), "LOJA X", 5000, category="Shopping")
    assert [c.key for c in rules.rule_refund_without_purchase(conn, TODAY, CFG, None)] == [
        f"ref:{posted}"]


# --- I5: recorrência = exatamente uma cobrança por mês nos dois meses seguidos ---

def test_frequent_merchant_is_not_recurrence(conn):
    add_item(conn)
    acc = add_account(conn)
    for month in ("2026-08", "2026-09", "2026-10"):
        for day in (3, 9, 15, 21, 27):
            add_tx(conn, acc, f"{month}-{day:02d}", "SUPERMERCADO BOM", -15000)
    assert rules.recurrences(conn, TODAY, CFG) == []


def test_recurrence_needs_single_charge_in_both_months(conn):
    add_item(conn)
    acc = add_account(conn)
    add_tx(conn, acc, "2026-07-05", SPOT, -2190)
    add_tx(conn, acc, "2026-08-05", SPOT, -2190)
    add_tx(conn, acc, "2026-08-20", SPOT, -2190)  # duas em agosto: o par jul/ago não vale
    assert rules.recurrences(conn, TODAY, CFG) == []
    add_tx(conn, acc, "2026-09-05", SPOT, -2190)  # ago/set também não (agosto tem duas)
    assert rules.recurrences(conn, TODAY, CFG) == []
    add_tx(conn, acc, "2026-10-05", SPOT, -2190)  # set/out: uma em cada mês
    (r,) = rules.recurrences(conn, TODAY, CFG)
    assert r["first_pair"] == ("2026-09", "2026-10") and r["monthly_cents"] == 2190


# --- E2 Task 0b: alerta urgente de conexão só depois de 2 falhas seguidas ---

def _run(conn, item_id, ok, message="x", n=[0]):
    n[0] += 1
    conn.execute(
        "INSERT INTO sync_runs(item_id, started_at, finished_at, ok, message) VALUES (?,?,?,?,?)",
        (item_id, f"2026-11-{n[0]:02d}T10:00:00+00:00", f"2026-11-{n[0]:02d}T10:00:01+00:00",
         ok, message))


def test_connection_first_transient_failure_waits(conn):
    add_item(conn, level="ERRO", message="Inter: sem resposta path=/auth")
    _run(conn, "it1", 1)
    _run(conn, "it1", 0, "Inter: sem resposta path=/auth")
    assert rules.rule_connection(conn, TODAY, CFG, None) == []


def test_connection_second_consecutive_failure_alerts(conn):
    add_item(conn, level="ERRO", message="Inter: sem resposta path=/auth")
    _run(conn, "it1", 0, "Inter: sem resposta path=/auth")
    _run(conn, "it1", 0, "Inter: sem resposta path=/auth")
    (c,) = rules.rule_connection(conn, TODAY, CFG, None)
    assert c.urgency == "urgent"


def test_connection_reauth_failure_alerts_at_once(conn):
    add_item(conn, level="ERRO", message="consentimento vencido")
    _run(conn, "it1", 1)
    _run(conn, "it1", 0, "Inter: consentimento vencido. Coleta não executada.")
    assert len(rules.rule_connection(conn, TODAY, CFG, None)) == 1


def test_connection_error_reported_by_pluggy_alerts_at_once(conn):
    add_item(conn, level="ERRO", message="status LOGIN_ERROR")
    _run(conn, "it1", 1)  # a coleta rodou; o ERRO veio da própria saúde do item
    assert len(rules.rule_connection(conn, TODAY, CFG, None)) == 1


def test_connection_first_ever_run_failing_waits(conn):
    add_item(conn, level="ERRO", message="sem resposta")
    _run(conn, "it1", 0, "sem resposta")
    assert rules.rule_connection(conn, TODAY, CFG, None) == []


# --- E2 Task 4: categoria estourando o orçamento ---

def _budget_setup(conn, cents=100_000):
    from tests.factories import add_history
    add_item(conn)
    acc = add_account(conn)
    add_history(conn, acc, {m: {"Restaurantes": cents}
                            for m in ["2026-04", "2026-05", "2026-06", "2026-07", "2026-08",
                                      "2026-09", "2026-10"]})
    return acc


def test_budget_auto_alerts_at_120_not_before(conn):
    acc = _budget_setup(conn)  # orçamento automático R$ 1.000,00
    add_tx(conn, acc, "2026-11-03", "x", -119_000, category="Restaurantes")
    assert rules.rule_budget(conn, TODAY, CFG, None) == []
    add_tx(conn, acc, "2026-11-04", "x", -1_000, category="Restaurantes")
    (c,) = rules.rule_budget(conn, TODAY, CFG, None)
    assert c.key == "budget:restaurantes:2026-11" and c.rule == "budget"
    assert c.target == "category:Restaurantes" and c.urgency == "digest" and c.silenceable
    assert "120%" in c.text and "R$ 1.200,00 de R$ 1.000,00" in c.text


def test_budget_manual_alerts_at_100(conn):
    from fin.organizer.budget import set_override
    acc = _budget_setup(conn)
    set_override(conn, "Restaurantes", 50_000)
    add_tx(conn, acc, "2026-11-03", "x", -49_900, category="Restaurantes")
    assert rules.rule_budget(conn, TODAY, CFG, None) == []
    add_tx(conn, acc, "2026-11-04", "x", -100, category="Restaurantes")
    assert len(rules.rule_budget(conn, TODAY, CFG, None)) == 1


def test_budget_below_floor_never_alerts(conn):
    acc = _budget_setup(conn, cents=5_000)  # R$ 50,00 < piso de R$ 100,00
    add_tx(conn, acc, "2026-11-03", "x", -50_000, category="Restaurantes")
    assert rules.rule_budget(conn, TODAY, CFG, None) == []


def test_budget_key_changes_by_month(conn):
    acc = _budget_setup(conn)
    add_tx(conn, acc, "2026-11-03", "x", -150_000, category="Restaurantes")
    add_tx(conn, acc, "2026-12-03", "x", -150_000, category="Restaurantes")
    (nov,) = rules.rule_budget(conn, TODAY, CFG, None)
    (dec,) = rules.rule_budget(conn, date(2026, 12, 10), CFG, None)
    assert nov.key != dec.key


# --- E2: vigias criados pelo usuário ---

def test_watch_rule_fires_once_per_period_and_not_before(conn):
    from fin.organizer import watch
    add_item(conn)
    acc = add_account(conn)
    watch.add_rule(conn, "category", "Food delivery", 30000, "month")
    add_tx(conn, acc, "2026-11-03", "IFOOD", -29900, category="Food delivery")
    assert rules.rule_watch(conn, TODAY, CFG, None) == []
    add_tx(conn, acc, "2026-11-04", "RAPPI", -100, category="Food delivery")
    (c,) = rules.rule_watch(conn, TODAY, CFG, None)
    assert c.key == "watch:1:2026-11" and c.rule == "watch" and c.target == "watch:1"
    assert c.urgency == "immediate" and not c.silenceable
    assert "Food delivery: R$ 300,00 no mês (seu limite: R$ 300,00)" in c.text
    assert rules.rule_watch(conn, date(2026, 12, 3), CFG, None) == []  # mês novo recomeça


def test_watch_rule_week_key_and_merchant(conn):
    from fin.organizer import watch
    add_item(conn)
    acc = add_account(conn)
    watch.add_rule(conn, "merchant", "uber", 5000, "week")
    add_tx(conn, acc, "2026-11-09", "UBER *TRIP", -6000, category="Transport")  # segunda de TODAY
    (c,) = rules.rule_watch(conn, TODAY, CFG, None)
    assert c.key == "watch:1:2026-W46" and "gastos com 'uber': R$ 60,00 na semana" in c.text


def test_watch_without_rules_is_empty(conn):
    assert rules.rule_watch(conn, TODAY, CFG, None) == []
