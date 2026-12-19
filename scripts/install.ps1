<#
.SYNOPSIS
    Antigravity × Gemini Web Stack (v3.0.1) Windows 一键安装与初始化脚本。
.DESCRIPTION
    在新电脑上自动完成：
      1. 检查 Python 3.10+ 与可选 Node.js 20+
      2. 自动从 GitHub Release 下载并校验 SHA-256 预编译网关（或加 -FromSource 从源码编译）
      3. 生成本机独立随机密钥与配置文件（不覆盖已有文件）
      4. 启动 8083 网关 + 8084 中转 + 单实例保活看门狗，并自动对齐 API 密钥与 v3.0.1 调优参数
      5. 如检测到本机安装了 Antigravity Lab，自动注册 4 档模型、画图/搜索 MCP 与「网页额度监控」侧栏插件
.PARAMETER Version
    要下载的 GitHub Release 标签，默认 v3.0.1。
.PARAMETER Repo
    GitHub 仓库路径（owner/repo）。
.PARAMETER FromSource
    从 gateway/ 源码本地编译 gemini-web2api-go.exe，而不下载预编译包。
.PARAMETER SkipLab
    跳过 Antigravity Lab 自动配置（纯无头 / 其他客户端模式）。
.PARAMETER SkipStart
    仅准备文件与二进制，不立即启动后台服务。
.PARAMETER Proxy
    可选，手动指定下载 Release 时使用的 HTTP 代理（默认自动探测 7897/7890/10809/10808）。
#>
param(
    [string]$Version = "v3.0.1",
    [string]$Repo = "ningmengningmeng233-sys/antigravity-gemini-web-stack",
    [switch]$FromSource,
    [switch]$SkipLab,
    [switch]$SkipStart,
    [string]$Proxy = ""
)

$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$GatewayExe = Join-Path $RepoRoot "gemini-web2api-go.exe"
$AssetName = "gemini-web2api-go-windows-amd64.exe"

function Write-Step([string]$Msg) {
    Write-Host "`n==> $Msg" -ForegroundColor Cyan
}

function Find-Python {
    $bundled = Join-Path $RepoRoot "runtime\python\python.exe"
    if (Test-Path $bundled) { return $bundled }
    foreach ($name in @("python", "py")) {
        $cmd = Get-Command $name -ErrorAction SilentlyContinue
        if ($cmd -and ($cmd.Source -notmatch "WindowsApps")) {
            return $cmd.Source
        }
    }
    return $null
}

function Detect-LocalProxy {
    if ($Proxy) { return $Proxy }
    foreach ($port in @(7897, 7890, 10809, 10808)) {
        try {
            $tcp = New-Object System.Net.Sockets.TcpClient
            $iar = $tcp.BeginConnect("127.0.0.1", $port, $null, $null)
            if ($iar.AsyncWaitHandle.WaitOne(250, $false) -and $tcp.Connected) {
                $tcp.Close()
                return "http://127.0.0.1:$port"
            }
            $tcp.Close()
        } catch {}
    }
    return ""
}

function Download-FileWithOptionalProxy([string]$Url, [string]$OutFile, [string]$ProxyUrl) {
    $params = @{
        Uri = $Url
        OutFile = $OutFile
        UseBasicParsing = $true
        TimeoutSec = 180
    }
    if ($ProxyUrl) {
        $params["Proxy"] = $ProxyUrl
    }
    Invoke-WebRequest @params
}

Write-Host "==========================================================" -ForegroundColor Green
Write-Host "  Antigravity x Gemini Web Stack ($Version) 一键安装向导" -ForegroundColor Green
Write-Host "  安装目录: $RepoRoot" -ForegroundColor Green
Write-Host "==========================================================" -ForegroundColor Green

# 1. Check Python 3.10+
Write-Step "1/6 检查运行环境 (Python 3.10+ / Node.js 20+)"
$pyExe = Find-Python
if (-not $pyExe) {
    Write-Error "未检测到 Python 3。请先安装 Python 3.10+ (https://www.python.org/downloads/windows/) 并勾选 'Add python.exe to PATH' 后重试。"
    exit 1
}
$pyVerOut = & $pyExe -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}'); raise SystemExit(0 if sys.version_info >= (3, 10) else 1)"
if ($LASTEXITCODE -ne 0) {
    Write-Error "检测到 Python $pyVerOut，版本低于 3.10，请升级到 Python 3.10 或更高版本。"
    exit 1
}
Write-Host "  [OK] Python $pyVerOut ($pyExe)" -ForegroundColor Green

$nodeCmd = Get-Command node -ErrorAction SilentlyContinue
if ($nodeCmd) {
    $nodeVer = & $nodeCmd.Source -v
    Write-Host "  [OK] Node.js $nodeVer (支持 Antigravity 侧栏「网页额度监控」插件)" -ForegroundColor Green
} else {
    Write-Host "  [提示] 未检测到 Node.js：核心 8083/8084 网关完全不受影响；如需使用 Antigravity 侧栏额度监控插件，请安装 Node.js 22+。" -ForegroundColor Yellow
}

