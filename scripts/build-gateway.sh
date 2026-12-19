#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
GATEWAY_DIR="${REPO_ROOT}/gateway"

BUILD_ALL=0
OUT_DIR="${REPO_ROOT}/dist"
OUTPUT=""
TARGET_OS=""
TARGET_ARCH=""
GO_BIN=""

usage() {
  cat <<'EOF'
用法: scripts/build-gateway.sh [选项]

选项:
  --all                 交叉编译全部 5 端静态二进制到 --out-dir 并生成 SHA256SUMS.txt
  --out-dir <目录>      --all 模式的输出目录（默认: ./dist）
  -o, --output <路径>   单平台编译输出路径（默认: ./gemini-web2api-go 或 .exe）
  --os <goos>           指定单平台 GOOS（默认自动探测当前系统）
  --arch <goarch>       指定单平台 GOARCH（默认自动探测当前架构）
  --go <路径>           手动指定 go 可执行文件路径
  -h, --help            显示帮助信息
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --all)
      BUILD_ALL=1
      shift
      ;;
    --out-dir)
      OUT_DIR="${2:?缺少 --out-dir 参数}"
      shift 2
      ;;
    -o|--output)
      OUTPUT="${2:?缺少 --output 参数}"
      shift 2
      ;;
    --os)
      TARGET_OS="${2:?缺少 --os 参数}"
      shift 2
      ;;
    --arch)
      TARGET_ARCH="${2:?缺少 --arch 参数}"
      shift 2
      ;;
    --go)
      GO_BIN="${2:?缺少 --go 参数}"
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

find_go() {
  if [[ -n "${GO_BIN}" ]]; then
    if [[ -x "${GO_BIN}" ]]; then
      printf '%s\n' "${GO_BIN}"
      return 0
    fi
    echo "[错误] 指定的 Go 路径不可执行: ${GO_BIN}" >&2
    return 1
  fi
  if [[ -x "${REPO_ROOT}/runtime/go/bin/go" ]]; then
    printf '%s\n' "${REPO_ROOT}/runtime/go/bin/go"
    return 0
  fi
  if command -v go >/dev/null 2>&1; then
    command -v go
    return 0
  fi
  return 1
}

detect_os() {
  if [[ -n "${TARGET_OS}" ]]; then
    printf '%s\n' "${TARGET_OS}"
    return 0
  fi
  case "$(uname -s)" in
    Linux) printf 'linux\n' ;;
    Darwin) printf 'darwin\n' ;;
    MINGW*|MSYS*|CYGWIN*) printf 'windows\n' ;;
    *)
      echo "[错误] 不支持的操作系统: $(uname -s)" >&2
      return 1
      ;;
  esac
}

detect_arch() {
  if [[ -n "${TARGET_ARCH}" ]]; then
    printf '%s\n' "${TARGET_ARCH}"
    return 0
  fi
  case "$(uname -m)" in
    x86_64|amd64) printf 'amd64\n' ;;
    aarch64|arm64) printf 'arm64\n' ;;
    *)
      echo "[错误] 不支持的 CPU 架构: $(uname -m)" >&2
      return 1
      ;;
  esac
}

compute_sha256() {
  local file_path="$1"
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "${file_path}" | awk '{print $1}'
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "${file_path}" | awk '{print $1}'
  elif command -v python3 >/dev/null 2>&1; then
    python3 -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "${file_path}"
  elif command -v python >/dev/null 2>&1; then
    python -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "${file_path}"
  else
    echo "[错误] 未找到 sha256sum / shasum / python3，无法计算 SHA-256" >&2
    return 1
  fi
}

if [[ ! -d "${GATEWAY_DIR}" ]]; then
  echo "[错误] 未找到 gateway 源码目录: ${GATEWAY_DIR}" >&2
  exit 1
fi

GO_CMD="$(find_go)" || {
  echo "[错误] 未找到 Go 编译器。请先安装 Go 1.26+ 或去掉 --from-source 改用预编译包。" >&2
  exit 1
}

echo "[build] 使用 Go: ${GO_CMD} ($(${GO_CMD} version))"

build_one() {
  local goos="$1"
  local goarch="$2"
  local out_path="$3"
  local out_parent
  out_parent="$(dirname "${out_path}")"
  mkdir -p "${out_parent}"

  echo "[build] 正在静态编译 ${goos}/${goarch} -> ${out_path}"
  (
    cd "${GATEWAY_DIR}"
    CGO_ENABLED=0 GOOS="${goos}" GOARCH="${goarch}" \
      "${GO_CMD}" build -trimpath -ldflags="-s -w" -o "${out_path}" .
  )
  if [[ "${goos}" != "windows" ]]; then
    chmod +x "${out_path}"
  fi
}

if [[ "${BUILD_ALL}" -eq 1 ]]; then
  mkdir -p "${OUT_DIR}"
  SUMS_FILE="${OUT_DIR}/SHA256SUMS.txt"
  : > "${SUMS_FILE}"

  TARGETS=(
    "windows amd64 gemini-web2api-go-windows-amd64.exe"
    "linux amd64 gemini-web2api-go-linux-amd64"
    "linux arm64 gemini-web2api-go-linux-arm64"
    "darwin amd64 gemini-web2api-go-darwin-amd64"
    "darwin arm64 gemini-web2api-go-darwin-arm64"
  )

  for entry in "${TARGETS[@]}"; do
    read -r goos goarch asset_name <<< "${entry}"
    out_file="${OUT_DIR}/${asset_name}"
    build_one "${goos}" "${goarch}" "${out_file}"
    hash_val="$(compute_sha256 "${out_file}")"
    printf '%s  %s\n' "${hash_val}" "${asset_name}" >> "${SUMS_FILE}"
    echo "[build] 完成 ${asset_name} (SHA-256: ${hash_val})"
  done

  echo "[build] 全部 5 端产物已输出至 ${OUT_DIR}，校验清单: ${SUMS_FILE}"
else
  GOOS_VAL="$(detect_os)"
  GOARCH_VAL="$(detect_arch)"
  if [[ -z "${OUTPUT}" ]]; then
    if [[ "${GOOS_VAL}" == "windows" ]]; then
      OUTPUT="${REPO_ROOT}/gemini-web2api-go.exe"
    else
      OUTPUT="${REPO_ROOT}/gemini-web2api-go"
    fi
  fi
  build_one "${GOOS_VAL}" "${GOARCH_VAL}" "${OUTPUT}"
  HASH_VAL="$(compute_sha256 "${OUTPUT}")"
  echo "[build] 编译完成: ${OUTPUT}"
  echo "[build] SHA-256 : ${HASH_VAL}"
fi
