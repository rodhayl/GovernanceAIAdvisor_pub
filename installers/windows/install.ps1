[CmdletBinding()]
param(
  [ValidateSet('menu','setup','install','start','stop','restart','status','reset-admin','uninstall')]
  [string]$Action = 'menu',
  [ValidateSet('agent','ui','server')]
  [string[]]$Component = @('agent'),
  [ValidateSet('codex','claude')]
  [string[]]$Client = @('codex','claude'),
  [string]$Source = '',
  [string]$Python = '',
  [switch]$Aliases,
  [switch]$NoService,
  [switch]$NoStart,
  [switch]$PurgeConfig,
  [switch]$PurgeData,
  [string]$ProfilePath = '',
  [string]$AdminEmail = 'admin@local'
)

$ErrorActionPreference = 'Stop'
$Repo = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
if (-not $Source) { $Source = $Repo }
$managed = Join-Path $Repo '.venv\Scripts\python.exe'
$PythonExe = if ($Python) { $Python } elseif ($env:GOVAI_PYTHON) { $env:GOVAI_PYTHON } elseif (Test-Path $managed) { $managed } else { (Get-Command python -ErrorAction Stop).Source }
$Lifecycle = Join-Path $Repo 'installers\common\lifecycle.py'
$AppConfig = Join-Path $env:APPDATA 'governance-ai'
$RuntimeState = Join-Path $env:LOCALAPPDATA 'governance-ai'
$EnvFile = Join-Path $AppConfig 'env'
$NativeState = Join-Path $RuntimeState 'native-install.json'
$PidFile = Join-Path $RuntimeState 'proxy.pid'
$UiPidFile = Join-Path $RuntimeState 'ui.pid'
$TaskName = 'GovernanceAI Proxy'
$UiTaskName = 'GovernanceAI UI'
$PilotTaskName = 'GovernanceAI Daily Pilot'
$Profile = if ($ProfilePath) { $ProfilePath } elseif ($env:GOVAI_PROFILE) { $env:GOVAI_PROFILE } else { $PROFILE.CurrentUserAllHosts }

