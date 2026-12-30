"""离线自测：CLI 测试公共辅助（隔离 HOME/环境变量、调用 cli.main、写加密测试配置）。"""
from __future__ import annotations

import contextlib
import io
import os
import sys
from pathlib import Path

from .. import cli
from .. import config as config_module
from ..config import save_config_document
from .isolation import home_default_constants


class IsolatedHome:
    """隔离 HOME 与所有 MDX_/FH_/LTX_/OPENLIST_ 环境变量，确保不触碰真实用户配置。"""

    PREFIXES = ("MDX_", "FH_", "LTX_", "OPENLIST_", "TGTODRIVE_")

    def __init__(self, home: Path):
        self.home = home
        self.saved: dict[str, str | None] = {}
        self.saved_defaults: dict[str, str] = {}
        self.saved_stdin = None

    def __enter__(self):
        for key in list(os.environ):
            if key.startswith(self.PREFIXES) or key in ("HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "XDG_DATA_HOME"):
                self.saved[key] = os.environ.get(key)
        for key in list(os.environ):
            if key.startswith(self.PREFIXES):
                os.environ.pop(key, None)
        os.environ["HOME"] = str(self.home)
        os.environ["USERPROFILE"] = str(self.home)
        os.environ["XDG_DATA_HOME"] = str(self.home / ".local" / "share")
        drive, tail = os.path.splitdrive(str(self.home))
        if os.name == "nt" and drive:
            os.environ["HOMEDRIVE"] = drive
            os.environ["HOMEPATH"] = tail or "\\"
        # config 模块的默认路径常量在导入时按真实 HOME 计算，必须一并重定向到隔离 HOME
        for name, value in home_default_constants(self.home).items():
            self.saved_defaults[name] = getattr(config_module, name)
            setattr(config_module, name, value)
        self.saved_stdin = sys.stdin
        sys.stdin = io.StringIO("")
        return self

    def __exit__(self, exc_type, exc, tb):
        sys.stdin = self.saved_stdin
        for name, value in self.saved_defaults.items():
            setattr(config_module, name, value)
        for key in list(os.environ):
            if key.startswith(self.PREFIXES) or key in ("HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "XDG_DATA_HOME"):
                os.environ.pop(key, None)
        for key, val in self.saved.items():
            if val is not None:
                os.environ[key] = val
        return False


def invoke_cli(argv: list[str]):
    """调用 cli.main，返回 (rc, stdout, stderr, system_exit_code)。"""
    out, err = io.StringIO(), io.StringIO()
    code = None
    rc = None
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(argv)
    except SystemExit as exc:
        code = exc.code
    return rc, out.getvalue(), err.getvalue(), code


def write_test_config(path: Path, base: Path, url: str, token: str, **overrides) -> None:
    data = {
        "base_url": url, "token": token,
        "source_root": "/盘/待整理", "dest_root": "/盘/已整理", "failed_root": "",
        "history_db": str(base / "history.sqlite3"), "spec_cache": str(base / "spec_cache.json"),
        "probe_specs": False, "request_interval": 0.1, "dir_settle_seconds": 0.0,
        "report_retention": 0, "ffprobe_path": "auto",
        # 显式 runs_dir 让任务总结报告的 _summaries 落在临时目录，避免污染仓库默认 runs/
        "runs_dir": str(base / "runs"),
        # 既有 CLI 端到端用例使用字节级假大小并以旧规则语义断言，这里显式关闭可选低阈值；
        # 固定 50 MiB 广告剔除与可选阈值由 threshold/verifier 专项用例覆盖。
        "threshold_bytes": 0,
    }
    data.update(overrides)
    save_config_document(path, data)