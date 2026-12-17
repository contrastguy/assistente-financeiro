"""Os scripts agendados: o fechamento mensal entra no run-sync sem mexer no resto."""
from pathlib import Path

SCRIPTS = Path(__file__).parents[1] / "scripts"


def _read(name: str) -> str:
    return (SCRIPTS / name).read_text(encoding="ascii")


def test_run_sync_closes_the_month_after_sync_and_vigia_and_keeps_the_sync_exit_code():
    s = _read("run-sync.ps1")
    sync, vigia = s.index("fin sync iniciado"), s.index("fin vigia iniciado")
    closing = s.index("fin fechamento --auto")
    assert sync < vigia < closing < s.rindex("exit $code")
    assert s.rstrip().endswith("exit $code")
    assert "$code = $LASTEXITCODE" in s and s.count("$code =") == 1  # o fechamento não o altera


def test_run_sync_backs_up_last_through_fin_and_keeps_the_sync_exit_code():
    s = _read("run-sync.ps1")
    closing, backup = s.index("fin fechamento --auto"), s.index("fin backup --diario")
    assert closing < backup < s.rindex("exit $code")
    assert s.count("$code =") == 1  # o backup não altera o código de saída
    code = "\n".join(line for line in s.splitlines() if not line.lstrip().startswith("#"))
    assert "Copy-Item" not in code and "fin.db" not in code  # só a API do SQLite copia o banco


def test_register_tasks_still_hides_the_window_with_conhost_headless():
    s = _read("register-tasks.ps1")
    assert "--headless" in s and "conhost.exe" in s
    assert "run-sync.ps1" in s and "run-bot.ps1" in s
