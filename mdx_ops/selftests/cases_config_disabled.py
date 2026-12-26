"""离线自测：history_db / spec_cache 显式停用语义、旧配置空串兼容与隔离 HOME 回归。"""
from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
from argparse import Namespace
from pathlib import Path

from .. import cli
from .. import config as config_module
from ..config import Config, save_config_document
from . import isolation
from .support import _MockClient

_ENV_KEYS = (
    "MDX_HISTORY_DB", "FH_HISTORY_DB", "MDX_SPEC_CACHE", "FH_SPEC_CACHE",
)


def _write_and_load(base: Path, name: str, doc: dict) -> Config:
    path = base / name
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    return Config.load(str(path), use_env=False)


def _run_mock_organize(cfg_path, mock_cfg, files):
    mock = _MockClient(mock_cfg, files)
    orig_client = cli.OpenListClient
    cli.OpenListClient = lambda _cfg: mock
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            rc = cli.cmd_organize(Namespace(
                config=str(cfg_path), profile=None, privacy=False,
                no_probe=False, workers=1,
            ))
    finally:
        cli.OpenListClient = orig_client
    return rc, out.getvalue()


def _run_config_disabled_paths_test(check):
    with tempfile.TemporaryDirectory() as td:
        base = Path(td).resolve()
        home = base / "home"
        home.mkdir()
        with isolation.isolated_home_scope(home):
            expected_db = str(home / ".config" / "mdx-tool" / "mdx_history.sqlite3")
            expected_spec = str(home / ".config" / "mdx-tool" / "spec_cache.json")
            check(config_module.DEFAULT_HISTORY_DB == expected_db
                  and config_module.DEFAULT_SPEC_CACHE == expected_spec,
                  "隔离 HOME 应重定向 DEFAULT_HISTORY_DB/DEFAULT_SPEC_CACHE")

            # 1. Config(off) -> to_public_dict -> save_config_document -> Config.load 往返保持停用
            cfg_off = Config(source_root="/盘/源", dest_root="/盘/目标",
                             history_db="off", spec_cache="off")
            pub = cfg_off.to_public_dict()
            check(pub["history_db"] == "off" and pub["spec_cache"] == "off",
                  f"停用态 to_public_dict 应输出 off: {pub.get('history_db')!r}/{pub.get('spec_cache')!r}")
            roundtrip = base / "roundtrip.json"
            save_config_document(roundtrip, dict(pub, base_url="http://127.0.0.1:5244", token="t"))
            cfg_rt = Config.load(str(roundtrip), use_env=False)
            check(cfg_rt.history_db == "" and cfg_rt.spec_cache == "",
                  f"停用态保存-加载往返后应保持停用: {cfg_rt.history_db!r}/{cfg_rt.spec_cache!r}")
            check(cfg_rt.history_db != expected_db and cfg_rt.spec_cache != expected_spec,
                  "停用态往返后不得回退默认历史库/规格缓存路径")

            # 旧版把停用写成 "" 的配置，按有意为之的兼容语义继续视为显式停用
            cfg_legacy = _write_and_load(base, "legacy_empty.json", {
                "base_url": "http://127.0.0.1:5244", "token": "t",
                "source_root": "/盘/源", "dest_root": "/盘/目标",
                "history_db": "", "spec_cache": "",
            })
            check(cfg_legacy.history_db == "" and cfg_legacy.spec_cache == "",
                  f"历史遗留空串配置应视为显式停用: {cfg_legacy.history_db!r}/{cfg_legacy.spec_cache!r}")

            # 2. 各种显式停用写法；键缺失/None 用默认路径；空环境变量仍按未设置
            for label, fields in (
                ("off", {"history_db": "off", "spec_cache": "off"}),
                ("none", {"history_db": " none ", "spec_cache": "NONE"}),
                ("false", {"history_db": False, "spec_cache": "False"}),
                ("zero", {"history_db": 0, "spec_cache": "0"}),
            ):
                c = _write_and_load(base, f"off_{label}.json", {
                    "source_root": "/盘/源", "dest_root": "/盘/目标", **fields,
                })
                check(c.history_db == "" and c.spec_cache == "",
                      f"{label} 取值应显式停用: {c.history_db!r}/{c.spec_cache!r}")

            c_missing = _write_and_load(base, "missing.json",
                                        {"source_root": "/盘/源", "dest_root": "/盘/目标"})
            check(c_missing.history_db == expected_db and c_missing.spec_cache == expected_spec,
                  f"键缺失应使用默认路径: {c_missing.history_db!r}/{c_missing.spec_cache!r}")
            c_null = _write_and_load(base, "null.json", {
                "source_root": "/盘/源", "dest_root": "/盘/目标",
                "history_db": None, "spec_cache": None,
            })
            check(c_null.history_db == expected_db and c_null.spec_cache == expected_spec,
                  f"null 应按缺省使用默认路径: {c_null.history_db!r}/{c_null.spec_cache!r}")

            saved_env = {k: os.environ.get(k) for k in _ENV_KEYS}
            try:
                for k in _ENV_KEYS:
                    os.environ[k] = ""
                c_env_empty_default = Config.load(str(base / "missing.json"))
                check(c_env_empty_default.history_db == expected_db
                      and c_env_empty_default.spec_cache == expected_spec,
                      f"环境变量空串应按未设置处理（回退配置默认）: "
                      f"{c_env_empty_default.history_db!r}/{c_env_empty_default.spec_cache!r}")
                c_env_empty_off = Config.load(str(base / "off_off.json"))
                check(c_env_empty_off.history_db == "" and c_env_empty_off.spec_cache == "",
                      "环境变量空串不应覆盖配置里的显式停用")
                os.environ["MDX_HISTORY_DB"] = "off"
                os.environ["MDX_SPEC_CACHE"] = "off"
                c_env_off = Config.load(str(base / "missing.json"))
                check(c_env_off.history_db == "" and c_env_off.spec_cache == "",
                      f"环境变量显式 off 应停用: {c_env_off.history_db!r}/{c_env_off.spec_cache!r}")
            finally:
                for k, v in saved_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

            # 3. 修复前故障路径回归：Config(off) -> 保存 -> organize(mock)，隔离 HOME 不得生成默认历史库
            runs_dir = base / "runs"
            org_cfg = Config(
                source_root="/media/待整理", dest_root="/media/已整理", failed_root="",
                exclude_names=[], threshold_bytes=0, request_interval=0.05, workers=1,
                dir_settle_seconds=0.0, history_db="off", spec_cache="off",
                probe_specs=False, runs_dir=str(runs_dir), report_retention=0,
            )
            org_data = org_cfg.to_public_dict()
            org_data.update({"base_url": "http://x", "token": "t", "runs_dir": str(runs_dir)})
            cfg_path = base / "organize_off.json"
            save_config_document(cfg_path, org_data)
            rc, text = _run_mock_organize(str(cfg_path), org_cfg, {"/media/待整理/ABP-146.mp4": 100})
            check(rc == 0 and "整理完成" in text,
                  f"隔离 HOME 下 organize 应成功: rc={rc} out={text[:300]}")
            default_db = Path(expected_db)
            default_spec = Path(expected_spec)
            check(not default_db.exists() and not default_spec.exists(),
                  "显式停用时 organize 不得在隔离 HOME 创建默认历史库/规格缓存")

            # 旧版遗留的 "" 停用配置走同一 organize 流程也不得回退默认历史库
            legacy_runs = base / "runs_legacy"
            legacy_cfg = Config(
                source_root="/media/待整理2", dest_root="/media/已整理2", failed_root="",
                exclude_names=[], threshold_bytes=0, request_interval=0.05, workers=1,
                dir_settle_seconds=0.0, history_db="off", spec_cache="off",
                probe_specs=False, runs_dir=str(legacy_runs), report_retention=0,
            )
            legacy_data = legacy_cfg.to_public_dict()
            legacy_data.update({
                "base_url": "http://x", "token": "t", "runs_dir": str(legacy_runs),
                "history_db": "", "spec_cache": "",
            })
            legacy_path = base / "organize_legacy.json"
            save_config_document(legacy_path, legacy_data)
            rc, text = _run_mock_organize(str(legacy_path), legacy_cfg,
                                          {"/media/待整理2/ABP-147.mp4": 100})
            check(rc == 0 and "整理完成" in text,
                  f"遗留空串停用配置下 organize 应成功: rc={rc} out={text[:300]}")
            check(not default_db.exists() and not default_spec.exists(),
                  "遗留空串停用配置不得被当成缺省并回退默认历史库/规格缓存")

        # 4. 隔离上下文辅助函数：进入重定向/清空，退出（含异常）还原且临时目录不残留
        saved_home = Path.home().resolve()
        saved_constants = {
            name: getattr(config_module, name) for name in isolation.DEFAULT_PATH_CONSTANTS
        }
        env_watch = ("HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH",
                     "MDX_TOOL_CONFIG", "FH_TOOL_CONFIG", "LTX_TOOL_CONFIG",
                     "OPENLIST_URL", "OPENLIST_TOKEN", "MDX_PRIVACY")
        saved_watch = {k: os.environ.get(k) for k in env_watch}
        leaked_home = None
        try:
            os.environ["MDX_TOOL_CONFIG"] = str(base / "must_be_cleared.json")
            os.environ["OPENLIST_TOKEN"] = "ENV_TOKEN_MUST_BE_CLEARED"
            os.environ["MDX_PRIVACY"] = "1"
            with isolation.isolated_selftest_env() as iso_home:
                leaked_home = iso_home
                consts = isolation.home_default_constants(iso_home)
                check(Path.home().resolve() == iso_home.resolve()
                      and Path(os.environ["USERPROFILE"]).resolve() == iso_home.resolve()
                      and config_module.DEFAULT_HISTORY_DB == consts["DEFAULT_HISTORY_DB"]
                      and config_module.DEFAULT_SPEC_CACHE == consts["DEFAULT_SPEC_CACHE"],
                      "隔离入口应把 HOME 与默认路径常量指向临时目录")
                check(consts["DEFAULT_HISTORY_DB"].startswith(str(iso_home))
                      and consts["DEFAULT_SPEC_CACHE"].startswith(str(iso_home))
                      and not os.environ.get("MDX_TOOL_CONFIG")
                      and not os.environ.get("OPENLIST_TOKEN")
                      and not os.environ.get("MDX_PRIVACY"),
                      "隔离入口默认路径应在临时 HOME 下且配置环境变量已清空")
            check(leaked_home is not None and not leaked_home.exists(),
                  "隔离入口退出后应删除临时 HOME 目录")
            check(Path.home().resolve() == saved_home
                  and config_module.DEFAULT_HISTORY_DB == saved_constants["DEFAULT_HISTORY_DB"]
                  and config_module.DEFAULT_SPEC_CACHE == saved_constants["DEFAULT_SPEC_CACHE"]
                  and os.environ.get("MDX_TOOL_CONFIG") == str(base / "must_be_cleared.json")
                  and os.environ.get("OPENLIST_TOKEN") == "ENV_TOKEN_MUST_BE_CLEARED"
                  and os.environ.get("MDX_PRIVACY") == "1",
                  "隔离入口退出后应还原 HOME/默认路径常量/环境变量")

            boom_home = None
            try:
                with isolation.isolated_selftest_env() as iso_home2:
                    boom_home = iso_home2
                    raise RuntimeError("selftest isolation boom")
            except RuntimeError:
                pass
            check(boom_home is not None and not boom_home.exists()
                  and config_module.DEFAULT_HISTORY_DB == saved_constants["DEFAULT_HISTORY_DB"]
                  and config_module.DEFAULT_SPEC_CACHE == saved_constants["DEFAULT_SPEC_CACHE"],
                  "隔离入口异常退出也应还原默认路径常量并清理临时目录")
        finally:
            for k, v in saved_watch.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v