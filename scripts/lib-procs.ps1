# Funcoes compartilhadas pelos scripts agendados (run-bot, run-sync) e de manutencao
# (restart-bot, stop-sync). Uso: . (Join-Path $PSScriptRoot 'lib-procs.ps1')
#
# Por que existe: Stop-ScheduledTask mata so o conhost.exe da tarefa; a cadeia filha
# (pwsh -> uv -> python -> python) continua viva e orfa. Aqui ficam (1) o vigia que faz a cadeia se
# encerrar quando o conhost some, (2) a busca e a morte da arvore de processos, (3) as regras que
# reconhecem os processos do bot e do sync pela linha de comando.

# Regras: Names = nomes de processo (sem .exe, em minusculas); Pattern = regex da linha de comando.
function Get-BotRules {
    @(
        @{ Names = @('pwsh', 'powershell'); Pattern = '-File\s+"?[^"]*run-bot\.ps1' },
        @{ Names = @('conhost'); Pattern = '--headless.*run-bot\.ps1' },
        @{ Names = @('uv', 'python', 'pythonw'); Pattern = '-m\s+fin\s+bot(\s|"|$)' }
    )
}

function Get-SyncRules {
    @(
        @{ Names = @('pwsh', 'powershell'); Pattern = '-File\s+"?[^"]*run-sync\.ps1' },
        @{ Names = @('conhost'); Pattern = '--headless.*run-sync\.ps1' },
        @{ Names = @('uv', 'python', 'pythonw'); Pattern = '-m\s+fin\s+(sync|vigia|fechamento)(\s|"|$)' }
    )
}

function Test-RuleMatch {
    param([hashtable[]]$Rules, [string]$Name, [string]$CommandLine)
    if (-not $CommandLine) { return $false }
    $short = ($Name -replace '\.exe$', '').ToLowerInvariant()
    foreach ($rule in $Rules) {
        if (($rule.Names -contains $short) -and ($CommandLine -match $rule.Pattern)) { return $true }
    }
    return $false
}

# Processos (fora este script e quem mais passar em -ExcludeIds) que casam com alguma regra.
# -Marker (so para testes): exige tambem esse texto na linha de comando, para nunca tocar no bot real.
function Find-ProcessesByRules {
    param([hashtable[]]$Rules, [int[]]$ExcludeIds = @(), [string]$Marker = '')
    $skip = @($PID) + $ExcludeIds
    $found = @()
    foreach ($p in (Get-CimInstance Win32_Process)) {
        if ($skip -contains [int]$p.ProcessId) { continue }
        if ($Marker -and -not ([string]$p.CommandLine).Contains($Marker)) { continue }
        if (Test-RuleMatch -Rules $Rules -Name $p.Name -CommandLine $p.CommandLine) { $found += $p }
    }
    return $found
}

# Mata o processo e todos os descendentes. Processo que ja morreu nao e erro.
function Stop-ProcessTree {
    param([int]$ProcessId)
    & taskkill.exe /F /T /PID $ProcessId 2>&1 | Out-Null
}

function Stop-ProcessesByRules {
    param([hashtable[]]$Rules, [int]$TimeoutSeconds = 30, [string]$Marker = '')
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    do {
        $found = @(Find-ProcessesByRules -Rules $Rules -Marker $Marker)
        foreach ($p in $found) { Stop-ProcessTree -ProcessId $p.ProcessId }
        if ($found.Count -eq 0) { return $true }
        Start-Sleep -Milliseconds 500
    } while ((Get-Date) -lt $deadline)
    return (@(Find-ProcessesByRules -Rules $Rules -Marker $Marker).Count -eq 0)
}

# PID gravado no arquivo de trava pelo processo python (src/fin/singleton.py), ou $null.
function Get-LockPid {
    param([string]$Path)
    if (-not (Test-Path $Path)) { return $null }
    $text = (Get-Content -Path $Path -Raw -ErrorAction SilentlyContinue)
    $n = 0
    if ($text -and [int]::TryParse($text.Trim(), [ref]$n) -and $n -gt 0) { return $n }
    return $null
}

# Quando a tarefa agendada e parada, so o conhost (pai deste script) morre. Este vigia, numa thread
# propria, confere o pai a cada $IntervalSeconds e, se ele sumiu, mata a arvore deste processo.
# So age quando o pai e um conhost (execucao pela tarefa); em terminal interativo nao faz nada.
# Devolve o objeto do vigia (guarde numa variavel para ele nao ser coletado) ou $null.
function Start-ParentWatchdog {
    param([string]$LogFile, [int]$IntervalSeconds = 5)
    $me = Get-CimInstance Win32_Process -Filter "ProcessId=$PID"
    $parent = Get-Process -Id $me.ParentProcessId -ErrorAction SilentlyContinue
    if (-not $parent -or $parent.ProcessName -ne 'conhost') { return $null }
    $ps = [powershell]::Create()
    [void]$ps.AddScript({
        param($parentId, $parentStart, $selfId, $interval, $logFile)
        while ($true) {
            Start-Sleep -Seconds $interval
            $alive = $false
            try {
                $p = [System.Diagnostics.Process]::GetProcessById($parentId)
                $alive = (-not $p.HasExited) -and ($p.StartTime -eq $parentStart)
            } catch { $alive = $false }
            if (-not $alive) {
                if ($logFile) {
                    try {
                        Add-Content -Path $logFile -Encoding utf8 -Value ("[{0}] conhost pai encerrado (tarefa parada); encerrando a arvore de processos" -f (Get-Date -Format 's'))
                    } catch { }
                }
                # Sem taskkill.exe: com o conhost morto, qualquer programa de console novo falha ao
                # iniciar (0xC0000142). Descendentes pelo CIM e Kill() do .NET nao precisam de console.
                $all = @(Get-CimInstance Win32_Process)
                $order = @(); $queue = @($selfId)
                while ($queue.Count -gt 0) {
                    $next = @()
                    foreach ($id in $queue) {
                        $order += $id
                        $next += @($all | Where-Object { $_.ParentProcessId -eq $id -and $_.ProcessId -ne $selfId } | ForEach-Object { $_.ProcessId })
                    }
                    $queue = $next
                }
                [array]::Reverse($order)  # folhas primeiro, este processo por ultimo
                foreach ($id in $order) {
                    try { [System.Diagnostics.Process]::GetProcessById([int]$id).Kill() } catch { }
                }
                return
            }
        }
    }).AddArgument($parent.Id).AddArgument($parent.StartTime).AddArgument($PID).AddArgument($IntervalSeconds).AddArgument($LogFile)
    [void]$ps.BeginInvoke()
    return $ps
}
