# Executado pela tarefa agendada fin-sync: roda `uv run python -m fin sync` e depois
# `python -m fin vigia` (mesmo log diario). O codigo de saida e o do sync.
# Nao recebe nem grava segredos; o .env e lido pelo proprio fin em tempo de execucao.
$ErrorActionPreference = 'Stop'
$env:PYTHONUTF8 = '1'
# Decodifica a saida do fin (UTF-8) corretamente ao capturar o pipe.
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)

$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
. (Join-Path $PSScriptRoot 'lib-procs.ps1')
$watchSeconds = if ($env:FIN_WATCHDOG_SECONDS) { [int]$env:FIN_WATCHDOG_SECONDS } else { 5 }

$logDir = Join-Path $root 'data\logs'
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$log = Join-Path $logDir ("sync-{0}.log" -f (Get-Date -Format 'yyyy-MM-dd'))

# Guarda apenas os logs dos ultimos 30 dias.
Get-ChildItem -Path $logDir -Filter 'sync-*.log' -File |
    Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-30) } |
    Remove-Item -Force -ErrorAction SilentlyContinue  # log velho travado nao aborta o sync

function Write-Log([string]$msg) {
    Add-Content -Path $log -Value $msg -Encoding utf8
}

# Resolve o uv: PATH primeiro, depois o caminho do WinGet.
$uv = $null
$cmd = Get-Command uv -ErrorAction SilentlyContinue
if ($cmd) { $uv = $cmd.Source }
if (-not $uv) {
    $glob = Join-Path $env:LOCALAPPDATA 'Microsoft\WinGet\Packages\astral-sh.uv_*\uv.exe'
    $found = Get-ChildItem -Path $glob -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($found) { $uv = $found.FullName }
}
if (-not $uv) {
    Write-Log ("[{0}] ERRO: uv nao encontrado. Instale com: winget install astral-sh.uv" -f (Get-Date -Format 's'))
    exit 1
}

Write-Log ("[{0}] fin sync iniciado" -f (Get-Date -Format 's'))
# Redireciona stdout+stderr do processo filho; erros nativos nao viram excecao do PowerShell.
$ErrorActionPreference = 'Continue'
# Stop-ScheduledTask mata so o conhost; o vigia encerra esta arvore quando o conhost some.
$watchdog = Start-ParentWatchdog -LogFile $log -IntervalSeconds $watchSeconds
& $uv run --frozen python -m fin sync 2>&1 | ForEach-Object { Write-Log ([string]$_) }
$code = $LASTEXITCODE
Write-Log ("[{0}] fin sync terminou com codigo {1}" -f (Get-Date -Format 's'), $code)
if ($code -eq 3) {
    # Outro fin sync ja esta rodando (trava data\sync.lock): ele cuida do vigia e do fechamento.
    Write-Log ("[{0}] outro fin-sync em andamento; esta execucao termina sem rodar vigia nem fechamento" -f (Get-Date -Format 's'))
    exit 0
}

# O vigia roda mesmo se o sync falhou (avisa o que ja esta no banco, inclusive a falha).
Write-Log ("[{0}] fin vigia iniciado" -f (Get-Date -Format 's'))
& $uv run --frozen python -m fin vigia 2>&1 | ForEach-Object { Write-Log ([string]$_) }
Write-Log ("[{0}] fin vigia terminou com codigo {1}" -f (Get-Date -Format 's'), $LASTEXITCODE)

# Fechamento mensal (E4): no 1o sync de cada mes fecha o mes passado, uma unica vez (idempotente;
# se o PC estava desligado no dia 1, fecha no proximo logon). Guarda o relatorio e enfileira texto
# e graficos: quem envia ao Telegram e o bot. Nao muda o codigo de saida do sync.
Write-Log ("[{0}] fin fechamento iniciado" -f (Get-Date -Format 's'))
& $uv run --frozen python -m fin fechamento --auto 2>&1 | ForEach-Object { Write-Log ([string]$_) }
Write-Log ("[{0}] fin fechamento terminou com codigo {1}" -f (Get-Date -Format 's'), $LASTEXITCODE)

# Backup diario (E9.0 T3), por ultimo para levar o que o vigia e o fechamento gravaram: copia pela
# API do SQLite (nunca Copy-Item do fin.db) para FIN_BACKUP_DIR (padrao E:\Backups\fin), 1 por dia,
# retencao 7 diarios + 4 semanais. Disco ausente ou cheio fica em app_state.backup_error e vira no
# maximo 1 aviso por semana. Nao muda o codigo de saida do sync.
Write-Log ("[{0}] fin backup iniciado" -f (Get-Date -Format 's'))
& $uv run --frozen python -m fin backup --diario 2>&1 | ForEach-Object { Write-Log ([string]$_) }
Write-Log ("[{0}] fin backup terminou com codigo {1}" -f (Get-Date -Format 's'), $LASTEXITCODE)
exit $code
