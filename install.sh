#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="${SCRIPT_DIR}"

VERSION="v3.2.0"
REPO="ningmengningmeng233-sys/antigravity-gemini-web-stack"
FROM_SOURCE=0
FORCE_DOWNLOAD=0
NO_LAB=0
SKIP_START=0
PROXY_URL=""

usage() {
  cat <<'EOF'
Antigravity x Gemini Web Stack (v3.2.0) macOS / Linux 一键安装向导

用法: ./install.sh [选项]

选项:
  --version <tag>       指定下载的 GitHub Release 版本（默认: v3.2.0）
  --repo <owner/repo>   指定 GitHub 仓库（默认: ningmengningmeng233-sys/antigravity-gemini-web-stack）
  --from-source         从 gateway/ 本地源码编译网关（即使本地已存在二进制也会强制重编）
  --force               强制重新下载并覆盖本地已存在的 gemini-web2api-go 二进制
  --no-lab              跳过 Antigravity Lab 自动配置（纯无头/服务器模式）
  --skip-start          仅准备文件与二进制，不立即启动后台服务
  --proxy <url>         指定下载 Release 时使用的 HTTP/SOCKS 代理（默认自动探测本机端口）
  -h, --help            显示帮助信息
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --version)
      VERSION="${2:?缺少 --version 参数}"
      shift 2
      ;;
    --repo)
      REPO="${2:?缺少 --repo 参数}"
      shift 2
      ;;
    --from-source)
      FROM_SOURCE=1
      shift
      ;;
    --force)
      FORCE_DOWNLOAD=1
      shift
      ;;
    --no-lab|--skip-lab)
      NO_LAB=1
      shift
      ;;
    --skip-start)
      SKIP_START=1
      shift
      ;;
    --proxy)
      PROXY_URL="${2:?缺少 --proxy 参数}"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "[错误] 未知参数: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

step() {
  printf '\n==> %s\n' "$1"
}

find_python() {
  local bundled="${REPO_ROOT}/runtime/python/bin/python3"
  if [[ -x "${bundled}" ]]; then
    printf '%s\n' "${bundled}"
    return 0
  fi
  for cmd in python3 python; do
    if command -v "${cmd}" >/dev/null 2>&1; then
      command -v "${cmd}"
      return 0
    fi
  done
  return 1
}

compute_sha256() {
  local file_path="$1"
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "${file_path}" | awk '{print $1}'
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "${file_path}" | awk '{print $1}'
  else
    "${PY_BIN}" -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "${file_path}"
  fi
}

detect_proxy() {
  if [[ -n "${PROXY_URL}" ]]; then
    printf '%s\n' "${PROXY_URL}"
    return 0
  fi
  for env_key in HTTPS_PROXY https_proxy HTTP_PROXY http_proxy ALL_PROXY all_proxy; do
    local val="${!env_key:-}"
    if [[ -n "${val}" ]]; then
      printf '%s\n' "${val}"
      return 0
    fi
  done
  "${PY_BIN}" - <<'PY'
import socket
for port in (7897, 7890, 10809, 10808):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.25):
            print(f"http://127.0.0.1:{port}")
            raise SystemExit(0)
    except OSError:
        pass
PY
}

download_file() {
  local url="$1"
  local out_file="$2"
  local proxy_val="$3"
  if command -v curl >/dev/null 2>&1; then
    if [[ -n "${proxy_val}" ]]; then
      curl -fsSL --connect-timeout 15 --max-time 180 --proxy "${proxy_val}" -o "${out_file}" "${url}"
    else
      curl -fsSL --connect-timeout 15 --max-time 180 -o "${out_file}" "${url}"
    fi
  elif command -v wget >/dev/null 2>&1; then
    if [[ -n "${proxy_val}" ]]; then
      https_proxy="${proxy_val}" http_proxy="${proxy_val}" wget -q --timeout=180 -O "${out_file}" "${url}"
    else
      wget -q --timeout=180 -O "${out_file}" "${url}"
    fi
  else
    echo "[错误] 未找到 curl 或 wget，无法下载预编译包。" >&2
    return 1
  fi
}

echo "=========================================================="
echo "  Antigravity x Gemini Web Stack (${VERSION}) 一键安装向导"
echo "  安装目录: ${REPO_ROOT}"
echo "=========================================================="

