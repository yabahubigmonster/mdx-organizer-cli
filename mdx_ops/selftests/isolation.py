"""自测环境隔离：临时 HOME、清空配置相关环境变量、重定向导入时计算的默认路径常量。"""
from __future__ import annotations

import contextlib
import os
import tempfile
from pathlib import Path

HOME_ENV_KEYS = ("HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH")
ENV_PREFIXES = ("MDX_", "FH_", "LTX_", "OPENLIST_", "TGTODRIVE_")
DEFAULT_PATH_CONSTANTS = (
    "DEFAULT_HISTORY_DB", "DEFAULT_SPEC_CACHE",
    "DEFAULT_LOCAL_HISTORY_DB", "DEFAULT_LOCAL_SPEC_CACHE",
    "DEFAULT_LOCAL_RUNS_DIR",
)


def home_default_constants(home: Path) -> dict[str, str]:
    """返回隔离 HOME 下 config 模块应使用的默认路径常量。"""
    base = Path(home) / ".config" / "mdx-tool"
    return {
        "DEFAULT_HISTORY_DB": str(base / "mdx_history.sqlite3"),
        "DEFAULT_SPEC_CACHE": str(base / "spec_cache.json"),
        "DEFAULT_LOCAL_HISTORY_DB": str(base / "mdx_history_local.sqlite3"),
        "DEFAULT_LOCAL_SPEC_CACHE": str(base / "spec_cache_local.json"),
        "DEFAULT_LOCAL_RUNS_DIR": str(Path(home) / "runs-local"),
    }


@contextlib.contextmanager
def isolated_home_env(home: Path):
    """临时 HOME/USERPROFILE（Windows 含 HOMEDRIVE/HOMEPATH）并重定向 XDG_DATA_HOME、清空配置相关环境变量。"""
    managed = list(HOME_ENV_KEYS) + ["XDG_DATA_HOME"]
    for key in os.environ:
        if key.startswith(ENV_PREFIXES) and key not in managed:
            managed.append(key)
    saved = {key: os.environ.get(key) for key in managed}
    try:
        for key in list(os.environ):
            if key.startswith(ENV_PREFIXES):
                os.environ.pop(key, None)
        os.environ["HOME"] = str(home)
        os.environ["USERPROFILE"] = str(home)
        os.environ["XDG_DATA_HOME"] = str(Path(home) / ".local" / "share")
        drive, tail = os.path.splitdrive(str(home))
        if os.name == "nt" and drive:
            os.environ["HOMEDRIVE"] = drive
            os.environ["HOMEPATH"] = tail or "\\"
        yield home
    finally:
        for key in list(os.environ):
            if key.startswith(ENV_PREFIXES):
                os.environ.pop(key, None)
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


@contextlib.contextmanager
def isolated_config_defaults(home: Path):
    """把 config 模块在导入时由真实 HOME 计算的默认路径常量临时重定向到隔离 HOME，结束后还原。"""
    from .. import config as config_module

    constants = home_default_constants(home)
    saved = {name: getattr(config_module, name) for name in constants}
    try:
        for name, value in constants.items():
            setattr(config_module, name, value)
        yield home
    finally:
        for name, value in saved.items():
            setattr(config_module, name, value)


@contextlib.contextmanager
def isolated_home_scope(home: Path):
    """组合隔离：环境变量 + config 默认路径常量。调用方负责 home 目录的生命周期。"""
    with isolated_home_env(home), isolated_config_defaults(home):
        yield home


@contextlib.contextmanager
def isolated_selftest_env():
    """自测入口隔离：创建临时 HOME，退出（含异常）时完整还原并删除临时目录。

    同时设置 ``MDX_SELFTEST_ACTIVE=1``：自测内部经 ``cli.main`` 触发的命令不再把任务总结
    摘要回落到工具默认 ``runs/`` 目录，避免污染真实运行目录。
    """
    with tempfile.TemporaryDirectory(prefix="mdx_selftest_home_") as td:
        home = Path(td)
        with isolated_home_scope(home):
            os.environ["MDX_SELFTEST_ACTIVE"] = "1"
            try:
                yield home
            finally:
                os.environ.pop("MDX_SELFTEST_ACTIVE", None)