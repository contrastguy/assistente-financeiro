import json
import os
from datetime import date
from pathlib import Path

import pytest
import respx
from typer.testing import CliRunner

from conftest import load_fixture
from fin import cli
from fin.cli import app
from fin.db import connect, migrate

SECRET = "s3cr3t-value-xyz"
ITEM = "11111111-1111-4111-8111-111111111111"
OFX = Path(__file__).parent / "fixtures" / "ofx" / "inter_v2.ofx"


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # nenhum .env real é lido
    monkeypatch.setenv("PLUGGY_CLIENT_ID", "cid")
    monkeypatch.setenv("PLUGGY_CLIENT_SECRET", SECRET)
    monkeypatch.setenv("PLUGGY_ITEM_IDS", ITEM)
    path = tmp_path / "dados" / "fin.db"
    monkeypatch.setenv("FIN_DB_PATH", str(path))
    monkeypatch.setattr(cli, "_today", lambda: date(2026, 11, 7))
    return path


@pytest.fixture
def cli_runner():
    return CliRunner()


@pytest.fixture
def use_fake(monkeypatch, fake_client):
    monkeypatch.setattr(cli, "client_factory", lambda settings: fake_client)
    return fake_client


def _seed(path, accounts=(), txs=()):
    conn = connect(path)
    migrate(conn)
    for key, name, cents in accounts:
        conn.execute(
            "insert into accounts(account_key, type, subtype, name, number_tail, balance_cents,"
            " updated_at) values (?, 'BANK', 'CHECKING_ACCOUNT', ?, '', ?, 'x')",
            (key, name, cents))
    for i, (day, desc, cents) in enumerate(txs):
        conn.execute(
            "insert into transactions(account_id, source, external_id, date, description,"
            " amount_cents, status, imported_at) values (1, 'ofx', ?, ?, ?, ?, 'POSTED', 'x')",
            (f"e{i}", day, desc, cents))
    conn.commit()
    conn.close()


def test_cli_null_balance_and_bill_total_print_dash(cli_runner, db_path, use_fake):
    use_fake.accounts[0]["balance"] = None
    use_fake.bills = [{**use_fake.bills[0], "totalAmount": None}]
    cli_runner.invoke(app, ["sync"])
    res = cli_runner.invoke(app, ["saldo"])
    assert res.exit_code == 0
    line = next(l for l in res.stdout.splitlines() if "Conta Corrente" in l)
    assert line.rstrip().endswith(" -") and "R$ 0,00" not in line
    rows = {r["name"]: r for r in json.loads(cli_runner.invoke(app, ["saldo", "--json"]).stdout)}
    assert rows["Conta Corrente"]["balance_cents"] is None
    res = cli_runner.invoke(app, ["faturas"])
    assert res.exit_code == 0 and "20/11/2026" in res.stdout
    assert json.loads(cli_runner.invoke(app, ["faturas", "--json"]).stdout)[0]["total_cents"] is None


def test_cli_sync_ok_exit_0_and_commits(cli_runner, db_path, use_fake):
    res = cli_runner.invoke(app, ["sync"])
    assert res.exit_code == 0, res.output
    assert ITEM in res.stdout and "OK" in res.stdout
    conn = connect(db_path)
    assert conn.execute("select count(*) from accounts").fetchone()[0] == 2
    assert conn.execute("select count(*) from sync_runs where ok=1").fetchone()[0] == 1


def test_cli_sync_exit_code_1_on_error(cli_runner, db_path, use_fake):
    use_fake.item = load_fixture("item_expired.json")
    res = cli_runner.invoke(app, ["sync"])
    assert res.exit_code == 1
    assert "ERRO" in res.stdout and "Traceback" not in res.output


def test_cli_sync_exit_1_on_health_erro_even_if_collected(cli_runner, db_path, use_fake):
    use_fake.item = {**use_fake.item, "status": "OUTDATED"}
    res = cli_runner.invoke(app, ["sync", "--json"])
    assert res.exit_code == 1
    [row] = json.loads(res.stdout)
    assert row["ok"] is True and row["health_level"] == "ERRO"


def test_cli_sync_json(cli_runner, db_path, use_fake):
    res = cli_runner.invoke(app, ["sync", "--json"])
    assert res.exit_code == 0
    assert json.loads(res.stdout) == [
        {"item_id": ITEM, "ok": True, "health_level": "OK",
         "message": json.loads(res.stdout)[0]["message"]}]