function Info([string]$Text) { Write-Host "  [govai] $Text" }
function Ensure-Dir([string]$Path) { New-Item -ItemType Directory -Force -Path $Path | Out-Null }
function Test-TzData {
  $check = @'
from importlib.metadata import version
from zoneinfo import ZoneInfo
version('tzdata')
ZoneInfo('Europe/Madrid')
ZoneInfo('America/Los_Angeles')
'@
  $prev = $ErrorActionPreference
  try {
    $ErrorActionPreference = 'SilentlyContinue'
    & $PythonExe -c $check 2>$null | Out-Null
    return ($LASTEXITCODE -eq 0)
  }
  catch {
    return $false
  }
  finally {
    $ErrorActionPreference = $prev
  }
}
function Ensure-TzData {
  if (-not (Test-TzData)) {
    Info "tzdata no disponible en $PythonExe; instalando dependencia requerida..."
    $prev = $ErrorActionPreference
    try {
      $ErrorActionPreference = 'SilentlyContinue'
      & $PythonExe -m pip install --disable-pip-version-check "tzdata>=2024.1" 2>&1 | Out-Null
      $pipExit = $LASTEXITCODE
    }
    catch {
      $pipExit = 1
    }
    finally {
      $ErrorActionPreference = $prev
    }
    if ($pipExit -ne 0 -or -not (Test-TzData)) {
      throw "No se pudo instalar y verificar tzdata en $PythonExe; la instalación Windows se detiene."
    }
  }
}
function Invoke-Lifecycle([string[]]$Arguments) {
  $output = & $PythonExe $Lifecycle @Arguments
  if ($LASTEXITCODE -ne 0) { throw "lifecycle falló: $output" }
  return ($output | Out-String).Trim() | ConvertFrom-Json
}
function Load-State {
  if (Test-Path $NativeState) { return Get-Content -Raw $NativeState | ConvertFrom-Json }
  return $null
}
function Save-State($State) {
  Ensure-Dir $RuntimeState
  $State | ConvertTo-Json -Depth 6 | Set-Content -Path $NativeState -Encoding utf8
}
function Install-Env {
  Ensure-Dir $AppConfig
  $identity = [Security.Principal.WindowsIdentity]::GetCurrent().Name
  & icacls.exe $AppConfig /inheritance:r /grant:r "${identity}:(OI)(CI)(F)" /c | Out-Null
  if ($LASTEXITCODE -ne 0) { throw "no se pudo proteger $AppConfig" }
  if (-not (Test-Path $EnvFile)) {
    @'
LANGFUSE_PUBLIC_KEY=
LANGFUSE_SECRET_KEY=
LANGFUSE_HOST=https://cloud.langfuse.com
LANGFUSE_PROXY_URL=http://127.0.0.1:4318/v1/traces
PROXY_COST_ONLY=1
GOVAI_LANGFUSE_MONTHLY_UNIT_LIMIT=50000
GOVAI_ADMIN_PASSWORD=
'@ | Set-Content -Path $EnvFile -Encoding utf8
  }
  & icacls.exe $EnvFile /inheritance:r /grant:r "${identity}:(F)" /c | Out-Null
  if ($LASTEXITCODE -ne 0) { throw "no se pudo proteger $EnvFile" }
  Get-ChildItem -Path $AppConfig -Filter *.toml -File -ErrorAction SilentlyContinue | ForEach-Object {
    & icacls.exe $_.FullName /inheritance:r /grant:r "${identity}:(F)" /c | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "no se pudo proteger $($_.FullName)" }
  }
}
function Use-Installed([string[]]$Arguments) {
  $state = Invoke-Lifecycle @('status')
  if (-not $state.installed) { throw 'GovernanceAIAdvisor no está instalado' }
  $old = $env:PYTHONPATH
  $env:PYTHONPATH = Join-Path $state.install_root 'current\src'
  try {
    $output = @(& $PythonExe -m governance_ai.cli @Arguments 2>&1)
    $code = $LASTEXITCODE
    if ($code -ne 0) {
      throw "govai $($Arguments -join ' ') falló: $($output -join [Environment]::NewLine)"
    }
    return [int]$code
  }
  finally { $env:PYTHONPATH = $old }
}
function Install-Profile([string]$Shim, [bool]$IncludeAliases = [bool]$Aliases) {
  if (-not $Profile) { return }
  $parent = Split-Path -Parent $Profile
  if ($parent) { Ensure-Dir $parent }
  $begin = '# >>> governance-ai >>>'; $end = '# <<< governance-ai <<<'
  $quotedShim = $Shim.Replace("'", "''")
  $lines = @($begin, "function govai { & '$quotedShim' @args }")
  if ($IncludeAliases) {
    $lines += "function govai-claude { & '$quotedShim' launch claude @args }"
    $lines += "function govai-codex { & '$quotedShim' launch codex @args }"
  }
  $lines += $end
  $block = $lines -join "`r`n"
  $text = if (Test-Path $Profile) { Get-Content -Raw $Profile } else { '' }
  if ($null -eq $text) { $text = '' }
  $pattern = '(?ms)^# >>> governance-ai >>>\r?\n.*?^# <<< governance-ai <<<\r?\n?'
  $clean = [regex]::Replace($text, $pattern, '')
  if ($clean -and -not $clean.EndsWith("`n")) { $clean += "`r`n" }
  Set-Content -Path $Profile -Value ($clean + $block + "`r`n") -Encoding utf8 -NoNewline
}
function Remove-Profile {
  if (-not $Profile -or -not (Test-Path $Profile)) { return }
  $text = Get-Content -Raw $Profile
  if ($null -eq $text) { $text = '' }
  $clean = [regex]::Replace($text, '(?ms)^# >>> governance-ai >>>\r?\n.*?^# <<< governance-ai <<<\r?\n?', '')
  if ($clean -ne $text) { Set-Content -Path $Profile -Value $clean -Encoding utf8 -NoNewline }
}
function Get-Setting([string]$Name, [string]$Default) {
  $old = $env:PYTHONPATH
  $env:PYTHONPATH = Join-Path $Repo 'src'
  try {
    $value = & $PythonExe -c 'import sys; from governance_ai.core.platform import merged_environment; print(merged_environment(strict=True).get(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else str()))' $Name $Default
    if ($LASTEXITCODE -ne 0) { throw }
    return [string]$value
  }
  finally { $env:PYTHONPATH = $old }
}
function Test-AgentCredentials {
  return -not [string]::IsNullOrWhiteSpace((Get-Setting 'LANGFUSE_PUBLIC_KEY' '')) -and
    -not [string]::IsNullOrWhiteSpace((Get-Setting 'LANGFUSE_SECRET_KEY' ''))
}
function Get-ProxyHealth {
  $port = Get-Setting 'PROXY_PORT' '4318'
  try { return Invoke-RestMethod -Uri "http://127.0.0.1:${port}/health" -TimeoutSec 2 }
  catch { return $null }
}
function Proxy-Health {
  $health = Get-ProxyHealth
  if (-not $health -or $health.service -ne 'otel-langfuse-proxy') { return $false }
  $state = Invoke-Lifecycle @('status')
  return [string]$health.version -eq [string]$state.version
}
function Ui-Health {
  $port = Get-Setting 'GOVAI_UI_PORT' '4390'
  try { return (Invoke-WebRequest -UseBasicParsing -Uri "http://127.0.0.1:${port}/" -TimeoutSec 2).StatusCode -eq 200 }
  catch { return $false }
}
function Server-Health($State) {
  if ('server' -notin $State.components) { return 'N/A' }
  $port = Get-Setting 'GOVAI_SERVER_PORT' '4490'
  try {
    $response = Invoke-RestMethod -Uri "http://127.0.0.1:${port}/health" -TimeoutSec 2
    return [bool]$response
  }
  catch { return $false }
}
function Get-Shim {
  $state = Invoke-Lifecycle @('status')
  $manifest = Get-Content -Raw $state.manifest | ConvertFrom-Json
  return [string]$manifest.shims[0]
}
function Stop-ProcessTree([string]$Path, [string]$Expected) {
  if (-not (Test-Path $Path)) { return }
  try { $id = [int](Get-Content -Raw $Path) } catch { $id = 0 }
  if ($id -gt 0) {
    $process = Get-CimInstance Win32_Process -Filter "ProcessId = $id" -ErrorAction SilentlyContinue
    if ($process -and $process.CommandLine -match 'govai' -and
        $process.CommandLine -match [regex]::Escape($Expected)) {
      & taskkill.exe /PID $id /T /F 2>$null | Out-Null
    }
  }
  Remove-Item $Path -Force -ErrorAction SilentlyContinue
}
function Stop-Proxy {
  Stop-ProcessTree $PidFile 'proxy serve'
}
function Start-BackgroundProcess([string]$Shim, [string]$Command, [string]$StdoutPath, [string]$StderrPath) {
  $transaction = [Environment]::GetEnvironmentVariable('GOVAI_INSTALL_TRANSACTION', 'Process')
  try {
    [Environment]::SetEnvironmentVariable('GOVAI_INSTALL_TRANSACTION', $null, 'Process')
    Start-Process -FilePath 'cmd.exe' -ArgumentList @('/d','/c',"`"$Shim`" $Command") -WindowStyle Hidden -RedirectStandardOutput $StdoutPath -RedirectStandardError $StderrPath -PassThru
  }
  finally { [Environment]::SetEnvironmentVariable('GOVAI_INSTALL_TRANSACTION', $transaction, 'Process') }
}
function Start-Proxy {
  if (Proxy-Health) { Info 'proxy ya está saludable'; return }
  $occupied = Get-ProxyHealth
  if ($occupied) {
    throw "el puerto $(Get-Setting 'PROXY_PORT' '4318') lo ocupa un proxy no gestionado o de otra versión; detén ese proceso y repite la instalación"
  }
  $shim = Get-Shim
  Ensure-Dir $RuntimeState
  $out = Join-Path $RuntimeState 'proxy.stdout.log'; $err = Join-Path $RuntimeState 'proxy.stderr.log'
  $process = Start-BackgroundProcess $shim 'proxy serve' $out $err
  Set-Content -Path $PidFile -Value $process.Id -Encoding ascii
  for ($i=0; $i -lt 40; $i++) { if (Proxy-Health) { Info "proxy saludable (PID $($process.Id))"; return }; Start-Sleep -Milliseconds 250 }
  Stop-Proxy; throw "proxy no respondió; revisa $err"
}
function Stop-Ui {
  Stop-ProcessTree $UiPidFile 'ui serve'
}
function Start-Ui {
  if (Ui-Health) { Info 'panel ya está saludable'; return }
  $shim = Get-Shim
  Ensure-Dir $RuntimeState
  $out = Join-Path $RuntimeState 'ui.stdout.log'; $err = Join-Path $RuntimeState 'ui.stderr.log'
  $process = Start-BackgroundProcess $shim 'ui serve' $out $err
  Set-Content -Path $UiPidFile -Value $process.Id -Encoding ascii
  for ($i=0; $i -lt 40; $i++) { if (Ui-Health) { Info "panel saludable (PID $($process.Id)) en http://127.0.0.1:$(Get-Setting 'GOVAI_UI_PORT' '4390')"; return }; Start-Sleep -Milliseconds 250 }
  Stop-Ui; throw "el panel no respondió; revisa $err"
}
function Register-Proxy([string]$Shim) {
  if ($NoService) { return }
  $taskAction = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument "/d /c `"`"$Shim`" proxy serve`""
  $trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
  $principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited
  Register-ScheduledTask -TaskName $TaskName -Action $taskAction -Trigger $trigger -Principal $principal -Force | Out-Null
}
function Register-Ui([string]$Shim) {
  if ($NoService) { return }
  $taskAction = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument "/d /c `"`"$Shim`" ui serve`""
  $trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
  $principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited
  Register-ScheduledTask -TaskName $UiTaskName -Action $taskAction -Trigger $trigger -Principal $principal -Force | Out-Null
}
function Register-Pilot([string]$Shim) {
  if ($NoService) { return }
  $taskAction = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument "/d /c `"`"$Shim`" pilot collect`""
  $trigger = New-ScheduledTaskTrigger -Daily -At '18:00'
  $principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited
  Register-ScheduledTask -TaskName $PilotTaskName -Action $taskAction -Trigger $trigger -Principal $principal -Force | Out-Null
}
function Docker-Compose([string[]]$Arguments) {
  $state = Invoke-Lifecycle @('status')
  $compose = Join-Path $state.install_root 'current\apps\server\compose.yml'
  & docker compose -f $compose --env-file $EnvFile @Arguments
  if ($LASTEXITCODE -ne 0) { throw "docker compose falló ($LASTEXITCODE)" }
}

function Reset-Admin {
  $state = Invoke-Lifecycle @('status')
  if ('server' -notin $state.components) { throw 'el componente server no está instalado' }
  if ([string]::IsNullOrWhiteSpace((Get-Setting 'GOVAI_ADMIN_PASSWORD' ''))) {
    throw "GOVAI_ADMIN_PASSWORD está vacío en $EnvFile"
  }
  Docker-Compose @('stop','govai-server')
  try {
    Docker-Compose @('run','--rm','--no-deps','govai-server','python3','-m',
                     'apps.server.main','--reset-admin-password',$AdminEmail,
                     '--confirm','RESET-ADMIN')
  }
  finally {
    Docker-Compose @('up','-d','govai-server','proxy')
  }
  Info "contraseña recuperada para $AdminEmail; sesiones anteriores revocadas"
}

function Invoke-ReservedAction([scriptblock]$Operation) {
  if ($null -ne [Environment]::GetEnvironmentVariable('GOVAI_INSTALL_TRANSACTION', 'Process')) {
    [void](Invoke-Lifecycle @('transaction-check'))
    & $Operation
    return
  }
  $info = [Diagnostics.ProcessStartInfo]::new()
  $info.FileName = $PythonExe
  $info.Arguments = '"' + $Lifecycle.Replace('"', '\"') + '" transaction-session'
  $info.UseShellExecute = $false
  $info.CreateNoWindow = $true
  $info.RedirectStandardInput = $true
  $info.RedirectStandardOutput = $true
  $info.RedirectStandardError = $true
  $info.StandardOutputEncoding = [Text.Encoding]::UTF8
  $info.StandardErrorEncoding = [Text.Encoding]::UTF8
  $info.EnvironmentVariables['PYTHONIOENCODING'] = 'utf-8'
  $process = [Diagnostics.Process]::new()
  $process.StartInfo = $info
  $started = $false
  $reserved = $false
  $completed = $false
  $failure = $null
  $releaseFailure = $null
  try {
    $started = $process.Start()
    $errors = $process.StandardError.ReadToEndAsync()
    $line = $process.StandardOutput.ReadLine()
    if (-not $line) { throw $errors.Result }
    $reservation = $line | ConvertFrom-Json
    if ($reservation.transaction -notmatch '^[0-9a-f]{64}$') {
      throw [IO.InvalidDataException]::new('transaction-session')
    }
    $env:GOVAI_INSTALL_TRANSACTION = $reservation.transaction
    $reserved = $true
    & $Operation
    $completed = $true
  }
  catch [Management.Automation.PipelineStoppedException] { $failure = $_ }
  catch { $failure = $_; $completed = $reserved }
  finally {
    if ($reserved) { [Environment]::SetEnvironmentVariable('GOVAI_INSTALL_TRANSACTION', $null, 'Process') }
    if ($started) {
      try {
        if ($reserved -and $completed) { $process.StandardInput.WriteLine('RELEASE') }
        $process.StandardInput.Close()
        $response = $process.StandardOutput.ReadToEnd()
        $process.WaitForExit()
        if ($process.ExitCode -ne 0) { throw $errors.Result }
        if ($reserved -and -not (($response | ConvertFrom-Json).released)) {
          throw [IO.InvalidDataException]::new('transaction-session')
        }
      }
      catch { $releaseFailure = $_ }
    }
    $process.Dispose()
  }
  if ($failure -and $releaseFailure) {
    throw [AggregateException]::new([Exception[]]@($failure.Exception, $releaseFailure.Exception))
  }
  if ($failure) { throw $failure }
  if ($releaseFailure) { throw $releaseFailure }
}

function Install-All {
  Ensure-TzData
  Install-Env
  $before = Invoke-Lifecycle @('status')
  $nativeBefore = Load-State
  $args = @('install','--source',$Source,'--defer-commit')
  foreach ($item in $Component) { $args += @('--component',$item) }
  $state = Invoke-Lifecycle $args
  $shim = [string]$state.shims[0]
  try {
    if ('agent' -in $Component) {
      if ('agent' -in $before.components) { Stop-Proxy }
      foreach ($name in $Client) {
        $rc = Use-Installed @('agent','configure',$name,'--command',$shim)
        if ($rc -ne 0) { throw "no se pudo configurar $name" }
      }
      if (Test-AgentCredentials) {
        Register-Proxy $shim
        Register-Pilot $shim
        if (-not $NoStart) { Start-Proxy }
      }
      else {
        Info "credenciales Langfuse vacías; configura $EnvFile y ejecuta start"
      }
    }
    if ('ui' -in $Component) {
      if ('ui' -in $before.components) { Stop-Ui }
      Register-Ui $shim
      if (-not $NoStart) { Start-Ui }
    }
    $managedClients = @()
    if ($nativeBefore) { $managedClients += @($nativeBefore.clients) }
    if ('agent' -in $Component) { $managedClients += @($Client) }
    $managedClients = @($managedClients | Where-Object { $_ } | Select-Object -Unique)
    $managedAliases = [bool]$Aliases -or [bool]($nativeBefore -and $nativeBefore.aliases)
    $native = [ordered]@{ components=$state.components; clients=$managedClients; aliases=$managedAliases; shim=$shim }
    Save-State $native
    if ('server' -in $Component -and -not $NoStart) {
      $serverArgs = @('up','-d')
      if ([string]::IsNullOrWhiteSpace((Get-Setting 'GOVAI_SERVER_IMAGE' ''))) {
        $serverArgs += '--build'
      }
      Docker-Compose $serverArgs
    }
    Install-Profile $shim $managedAliases
    [void](Invoke-Lifecycle @('commit'))
    Info "instalado fuera del checkout en $($state.current)"
    if ('agent' -in $Component -and 'codex' -in $Client) {
      Info 'abre Codex y ejecuta /hooks para confiar el hook'
    }
  }
  catch {
    $installFailure = $_
    Stop-Proxy
    Stop-Ui
    if ('server' -in $Component -and -not $NoStart) {
      try { Docker-Compose @('down') }
      catch { throw [AggregateException]::new([Exception[]]@($installFailure.Exception, $_.Exception)) }
    }
    if ('agent' -in $Component -and 'agent' -notin $before.components) {
      foreach ($name in $Client) { try { [void](Use-Installed @('agent','unconfigure',$name)) } catch {} }
      if (-not $NoService) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $PilotTaskName -Confirm:$false -ErrorAction SilentlyContinue
      }
    }
    if ('ui' -in $Component -and 'ui' -notin $before.components -and -not $NoService) {
      Unregister-ScheduledTask -TaskName $UiTaskName -Confirm:$false -ErrorAction SilentlyContinue
    }
    if ($before.installed) {
      try { [void](Invoke-Lifecycle @('rollback')) }
      catch { throw [AggregateException]::new([Exception[]]@($installFailure.Exception, $_.Exception)) }
    }
    else {
      $abortArgs = @('uninstall')
      foreach ($item in @($state.components)) { $abortArgs += @('--component',[string]$item) }
      try { [void](Invoke-Lifecycle $abortArgs) }
      catch { throw [AggregateException]::new([Exception[]]@($installFailure.Exception, $_.Exception)) }
    }
    if ($nativeBefore) { Save-State $nativeBefore }
    else { Remove-Item $NativeState -Force -ErrorAction SilentlyContinue }
    if ('agent' -in $before.components) {
      $oldShim = Get-Shim; Register-Proxy $oldShim; Register-Pilot $oldShim
      if (-not $NoStart) { Start-Proxy }
    }
    if ('ui' -in $before.components) {
      $oldShim = Get-Shim; Register-Ui $oldShim
      if (-not $NoStart) { Start-Ui }
    }
    if ('server' -in $before.components -and -not $NoStart) {
      try { Docker-Compose @('up','-d') } catch {}
    }
    throw
  }
}
function Uninstall-All {
  $native = Load-State
  $selected = @($Component)
  $installed = Invoke-Lifecycle @('status')
  if ($PurgeConfig -or $PurgeData) {
    $missing = @($installed.components | Where-Object { $_ -notin $selected })
    if ($missing.Count -gt 0) {
      throw 'PurgeConfig/PurgeData requieren seleccionar todos los componentes instalados'
    }
  }
  if ('server' -in $selected -and 'server' -in $installed.components) {
    try { Docker-Compose (@('down') + $(if ($PurgeData) { @('--volumes') } else { @() })) }
    catch { throw "docker compose down falló; runtime y manifiesto conservados; corrige Docker y reintenta: $($_.Exception.Message)" }
  }
  if ('agent' -in $selected -and 'agent' -in $installed.components) {
    Stop-Proxy
    if (-not $NoService) { Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue }
    if (-not $NoService) { Unregister-ScheduledTask -TaskName $PilotTaskName -Confirm:$false -ErrorAction SilentlyContinue }
    foreach ($name in @($native.clients)) { [void](Use-Installed @('agent','unconfigure',[string]$name)) }
  }
  if ('ui' -in $selected -and 'ui' -in $installed.components) {
    Stop-Ui
    if (-not $NoService) { Unregister-ScheduledTask -TaskName $UiTaskName -Confirm:$false -ErrorAction SilentlyContinue }
  }
  $args = @('uninstall')
  foreach ($item in $selected) { $args += @('--component',$item) }
  if ($PurgeConfig) { $args += '--purge-config' }
  $result = Invoke-Lifecycle $args
  if (-not $result.components -or $result.components.Count -eq 0) { Remove-Profile }
  if (-not $result.components -or $result.components.Count -eq 0) { Remove-Item $NativeState -Force -ErrorAction SilentlyContinue }
  if ($PurgeData -and (-not $result.components -or $result.components.Count -eq 0) -and
      (Split-Path -Leaf $RuntimeState) -eq 'governance-ai') {
    if (Test-Path -LiteralPath $RuntimeState -ErrorAction Stop) {
      Remove-Item -LiteralPath $RuntimeState -Recurse -Force -ErrorAction Stop
    }
  }
  Info "desinstalado; archivos modificados conservados: $(@($result.preserved).Count)"
}
function Show-Status {
  $state = Invoke-Lifecycle @('status')
  $proxy = Proxy-Health
  [pscustomobject]@{ Installed=$state.installed; Version=$state.version; Components=($state.components -join ','); ProxyHealthy=$proxy; UiHealthy=(Ui-Health); ServerHealthy=(Server-Health $state); Root=$state.install_root } | Format-List
}
function Show-Menu {
  while ($true) {
    Write-Host "`nGovernanceAIAdvisor - instalador Windows"
    Write-Host '  1) Configuración guiada + instalación'
    Write-Host '  2) Developer Agent (Codex + Claude)'
    Write-Host '  3) Developer Agent + panel local'
    Write-Host '  4) Organization Server (Docker Compose)'
    Write-Host '  5) Agent + panel + Server'
    Write-Host '  6) Estado'
    Write-Host '  7) Desinstalar conservando configuración/datos'
    Write-Host '  8) Purgar instalación, configuración y datos'
    Write-Host '  9) Recuperar contraseña de admin del Server'
    Write-Host '  0) Salir'
    switch (Read-Host 'Elige una opción') {
      '1' { Invoke-ReservedAction { & $PythonExe (Join-Path $Repo 'installers\common\setup_wizard.py') } }
      '2' { $script:Component=@('agent'); Invoke-ReservedAction { Install-All } }
      '3' { $script:Component=@('agent','ui'); Invoke-ReservedAction { Install-All } }
      '4' { $script:Component=@('server'); Invoke-ReservedAction { Install-All } }
      '5' { $script:Component=@('agent','ui','server'); Invoke-ReservedAction { Install-All } }
      '6' { Show-Status }
      '7' { $script:Component=@('agent','ui','server'); Invoke-ReservedAction { Uninstall-All } }
      '8' { $script:Component=@('agent','ui','server'); $script:PurgeConfig=$true; $script:PurgeData=$true; Invoke-ReservedAction { Uninstall-All } }
      '9' { Invoke-ReservedAction { Reset-Admin } }
      '0' { return }
      default { Write-Host 'Opción no válida.' }
    }
  }
}

switch ($Action) {
  menu { Show-Menu }
  setup {
    $setupResult = @{code=0}
    Invoke-ReservedAction {
      & $PythonExe (Join-Path $Repo 'installers\common\setup_wizard.py')
      $setupResult.code = $LASTEXITCODE
    }
    exit $setupResult.code
  }
  install { Invoke-ReservedAction { Install-All } }
  start {
    Invoke-ReservedAction {
      Ensure-TzData
      $state=Invoke-Lifecycle @('status')
      if ('agent' -in $state.components) {
        if (-not (Test-AgentCredentials)) { throw "faltan credenciales Langfuse en $EnvFile" }
        $shim = Get-Shim
        Register-Proxy $shim
        Register-Pilot $shim
        Start-Proxy
      }
      if ('ui' -in $state.components) { Start-Ui }
      if ('server' -in $state.components) { Docker-Compose @('up','-d') }
    }
  }
  stop {
    Invoke-ReservedAction {
      $state=Invoke-Lifecycle @('status')
      if ('agent' -in $state.components) { Stop-Proxy }
      if ('ui' -in $state.components) { Stop-Ui }
      if ('server' -in $state.components) { Docker-Compose @('stop') }
    }
  }
  restart {
    $restartOptions = @{} + $PSBoundParameters
    Invoke-ReservedAction {
      $restartOptions.Action = 'stop'
      & $PSCommandPath @restartOptions
      $restartOptions.Action = 'start'
      & $PSCommandPath @restartOptions
    }
  }
  reset-admin { Invoke-ReservedAction { Reset-Admin } }
  status { Show-Status }
  uninstall { Invoke-ReservedAction { Uninstall-All } }
}
