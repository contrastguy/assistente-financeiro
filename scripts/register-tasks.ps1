# Registra (ou atualiza) as tarefas agendadas fin-sync e fin-bot. Idempotente.
# Apenas registra: para iniciar o bot agora, use Start-ScheduledTask fin-bot.
# Uso:  pwsh scripts\register-tasks.ps1            registra/atualiza
#       pwsh scripts\register-tasks.ps1 -Unregister   remove as duas
# Roda como o usuario atual, somente com o usuario logado (sem senha armazenada).
param([switch]$Unregister)

$ErrorActionPreference = 'Stop'
$taskName = 'fin-sync'
$botTaskName = 'fin-bot'

if ($Unregister) {
    foreach ($name in @($taskName, $botTaskName)) {
        if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
            Unregister-ScheduledTask -TaskName $name -Confirm:$false
            Write-Host "Tarefa '$name' removida."
        } else {
            Write-Host "Tarefa '$name' nao existe; nada a remover."
        }
    }
    return
}

$root = Split-Path -Parent $PSScriptRoot
$wrapper = Join-Path $root 'scripts\run-sync.ps1'
$botWrapper = Join-Path $root 'scripts\run-bot.ps1'
foreach ($f in @($wrapper, $botWrapper)) {
    if (-not (Test-Path $f)) { throw "Nao encontrei $f" }
}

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

# fin-bot: laco de long polling; sobe no logon, sem limite de tempo. O run-bot.ps1 ja reinicia
# o bot quando ele cai; o RestartCount abaixo e a segunda camada (se o proprio wrapper morrer).
$botAction = New-ScheduledTaskAction -Execute $shell.Source `
    -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$botWrapper`"" `
    -WorkingDirectory $root
$botTrigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$botSettings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -MultipleInstances IgnoreNew -StartWhenAvailable `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries

Register-ScheduledTask -TaskName $botTaskName -Action $botAction -Trigger $botTrigger `
    -Settings $botSettings -Principal $principal `
    -Description 'Bot do Telegram (fin bot). Log em data\logs.' -Force | Out-Null

Write-Host "Tarefa '$botTaskName' registrada ($user, no logon, sem limite de tempo, reinicio a cada 1 min)."
Write-Host "Para iniciar agora: Start-ScheduledTask $botTaskName"
