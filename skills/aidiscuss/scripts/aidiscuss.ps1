#requires -Version 5.1
<#
aidiscuss.ps1  AIDiscuss 多模型代码方案讨论器的 skill 包装器。

用法：
  aidiscuss.ps1 doctor
  aidiscuss.ps1 models
  aidiscuss.ps1 discuss --repo <仓库> --file <需求.md> --rounds 2 --out <目录>
  aidiscuss.ps1 split   --session <会话目录> --check "npm test"
  aidiscuss.ps1 start   --repo <仓库> --file <需求.md> --rounds 2 --out <目录>
  aidiscuss.ps1 start run --repo <仓库> --file <需求.md> --check "npm test" --out <目录>
  aidiscuss.ps1 start execute --session <会话目录>
  aidiscuss.ps1 start assets make --session <会话目录>

start = 后台运行并立即返回，避免 agent 的命令超时。默认运行 discuss，
        也可以写明 discuss、run、execute 或 assets make。

注意：本脚本故意不使用 param 块。--repo / --out 这类 CLI 参数如果交给
PowerShell 参数绑定，会被当成 -repo / -out 解析（-out 还会和 -OutVariable
产生歧义错误），所以统一从 $args 里手工取。
#>

$aidiscussArgs = @($args)
if ($aidiscussArgs.Count -eq 0) { $aidiscussArgs = @('discuss') }
$Command = [string]$aidiscussArgs[0]
$Rest = @($aidiscussArgs | Select-Object -Skip 1)

$ErrorActionPreference = 'Stop'
$env:NO_COLOR = '1'

function Read-RuntimeConf {
    $conf = @{}
    $path = Join-Path $PSScriptRoot '..\runtime.conf'
    if (Test-Path -LiteralPath $path) {
        foreach ($line in (Get-Content -LiteralPath $path -Encoding UTF8)) {
            if ($line -match '^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.+?)\s*$') {
                $conf[$Matches[1]] = $Matches[2]
            }
        }
    }
    return $conf
}

function Resolve-ProjectRoot {
    param([hashtable]$Conf)

    $candidates = @()
    if ($env:AIDISCUSS_HOME) { $candidates += $env:AIDISCUSS_HOME }
    if ($Conf['project']) { $candidates += $Conf['project'] }
    $candidates += (Join-Path $PSScriptRoot '..\..\..')
    $candidates += (Join-Path $HOME 'AIDiscuss')

    foreach ($candidate in $candidates) {
        if (-not $candidate) { continue }
        try { $full = (Resolve-Path -LiteralPath $candidate -ErrorAction Stop).Path }
        catch { continue }
        if (Test-Path -LiteralPath (Join-Path $full 'app\cli.py')) { return $full }
    }
    throw 'aidiscuss: 找不到 AIDiscuss 项目根。请设置 AIDISCUSS_HOME，或修正 runtime.conf 里的 project=。'
}

function Resolve-Python {
    param([hashtable]$Conf, [string]$ProjectRoot)

    if ($Conf['python'] -and (Test-Path -LiteralPath $Conf['python'])) { return $Conf['python'] }
    $venv = Join-Path $ProjectRoot '.venv\Scripts\python.exe'
    if (Test-Path -LiteralPath $venv) { return $venv }
    $found = Get-Command python -ErrorAction SilentlyContinue
    if ($found) { return $found.Source }
    throw 'aidiscuss: 找不到可用的 Python 解释器（.venv\Scripts\python.exe 或 PATH 里的 python）。'
}

function Get-OptionValue {
    param([string[]]$Arguments, [string]$Name)

    for ($i = 0; $i -lt $Arguments.Count; $i++) {
        $arg = $Arguments[$i]
        if ($arg -eq $Name) {
            if ($i + 1 -ge $Arguments.Count) { throw "aidiscuss: $Name 缺少取值。" }
            return $Arguments[$i + 1]
        }
        if ($arg -like "$Name=*") { return $arg.Substring($Name.Length + 1) }
    }
    return $null
}

