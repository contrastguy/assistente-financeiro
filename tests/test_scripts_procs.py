"""Scripts de processo (Windows + pwsh): parar tarefa sem deixar órfão e nunca duas instâncias.

Os testes usam processos de mentira marcados com um UUID; nunca tocam no bot de verdade.
"""
import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

PWSH = shutil.which("pwsh")
CONHOST = Path(os.environ.get("WINDIR", "C:/Windows")) / "System32" / "conhost.exe"
pytestmark = pytest.mark.skipif(sys.platform != "win32" or not PWSH or not CONHOST.exists(),
                                reason="precisa de Windows, pwsh e conhost")
SCRIPTS = Path(__file__).parents[1] / "scripts"
FAKE_PY = sys.executable

# Linhas de comando reais da cadeia do bot em produção (03/12/2026), na ordem pai -> filho.
REAL_BOT_CHAIN = [
    ("conhost.exe", r'"C:\WINDOWS\System32\conhost.exe" --headless "C:\Users\M\pwsh.exe" -NoProfile '
                    r'-ExecutionPolicy Bypass -File "H:\p\assistente-financeiro\scripts\run-bot.ps1"'),
    ("pwsh.exe", r"C:\Users\M\pwsh.exe -NoProfile -ExecutionPolicy Bypass -File "
                 r"H:\p\assistente-financeiro\scripts\run-bot.ps1"),
    ("uv.exe", r'"C:\Users\M\uv.exe" run python -m fin bot'),
    ("uv.exe", r'"C:\Users\M\uv.exe" run --frozen python -m fin bot'),   # E9.0 T6
    ("python.exe", r'"H:\p\assistente-financeiro\.venv\Scripts\python.exe" -m fin bot'),
    ("python.exe", r'"C:\Users\M\Python312\python.exe" -m fin bot'),
]
NOT_THE_BOT = [
    ("pwsh.exe", r'pwsh.exe -NoProfile -Command "Get-CimInstance Win32_Process | ? { $_.CommandLine -match \"run-bot|fin bot\" }"'),
    ("pwsh.exe", r"pwsh.exe -NoProfile -File H:\p\scripts\restart-bot.ps1"),
    ("python.exe", r'python.exe -m fin ask "como está o bot"'),
    ("python.exe", r"python.exe -m fin botx"),
    ("python.exe", r"python.exe -m pytest tests/test_bot.py"),
    ("python.exe", r"python.exe -m fin vigia"),
    ("explorer.exe", r"explorer.exe -m fin bot"),
]
SYNC_CHAIN = [
    ("pwsh.exe", r"pwsh.exe -NoProfile -File H:\p\scripts\run-sync.ps1"),
    ("uv.exe", r'"uv.exe" run python -m fin sync'),
    ("uv.exe", r'"uv.exe" run --frozen python -m fin sync'),
    ("python.exe", r"python.exe -m fin vigia"),
    ("python.exe", r"python.exe -m fin fechamento --auto"),
    ("conhost.exe", r'conhost.exe --headless pwsh.exe -File "H:\p\scripts\run-sync.ps1"'),
]


def run_ps(script: str, *args: str, timeout: float = 90, env: dict | None = None):
    return subprocess.run([PWSH, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script, *args],
                          capture_output=True, text=True, timeout=timeout,
                          env={**os.environ, **(env or {})})


def count_with(marker: str, wait: str = "gone", seconds: int = 30, at_least: int = 1) -> int:
    """Quantos processos têm `marker` na linha de comando; espera sumir ('gone') ou aparecer ('up')."""
    script = f"""
    $end = (Get-Date).AddSeconds({seconds}); $n = 0
    do {{
        $n = @(Get-CimInstance Win32_Process | Where-Object {{ $_.CommandLine -like '*{marker}*' -and $_.ProcessId -ne $PID }}).Count
        if ('{wait}' -eq 'gone' -and $n -eq 0) {{ break }}
        if ('{wait}' -eq 'up' -and $n -ge {at_least}) {{ break }}
        Start-Sleep -Milliseconds 400
    }} while ((Get-Date) -lt $end)
    $n"""
    return int(run_ps(script, timeout=seconds + 30).stdout.strip().splitlines()[-1])


def kill_all(marker: str) -> None:
    run_ps(f"Get-CimInstance Win32_Process | Where-Object {{ $_.CommandLine -like '*{marker}*' -and "
           f"$_.ProcessId -ne $PID }} | ForEach-Object {{ taskkill /F /T /PID $_.ProcessId 2>&1 | Out-Null }}")


