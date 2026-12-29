#!/usr/bin/env bash
# aidiscuss.sh  AIDiscuss skill 包装器（Git Bash / WSL / Linux / macOS）
# 会自动定位项目根与 .venv 里的 Python。start 在 Windows 上转交 PowerShell 版，其他系统用 nohup。
set -euo pipefail
export NO_COLOR=1

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

to_host_path() {
  if command -v cygpath >/dev/null 2>&1; then cygpath -u "$1"
  elif command -v wslpath >/dev/null 2>&1; then wslpath -u "$1"
  else printf '%s\n' "$1"; fi
}

read_conf() {
  local key="$1" file="$SCRIPT_DIR/../runtime.conf"
  [ -f "$file" ] || return 0
  sed -n "s/^[[:space:]]*${key}[[:space:]]*=//p" "$file" | head -n1 | sed 's/[[:space:]]*$//'
}

ROOT=""
if [ -n "${AIDISCUSS_HOME:-}" ] && [ -f "$AIDISCUSS_HOME/app/cli.py" ]; then
  ROOT="$AIDISCUSS_HOME"
fi
if [ -z "$ROOT" ]; then
  cand="$(read_conf project)"
  if [ -n "$cand" ] && [ -f "$(to_host_path "$cand")/app/cli.py" ]; then
    ROOT="$(to_host_path "$cand")"
  fi
fi
if [ -z "$ROOT" ] && [ -f "$SCRIPT_DIR/../../../app/cli.py" ]; then
  ROOT="$(cd -- "$SCRIPT_DIR/../../.." && pwd)"
fi
if [ -z "$ROOT" ]; then
  echo "aidiscuss: 找不到 AIDiscuss 项目根，请设置 AIDISCUSS_HOME。" >&2
  exit 1
fi

# macOS / Linux 也可能装了 PowerShell，所以看系统，不看有没有这个命令
case "$(uname -s)" in MINGW*|MSYS*|CYGWIN*) on_windows=1 ;; *) on_windows="" ;; esac
if [ "${1:-}" = "start" ] && [ -n "$on_windows" ] && command -v powershell >/dev/null 2>&1; then
  PS1="$(to_host_path "$SCRIPT_DIR/aidiscuss.ps1")"
  if command -v pwsh >/dev/null 2>&1; then
    exec pwsh -NoProfile -ExecutionPolicy Bypass -File "$(cygpath -w "$PS1" 2>/dev/null || echo "$PS1")" "$@"
  else
    exec powershell -NoProfile -ExecutionPolicy Bypass -File "$(cygpath -w "$PS1" 2>/dev/null || echo "$PS1")" "$@"
  fi
fi

PY="$(read_conf python)"
if [ -n "$PY" ]; then PY="$(to_host_path "$PY")"; fi
if [ -z "$PY" ] || [ ! -x "$PY" ]; then
  if [ -x "$ROOT/.venv/Scripts/python.exe" ]; then PY="$ROOT/.venv/Scripts/python.exe"
  elif [ -x "$ROOT/.venv/bin/python" ]; then PY="$ROOT/.venv/bin/python"
  else PY="$(command -v python3 || command -v python)"; fi
fi

# -P：不把当前目录放进模块搜索路径，否则目标项目里的 app 目录会顶掉本程序。
# Windows 版 Python 需要 Windows 形式的路径
if command -v cygpath >/dev/null 2>&1; then PYTHONPATH="$(cygpath -w "$ROOT")"; else PYTHONPATH="$ROOT"; fi
export PYTHONPATH

if [ "${1:-}" = "start" ]; then
  shift
  words=()
  while [ $# -gt 0 ]; do
    case "$1" in -*) break ;; esac
    words+=("$1"); shift
  done
  if [ ${#words[@]} -eq 0 ]; then words=(discuss); fi
  job="${words[*]}"
  case "$job" in
    discuss|run) dir_option=--out ;;
    execute|"assets make") dir_option=--session ;;
    *) echo "aidiscuss start: 不能后台运行 $job，只支持 discuss、run、execute、assets make。" >&2; exit 1 ;;
  esac
  out=""; previous=""
  for arg in "$@"; do
    [ "$previous" = "$dir_option" ] && out="$arg"
    case "$arg" in "$dir_option="*) out="${arg#*=}" ;; esac
    previous="$arg"
  done
  if [ -z "$out" ]; then
    echo "aidiscuss start $job: 必须用 $dir_option <目录>" >&2
    exit 1
  fi
  mkdir -p "$out"
  nohup "$PY" -P -m app.cli "${words[@]}" "$@" >"$out/run.out.log" 2>"$out/run.err.log" </dev/null &
  echo "AIDISCUSS_STARTED pid=$!"
  echo "AIDISCUSS_OUT $out"
  exit 0
fi

exec "$PY" -P -m app.cli "$@"
