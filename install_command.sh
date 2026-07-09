#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_SCRIPT="$SCRIPT_DIR/tweet2md.py"
PYTHON_BIN="${VIRTUAL_ENV:-$SCRIPT_DIR/.venv}/bin/python"
BIN_DIR="$HOME/.local/bin"
COMMAND_PATH="$BIN_DIR/tweet2md"

if [[ ! -f "$PROJECT_SCRIPT" ]]; then
  echo "[error] 找不到脚本: $PROJECT_SCRIPT" >&2
  exit 1
fi

if [[ ! -x "$PYTHON_BIN" ]]; then
  PYTHON_BIN="$(command -v python3 || true)"
fi

if [[ -z "$PYTHON_BIN" || ! -x "$PYTHON_BIN" ]]; then
  echo "[error] 找不到 Python。请先创建虚拟环境或安装 python3。" >&2
  exit 1
fi

mkdir -p "$BIN_DIR"
cat > "$COMMAND_PATH" <<EOF
#!/bin/zsh
exec "$PYTHON_BIN" "$PROJECT_SCRIPT" "\$@"
EOF
chmod +x "$COMMAND_PATH"

echo "[ok] 已安装命令: $COMMAND_PATH"
if [[ ":$PATH:" != *":$BIN_DIR:"* ]]; then
  echo "[info] ~/.local/bin 当前不在 PATH，正在写入 ~/.zshrc"
  echo 'export PATH="$HOME/.local/bin:$PATH"' >> "$HOME/.zshrc"
  echo "[info] 请执行: source ~/.zshrc"
fi

echo '以后直接执行: tweet2md "https://x.com/user/status/123"'
