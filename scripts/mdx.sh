#!/usr/bin/env bash
set -euo pipefail

script_dir="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
skill_dir="$(CDPATH= cd -- "$script_dir/.." && pwd)"
tool_dir="${MDX_TOOL_DIR:-${FH_TOOL_DIR:-${LTX_TOOL_DIR:-$skill_dir}}}"
entry="$tool_dir/mdx_tool.py"

if [ ! -f "$entry" ]; then
    echo "找不到 MDx整理工具入口：$entry（请设置 MDX_TOOL_DIR）" >&2
    exit 2
fi

py=""
for var in MDX_PYTHON FH_PYTHON LTX_PYTHON; do
    val="${!var:-}"
    if [ -z "$val" ]; then
        continue
    fi
    if [ -x "$val" ]; then
        py="$val"
        break
    fi
    if command -v "$val" >/dev/null 2>&1; then
        py="$(command -v "$val")"
        break
    fi
done
if [ -z "$py" ]; then
    if command -v python3 >/dev/null 2>&1; then
        py="$(command -v python3)"
    elif command -v python >/dev/null 2>&1; then
        py="$(command -v python)"
    fi
fi
if [ -z "$py" ]; then
    echo "找不到可用的 Python，请设置 MDX_PYTHON 环境变量指向 python3（3.10+）" >&2
    exit 2
fi
if ! "$py" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)'; then
    echo "Python 版本过低：需要 3.10+，当前为 $("$py" --version 2>&1)" >&2
    exit 2
fi

export PYTHONUTF8=1
export PYTHONIOENCODING=utf-8
exec "$py" "$entry" "$@"