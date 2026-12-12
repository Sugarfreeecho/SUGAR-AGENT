<#
.SYNOPSIS
    在固定短路径下运行 pytest，规避 Windows MAX_PATH(260) 限制。

.DESCRIPTION
    本项目的测试会把 session id、blob 临时文件写到 pytest 的 tmp_path 深层目录。
    默认 TEMP 指向 D:\...\workspace\TempOutput\scratch\<session>\<uuid>-xxxx，
    再叠加用例名与 session id 很容易超过 260 字符，表现为
    FileNotFoundError / 路径过长 / 莫名 IO 失败。

    之前的做法是每次临时指定一个新的短 --basetemp（C:\pt、C:\pt3 ... C:\pt16、
    C:\pt_g1 ... C:\pt_h9、C:\pt_final3 等），而 pytest 只清空"当次指定的那一个"
    目录，名字一换旧目录就永久残留，最终在 C 盘根目录堆了 56 个目录、约 3.5 GB。

    本脚本固定使用 C:\ps\bt：每次运行前清空、运行后复用，
    无论跑多少次都只占用这一个目录。

    可以用环境变量 PYTEST_BASETEMP 覆盖默认值，例如：
        $env:PYTEST_BASETEMP = 'C:\bt'

    参数全部原样透传给 pytest（不声明 param 块，避免 -k / -V 之类
    被 PowerShell 前缀匹配吃掉）。

.EXAMPLE
    .\scripts\run_tests.ps1 tests\test_session_visibility.py -q

.EXAMPLE
    .\scripts\run_tests.ps1 -k runtime_v2 -q

.EXAMPLE
    .\scripts\run_tests.ps1 tests\test_vision_api.py --collect-only -q
#>

$ErrorActionPreference = 'Stop'

$Basetemp = if ($env:PYTEST_BASETEMP) { $env:PYTEST_BASETEMP } else { 'C:\ps\bt' }
$pytestArgs = $args

$projectRoot = Split-Path $PSScriptRoot -Parent
$python = Join-Path $projectRoot 'python\python.exe'

if (-not (Test-Path -LiteralPath $python)) {
    throw "找不到解释器：$python"
}

if ($Basetemp.Length -gt 40) {
    Write-Warning "basetemp 路径偏长（$($Basetemp.Length) 字符），建议不超过 40 字符，如 C:\ps\bt。"
}

# 长路径安全删除：\\?\ 前缀绕过 260 限制，并先清只读属性
function Remove-LongPath {
    param([string]$Target)

    if (-not (Test-Path -LiteralPath $Target)) { return }

    $long = '\\?\' + [System.IO.Path]::GetFullPath($Target)

    Get-ChildItem -LiteralPath $long -Recurse -Force -ErrorAction SilentlyContinue | ForEach-Object {
        try {
            if ($_.Attributes -band [System.IO.FileAttributes]::ReadOnly) {
                $_.Attributes = $_.Attributes -band (-bnot [System.IO.FileAttributes]::ReadOnly)
            }
        } catch { }
    }

    try {
        [System.IO.Directory]::Delete($long, $true)
    } catch {
        Write-Warning "清理 basetemp 失败（可手动删除）：$($_.Exception.Message)"
    }
}

Remove-LongPath $Basetemp
New-Item -ItemType Directory -Path $Basetemp -Force | Out-Null

$pytest = @('-m', 'pytest', '--basetemp', $Basetemp) + $pytestArgs

Push-Location $projectRoot
$exitCode = 0
try {
    Write-Host "basetemp: $Basetemp" -ForegroundColor DarkGray
    & $python @pytest
    $exitCode = if ($null -ne $LASTEXITCODE) { $LASTEXITCODE } else { 0 }
} finally {
    Pop-Location
}

if (Test-Path -LiteralPath $Basetemp) {
    $long = '\\?\' + [System.IO.Path]::GetFullPath($Basetemp)
    $files = Get-ChildItem -LiteralPath $long -Recurse -File -Force -ErrorAction SilentlyContinue
    $mb = [math]::Round(([double](($files | Measure-Object -Property Length -Sum).Sum)) / 1MB, 1)
    Write-Host ("basetemp 占用 {0:N1} MB（{1} 个文件），位置 {2}；下次运行会自动清空复用。" -f $mb, $files.Count, $Basetemp) -ForegroundColor DarkGray
}

exit $exitCode
