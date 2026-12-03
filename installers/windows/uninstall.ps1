[CmdletBinding()]
param(
  [ValidateSet('agent','ui','server')][string[]]$Component=@('agent','ui','server'),
  [switch]$PurgeConfig,
  [switch]$PurgeData,
  [switch]$NoService,
  [string]$ProfilePath=''
)
$installer = Join-Path $PSScriptRoot 'install.ps1'
& $installer -Action uninstall -Component $Component -PurgeConfig:$PurgeConfig `
  -PurgeData:$PurgeData -NoService:$NoService -ProfilePath $ProfilePath
exit $LASTEXITCODE
