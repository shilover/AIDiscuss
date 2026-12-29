#requires -Version 5.1
<#
install.ps1  在这台电脑上安装 AIDiscuss。可以重复运行，换目录后重跑一次即可。

依次做：
  1. 没有 .venv 就创建，并安装依赖
  2. 写入 skills/aidiscuss/runtime.conf（项目根 + 解释器路径）
  3. 在 ~/.agents/skills/aidiscuss 和 ~/.claude/skills/aidiscuss 建立 Junction
  4. 检测这台电脑能用的模型，自动分配角色（-SkipSetup 跳过）

Junction 只是链接，编辑本仓库 skills\aidiscuss 下的文件即刻生效。
#>
[CmdletBinding()]
param(
    [switch]$Uninstall,
    [switch]$SkipSetup
)

$ErrorActionPreference = 'Stop'

$projectRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$skillSource = Join-Path $PSScriptRoot 'aidiscuss'
if (-not (Test-Path -LiteralPath (Join-Path $skillSource 'SKILL.md'))) {
    throw "找不到 skill 源目录: $skillSource"
}

# 各 agent 的 skill 根目录
$roots = @(
    (Join-Path $HOME '.agents\skills'),
    (Join-Path $HOME '.claude\skills')
)

# PS 5.1 在 Stop 模式下会把外部程序写到 stderr 的内容当成异常，所以调用外部程序时临时放宽，
# 成败只看退出码。
function Invoke-Native {
    param([string]$Program, [string[]]$Arguments, [switch]$Quiet)

    $ErrorActionPreference = 'Continue'
    if ($Quiet) { & $Program @Arguments *> $null } else { & $Program @Arguments | Out-Host }
    return $LASTEXITCODE
}

# 只删链接，不碰真实目录：里面可能是用户自己的文件
function Remove-SkillLink {
    param([string]$Link)

    $item = Get-Item -LiteralPath $Link -Force
    if ($item.LinkType -ne 'Junction' -and $item.LinkType -ne 'SymbolicLink') {
        throw "$Link 是真实目录而不是链接，请先自行移走或备份。"
    }
    & cmd /c rmdir "$Link" | Out-Null
}

if ($Uninstall) {
    foreach ($root in $roots) {
        $link = Join-Path $root 'aidiscuss'
        if (Test-Path -LiteralPath $link) {
            Remove-SkillLink -Link $link
            Write-Host "removed  $link"
        }
    }
    return
}

# 1) Python 环境
$python = Join-Path $projectRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python)) {
    $base = $null
    foreach ($candidate in @(@('py', '-3'), @('python'), @('python3'))) {
        if (-not (Get-Command $candidate[0] -ErrorAction SilentlyContinue)) { continue }
        $extra = @($candidate | Select-Object -Skip 1)
        # 应用商店的占位 python 能找到但不能运行，所以要真的跑一次
        $code = Invoke-Native -Quiet $candidate[0] ($extra + @('-c', 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)'))
        if ($code -eq 0) { $base = $candidate; break }
    }
    if (-not $base) { throw '需要 Python 3.11 或更新版本，请先安装：https://www.python.org/downloads/' }
    Write-Host '创建 .venv ...'
    $extra = @($base | Select-Object -Skip 1)
    if ((Invoke-Native $base[0] ($extra + @('-m', 'venv', (Join-Path $projectRoot '.venv')))) -ne 0) { throw '创建 .venv 失败' }
}
if ((Invoke-Native -Quiet $python @('-c', 'import cryptography, httpx, PIL, pydantic, rich, typer')) -ne 0) {
    Write-Host '安装依赖 ...'
    if ((Invoke-Native $python @('-m', 'pip', 'install', '-q', '-r', (Join-Path $projectRoot 'requirements.txt'))) -ne 0) { throw '安装依赖失败，请检查网络或 pip 镜像设置' }
}

# 2) runtime.conf
$confPath = Join-Path $skillSource 'runtime.conf'
$confLines = @(
    '# AIDiscuss skill 运行时配置。由 skills/install.ps1 生成，可手工修改。',
    "# project: AIDiscuss 项目根（含 app/cli.py）",
    "# python:  解释器路径（含 pydantic/typer/rich/httpx 的环境）",
    "project=$projectRoot",
    "python=$python"
)
[System.IO.File]::WriteAllText($confPath, ($confLines -join "`r`n") + "`r`n", (New-Object System.Text.UTF8Encoding($false)))
Write-Host "wrote    $confPath"

# 3) 建 Junction
foreach ($root in $roots) {
    New-Item -ItemType Directory -Force -Path $root | Out-Null
    $link = Join-Path $root 'aidiscuss'

    # Get-Item 而不是 Test-Path：项目搬走后留下的失效链接也要能替换
    $item = Get-Item -LiteralPath $link -Force -ErrorAction SilentlyContinue
    if ($item) {
        if ($item.LinkType -eq 'Junction' -and $item.Target -contains $skillSource) {
            Write-Host "ok       $link  (已指向 $skillSource)"
            continue
        }
        Remove-SkillLink -Link $link
        Write-Host "replaced $link"
    }

    New-Item -ItemType Junction -Path $link -Target $skillSource | Out-Null
    Write-Host "linked   $link -> $skillSource"
}

# 4) 检测模型
if (-not $SkipSetup) {
    Write-Host ''
    $env:PYTHONPATH = $projectRoot
    if ((Invoke-Native $python @('-P', '-m', 'app.cli', 'setup')) -ne 0) {
        Write-Host '模型检测没有完成。处理好账号后运行：'
        Write-Host "  powershell -NoProfile -ExecutionPolicy Bypass -File `"$skillSource\scripts\aidiscuss.ps1`" setup"
    }
}

Write-Host ''
Write-Host '安装完成。在 Claude Code / dsh 里说「用 aidiscuss 讨论这个改动」即可触发。'
