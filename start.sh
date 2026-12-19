#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

find_python() {
  if [[ -x "${SCRIPT_DIR}/runtime/python/bin/python3" ]]; then
    printf '%s\n' "${SCRIPT_DIR}/runtime/python/bin/python3"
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

PY_BIN="$(find_python)" || {
  echo "[错误] 未检测到 Python 3，请先安装 Python 3.10+。" >&2
  exit 1
}

echo "==> 正在后台启动 Antigravity x Gemini Web Stack（8083 网关 + 8084 中转 + 看门狗）..."
if "${PY_BIN}" "${SCRIPT_DIR}/tools/start-all.py" --headless --init-secrets --root "${SCRIPT_DIR}" "$@"; then
  echo "[OK] 服务启动完成。可运行 ./health.sh 检查各组件状态。"
else
  echo "[警告] 服务启动未完全就绪，请检查本机代理或查看 ${SCRIPT_DIR}/start-log.txt。" >&2
  exit 1
fi
