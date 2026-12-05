# Para um fin-sync em andamento (e o que ele roda: vigia, fechamento) sem deixar processo orfao.
# Stop-ScheduledTask fin-sync mata so o conhost; o sync (python) continuaria escrevendo no banco.
# Nao inicia nada: o fin-sync roda no horario (07:00 e no logon); para coletar agora, use
# `uv run python -m fin sync`.
#
# Uso:  pwsh scripts\stop-sync.ps1            para
#       pwsh scripts\stop-sync.ps1 -DryRun    so mostra o que seria parado
param(
    [switch]$DryRun,
    [int]$TimeoutSeconds = 30,
    [string]$TaskName = 'fin-sync'
)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'lib-procs.ps1')

$rules = Get-SyncRules
$before = @(Find-ProcessesByRules -Rules $rules)
if ($before.Count -eq 0) { Write-Host 'Nenhum fin-sync em andamento.' }
else {
    Write-Host ("Processos do fin-sync ({0}):" -f $before.Count)
    foreach ($p in $before) {
        $c = [string]$p.CommandLine
        if ($c.Length -gt 110) { $c = $c.Substring(0, 110) + '...' }
        Write-Host ('  PID {0,-6} pai {1,-6} {2,-12} {3}' -f $p.ProcessId, $p.ParentProcessId, $p.Name, $c)
    }
}
if ($DryRun) { Write-Host 'DryRun: nada foi parado.'; exit 0 }

if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
}
if (-not (Stop-ProcessesByRules -Rules $rules -TimeoutSeconds $TimeoutSeconds)) {
    Write-Host 'ERRO: estes processos continuam vivos:'
    Find-ProcessesByRules -Rules $rules | ForEach-Object { Write-Host ('  PID {0} {1}' -f $_.ProcessId, $_.Name) }
    exit 1
}
Write-Host 'fin-sync parado (nenhum processo restante).'
exit 0
