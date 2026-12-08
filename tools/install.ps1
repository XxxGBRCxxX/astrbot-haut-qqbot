# AstrBot 插件强制更新（Windows 服务器版）
#
# ## 为什么需要它
#
# AstrBot 装 zip 的行为是「解压新文件」：
#   · 已存在的同名文件 **不覆盖**
#   · 子目录 **不处理**
#
# 实测证据（2026-10-22，服务器上 /胖乖版本 的输出）：
#   pangguai_client : （无版本号 = 旧版）
#     UA            : QEUser/1.143.1 ... Android 12 ...   ← 极老
#   raw_probe       : 已加载      ← 新文件，之前不存在，所以进去了
#   haut_protocol   : 没有        ← 是个目录，没解压
#
# 结果就是「改了等于没改」。这个脚本先整目录删掉再解压，没有残留。
#
# ## 用法
#
# 把全部插件 zip 和这个脚本放在同一个目录，然后：
#
#     powershell -ExecutionPolicy Bypass -File install.ps1
#
# 插件目录会自动找；找不到就手动给：
#
#     powershell -ExecutionPolicy Bypass -File install.ps1 -PluginDir "D:\AstrBot\data\plugins"
#
# 加 -DryRun 只看会做什么。

param(
    [string]$PluginDir = "",
    [switch]$DryRun
)

$ErrorActionPreference = "Continue"

function Find-PluginDir {
    param([string]$given)
    if ($given -and (Test-Path $given)) { return (Resolve-Path $given).Path }

    # Windows 上常见的几种放法，按可能性排
    $cands = @(
        "D:\AstrBot\data\plugins",
        "C:\AstrBot\data\plugins",
        "D:\astrbot\data\plugins",
        "C:\astrbot\data\plugins",
        "$env:USERPROFILE\AstrBot\data\plugins",
        "$env:USERPROFILE\Desktop\AstrBot\data\plugins",
        ".\data\plugins",
        ".\plugins"
    )
    foreach ($c in $cands) {
        if (Test-Path $c) { return (Resolve-Path $c).Path }
    }
    return ""
}

$dir = Find-PluginDir $PluginDir
if (-not $dir) {
    Write-Host "找不到插件目录。" -ForegroundColor Red
    Write-Host ""
    Write-Host "手动指定，比如："
    Write-Host '  powershell -ExecutionPolicy Bypass -File install.ps1 -PluginDir "D:\AstrBot\data\plugins"'
    Write-Host ""
    Write-Host "不知道在哪？在 AstrBot 目录下找 data\plugins 文件夹："
    Write-Host '  Get-ChildItem -Path C:\,D:\ -Directory -Filter "plugins" -Recurse -ErrorAction SilentlyContinue | Where-Object { $_.FullName -like "*data\plugins" }'
    exit 1
}

$here = Split-Path -Parent $MyInvocation.MyCommand.Path

Write-Host ("=" * 62)
Write-Host " AstrBot 插件强制更新（Windows）"
Write-Host " 插件目录：$dir"
Write-Host " 脚本目录：$here"
if ($DryRun) { Write-Host " 模式：只看不做" -ForegroundColor Yellow }
Write-Host ("=" * 62)
Write-Host ""

$zips = Get-ChildItem $here -File -Filter "*.zip"
if ($zips.Count -eq 0) {
    Write-Host "这个目录里没有 zip。" -ForegroundColor Red
    Write-Host "把插件包和这个脚本放在一起再跑。"
    exit 1
}

Add-Type -AssemblyName System.IO.Compression.FileSystem

$ok = 0
$fail = 0

foreach ($z in ($zips | Sort-Object Name)) {
    $name = $z.BaseName
    $target = Join-Path $dir $name

    $old = 0
    if (Test-Path $target) {
        $old = (Get-ChildItem $target -Recurse -File -ErrorAction SilentlyContinue).Count
    }

    $new = 0
    try {
        $za = [System.IO.Compression.ZipFile]::OpenRead($z.FullName)
        $new = ($za.Entries | Where-Object { $_.Name -ne "" }).Count
        $za.Dispose()
    } catch {
        $new = -1
    }

    Write-Host ("  {0,-42} 旧 {1,3} → 新 {2,3}" -f $name, $old, $new)

    if ($DryRun) { continue }

    # ① 整目录删掉 —— 与「装 zip」唯一的关键差别
    if (Test-Path $target) {
        try {
            Remove-Item $target -Recurse -Force -ErrorAction Stop
        } catch {
            Write-Host "     X 删不掉：$($_.Exception.Message)" -ForegroundColor Red
            Write-Host "       （可能 AstrBot 正开着，占了文件句柄 —— 先停掉它）"
            $fail++
            continue
        }
    }

    # ② 解压
    try {
        New-Item -ItemType Directory -Force -Path $target | Out-Null
        [System.IO.Compression.ZipFile]::ExtractToDirectory($z.FullName, $target)

        # 清掉可能带进来的 pycache
        Get-ChildItem $target -Recurse -Directory -Filter "__pycache__" -ErrorAction SilentlyContinue |
            Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
        Get-ChildItem $target -Recurse -File -Filter "*.pyc" -ErrorAction SilentlyContinue |
            Remove-Item -Force -ErrorAction SilentlyContinue

        $n = (Get-ChildItem $target -Recurse -File).Count
        Write-Host "     OK 已装 $n 个文件" -ForegroundColor Green
        $ok++
    } catch {
        Write-Host "     X 解压失败：$($_.Exception.Message)" -ForegroundColor Red
        $fail++
    }
}

Write-Host ""
Write-Host ("=" * 62)
if ($DryRun) {
    Write-Host " 只看不做。去掉 -DryRun 才会动手。" -ForegroundColor Yellow
} else {
    Write-Host " 完成：$ok 个成功，$fail 个失败"
    Write-Host ""
    Write-Host " ★ 还差最后一步：重启 AstrBot" -ForegroundColor Cyan
    Write-Host ""
    Write-Host "   热重载（重装插件）不会重新 import 子模块 ——"
    Write-Host "   sys.modules 里还留着旧的那个，from xxx import yyy 拿到的永远是老的。"
    Write-Host ""
    Write-Host "   Windows 上关掉 AstrBot 窗口再启动就行。"
    Write-Host ""
    Write-Host "   重启后验证："
    Write-Host "     /胖乖版本      期望 2026-10-22.solo1"
    Write-Host "     /AI 状态       看 AI 凭据还在不在"
}
Write-Host ("=" * 62)
