#!/usr/bin/env python3
"""MDx整理工具入口：python mdx_tool.py <plan|apply|status|audit|prune-small|find|purge|parse|selftest>"""
from __future__ import annotations

import sys
from typing import Any, cast

from mdx_ops.cli import main

stdout = cast(Any, sys.stdout)
stderr = cast(Any, sys.stderr)
try:
    stdout.reconfigure(encoding="utf-8")
    stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

if __name__ == "__main__":
    raise SystemExit(main())