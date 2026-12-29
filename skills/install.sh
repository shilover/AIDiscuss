#!/usr/bin/env bash
# install.sh  在 macOS / Linux 上安装 AIDiscuss。可以重复运行，换目录后重跑一次即可。
#   bash skills/install.sh [--skip-setup | --uninstall]
set -euo pipefail

HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd -- "$HERE/.." && pwd)"
SOURCE="$HERE/aidiscuss"
LINKS=("$HOME/.agents/skills/aidiscuss" "$HOME/.claude/skills/aidiscuss")

# 只删链接，不碰真实目录
remove_link() {
  if [ -L "$1" ]; then rm -- "$1"
  elif [ -e "$1" ]; then echo "$1 是真实目录而不是链接，请先自行移走或备份。" >&2; exit 1; fi
}

if [ "${1:-}" = "--uninstall" ]; then
  for link in "${LINKS[@]}"; do remove_link "$link"; done
  exit 0
fi

PY="$ROOT/.venv/bin/python"
if [ ! -x "$PY" ]; then
  base=""
  for candidate in python3 python; do
    if command -v "$candidate" >/dev/null 2>&1 &&
       "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
      base="$candidate"; break
    fi
  done
  if [ -z "$base" ]; then echo "需要 Python 3.11 或更新版本" >&2; exit 1; fi
  echo "创建 .venv ..."
  if ! "$base" -m venv "$ROOT/.venv"; then
    rm -rf -- "$ROOT/.venv"  # 只建了一半的环境留着，下次会误以为已经装好
    echo "创建 .venv 失败。Debian / Ubuntu 请先运行: sudo apt install python3-venv" >&2
    exit 1
  fi
fi
if ! "$PY" -c 'import cryptography, httpx, PIL, pydantic, rich, typer' 2>/dev/null; then
  echo "安装依赖 ..."
  "$PY" -m pip install -q -r "$ROOT/requirements.txt"
fi

chmod +x "$SOURCE/scripts/aidiscuss.sh"
printf 'project=%s\npython=%s\n' "$ROOT" "$PY" > "$SOURCE/runtime.conf"
for link in "${LINKS[@]}"; do
  mkdir -p "$(dirname -- "$link")"
  remove_link "$link"
  ln -s "$SOURCE" "$link"
  echo "linked $link"
done

if [ "${1:-}" != "--skip-setup" ]; then
  PYTHONPATH="$ROOT" "$PY" -P -m app.cli setup ||
    echo "模型检测没有完成，处理好账号后运行: $SOURCE/scripts/aidiscuss.sh setup"
fi
echo "安装完成。在 Claude Code / dsh 里说「用 aidiscuss 讨论这个改动」即可触发。"