$conf = Read-RuntimeConf
$projectRoot = Resolve-ProjectRoot -Conf $conf
$python = Resolve-Python -Conf $conf -ProjectRoot $projectRoot

if ($Command -eq 'config') {
    $confPath = Join-Path $PSScriptRoot '..\runtime.conf'
    Write-Output "conf    = $((Resolve-Path -LiteralPath $confPath -ErrorAction SilentlyContinue).Path)"
    Write-Output "project = $projectRoot"
    Write-Output "python  = $python"
    exit 0
}

function Invoke-Aidiscuss {
    param([string[]]$Arguments)

    # 用 PYTHONPATH 定位程序而不切换目录，这样用户给的相对路径按当前目录解析。
    # -P：不把当前目录放进模块搜索路径，否则目标项目里的 app 目录会顶掉本程序
    $env:PYTHONPATH = $projectRoot
    # PS 5.1 在 Stop 模式下会把 stderr 输出当成异常，成败只看退出码
    $ErrorActionPreference = 'Continue'
    & $python '-P' '-m' 'app.cli' @Arguments
    exit $LASTEXITCODE
}

if ($Command -ne 'start') {
    Invoke-Aidiscuss -Arguments (@($Command) + $Rest)
}

# ---- start：后台运行耗时的命令，不写命令名时是 discuss ----
$words = @()
foreach ($a in $Rest) {
    if ([string]$a -like '-*') { break }
    $words += [string]$a
}
if ($words.Count -gt 0) { $job = $words -join ' ' } else { $job = 'discuss' }
$Rest = @($Rest | Select-Object -Skip $words.Count)
$dirOptions = @{ 'discuss' = '--out'; 'run' = '--out'; 'execute' = '--session'; 'assets make' = '--session' }
$dirOption = $dirOptions[$job]
if (-not $dirOption) {
    throw "aidiscuss start: 不能后台运行 $job，只支持 discuss、run、execute、assets make。"
}
$outDir = Get-OptionValue -Arguments $Rest -Name $dirOption
if (-not $outDir) {
    throw "aidiscuss start ${job}: 必须用 $dirOption <目录>（后台运行需要先知道产物位置）。"
}

# 不用 GetFullPath：它按进程启动目录解析，和 PowerShell 的当前目录可能不同
$outDir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($outDir)
New-Item -ItemType Directory -Force -Path $outDir | Out-Null
$stdoutLog = Join-Path $outDir 'run.out.log'
$stderrLog = Join-Path $outDir 'run.err.log'
# 接上空输入：否则隐藏窗口会被当成有人在终端前，遇到要确认的地方就一直等下去
$stdinFile = Join-Path $outDir 'run.in'
[System.IO.File]::WriteAllText($stdinFile, '')

$shell = (Get-Command pwsh -ErrorAction SilentlyContinue)
if (-not $shell) { $shell = Get-Command powershell -ErrorAction Stop }

$childArgs = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $PSCommandPath) + ($job -split ' ') + $Rest
$quoted = foreach ($a in $childArgs) {
    if ($a -match '[\s"]') { '"' + ($a -replace '"', '\"') + '"' } else { $a }
}

$proc = Start-Process -FilePath $shell.Source `
    -ArgumentList ($quoted -join ' ') `
    -WorkingDirectory (Get-Location).ProviderPath `
    -RedirectStandardInput $stdinFile `
    -RedirectStandardOutput $stdoutLog `
    -RedirectStandardError $stderrLog `
    -WindowStyle Hidden `
    -PassThru

Write-Output "AIDISCUSS_STARTED pid=$($proc.Id)"
Write-Output "AIDISCUSS_OUT $outDir"
Write-Output "AIDISCUSS_LOG $stdoutLog"
Write-Output "AIDISCUSS_ERR $stderrLog"
exit 0