# 1. Check Python 3.10+ & optional Node.js
step "1/6 检查运行环境 (Python 3.10+ / Node.js 20+)"
PY_BIN="$(find_python)" || {
  echo "[错误] 未检测到 Python 3。请先安装 Python 3.10+ 后重试。" >&2
  exit 1
}
PY_VER="$("${PY_BIN}" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"); raise SystemExit(0 if sys.version_info >= (3, 10) else 1)')" || {
  echo "[错误] 检测到 Python 版本低于 3.10，请升级到 Python 3.10 或更高版本。" >&2
  exit 1
}
echo "  [OK] Python ${PY_VER} (${PY_BIN})"

if command -v node >/dev/null 2>&1; then
  echo "  [OK] Node.js $(node -v) (支持 Antigravity 侧栏「网页额度监控」插件)"
else
  echo "  [提示] 未检测到 Node.js：核心 8083/8084 网关完全不受影响；如需使用侧栏额度监控插件，请安装 Node.js 22+。"
fi

# 2. Detect platform & prepare gateway binary
step "2/6 准备网页版核心网关 (gemini-web2api-go)"
UNAME_S="$(uname -s)"
UNAME_M="$(uname -m)"
case "${UNAME_S}" in
  Linux) OS_NAME="linux" ;;
  Darwin) OS_NAME="darwin" ;;
  *)
    echo "[错误] install.sh 仅适用于 macOS / Linux（当前: ${UNAME_S}）；Windows 请运行 install.cmd。" >&2
    exit 1
    ;;
esac
case "${UNAME_M}" in
  x86_64|amd64) ARCH_NAME="amd64" ;;
  aarch64|arm64) ARCH_NAME="arm64" ;;
  *)
    echo "[错误] 不支持的 CPU 架构: ${UNAME_M}（支持 amd64 / arm64）。" >&2
    exit 1
    ;;
esac

ASSET_NAME="gemini-web2api-go-${OS_NAME}-${ARCH_NAME}"
GATEWAY_BIN="${REPO_ROOT}/gemini-web2api-go"

if [[ "${FROM_SOURCE}" -eq 1 ]]; then
  bash "${REPO_ROOT}/scripts/build-gateway.sh" --os "${OS_NAME}" --arch "${ARCH_NAME}" --output "${GATEWAY_BIN}"
elif [[ -f "${GATEWAY_BIN}" && "${FORCE_DOWNLOAD}" -eq 0 ]]; then
  chmod +x "${GATEWAY_BIN}"
  CUR_HASH="$(compute_sha256 "${GATEWAY_BIN}")"
  echo "  [OK] 已存在本地网关二进制，跳过下载 (SHA-256: ${CUR_HASH}；如需重下或重编请加 --force 或 --from-source)"
