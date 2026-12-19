<#
.SYNOPSIS
    从 gateway/ 源码编译零依赖的 Windows x64 网页网关 (gemini-web2api-go.exe)。
.PARAMETER Output
    输出可执行文件路径（默认输出到仓库根目录 gemini-web2api-go.exe）。
.PARAMETER GoBin
    可选，手动指定 go.exe 路径（默认优先检测 PATH 与 runtime\go\bin\go.exe）。
#>
param(
    [string]$Output = "",
    [string]$GoBin = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$GatewayDir = Join-Path $RepoRoot "gateway"
if (-not $Output) {
    $Output = Join-Path $RepoRoot "gemini-web2api-go.exe"
}

function Find-GoExe {
    if ($GoBin -and (Test-Path $GoBin)) { return (Resolve-Path $GoBin).Path }
    $portable = Join-Path $RepoRoot "runtime\go\bin\go.exe"
    if (Test-Path $portable) { return $portable }
    $cmd = Get-Command go -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    return $null
}

$go = Find-GoExe
if (-not $go) {
    Write-Error "未找到 Go 编译器。请安装 Go 1.24+ 或直接运行 scripts\install.ps1 下载预编译版本。"
    exit 1
}

Write-Host "[build] 使用 Go: $go" -ForegroundColor Cyan
& $go version

$env:CGO_ENABLED = "0"
$env:GOOS = "windows"
$env:GOARCH = "amd64"

Push-Location $GatewayDir
try {
    Write-Host "[build] 正在编译 $Output ..." -ForegroundColor Cyan
    & $go build -trimpath -ldflags "-s -w" -o $Output .
    if ($LASTEXITCODE -ne 0) {
        throw "go build 失败 (exit=$LASTEXITCODE)"
    }
}
finally {
    Pop-Location
}

$fi = Get-Item $Output
$hash = (Get-FileHash -Path $Output -Algorithm SHA256).Hash
Write-Host "[build] 编译完成: $($fi.FullName) ($($fi.Length) bytes)" -ForegroundColor Green
Write-Host "[build] SHA-256 : $hash" -ForegroundColor Green
