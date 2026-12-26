"""离线自测入口：实际测试套件拆分在 mdx_ops.selftests 包内。"""
from __future__ import annotations

from .selftests import run_selftest

__all__ = ["run_selftest"]