# 2. Obtain gemini-web2api-go.exe
Write-Step "2/6 准备网页版核心网关 (gemini-web2api-go.exe)"
if (Test-Path $GatewayExe) {
    $curHash = (Get-FileHash -Path $GatewayExe -Algorithm SHA256).Hash
    Write-Host "  [OK] 已存在本地网关二进制，跳过下载 (SHA-256: $curHash)" -ForegroundColor Green
} elseif ($FromSource) {
    & (Join-Path $PSScriptRoot "build-gateway.ps1") -Output $GatewayExe
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
} else {
    $proxyUrl = Detect-LocalProxy
    if ($proxyUrl) {
        Write-Host "  [网络] 自动检测到本机代理: $proxyUrl" -ForegroundColor DarkCyan
    } else {
        Write-Host "  [网络] 未检测到常见代理端口，尝试直连 GitHub Release..." -ForegroundColor DarkCyan
    }
    $baseRelease = "https://github.com/$Repo/releases/download/$Version"
    $tmpExe = "$GatewayExe.download"
    $tmpSums = Join-Path $RepoRoot "SHA256SUMS.download"
    try {
        Write-Host "  正在下载 $AssetName ..."
        Download-FileWithOptionalProxy "$baseRelease/$AssetName" $tmpExe $proxyUrl
        Write-Host "  正在下载并核对 SHA256SUMS.txt ..."
        Download-FileWithOptionalProxy "$baseRelease/SHA256SUMS.txt" $tmpSums $proxyUrl

        $actualHash = (Get-FileHash -Path $tmpExe -Algorithm SHA256).Hash.ToUpperInvariant()
        $expectedLine = Get-Content $tmpSums | Where-Object { $_ -match [regex]::Escape($AssetName) } | Select-Object -First 1
        if (-not $expectedLine) {
            throw "SHA256SUMS.txt 中未找到 $AssetName 的校验值"
        }
        $expectedHash = ($expectedLine.Trim() -split "\s+")[0].ToUpperInvariant()
        if ($actualHash -ne $expectedHash) {
            throw "SHA-256 校验不匹配！预期=$expectedHash 实际=$actualHash"
        }
        Move-Item -Force $tmpExe $GatewayExe
        Remove-Item -Force $tmpSums -ErrorAction SilentlyContinue
        Write-Host "  [OK] 预编译网关下载并校验通过 (SHA-256: $actualHash)" -ForegroundColor Green
    } catch {
        Remove-Item -Force $tmpExe -ErrorAction SilentlyContinue
        Remove-Item -Force $tmpSums -ErrorAction SilentlyContinue
        Write-Warning "从 GitHub Release 下载预编译网关失败: $_"
        $goCmd = Get-Command go -ErrorAction SilentlyContinue
        if ($goCmd) {
            Write-Host "  检测到本机已安装 Go，自动改为从 gateway/ 本地编译..." -ForegroundColor Yellow
            & (Join-Path $PSScriptRoot "build-gateway.ps1") -Output $GatewayExe
            if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        } else {
            Write-Error "请检查网络/代理（可用 -Proxy http://127.0.0.1:7897），或安装 Go 1.24+ 后加 -FromSource 本地编译。"
            exit 1
        }
    }
}

# 3. Initialize configs & random local secrets
Write-Step "3/6 初始化本机配置与随机密钥（零冲突、不覆盖已有配置）"
& $pyExe (Join-Path $RepoRoot "tools\bootstrap-stack.py") init-files --root $RepoRoot
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

if ($SkipStart) {
    Write-Host "`n已指定 -SkipStart，跳过启动服务。后续可双击 start.cmd 启动。" -ForegroundColor Yellow
    exit 0
}

# 4. Start backend stack (8083 + 8084 + watchdog)
Write-Step "4/6 启动后台核心栈 (8083 网关 + 8084 中转 + 单实例保活看门狗)"
& $pyExe (Join-Path $RepoRoot "tools\stack-ctl.py") ensure-ready --init-secrets --root $RepoRoot
if ($LASTEXITCODE -ne 0) {
    Write-Warning "后台服务启动返回非零退出码，请检查本机代理是否已开启，或查看 start-log.txt。"
}

# 5. Sync API key + apply v3.0.1 tuned gateway settings
Write-Step "5/6 对齐本机 API 密钥并写入 v3.0.1 推荐防降级/并发参数"
& $pyExe (Join-Path $RepoRoot "tools\bootstrap-stack.py") sync-gateway --root $RepoRoot --apply-gateway-tuning
if ($LASTEXITCODE -ne 0) {
    Write-Warning "网关参数对齐失败（可能 8083 尚未就绪），待 8083 启动后可重跑 scripts\install.ps1。"
}

# 6. Optional Antigravity Lab registration
if (-not $SkipLab) {
    Write-Step "6/6 自动对接 Antigravity Lab（模型 + 画图/搜索 MCP + 侧栏额度监控插件）"
    & $pyExe (Join-Path $RepoRoot "tools\bootstrap-stack.py") configure-lab --root $RepoRoot
} else {
    Write-Step "6/6 已跳过 Antigravity Lab 自动配置 (-SkipLab)"
}

Write-Host "`n================ 运行状态体检 ================" -ForegroundColor Cyan
& $pyExe (Join-Path $RepoRoot "tools\health-check.py") --headless --root $RepoRoot

$adminTokenFile = Join-Path $RepoRoot "admin-token.txt"
Write-Host "`n==========================================================" -ForegroundColor Green
Write-Host "  安装完成！接下来只需 2 步导入你的 Google 账号即可开用：" -ForegroundColor Green
Write-Host "  1. 在浏览器打开扩展管理页（开启开发者模式），点击「加载已解压的扩展程序」" -ForegroundColor White
Write-Host "     选择目录: $(Join-Path $RepoRoot 'sync-extension')" -ForegroundColor Yellow
Write-Host "  2. 访问管理后台 http://127.0.0.1:8083/admin （管理密码保存在 admin-token.txt）" -ForegroundColor White
Write-Host "     并在扩展里填入 http://127.0.0.1:8083 和该密码，点「一键同步」即可！" -ForegroundColor White
Write-Host "  3. 若安装了 Antigravity Lab，重启 Lab 或双击 launch-lab.vbs 即可看到 4 个网页模型与侧栏监控。" -ForegroundColor White
Write-Host "==========================================================" -ForegroundColor Green