def rule_matches(tmp_path: Path, fn: str, samples: list[tuple[str, str]]) -> list[bool]:
    (tmp_path / "samples.json").write_text(json.dumps(samples), encoding="utf-8")
    script = f""". '{SCRIPTS / "lib-procs.ps1"}'
    $rules = {fn}
    $s = Get-Content '{tmp_path / "samples.json"}' -Raw | ConvertFrom-Json
    foreach ($x in $s) {{ (Test-RuleMatch -Rules $rules -Name $x[0] -CommandLine $x[1]).ToString() }}"""
    out = run_ps(script).stdout.split()
    return [w == "True" for w in out]


def test_bot_rules_match_the_real_chain_and_nothing_else(tmp_path):
    assert rule_matches(tmp_path, "Get-BotRules", REAL_BOT_CHAIN) == [True] * len(REAL_BOT_CHAIN)
    assert rule_matches(tmp_path, "Get-BotRules", NOT_THE_BOT) == [False] * len(NOT_THE_BOT)


def test_sync_rules_match_sync_vigia_fechamento_and_not_the_bot(tmp_path):
    assert rule_matches(tmp_path, "Get-SyncRules", SYNC_CHAIN) == [True] * len(SYNC_CHAIN)
    assert rule_matches(tmp_path, "Get-SyncRules", REAL_BOT_CHAIN) == [False] * len(REAL_BOT_CHAIN)


def test_stop_processes_by_rules_kills_a_whole_orphan_chain(tmp_path):
    marker = "FINTEST" + uuid.uuid4().hex
    chain = tmp_path / "chain.ps1"
    chain.write_text(f"& '{FAKE_PY}' -c 'import time; time.sleep(300)' {marker}\n", encoding="utf-8")
    proc = subprocess.Popen([PWSH, "-NoProfile", "-File", str(chain)])
    try:
        assert count_with(marker, "up", 20, at_least=2) >= 2  # pwsh + python (launcher e real)
        script = f""". '{SCRIPTS / "lib-procs.ps1"}'
        $rules = @(@{{ Names = @('pwsh', 'python', 'pythonw'); Pattern = '{marker}' }})
        (Stop-ProcessesByRules -Rules $rules -TimeoutSeconds 20).ToString()"""
        assert run_ps(script).stdout.split()[-1] == "True"
        assert count_with(marker, "gone", 10) == 0
    finally:
        kill_all(marker)
        proc.wait(timeout=10)


def _fake_runtime(tmp_path: Path, uv_body: str) -> tuple[Path, str]:
    """Pasta própria com cópias dos scripts e um uv.cmd falso; devolve (raiz, marcador)."""
    marker = "FINTEST" + uuid.uuid4().hex
    root = tmp_path / marker
    (root / "scripts").mkdir(parents=True)
    (root / "bin").mkdir()
    for name in ("lib-procs.ps1", "run-bot.ps1", "run-sync.ps1"):
        shutil.copy(SCRIPTS / name, root / "scripts" / name)
    (root / "bin" / "uv.cmd").write_text("@echo off\r\n" + uv_body.replace("{MARKER}", marker) + "\r\n")
    return root, marker


def _env(root: Path, **extra) -> dict:
    return {**os.environ, "PATH": str(root / "bin") + os.pathsep + os.environ["PATH"],
            "FAKE_PY": FAKE_PY, **extra}


def test_stopping_the_task_conhost_takes_the_whole_chain_down(tmp_path):
    """É o bug: Stop-ScheduledTask mata só o conhost. O vigia do run-bot.ps1 acaba com o resto."""
    root, marker = _fake_runtime(tmp_path, '"%FAKE_PY%" -c "import time; time.sleep(300)" {MARKER} -m fin bot')
    host = subprocess.Popen([str(CONHOST), "--headless", PWSH, "-NoProfile", "-ExecutionPolicy", "Bypass",
                             "-File", str(root / "scripts" / "run-bot.ps1")],
                            env=_env(root, FIN_WATCHDOG_SECONDS="1"))
    try:
        # conhost + pwsh + cmd + python (launcher e real): a cadeia inteira subiu
        assert count_with(marker, "up", 40, at_least=4) >= 4
        host.kill()  # o que o Stop-ScheduledTask faz
        host.wait(timeout=10)
        assert count_with(marker, "gone", 30) == 0, "a cadeia filha ficou órfã"
        log = next((root / "data" / "logs").glob("bot-*.log")).read_text(encoding="utf-8")
        assert "conhost pai encerrado" in log
    finally:
        kill_all(marker)


