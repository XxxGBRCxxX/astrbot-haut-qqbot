<#
  AstrBot 在 Windows 上的原生部署（不用 Docker）。
  做的事：建 venv → 装依赖 → 用 NSSM 注册成服务（开机自启、崩溃重启）→ 开防火墙端口。

  前提：
    · Windows 10/11 或 Windows Server 2019+
    · Python 3.10+（py -3 --version 能出来）
    · NSSM（https://nssm.cc）解压后把路径加到 PATH，或传 -Nssm 参数

  用法：
    .\install-windows.ps1 -InstallDir D:\AstrBot -Port 6185
    .\install-windows.ps1 -InstallDir D:\AstrBot -Port 6185 -Nssm C:\tools\nssm\nssm.exe
#>
param(
    [Parameter(Mandatory = $true)][string]$InstallDir,
    [int]$Port = 6185,
    [string]$Nssm = "nssm",
    [switch]$SkipFirewall
)

$ErrorActionPreference = "Stop"

function Step($text) { Write-Host "`n== $text" -ForegroundColor Cyan }

Step "检查 Python"
$py = (Get-Command py -ErrorAction SilentlyContinue)
if (-not $py) { throw "找不到 py 启动器。装 Python 3.10+ 并勾选 py launcher。" }
& py -3 --version

Step "准备目录 $InstallDir"
New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $InstallDir "data") | Out-Null

Step "拉取 AstrBot 源码"
$repo = Join-Path $InstallDir "AstrBot"
if (-not (Test-Path $repo)) {
    git clone --depth 1 https://github.com/AstrBotDevs/AstrBot.git $repo
} else {
    Write-Host "已存在，跳过克隆（要升级就删掉这个目录重跑）"
}

Step "建虚拟环境并装依赖"
$venv = Join-Path $InstallDir "venv"
if (-not (Test-Path $venv)) { & py -3 -m venv $venv }
$python = Join-Path $venv "Scripts\python.exe"
& $python -m pip install --upgrade pip
$req = Join-Path $repo "requirements.txt"
if (Test-Path $req) {
    & $python -m pip install -r $req
} else {
    Write-Host "没找到 requirements.txt，按仓库 README 手动装" -ForegroundColor Yellow
}

Step "把插件装进 data\plugins"
$plugins = Join-Path $PSScriptRoot "..\plugins"
if (Test-Path $plugins) {
    $target = Join-Path $repo "data\plugins"
    New-Item -ItemType Directory -Force -Path $target | Out-Null
    Get-ChildItem $plugins -Directory | ForEach-Object {
        $dest = Join-Path $target $_.Name
        if (Test-Path $dest) { Remove-Item $dest -Recurse -Force }
        Copy-Item $_.FullName $dest -Recurse -Force
        Write-Host "  插件 $($_.Name)"
    }
}

Step "注册 Windows 服务（NSSM）"
$mainPy = Join-Path $repo "main.py"
& $Nssm stop AstrBot 2>$null | Out-Null
& $Nssm remove AstrBot confirm 2>$null | Out-Null
& $Nssm install AstrBot $python $mainPy
& $Nssm set AstrBot AppDirectory $repo
& $Nssm set AstrBot AppStdout (Join-Path $InstallDir "astrbot.out.log")
& $Nssm set AstrBot AppStderr (Join-Path $InstallDir "astrbot.err.log")
& $Nssm set AstrBot AppRotateFiles 1
& $Nssm set AstrBot AppRotateBytes 10485760
& $Nssm set AstrBot Start SERVICE_AUTO_START
& $Nssm start AstrBot

if (-not $SkipFirewall) {
    Step "放行端口 $Port"
    New-NetFirewallRule -DisplayName "AstrBot WebUI $Port" -Direction Inbound -Protocol TCP `
        -LocalPort $Port -Action Allow -ErrorAction SilentlyContinue | Out-Null
}

Step "完成"
Write-Host "WebUI: http://127.0.0.1:$Port  （云服务器就用公网 IP，安全组也要放行 $Port）"
Write-Host "日志:  $InstallDir\astrbot.out.log"
Write-Host "数据:  $repo\data   —— 迁移时整个 data 目录拷走即可"
Write-Host "升级:  停服务 → 删 $repo → 重跑本脚本（data 保留）" -ForegroundColor Yellow
