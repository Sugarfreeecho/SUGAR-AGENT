param([switch]$InstallAcl, [string[]]$WorkDir, [switch]$IfNeeded)
$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
$Source = Join-Path $Root 'app\native\windows\SugarAgentEgressHelper.cs'
$Output = Join-Path $Root 'app\native\sugaragent-egress-helper.exe'
$BuildNeeded = $true
if ($IfNeeded -and (Test-Path -LiteralPath $Output) -and
    ((Get-Item -LiteralPath $Output).LastWriteTimeUtc -ge (Get-Item -LiteralPath $Source).LastWriteTimeUtc)) {
    try {
        $Health = & $Output health --json | ConvertFrom-Json
        $BuildNeeded = $LASTEXITCODE -ne 0 -or $Health.enforcement -notin @('partial','strong') -or
            'filesystem-grants' -notin $Health.capabilities -or
            'network-in-sandbox' -notin $Health.capabilities -or
            'per-session-sid' -notin $Health.capabilities -or
            'scoped-filesystem' -notin $Health.capabilities
    } catch { $BuildNeeded = $true }
}
if ($BuildNeeded) {
    $Compiler = "$env:WINDIR\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
    if (-not (Test-Path -LiteralPath $Compiler)) { $Compiler = "$env:WINDIR\Microsoft.NET\Framework\v4.0.30319\csc.exe" }
    if (-not (Test-Path -LiteralPath $Compiler)) { throw 'Windows C# compiler is unavailable.' }
    & $Compiler /nologo /optimize+ /target:exe "/out:$Output" /reference:System.Web.Extensions.dll $Source
    if ($LASTEXITCODE -ne 0) { throw "Helper compilation failed with exit code $LASTEXITCODE" }
    $Health = & $Output health --json | ConvertFrom-Json
    if ($LASTEXITCODE -ne 0) { throw 'Helper health check failed.' }
}
if ($Health.enforcement -notin @('partial','strong') -or
    'filesystem-grants' -notin $Health.capabilities -or
    'network-in-sandbox' -notin $Health.capabilities -or
    'per-session-sid' -notin $Health.capabilities -or
    'scoped-filesystem' -notin $Health.capabilities) {
    throw "Helper self-check failed: $($Health.reason)"
}
if ($InstallAcl) {
    $PathsJson = & (Join-Path $Root 'python\python.exe') (Join-Path $Root 'app\workspace_paths.py') --project-root $Root --sandbox
    if ($LASTEXITCODE -ne 0) { throw 'Failed to resolve configured workspace.' }
    $Paths = $PathsJson | ConvertFrom-Json
    $Protected = @($Paths.deny_read_dirs)
    if (-not $WorkDir) {
        $WorkDir = @([string]$Paths.work_dir)
    }
    $Runtime = Join-Path $Root 'python'
    if (Test-Path -LiteralPath $Runtime -PathType Container) {
        & $Output install-acl --runtime $Runtime @Protected
        if ($LASTEXITCODE -ne 0) { throw "Failed to provision AppContainer runtime access to $Runtime" }
    }
    foreach ($TargetWorkDir in $WorkDir) {
        $ResolvedWorkDir = (Resolve-Path -LiteralPath $TargetWorkDir).Path
        & $Output install-acl --workspace $ResolvedWorkDir @Protected
        if ($LASTEXITCODE -ne 0) { throw "Failed to provision AppContainer access to $ResolvedWorkDir" }
    }
}
Write-Host "Helper ready: $Output"
Write-Host "Health: $($Health.enforcement) / $($Health.backend)"
