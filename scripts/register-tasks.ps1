# Registra (ou atualiza) a tarefa agendada fin-sync. Idempotente.
# Uso:  pwsh scripts\register-tasks.ps1            registra/atualiza
#       pwsh scripts\register-tasks.ps1 -Unregister   remove
# Roda como o usuario atual, somente com o usuario logado (sem senha armazenada).
param([switch]$Unregister)

$ErrorActionPreference = 'Stop'
$taskName = 'fin-sync'

if ($Unregister) {
    if (Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
        Write-Host "Tarefa '$taskName' removida."
    } else {
        Write-Host "Tarefa '$taskName' nao existe; nada a remover."
    }
    return
}

$root = Split-Path -Parent $PSScriptRoot
$wrapper = Join-Path $root 'scripts\run-sync.ps1'
if (-not (Test-Path $wrapper)) { throw "Nao encontrei $wrapper" }

# pwsh se existir; senao o Windows PowerShell.
$shell = Get-Command pwsh -ErrorAction SilentlyContinue
if (-not $shell) { $shell = Get-Command powershell.exe -ErrorAction SilentlyContinue }
if (-not $shell) { throw 'Nem pwsh nem powershell.exe encontrados.' }

$action = New-ScheduledTaskAction -Execute $shell.Source `
    -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$wrapper`"" `
    -WorkingDirectory $root

$user = "$env:USERDOMAIN\$env:USERNAME"
$triggers = @(
    (New-ScheduledTaskTrigger -Daily -At '07:00'),
    (New-ScheduledTaskTrigger -AtLogOn -User $user)
)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Hours 1)
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $triggers `
    -Settings $settings -Principal $principal `
    -Description 'Coleta Pluggy (fin sync). Log em data\logs.' -Force | Out-Null

Write-Host "Tarefa '$taskName' registrada ($user, diario 07:00 + no logon, StartWhenAvailable)."
Write-Host "Logs: $(Join-Path $root 'data\logs')"
