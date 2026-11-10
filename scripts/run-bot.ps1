# Executado pela tarefa agendada fin-bot: supervisiona `uv run python -m fin bot` (long polling).
# Se o bot cair (codigo != 0 ou nao), registra o codigo e sobe de novo apos 30 s, para sempre.
# O reinicio da propria tarefa (RestartCount) fica como segunda camada.
# Log diario em data\logs\bot-AAAA-MM-DD.log: o nome e resolvido a cada linha, entao o log vira
# o dia mesmo com o bot rodando direto.
# Nao recebe nem grava segredos; o .env e lido pelo proprio fin em tempo de execucao.
$ErrorActionPreference = 'Stop'
$env:PYTHONUTF8 = '1'
# Decodifica a saida do fin (UTF-8) corretamente ao capturar o pipe.
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)

$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$logDir = Join-Path $root 'data\logs'
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$restartSeconds = 30

function Get-LogPath {
    Join-Path $logDir ("bot-{0}.log" -f (Get-Date -Format 'yyyy-MM-dd'))
}

function Write-Log([string]$msg) {
    Add-Content -Path (Get-LogPath) -Value $msg -Encoding utf8
}

function Remove-OldLogs {
    # Guarda apenas os logs dos ultimos 30 dias; log velho travado nao aborta o bot.
    Get-ChildItem -Path $logDir -Filter 'bot-*.log' -File -ErrorAction SilentlyContinue |
        Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-30) } |
        Remove-Item -Force -ErrorAction SilentlyContinue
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

# Daqui em diante nada derruba o supervisor: erros nativos e de log nao viram excecao.
$ErrorActionPreference = 'Continue'
while ($true) {
    Remove-OldLogs
    Write-Log ("[{0}] fin bot iniciado" -f (Get-Date -Format 's'))
    # Redireciona stdout+stderr do processo filho para o log do dia.
    & $uv run python -m fin bot 2>&1 | ForEach-Object { Write-Log ([string]$_) }
    $code = $LASTEXITCODE
    Write-Log ("[{0}] fin bot terminou com codigo {1}; reinicio em {2} s" -f (Get-Date -Format 's'), $code, $restartSeconds)
    Start-Sleep -Seconds $restartSeconds
}
