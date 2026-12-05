# Para e reinicia o bot do Telegram (tarefa fin-bot) sem deixar processo orfao e sem duas instancias.
#
# Stop-ScheduledTask mata so o conhost.exe da tarefa; a cadeia filha (pwsh -> uv -> python -> python)
# continuaria viva e disputaria o getUpdates com a tarefa nova (409 Conflict). Este script:
#   1. para a tarefa;
#   2. mata a arvore de TODO processo do bot (supervisor run-bot.ps1, uv, python, conhost), achado
#      pela linha de comando, e espera sumirem;
#   3. sobe a tarefa de novo e confere que ficou exatamente uma instancia (trava data\bot.lock).
#
# Uso:  pwsh scripts\restart-bot.ps1             para tudo e sobe de novo
#       pwsh scripts\restart-bot.ps1 -Stop       so para
#       pwsh scripts\restart-bot.ps1 -DryRun     so mostra o que seria parado (nao muda nada)
# Codigo de saida: 0 = ok; 1 = algo nao parou ou o bot nao subiu.
param(
    [switch]$Stop,
    [switch]$DryRun,
    [int]$TimeoutSeconds = 30,
    [string]$TaskName = 'fin-bot',
    [string]$Marker = ''   # so para testes: restringe a processos com este texto na linha de comando
)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'lib-procs.ps1')

$root = Split-Path -Parent $PSScriptRoot
$lockFile = Join-Path $root 'data\bot.lock'
$rules = Get-BotRules

function Format-Procs($procs) {
    foreach ($p in $procs) {
        $c = [string]$p.CommandLine
        if ($c.Length -gt 110) { $c = $c.Substring(0, 110) + '...' }
        '  PID {0,-6} pai {1,-6} {2,-12} {3}' -f $p.ProcessId, $p.ParentProcessId, $p.Name, $c
    }
}

$before = @(Find-ProcessesByRules -Rules $rules -Marker $Marker)
$task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
$taskState = if ($task) { [string]$task.State } else { 'nao registrada' }
Write-Host ("Tarefa {0}: {1}" -f $TaskName, $taskState)
Write-Host ("Trava {0}: PID {1}" -f $lockFile, $(if (Get-LockPid $lockFile) { Get-LockPid $lockFile } else { '(vazia)' }))
if ($before.Count -eq 0) { Write-Host 'Nenhum processo do bot encontrado.' }
else { Write-Host ("Processos do bot ({0}):" -f $before.Count); Format-Procs $before | Write-Host }

if ($DryRun) {
    Write-Host 'DryRun: nada foi parado nem iniciado.'
    exit 0
}

if ($task) { Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue }
if (-not (Stop-ProcessesByRules -Rules $rules -TimeoutSeconds $TimeoutSeconds -Marker $Marker)) {
    Write-Host 'ERRO: estes processos do bot continuam vivos:'
    Format-Procs (Find-ProcessesByRules -Rules $rules -Marker $Marker) | Write-Host
    exit 1
}
Write-Host 'Bot parado (nenhum processo restante).'
# Nenhum processo segura a trava: tira o PID velho para a conferencia de subida nao se enganar.
Remove-Item -Path $lockFile -Force -ErrorAction SilentlyContinue
if ($Stop) { exit 0 }

if (-not $task) {
    Write-Host ("ERRO: a tarefa {0} nao esta registrada; rode scripts\register-tasks.ps1" -f $TaskName)
    exit 1
}
Start-ScheduledTask -TaskName $TaskName

# Sobe quando o python grava o PID na trava e ha exatamente um supervisor.
$deadline = (Get-Date).AddSeconds($TimeoutSeconds)
$ok = $false
do {
    Start-Sleep -Seconds 1
    $lockPid = Get-LockPid $lockFile
    if ($lockPid -and (Get-Process -Id $lockPid -ErrorAction SilentlyContinue)) { $ok = $true }
} while (-not $ok -and (Get-Date) -lt $deadline)

$supervisors = @(Find-ProcessesByRules -Rules @($rules[0]) -Marker $Marker)
if (-not $ok) {
    Write-Host ("ERRO: o bot nao gravou a trava em {0} s; veja data\logs\bot-*.log" -f $TimeoutSeconds)
    exit 1
}
if ($supervisors.Count -ne 1) {
    Write-Host ("ERRO: {0} supervisores run-bot.ps1 vivos (esperado 1):" -f $supervisors.Count)
    Format-Procs $supervisors | Write-Host
    exit 1
}
Write-Host ("Bot no ar: PID {0}, um supervisor (PID {1})." -f $lockPid, $supervisors[0].ProcessId)
$log = Join-Path $root ("data\logs\bot-{0}.log" -f (Get-Date -Format 'yyyy-MM-dd'))
if (Test-Path $log) { Write-Host 'Fim do log:'; Get-Content $log -Tail 4 | ForEach-Object { Write-Host ("  " + $_) } }
exit 0