else
  DETECTED_PROXY="$(detect_proxy || true)"
  if [[ -n "${DETECTED_PROXY}" ]]; then
    echo "  [网络] 使用代理: ${DETECTED_PROXY}"
  else
    echo "  [网络] 未检测到常见本机代理端口，尝试直连 GitHub Release..."
  fi

  BASE_URL="https://github.com/${REPO}/releases/download/${VERSION}"
  TMP_BIN="${GATEWAY_BIN}.download.$$"
  TMP_SUMS="${REPO_ROOT}/SHA256SUMS.download.$$"
  cleanup_tmp() {
    rm -f "${TMP_BIN}" "${TMP_SUMS}"
  }
  trap cleanup_tmp EXIT

  if download_file "${BASE_URL}/${ASSET_NAME}" "${TMP_BIN}" "${DETECTED_PROXY}" \
     && download_file "${BASE_URL}/SHA256SUMS.txt" "${TMP_SUMS}" "${DETECTED_PROXY}"; then
    EXPECTED_HASH="$(awk -v name="${ASSET_NAME}" '$2 == name || $2 == ("*" name) {print tolower($1); exit}' "${TMP_SUMS}")"
    if [[ -z "${EXPECTED_HASH}" ]]; then
      echo "[错误] SHA256SUMS.txt 中未找到 ${ASSET_NAME} 的校验值。" >&2
      exit 1
    fi
    ACTUAL_HASH="$(compute_sha256 "${TMP_BIN}" | tr '[:upper:]' '[:lower:]')"
    if [[ "${ACTUAL_HASH}" != "${EXPECTED_HASH}" ]]; then
      echo "[错误] SHA-256 校验失败！预期=${EXPECTED_HASH} 实际=${ACTUAL_HASH}" >&2
      exit 1
    fi
    chmod +x "${TMP_BIN}"
    mv -f "${TMP_BIN}" "${GATEWAY_BIN}"
    rm -f "${TMP_SUMS}"
    echo "  [OK] 预编译网关 (${ASSET_NAME}) 下载并校验通过 (SHA-256: ${ACTUAL_HASH})"
  else
    cleanup_tmp
    echo "  [警告] 从 GitHub Release 下载预编译网关失败。" >&2
    if command -v go >/dev/null 2>&1; then
      echo "  检测到本机已安装 Go，自动切换为从 gateway/ 本地编译..."
      bash "${REPO_ROOT}/scripts/build-gateway.sh" --os "${OS_NAME}" --arch "${ARCH_NAME}" --output "${GATEWAY_BIN}"
    else
      echo "[错误] 请检查网络/代理（可用 --proxy http://127.0.0.1:7897），或安装 Go 1.26+ 后加 --from-source 编译。" >&2
      exit 1
    fi
  fi
  trap - EXIT
fi

# 3. Initialize config files & random local secrets
step "3/6 初始化本机配置与随机密钥（零冲突、不覆盖已有配置）"
"${PY_BIN}" "${REPO_ROOT}/tools/bootstrap-stack.py" init-files --root "${REPO_ROOT}"

if [[ "${SKIP_START}" -eq 1 ]]; then
  printf '\n已指定 --skip-start，跳过启动服务。后续可运行 ./start.sh 启动。\n'
  exit 0
fi

# 4. Start backend stack (8083 + 8084 + watchdog)
step "4/6 启动后台核心栈 (8083 网关 + 8084 中转 + 单实例保活看门狗)"
if ! "${PY_BIN}" "${REPO_ROOT}/tools/stack-ctl.py" ensure-ready --init-secrets --root "${REPO_ROOT}"; then
  echo "  [警告] 后台服务启动返回非零退出码，请检查本机代理或 start-log.txt。" >&2
fi

# 5. Sync API key, gateway tuning, and optional multi-proxy pool
step "5/6 对齐本机 API 密钥、防降级参数与代理池"
if ! "${PY_BIN}" "${REPO_ROOT}/tools/bootstrap-stack.py" sync-gateway --root "${REPO_ROOT}" --apply-gateway-tuning; then
  echo "  [警告] 网关参数对齐失败（可能 8083 尚未就绪），待 8083 启动后可重跑 ./install.sh。" >&2
fi

# 6. Optional Antigravity Lab registration
if [[ "${NO_LAB}" -eq 0 ]]; then
  step "6/6 自动对接 Antigravity Lab（模型 + 画图/搜索 MCP + 侧栏额度监控插件）"
  "${PY_BIN}" "${REPO_ROOT}/tools/bootstrap-stack.py" configure-lab --root "${REPO_ROOT}"
else
  step "6/6 已跳过 Antigravity Lab 自动配置 (--no-lab)"
fi

printf '\n================ 运行状态体检 ================\n'
"${PY_BIN}" "${REPO_ROOT}/tools/health-check.py" --headless --root "${REPO_ROOT}" || true

printf '\n==========================================================\n'
printf '  安装完成！接下来只需 2 步导入你的 Google 账号即可开用：\n'
printf '  1. 在 Chrome/Edge 打开扩展管理页（开启开发者模式），加载目录：\n'
printf '     %s/sync-extension\n' "${REPO_ROOT}"
printf '  2. 访问管理后台 http://127.0.0.1:8083/admin （密码保存在 admin-token.txt）\n'
printf '     并在扩展里填入 http://127.0.0.1:8083 与该密码，点击「一键同步」即可！\n'
printf '  3. 日常运维命令：./start.sh（启动） / ./stop.sh（停机） / ./health.sh（体检）\n'
printf '==========================================================\n'