def test_cli_gastos_json(cli_runner, db_path):
    _seed(db_path, accounts=[("manual:Carteira", "Carteira", 0)], txs=[
        ("2026-10-03", "Padaria", -1050), ("2026-10-20", "Padaria", -200),
        ("2026-09-30", "Padaria", -999)])
    res = cli_runner.invoke(app, ["gastos", "--mes", "2026-10", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert isinstance(data, list)
    assert data == [{"category": "Sem categoria", "total_cents": 1250}]


def test_cli_gastos_default_month_and_table(cli_runner, db_path):
    _seed(db_path, accounts=[("manual:Carteira", "Carteira", 0)],
          txs=[("2026-11-02", "Café", -123456)])
    res = cli_runner.invoke(app, ["gastos"])
    assert res.exit_code == 0
    assert "Sem categoria" in res.stdout and "R$ 1.234,56" in res.stdout


def test_cli_gastos_invalid_month(cli_runner, db_path):
    res = cli_runner.invoke(app, ["gastos", "--mes", "2026-13"])
    assert res.exit_code == 1
    assert "AAAA-MM" in res.stderr and "Traceback" not in res.output


def test_cli_money_format(cli_runner, db_path):
    _seed(db_path, accounts=[("manual:Carteira", "Carteira", 123456),
                             ("manual:Cheque", "Cheque", -50)])
    res = cli_runner.invoke(app, ["saldo"])
    assert res.exit_code == 0
    assert "R$ 1.234,56" in res.stdout and "-R$ 0,50" in res.stdout
    res = cli_runner.invoke(app, ["saldo", "--json"])
    assert {r["name"]: r["balance_cents"] for r in json.loads(res.stdout)} == {
        "Carteira": 123456, "Cheque": -50}


def test_read_only_commands_do_not_need_pluggy_vars(cli_runner, db_path, monkeypatch):
    for var in ("PLUGGY_CLIENT_ID", "PLUGGY_CLIENT_SECRET", "PLUGGY_ITEM_IDS"):
        monkeypatch.delenv(var)
    for args in (["saldo"], ["status"], ["faturas"], ["investimentos"], ["regra", "list"],
                 ["gastos", "--mes", "2026-10"]):
        res = cli_runner.invoke(app, args)
        assert res.exit_code == 0, (args, res.output)


def test_cli_sync_config_error(cli_runner, db_path, monkeypatch):
    monkeypatch.delenv("PLUGGY_ITEM_IDS")
    res = cli_runner.invoke(app, ["sync"])
    assert res.exit_code == 1
    assert "PLUGGY_ITEM_IDS" in res.stderr
    assert SECRET not in res.output and "Traceback" not in res.output


def test_cli_never_prints_secret(cli_runner, db_path):
    # fábrica real (PluggyClient); a Pluggy recusa as credenciais e ecoa o secret no corpo
    with respx.mock(base_url="https://api.pluggy.ai") as mock:
        mock.post("/auth").respond(
            401, json={"code": "INVALID_CREDENTIALS", "message": f"bad secret {SECRET}"})
        for args in (["sync"], ["sync", "--json"]):
            res = cli_runner.invoke(app, args)
            assert res.exit_code == 1
            assert SECRET not in res.stdout and SECRET not in res.stderr
            assert "INVALID_CREDENTIALS" in res.stdout
    res = cli_runner.invoke(app, ["status"])
    assert res.exit_code == 1 and SECRET not in res.output


def test_cli_status(cli_runner, db_path, use_fake):
    cli_runner.invoke(app, ["sync"])
    res = cli_runner.invoke(app, ["status"])
    assert res.exit_code == 0 and "Inter" in res.stdout
    res = cli_runner.invoke(app, ["status", "--json"])
    [row] = json.loads(res.stdout)
    assert row["item_id"] == ITEM and row["health_level"] == "OK" and row["last_ok_sync"]

    use_fake.item = load_fixture("item_expired.json")
    cli_runner.invoke(app, ["sync"])
    res = cli_runner.invoke(app, ["status"])
    assert res.exit_code == 1 and "ERRO" in res.stdout


def test_cli_status_ignores_erro_of_inactive_item(cli_runner, db_path, use_fake, monkeypatch):
    use_fake.item = load_fixture("item_expired.json")
    cli_runner.invoke(app, ["sync"])
    monkeypatch.setenv("PLUGGY_ITEM_IDS", "outro-item")
    use_fake.item = {**load_fixture("item.json"), "id": "outro-item"}
    cli_runner.invoke(app, ["sync"])
    res = cli_runner.invoke(app, ["status"])
    assert res.exit_code == 0, res.output
    assert "inativo" in res.stdout


def test_cli_faturas_e_investimentos(cli_runner, db_path, use_fake):
    cli_runner.invoke(app, ["sync"])
    res = cli_runner.invoke(app, ["faturas"])
    assert res.exit_code == 0 and "R$ 1.209,50" in res.stdout and "20/11/2026" in res.stdout
    res = cli_runner.invoke(app, ["faturas", "--json"])
    assert json.loads(res.stdout)[0]["total_cents"] == 120950
    res = cli_runner.invoke(app, ["investimentos"])
    assert res.exit_code == 0 and "FIXED_INCOME" in res.stdout and "R$ " in res.stdout
    res = cli_runner.invoke(app, ["investimentos", "--json"])
    data = json.loads(res.stdout)
    assert set(data) == {"by_type", "assets"} and data["assets"]


def test_cli_import_ofx(cli_runner, db_path):
    res = cli_runner.invoke(app, ["import-ofx", str(OFX), "--nova-conta", "Inter OFX"])
    assert res.exit_code == 0, res.output
    assert "3" in res.stdout
    res = cli_runner.invoke(app, ["import-ofx", str(OFX), "--nova-conta", "Inter OFX", "--json"])
    out = json.loads(res.stdout)
    assert {k: out[k] for k in ("inserted", "skipped", "duplicates")} == {
        "inserted": 0, "skipped": 3, "duplicates": 0}
    assert out["balance"] == "igual" and "já estava gravado" in out["balance_note"]
    conn = connect(db_path)
    assert conn.execute("select count(*) from transactions").fetchone()[0] == 3


def test_cli_import_ofx_requires_exactly_one_target(cli_runner, db_path):
    for extra in ([], ["--conta", "1", "--nova-conta", "X"]):
        res = cli_runner.invoke(app, ["import-ofx", str(OFX), *extra])
        assert res.exit_code == 1
        assert "--conta" in res.stderr and "Traceback" not in res.output


def test_cli_import_ofx_errors(cli_runner, db_path, tmp_path):
    res = cli_runner.invoke(app, ["import-ofx", str(OFX), "--conta", "99"])
    assert res.exit_code == 1 and "99" in res.stderr
    res = cli_runner.invoke(app, ["import-ofx", str(tmp_path / "nao.ofx"), "--nova-conta", "X"])
    assert res.exit_code == 1 and "Traceback" not in res.output and res.stderr


def test_cli_regra(cli_runner, db_path):
    res = cli_runner.invoke(app, ["regra", "add", "padaria", "Alimentação"])
    assert res.exit_code == 0, res.output
    conn = connect(db_path)  # prova o commit
    assert tuple(conn.execute("select pattern, category from category_rules").fetchall()[0]) == (
        "padaria", "Alimentação")
    res = cli_runner.invoke(app, ["regra", "list", "--json"])
    [rule] = json.loads(res.stdout)
    assert rule["pattern"] == "padaria" and rule["category"] == "Alimentação"
    assert "Alimentação" in cli_runner.invoke(app, ["regra", "list"]).stdout
    res = cli_runner.invoke(app, ["regra", "add", " ", "X"])
    assert res.exit_code == 1 and res.stderr


def test_cli_saldo_shows_internal_id(cli_runner, db_path):
    _seed(db_path, accounts=[("manual:Carteira", "Carteira", 100)])
    res = cli_runner.invoke(app, ["saldo"])
    assert res.exit_code == 0
    assert res.stdout.split()[0] == "1"  # coluna ID (usar em import-ofx --conta)
    [row] = json.loads(cli_runner.invoke(app, ["saldo", "--json"]).stdout)
    assert row["id"] == 1


def test_cli_status_shows_consent_and_last_update(cli_runner, db_path, use_fake):
    cli_runner.invoke(app, ["sync"])
    res = cli_runner.invoke(app, ["status"])
    assert res.exit_code == 0
    assert "Consentimento até 01/03/2027" in res.stdout
    assert "Inter (conector 823, item " in res.stdout  # dia-1: anotar connector.id/nome de cada item
    assert "Atualizado no banco: 06/11/2026 06:30" in res.stdout  # 09:30Z em São Paulo
    [row] = json.loads(cli_runner.invoke(app, ["status", "--json"]).stdout)
    assert row["consent_expires_at"] == "2027-03-01T12:00:00.000Z"
    assert row["last_updated_at"] == "2026-11-06T09:30:00.000Z"
    assert row["renewal_warnings"] == []


def test_cli_status_renewal_warning(cli_runner, db_path, use_fake, monkeypatch):
    cli_runner.invoke(app, ["sync"])
    # renovação que trocou o final do cartão: conta nova, a antiga fica no item inativo
    monkeypatch.setenv("PLUGGY_ITEM_IDS", "novo-item")
    use_fake.item = {**load_fixture("item.json"), "id": "novo-item"}
    use_fake.accounts = [
        {**use_fake.accounts[0], "id": "acc-n1"},
        {**use_fake.accounts[1], "id": "acc-n2", "number": "xxxx9999"},
    ]
    old_ids = [a["id"] for a in load_fixture("accounts.json")["results"]]
    use_fake.transactions = {
        new: [{**t, "id": t["id"] + "-n"} for t in use_fake.transactions[old]]
        for old, new in zip(old_ids, ("acc-n1", "acc-n2"))}
    cli_runner.invoke(app, ["sync"])
    res = cli_runner.invoke(app, ["status"])
    assert res.exit_code == 0, res.output
    assert "AVISO" in res.stdout and "Mastercard Black" in res.stdout and "8670" in res.stdout
    rows = {r["item_id"]: r for r in json.loads(cli_runner.invoke(app, ["status", "--json"]).stdout)}
    [w] = rows[ITEM]["renewal_warnings"]
    assert "8670" in w["message"] and rows["novo-item"]["renewal_warnings"] == []


def test_vigia_command(cli_runner, db_path, monkeypatch):
    from datetime import datetime, timezone
    _seed(db_path, accounts=[("a1", "Conta", 0)])
    monkeypatch.setattr(cli, "_now_utc", lambda: datetime(2026, 11, 7, 15, 0, tzinfo=timezone.utc))
    res = cli_runner.invoke(app, ["vigia"])
    assert res.exit_code == 0, res.output
    assert "base inicial" in res.stdout
    res = cli_runner.invoke(app, ["vigia"])
    assert res.exit_code == 0, res.output
    assert "Vigia: 0 novos (0 na fila, 0 no resumo, 0 silenciados)" in res.stdout
    res = cli_runner.invoke(app, ["vigia", "--json"])
    assert json.loads(res.stdout)["new"] == 0


def test_telegram_chat_id_lists_chats(cli_runner, db_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:tok")
    updates = {"ok": True, "result": [{"update_id": 1, "message": {
        "message_id": 1, "chat": {"id": 555, "first_name": "Matheus"}, "text": "/start"}}]}
    with respx.mock(base_url="https://api.telegram.org") as mock:
        mock.post("/bot123:tok/getUpdates").respond(json=updates)
        r = cli_runner.invoke(app, ["telegram-chat-id"])
    assert r.exit_code == 0, r.output
    assert "555" in r.output and "Matheus" in r.output
    with respx.mock(base_url="https://api.telegram.org") as mock:
        mock.post("/bot123:tok/getUpdates").respond(json={"ok": True, "result": []})
        r = cli_runner.invoke(app, ["telegram-chat-id"])
    assert r.exit_code == 0 and "Mande /start" in r.output


def test_bot_requires_telegram_env(cli_runner, db_path, monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    r = cli_runner.invoke(app, ["bot"])
    assert r.exit_code == 1
    assert "TELEGRAM_BOT_TOKEN" in r.output
    assert "Traceback" not in r.output


# --- E2 Task 11: fin ask ---

class _AskAi:
    def __init__(self, result):
        self.result = result
        self.prompts = []

    def ask(self, system, prompt, schema):
        self.prompts.append(prompt)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def _ask_db(db_path):
    from tests.factories import add_account, add_history, add_item
    conn = connect(db_path)
    migrate(conn)
    add_item(conn)
    acc = add_account(conn)
    add_history(conn, acc, {m: {"Restaurantes": 64000} for m in
                            ["2026-04", "2026-05", "2026-06", "2026-07", "2026-08", "2026-09",
                             "2026-10"]})
    conn.commit()
    conn.close()


def test_ask_prints_reply_and_usage(db_path, cli_runner, monkeypatch):
    from fin.chat.claude_cli import AiResult
    _ask_db(db_path)
    ai = _AskAi(AiResult({"reply": "Gastou R$ 640,00.", "proposal": None, "query": None},
                         "Gastou R$ 640,00.", 1200, 160, 0.0066))
    monkeypatch.setattr(cli, "_ai_factory", lambda: ai)
    r = cli_runner.invoke(app, ["ask", "quanto gastei?"])
    assert r.exit_code == 0, r.output
    assert "Gastou R$ 640,00." in r.stdout and "tokens 1200/160" in r.output
    assert "quanto gastei?" in ai.prompts[0]


def test_ask_proposal_goes_to_outbox_with_buttons_not_to_db(db_path, cli_runner, monkeypatch):
    from fin.chat.claude_cli import AiResult
    _ask_db(db_path)
    prop = {"kind": "set_budget", "category": "Restaurantes", "amount_cents": 80000}
    ai = _AskAi(AiResult({"reply": "Posso.", "proposal": prop, "query": None}, "Posso."))
    monkeypatch.setattr(cli, "_ai_factory", lambda: ai)
    r = cli_runner.invoke(app, ["ask", "--json", "aumenta restaurantes para 800"])
    assert r.exit_code == 0, r.output
    data = json.loads(r.stdout)
    assert data["proposal_queued_for_telegram"] is True and data["proposal_id"] == 1
    conn = connect(db_path)
    text, buttons = conn.execute("select text, buttons_json from outbox where urgency = 'urgent'").fetchone()
    assert "800,00" in text and json.loads(buttons)[0][0] == ["Salvar ✅", "pr:ok:1"]
    assert conn.execute("select count(*) from budget_overrides").fetchone()[0] == 0  # só o botão grava


def test_ask_ai_failure_is_friendly_and_exit_zero(db_path, cli_runner, monkeypatch):
    from fin.chat.claude_cli import AiTimeout
    _ask_db(db_path)
    monkeypatch.setattr(cli, "_ai_factory", lambda: _AskAi(AiTimeout("x")))
    r = cli_runner.invoke(app, ["ask", "oi"])
    assert r.exit_code == 0 and "Não consegui responder agora" in r.stdout
    assert "FALHOU AiTimeout" in r.output


def test_mercado_command_refreshes_and_prints_with_dates(db_path, cli_runner, monkeypatch):
    from test_market import Http
    monkeypatch.setattr(cli, "_market_http", lambda: Http())
    monkeypatch.setattr(cli, "_today", lambda: date(2026, 12, 2))
    r = cli_runner.invoke(app, ["mercado"])
    assert r.exit_code == 0, r.output
    assert "CDI: 13,65% a.a. (BCB/SGS, 01/12/2026)" in r.output
    assert "[sgs: ok]" in r.output
    r2 = cli_runner.invoke(app, ["mercado", "--offline"])  # só o cache, sem rede
    assert r2.exit_code == 0 and "Selic meta" in r2.output and "[sgs" not in r2.output


def _market_ready(db_path, cli_runner, monkeypatch):
    from test_market import Http
    monkeypatch.setattr(cli, "_market_http", lambda: Http())
    monkeypatch.setattr(cli, "_today", lambda: date(2026, 12, 2))
    assert cli_runner.invoke(app, ["mercado"]).exit_code == 0


def test_comparar_command(db_path, cli_runner, monkeypatch):
    _market_ready(db_path, cli_runner, monkeypatch)
    r = cli_runner.invoke(app, ["comparar", "10.000,50", "--meses", "12", "--cdb", "110"])
    assert r.exit_code == 0, r.output
    assert "Comparação para R$ 10.000,50 por 12 meses" in r.output and "CDB/RDB 110% do CDI" in r.output
    assert "Premissas e fontes" in r.output


def test_comparar_validates_input_and_missing_market(db_path, cli_runner, monkeypatch):
    monkeypatch.setattr(cli, "_today", lambda: date(2026, 12, 2))
    r = cli_runner.invoke(app, ["comparar", "10000"])
    assert r.exit_code == 1 and "fin mercado" in r.output
    assert cli_runner.invoke(app, ["comparar", "abc"]).exit_code == 1
    assert cli_runner.invoke(app, ["comparar", "100", "--meses", "0"]).exit_code == 1


def test_metas_parcelas_reserva_commands_run_on_empty_db(db_path, cli_runner, monkeypatch):
    monkeypatch.setattr(cli, "_today", lambda: date(2026, 12, 2))
    assert "ainda não tem metas" in cli_runner.invoke(app, ["metas"]).output
    assert "Nenhuma compra parcelada" in cli_runner.invoke(app, ["parcelas"]).output
    assert "3 meses de histórico" in cli_runner.invoke(app, ["reserva"]).output
    assert cli_runner.invoke(app, ["reserva", "--alvo", "99"]).exit_code == 1


def _closing_db(db_path):
    from tests.factories import add_account, add_history, add_item, add_tx
    conn = connect(db_path)
    migrate(conn)
    add_item(conn)
    acc = add_account(conn)
    add_history(conn, acc, {f"2026-{m:02d}": {"Eating out": 100_000} for m in range(3, 11)})
    add_tx(conn, acc, "2026-10-05", "SALARIO", 500_000, category="Salary")
    conn.commit()
    conn.close()


class _ClosingAi:
    def __init__(self):
        self.n = 0

    def ask(self, system, prompt, schema):
        from fin.chat.claude_cli import AiResult
        self.n += 1
        return AiResult({"summary": "Mês calmo.", "highlights": [], "attention": []}, "", 10, 5, 0.01)


def test_fechamento_rehearsal_prints_text_and_writes_files_without_storing(db_path, cli_runner, monkeypatch, tmp_path):
    _closing_db(db_path)
    ai = _ClosingAi()
    monkeypatch.setattr(cli, "_ai_factory", lambda: ai)
    monkeypatch.setattr(cli, "_today", lambda: date(2026, 11, 4))
    out = tmp_path / "saida"
    r = cli_runner.invoke(app, ["fechamento", "--saida", str(out)])
    assert r.exit_code == 0, r.output
    assert "Fechamento de outubro/2026" in r.stdout and "Mês calmo." in r.stdout and ai.n == 1
    assert (out / "fechamento-2026-10.txt").read_text(encoding="utf-8").startswith("📊")
    pngs = sorted(p.name for p in out.glob("*.png"))
    assert pngs and pngs[0].startswith("grafico-1-2026-10")
    assert (out / pngs[0]).read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    conn = connect(db_path)
    assert conn.execute("SELECT count(*) FROM monthly_reports").fetchone()[0] == 0  # ensaio


def test_fechamento_without_ai(db_path, cli_runner, monkeypatch):
    _closing_db(db_path)
    monkeypatch.setattr(cli, "_ai_factory", lambda: pytest.fail("não deve chamar a IA"))
    monkeypatch.setattr(cli, "_today", lambda: date(2026, 11, 4))
    r = cli_runner.invoke(app, ["fechamento", "2026-10", "--sem-ia"])
    assert r.exit_code == 0 and "Sem análise por IA" in r.stdout


def test_fechamento_auto_stores_and_queues_once_and_never_sends(db_path, cli_runner, monkeypatch):
    _closing_db(db_path)
    ai = _ClosingAi()
    monkeypatch.setattr(cli, "_ai_factory", lambda: ai)
    monkeypatch.setattr(cli, "_today", lambda: date(2026, 11, 4))
    r = cli_runner.invoke(app, ["fechamento", "--auto"])
    assert r.exit_code == 0 and "2026-10 guardado e enfileirado" in r.stdout
    again = cli_runner.invoke(app, ["fechamento", "--auto"])
    assert "Nada a fechar" in again.stdout and ai.n == 1
    conn = connect(db_path)
    assert conn.execute("SELECT count(*) FROM monthly_reports").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM report_items WHERE sent_at IS NULL").fetchone()[0] >= 3


@pytest.mark.parametrize("args", [["2026-13"], ["2027-01"], ["2020-01"], ["--auto", "2026-10"]])
def test_fechamento_bad_input_is_friendly(db_path, cli_runner, monkeypatch, args):
    _closing_db(db_path)
    monkeypatch.setattr(cli, "_today", lambda: date(2026, 11, 4))
    r = cli_runner.invoke(app, ["fechamento", "--sem-ia", *args])
    assert r.exit_code == 1 and "Traceback" not in r.output and r.stderr.startswith("Erro:")


# --- instância única (bot e sync) ---

def test_bot_refuses_a_second_instance_with_exit_3(cli_runner, db_path, monkeypatch):
    from fin.singleton import InstanceLock
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:tok")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "7")
    monkeypatch.setattr("fin.telegram.bot.run_bot", lambda *a, **k: pytest.fail("não deveria subir"))
    with InstanceLock(db_path.parent / "bot.lock"):
        r = cli_runner.invoke(app, ["bot"])
    assert r.exit_code == cli.EXIT_ALREADY_RUNNING == 3
    assert "o bot já está em execução" in r.stderr and "Traceback" not in r.output


def test_bot_takes_and_releases_the_lock(cli_runner, db_path, monkeypatch):
    from fin.singleton import InstanceLock, read_pid
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:tok")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "7")
    seen = {}

    def fake_run_bot(settings, **kw):
        seen["pid"] = read_pid(db_path.parent / "bot.lock")

    monkeypatch.setattr("fin.telegram.bot.run_bot", fake_run_bot)
    r = cli_runner.invoke(app, ["bot"])
    assert r.exit_code == 0 and seen["pid"] == os.getpid()
    InstanceLock(db_path.parent / "bot.lock").acquire()  # liberou ao sair


def test_missing_telegram_config_still_reports_config_error_and_frees_the_lock(cli_runner, db_path, monkeypatch):
    from fin.singleton import InstanceLock
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    r = cli_runner.invoke(app, ["bot"])
    assert r.exit_code == 1 and "TELEGRAM_BOT_TOKEN" in r.output
    InstanceLock(db_path.parent / "bot.lock").acquire()


def test_sync_refuses_while_another_sync_runs(cli_runner, db_path, use_fake):
    from fin.singleton import InstanceLock
    with InstanceLock(db_path.parent / "sync.lock"):
        r = cli_runner.invoke(app, ["sync"])
    assert r.exit_code == 3 and "outro sync já está em execução" in r.stderr


def _snapshot(path, account_id, day, cents, source="pluggy", captured_at=None):
    conn = connect(path)
    conn.execute(
        "insert into account_snapshots(account_id, date, balance_cents, captured_at, source)"
        " values (?, ?, ?, ?, ?)",
        (account_id, day, cents, captured_at or f"{day}T18:00:00+00:00", source))
    conn.commit()
    conn.close()


def _data(path):
    """Linhas das tabelas que o saldo-em lê (o arquivo em si muda: `_open` roda migrate)."""
    conn = connect(path)
    try:
        return {t: [tuple(r) for r in conn.execute(f"select * from {t} order by rowid")]
                for t in ("accounts", "transactions", "account_snapshots", "investment_snapshots")}
    finally:
        conn.close()


def test_cli_saldo_em_json_is_transparent_and_read_only(cli_runner, db_path):
    _seed(db_path, accounts=[("manual:Corrente", "Corrente", 0)],
          txs=[("2026-11-05", "mercado", -2500)])
    _snapshot(db_path, 1, "2026-11-06", 100000)
    before = _data(db_path)
    res = cli_runner.invoke(app, ["saldo-em", "2026-11-04", "--json"])
    assert res.exit_code == 0, res.output
    out = json.loads(res.stdout)
    assert (out["date"], out["official"], out["max_stale_days"]) == ("2026-11-04", False, 7)
    assert out["investments"] == [] and out["cards"] == [] and len(out["notes"]) == 2
    [acc] = out["accounts"]
    assert (acc["name"], acc["balance_cents"], acc["range_cents"], acc["source"], acc["as_of"],
            acc["stale_days"], acc["captured_at"], acc["captured_at_local"]) == (
        "Corrente", 102500, None, "reconstruido", "2026-11-06", 2,
        "2026-11-06T18:00:00+00:00", "2026-11-06T15:00")
    assert acc["warnings"][0].startswith("estimativa, não é saldo do banco")
    assert _data(db_path) == before


def test_cli_saldo_em_text_labels_and_warnings(cli_runner, db_path):
    _seed(db_path, accounts=[("manual:Corrente", "Corrente", 0)])
    _snapshot(db_path, 1, "2026-11-01", 4200, source="ofx", captured_at="2026-11-01")
    res = cli_runner.invoke(app, ["saldo-em", "2026-11-03"])
    assert res.exit_code == 0, res.output
    assert "Saldos em 03/11/2026" in res.stdout
    assert "R$ 42,00" in res.stdout and "saldo antigo, de 01/11/2026 (2 dia(s) antes)" in res.stdout
    assert "- não é o saldo da data" in res.stdout
    assert "Atenção: Nenhum valor aqui é o saldo oficial" in res.stdout
    assert "Conta conjunta" in res.stdout
    res = cli_runner.invoke(app, ["saldo-em", "2026-11-01"])
    assert "extrato OFX do dia, sem hora" in res.stdout
    res = cli_runner.invoke(app, ["saldo-em", "2026-11-03", "--max-dias", "1"])
    assert "R$ 42,00" not in res.stdout and "valor omitido" in res.stdout


def test_cli_saldo_em_range_and_cards(cli_runner, db_path):
    _seed(db_path, accounts=[("manual:Corrente", "Corrente", 0)],
          txs=[("2026-11-06", "salario", 5000)])
    _snapshot(db_path, 1, "2026-11-06", 100000)
    conn = connect(db_path)
    conn.execute(
        "insert into accounts(account_key, type, subtype, name, number_tail, balance_cents,"
        " updated_at) values ('manual:Cartao', 'CREDIT', 'CREDIT_CARD', 'Cartao', '', 0, 'x')")
    conn.commit()
    conn.close()
    _snapshot(db_path, 2, "2026-11-05", 3000)
    res = cli_runner.invoke(app, ["saldo-em", "2026-11-05"])
    assert res.exit_code == 0, res.output
    assert "entre R$ 950,00 e R$ 1.000,00" in res.stdout and "ESTIMATIVA" in res.stdout
    assert "Cartões (dívida, não é saldo de conta):" in res.stdout
    out = json.loads(cli_runner.invoke(app, ["saldo-em", "2026-11-05", "--json"]).stdout)
    assert [a["name"] for a in out["accounts"]] == ["Corrente"]
    assert [c["name"] for c in out["cards"]] == ["Cartao"]
    assert out["accounts"][0]["range_cents"] == [95000, 100000]
    # no próprio dia da foto (lida às 15:00) o salário sem hora pode ter entrado depois: faixa
    res = cli_runner.invoke(app, ["saldo-em", "2026-11-06"])
    assert "entre R$ 1.000,00 e R$ 1.050,00" in res.stdout
    assert "captura parcial do dia, 15:00: faixa de fim de dia" in res.stdout
    assert "valor lido às 15:00: R$ 1.000,00 (não é o saldo de fim de dia)" in res.stdout
    acc = json.loads(cli_runner.invoke(app, ["saldo-em", "2026-11-06", "--json"]).stdout)["accounts"][0]
    assert (acc["balance_cents"], acc["range_cents"], acc["snapshot_cents"]) == (None, [100000, 105000], 100000)


def test_cli_saldo_em_weight_zero_is_not_mine(cli_runner, db_path):
    _seed(db_path, accounts=[("manual:Corrente", "Corrente", 0)])
    _snapshot(db_path, 1, "2026-11-06", 100000)
    conn = connect(db_path)
    conn.execute("insert into account_weights(account_id, weight_pct, created_at) values (1, 0, 'x')")
    conn.commit()
    conn.close()
    res = cli_runner.invoke(app, ["saldo-em", "2026-11-06"])
    assert res.exit_code == 0, res.output
    assert "conta marcada como não minha (peso 0%): sua parte R$ 0,00 (confirme)" in res.stdout
    assert "peso de gastos" not in res.stdout


def test_cli_saldo_em_checked_and_divergent(cli_runner, db_path):
    """Foto D+1 que estreita a faixa: rótulo próprio e o valor lido à parte. Faixas que não se
    cruzam: sem valor único, faixa que cobre as duas, marcada como divergente."""
    _seed(db_path, accounts=[("manual:Corrente", "Corrente", 0)],
          txs=[("2026-11-06", "salario", 5000)])
    _snapshot(db_path, 1, "2026-11-06", 100000)                   # 15:00
    _snapshot(db_path, 1, "2026-11-07", 105000)
    res = cli_runner.invoke(app, ["saldo-em", "2026-11-06"])
    assert res.exit_code == 0, res.output
    assert "R$ 1.050,00 (derivado)" in res.stdout and "entre R$" not in res.stdout
    assert ("RECONSTRUÍDO/CONFERIDO: captura das 15:00 estreitada pela foto de 07/11/2026"
            " (depende das transações importadas)") in res.stdout
    assert "valor lido às 15:00: R$ 1.000,00" in res.stdout
    acc = json.loads(cli_runner.invoke(app, ["saldo-em", "2026-11-06", "--json"]).stdout)["accounts"][0]
    # JSON: o ponto derivado não vai em balance_cents (consumidor não o toma por valor lido)
    assert (acc["balance_cents"], acc["range_cents"], acc["point_is_derived"], acc["source"],
            acc["checked_with"], acc["snapshot_cents"], acc["diverges"]) == (
        None, [105000, 105000], True, "conferido", "2026-11-07", 100000, False)
    conn = connect(db_path)
    conn.execute("update account_snapshots set balance_cents = 300000 where date = '2026-11-07'")
    conn.commit()
    conn.close()
    res = cli_runner.invoke(app, ["saldo-em", "2026-11-06"])
    assert "entre R$ 1.000,00 e R$ 3.000,00" in res.stdout
    assert "DIVERGENTE da foto seguinte" in res.stdout and "- DIVERGÊNCIA" in res.stdout
    assert "valor lido às 15:00: R$ 1.000,00" in res.stdout


@pytest.mark.parametrize("arg,msg", [("31/12/2026", "AAAA-MM-DD"), ("2026-11-08", "ainda não chegou")])
def test_cli_saldo_em_rejects_bad_or_future_date(cli_runner, db_path, arg, msg):
    res = cli_runner.invoke(app, ["saldo-em", arg])
    assert res.exit_code == 1 and msg in res.stderr and "Traceback" not in res.output
