"""E9.0 T7: textos do CLI que a suíte ainda não exercitava (`fin backup`, `fin saldo-em`,
`fin vigia`, `fin import-ofx`). Banco temporário; nada de .env, disco real ou rede."""
import json
import sqlite3
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from fin import cli, queries
from fin.cli import app
from fin.db import connect, migrate
from fin.ops import backup as ops
from fin.ops.backup import BackupResult

TODAY = date(2026, 12, 17)
runner = CliRunner()


@pytest.fixture
def cli_db(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # nenhum .env real é lido
    path = tmp_path / "dados" / "fin.db"
    monkeypatch.setenv("FIN_DB_PATH", str(path))
    monkeypatch.delenv("FIN_BACKUP_DIR", raising=False)
    monkeypatch.setattr(cli, "_today", lambda: TODAY)
    c = connect(path)
    migrate(c)
    c.close()
    return path


def _fake_backup(monkeypatch, result):
    calls = []

    def fake(db_path, dest, day, *, now_utc=None, new_volume=False):
        calls.append((Path(dest), day, new_volume))
        return result
    monkeypatch.setattr(ops, "daily_backup", fake)
    return calls


@pytest.mark.parametrize("result,expected", [
    (BackupResult("ja_feito", path=Path("X:/bk/fin-2026-12-17.db")), ["O backup de hoje já existe"]),
    (BackupResult("falhou", error="disco E: cheio", warned=False),
     ["AVISO o backup de hoje falhou: disco E: cheio (já avisado nesta semana; o sync não é afetado)"]),
    (BackupResult("falhou", error="disco E: cheio", state_saved=False),
     ["o estado não foi gravado no banco e nenhum aviso foi enfileirado"]),
    (BackupResult("ok", path=Path("X:/bk/fin-2026-12-17.db"), pruned=["a.db", "b.db"],
                  notes=["marcador anterior substituído"], state_saved=False),
     ["Backup de hoje gravado", "Retenção: 2 arquivo(s) antigo(s) apagado(s).",
      "Nota: marcador anterior substituído",
      "AVISO o estado do backup não foi gravado no banco (travado); detalhe no log."]),
])
def test_cli_backup_texts_for_each_outcome(cli_db, tmp_path, monkeypatch, result, expected):
    calls = _fake_backup(monkeypatch, result)
    res = runner.invoke(app, ["backup", "--diario", "--destino", str(tmp_path / "bk")])
    assert res.exit_code == 0, res.output
    for text in expected:
        assert text in res.stdout
    assert "Último backup:" in res.stdout
    assert calls == [(tmp_path / "bk", TODAY, False)]


def test_cli_backup_json_of_a_failure_has_no_path(cli_db, tmp_path, monkeypatch):
    _fake_backup(monkeypatch, BackupResult("falhou", error="disco E: indisponível", warned=True))
    res = runner.invoke(app, ["backup", "--diario", "--destino", str(tmp_path / "bk"), "--json"])
    data = json.loads(res.stdout)
    assert data["status"] == "falhou" and data["path"] is None and data["warned"] is True
    assert set(data["backup"]) == {"last_backup_at", "error", "stale", "note"}


def test_cli_backup_json_without_diario_only_reads(cli_db, tmp_path, monkeypatch):
    calls = _fake_backup(monkeypatch, None)
    res = runner.invoke(app, ["backup", "--destino", str(tmp_path / "bk"), "--json"])
    data = json.loads(res.stdout)
    assert calls == [] and "status" not in data
    assert data["destino"] == str(tmp_path / "bk") and data["estado"] == ["Último backup: nenhum ainda"]


def test_cli_backup_novo_disco_requires_diario(cli_db, tmp_path):
    res = runner.invoke(app, ["backup", "--novo-disco", "--destino", str(tmp_path / "bk")])
    assert res.exit_code == 1 and "--novo-disco só vale junto com --diario" in res.stderr


def test_vigia_survives_a_locked_backup_check(cli_db, monkeypatch):
    def locked(conn, now):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(ops, "check_stale", locked)
    res = runner.invoke(app, ["vigia"])
    assert res.exit_code == 0, res.output
    assert "AVISO não deu para conferir o backup: OperationalError" in res.stderr
    assert "backup parado" not in res.stdout


# ---------------------------------------------------------------- saldo-em: rótulos e linhas

@pytest.mark.parametrize("row,label", [
    ({"source": "foto"}, "foto do dia (sem hora)"),
    ({"source": "foto", "captured_at_local": "2026-12-31 23:59", "origin": "ofx"},
     "extrato OFX do fim do dia, 23:59"),
    ({"source": "foto", "captured_at_local": "2026-12-31 23:59:30", "origin": "pluggy"},
     "captura do fim do dia, 23:59:30"),
    ({"source": "foto", "captured_at": "2026-12-31T12:00:00Z"}, "captura parcial do dia, sem hora"),
    ({"source": "?"}, "sem saldo registrado"),
])
def test_balance_label_edges(row, label):
    assert cli._balance_label(row) == label


def test_balance_rows_show_the_share_and_the_read_value(capsys):
    cli._echo_balance_rows([{"name": "Conjunta", "balance_cents": 10_000, "source": "foto",
                             "captured_at_local": "2026-12-31 18:00", "snapshot_cents": 12_000,
                             "share_pct": 50, "share_cents": 5_000, "warnings": ["aviso"]},
                            {"name": "Sem hora", "balance_cents": 1_000, "source": "foto",
                             "snapshot_cents": 2_000}])
    out = capsys.readouterr().out
    assert "valor lido às 18:00" in out and "sua parte pelo peso de gastos (50%)" in out
    assert "- aviso" in out
    assert "valor lido (hora não informada)" in out


def test_saldo_em_with_cards_and_investments_but_no_accounts(cli_db, monkeypatch):
    card = {"name": "Cartão", "is_card": True, "balance_cents": -5_000, "source": "foto",
            "captured_at_local": "2026-12-31 23:59", "origin": "pluggy"}
    inv = {"name": "Tesouro", "balance_cents": 100_000, "source": "anterior",
           "as_of": "2026-12-30", "stale_days": 1}
    monkeypatch.setattr(queries, "balances_on", lambda conn, day, max_days: [card])
    monkeypatch.setattr(queries, "investments_on", lambda conn, day, max_days: [inv])
    res = runner.invoke(app, ["saldo-em", "2026-12-16"])
    assert res.exit_code == 0, res.output
    out = res.stdout
    assert "  Nenhuma conta." in out and "Cartões (dívida, não é saldo de conta):" in out
    assert "Tesouro" in out and "saldo antigo, de 30/12/2026 (1 dia(s) antes)" in out
    assert "Nenhum investimento com saldo" not in out


def test_import_ofx_without_balance_note_prints_only_the_counts(cli_db, tmp_path, monkeypatch):
    report = SimpleNamespace(inserted=2, skipped=1, duplicates=0, balance_note=None)
    monkeypatch.setattr(cli, "import_ofx", lambda conn, path, **kw: report)
    arquivo = tmp_path / "extrato.ofx"
    arquivo.write_text("x", encoding="ascii")
    res = runner.invoke(app, ["import-ofx", str(arquivo), "--nova-conta", "Manual"])
    assert res.exit_code == 0, res.output
    assert "Importadas: 2. Já existentes (ignoradas): 1." in res.stdout
    assert "Saldo:" not in res.stdout