def test_no_watchdog_when_started_from_a_terminal(tmp_path):
    """Fora da tarefa (pai não é conhost) o vigia não age: fechar o script na mão segue normal."""
    root, marker = _fake_runtime(tmp_path, "exit 0")
    r = run_ps(f". '{root / 'scripts' / 'lib-procs.ps1'}'; $w = Start-ParentWatchdog -LogFile x -IntervalSeconds 1;"
               " if ($null -eq $w) { 'sem-vigia' } else { 'com-vigia' }")
    assert r.stdout.split()[-1] == "sem-vigia"


def test_supervisor_waits_on_exit_code_3_then_gives_up_quietly(tmp_path):
    root, marker = _fake_runtime(tmp_path, "exit /b 3")
    r = subprocess.run([PWSH, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                        str(root / "scripts" / "run-bot.ps1")], capture_output=True, text=True, timeout=60,
                       env=_env(root, FIN_BUSY_WAIT_SECONDS="1", FIN_BUSY_MAX_TRIES="3"))
    assert r.returncode == 0  # não é falha: a outra instância é o bot
    log = next((root / "data" / "logs").glob("bot-*.log")).read_text(encoding="utf-8")
    assert log.count("fin bot iniciado") == 3
    assert "ja existe outro bot em execucao" in log and "desisto" in log
    assert "reinicio em" not in log  # nada de laço de reinício de 30 s


def test_supervisor_still_restarts_after_a_crash(tmp_path):
    root, marker = _fake_runtime(tmp_path, "exit /b 1")
    script = (root / "scripts" / "run-bot.ps1")
    text = script.read_text(encoding="utf-8").replace("$restartSeconds = 30", "$restartSeconds = 1")
    script.write_text(text, encoding="utf-8")
    proc = subprocess.Popen([PWSH, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
                            env=_env(root))
    try:
        assert count_with(marker, "up", 20) >= 1
        import time
        time.sleep(6)
        log = next((root / "data" / "logs").glob("bot-*.log")).read_text(encoding="utf-8")
        assert log.count("fin bot iniciado") >= 2 and "terminou com codigo 1" in log
    finally:
        kill_all(marker)
        proc.wait(timeout=10)


def test_run_sync_exits_zero_without_vigia_when_another_sync_runs(tmp_path):
    root, marker = _fake_runtime(tmp_path, "if \"%6\"==\"sync\" (exit /b 3) else (echo %* >> \"%~dp0..\\calls.txt\")")
    r = subprocess.run([PWSH, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                        str(root / "scripts" / "run-sync.ps1")], capture_output=True, text=True, timeout=60,
                       env=_env(root))
    assert r.returncode == 0
    log = next((root / "data" / "logs").glob("sync-*.log")).read_text(encoding="utf-8")
    assert "outro fin-sync em andamento" in log
    assert "fin vigia iniciado" not in log and "fin fechamento iniciado" not in log
    assert not (root / "calls.txt").exists()


def test_restart_and_stop_scripts_dry_run_change_nothing(tmp_path):
    for name in ("restart-bot.ps1", "stop-sync.ps1"):
        r = subprocess.run([PWSH, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                            str(SCRIPTS / name), "-DryRun"], capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stdout + r.stderr
        assert "DryRun" in r.stdout


# --- restart-bot.ps1 de ponta a ponta: tarefa agendada temporária + bot de mentira ---
# Tudo restrito por um marcador único na linha de comando; o bot de produção nunca é tocado.

FAKE_BOT = """
import sys, time
from fin.singleton import AlreadyRunning, InstanceLock
lock = InstanceLock(sys.argv[1])
try:
    lock.acquire()
except AlreadyRunning:
    sys.exit(3)
time.sleep(600)
"""


def _task_runtime(tmp_path: Path) -> tuple[Path, str]:
    """Raiz própria com cópia dos scripts; uv.cmd falso roda o bot falso; run-bot.ps1 SEM vigia,
    para reproduzir o bug (Stop-ScheduledTask deixa a cadeia órfã)."""
    marker = "FINTEST" + uuid.uuid4().hex
    root = tmp_path / marker
    (root / "scripts").mkdir(parents=True)
    (root / "data").mkdir()
    (root / "bin").mkdir()
    for name in ("lib-procs.ps1", "run-bot.ps1", "restart-bot.ps1"):
        shutil.copy(SCRIPTS / name, root / "scripts" / name)
    fake = root / "fake_bot.py"
    fake.write_text(FAKE_BOT, encoding="utf-8")
    src = Path(__file__).parents[1] / "src"
    (root / "bin" / "uv.cmd").write_text(
        f'@echo off\r\nset PYTHONPATH={src}\r\n"{FAKE_PY}" "{fake}" "{root / "data" / "bot.lock"}" {marker} -m fin bot\r\n')
    run_bot = root / "scripts" / "run-bot.ps1"
    text = run_bot.read_text(encoding="utf-8")
    watchdog_line = "$watchdog = Start-ParentWatchdog -LogFile (Get-LogPath) -IntervalSeconds $watchSeconds"
    assert watchdog_line in text
    text = text.replace(watchdog_line, "$watchdog = $null  # sem vigia: reproduz o bug do orfao")
    dot = ". (Join-Path $PSScriptRoot 'lib-procs.ps1')"
    assert dot in text
    text = text.replace(dot, dot + f"\n$env:PATH = '{root / 'bin'}' + ';' + $env:PATH")
    run_bot.write_text(text, encoding="utf-8")
    return root, marker


def _register_task(root: Path, name: str) -> None:
    arg = f'--headless "{PWSH}" -NoProfile -ExecutionPolicy Bypass -File "{root / "scripts" / "run-bot.ps1"}"'
    script = (
        f"$a = New-ScheduledTaskAction -Execute '{CONHOST}' -Argument '{arg}' -WorkingDirectory '{root}'\n"
        "$s = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew\n"
        f"Register-ScheduledTask -TaskName '{name}' -Action $a -Settings $s -Force | Out-Null\n"
        "'registered'"
    )
    r = run_ps(script)
    if "registered" not in r.stdout:
        pytest.skip("não consegui registrar a tarefa de teste: " + (r.stderr or r.stdout)[:300])


def _lock_pid(root: Path):
    try:
        return int((root / "data" / "bot.lock").read_text().strip())
    except (OSError, ValueError):
        return None


def _wait_lock_pid(root: Path, seconds: int = 40) -> int:
    import time
    end = time.time() + seconds
    while time.time() < end:
        pid = _lock_pid(root)
        if pid:
            return pid
        time.sleep(0.5)
    raise AssertionError("o bot falso não gravou a trava")


def _pid_alive(pid: int) -> bool:
    out = run_ps(f"@(Get-Process -Id {pid} -ErrorAction SilentlyContinue).Count").stdout.split()
    return out[-1] == "1"


def test_restart_bot_script_cleans_the_orphans_and_leaves_exactly_one_instance(tmp_path):
    import time
    root, marker = _task_runtime(tmp_path)
    task = "fin-bot-test-" + uuid.uuid4().hex[:8]
    _register_task(root, task)
    restart = [PWSH, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(root / "scripts" / "restart-bot.ps1"),
               "-TaskName", task, "-Marker", marker, "-TimeoutSeconds", "40"]
    try:
        run_ps(f"Start-ScheduledTask -TaskName '{task}'")
        first = _wait_lock_pid(root)
        # O bug: parar a tarefa deixa a cadeia (e a trava) viva
        run_ps(f"Stop-ScheduledTask -TaskName '{task}'")
        time.sleep(3)
        assert _pid_alive(first), "esperava o órfão vivo (sem vigia, é o comportamento do bug)"

        r = subprocess.run(restart, capture_output=True, text=True, timeout=150)
        assert r.returncode == 0, r.stdout + r.stderr
        assert "Bot parado" in r.stdout and "Bot no ar: PID" in r.stdout
        second = _lock_pid(root)
        assert second and second != first and _pid_alive(second)
        assert not _pid_alive(first), "o python antigo continuou vivo"
        sup = run_ps(f"@(Get-CimInstance Win32_Process | Where-Object {{ $_.CommandLine -like '*{marker}*run-bot.ps1*' "
                     f"-and $_.Name -like 'pwsh*' -and $_.ProcessId -ne $PID }}).Count").stdout.split()[-1]
        assert sup == "1", "devia haver um único supervisor"

        # -Stop só para
        r = subprocess.run([*restart, "-Stop"], capture_output=True, text=True, timeout=150)
        assert r.returncode == 0 and "Bot parado" in r.stdout and "Bot no ar" not in r.stdout
        assert count_with(marker, "gone", 15) == 0
    finally:
        run_ps(f"Unregister-ScheduledTask -TaskName '{task}' -Confirm:$false -ErrorAction SilentlyContinue")
        kill_all(marker)


def test_a_second_bot_refuses_while_the_first_is_alive(tmp_path):
    """A causa do 409 eram duas instâncias: com a trava, a segunda sai com 3 enquanto a primeira viver."""
    root, marker = _task_runtime(tmp_path)
    fake = root / "fake_bot.py"
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).parents[1] / "src")}
    lock = str(root / "data" / "bot.lock")
    first = subprocess.Popen([FAKE_PY, str(fake), lock, marker], env=env)
    try:
        _wait_lock_pid(root)
        second = subprocess.run([FAKE_PY, str(fake), lock, marker], env=env, timeout=30)
        assert second.returncode == 3
    finally:
        first.kill()
        first.wait()
        kill_all(marker)

