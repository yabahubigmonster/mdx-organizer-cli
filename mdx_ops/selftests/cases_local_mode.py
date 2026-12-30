"""离线自测：原生本地直连后端（backend=local）、路径隔离、系统回收站、doctor 与历史库隔离。"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import io
import json
import os
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
import urllib.parse
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

from .. import cli, system_trash
from .. import config as config_module
from .. import probe as probe_module
from ..config import (
    DEFAULT_LOCAL_HISTORY_DB,
    DEFAULT_LOCAL_RUNS_DIR,
    DEFAULT_LOCAL_SPEC_CACHE,
    EXECUTION_CONFIG_KEYS,
    PLAN_VERSION,
    Config,
    ConfigError,
    execution_config_mismatches,
)
from ..executor import validate_plan_compatibility
from ..history import HistoryDB, verify_history_backend_path
from ..local_client import LocalClient
from ..openlist import ApiError, FatalAbort
from ..planner import _match_folder_version_rule, folder_rule_for_dir
from ..scanner import scan_sources
from .cli_support import IsolatedHome

PHRASE_CHANGE = "确认修改目录"


def _write_local_config(base: Path, name: str = "local.json", **overrides) -> tuple[Path, Config]:
    src = Path(overrides.pop("source_root", base / "src"))
    dst = Path(overrides.pop("dest_root", base / "dst"))
    failed = Path(overrides.pop("failed_root", base / "fail"))
    for d in (src, dst, base / "runs"):
        if d:
            Path(d).mkdir(parents=True, exist_ok=True)
    if failed:
        Path(failed).mkdir(parents=True, exist_ok=True)
    data = {
        "backend": "local",
        "source_root": str(src),
        "dest_root": str(dst),
        "failed_root": str(failed) if failed else "",
        "history_db": str(base / "local_history.sqlite3"),
        "spec_cache": str(base / "local_spec_cache.json"),
        "runs_dir": str(base / "runs"),
        "probe_specs": False,
        "threshold_bytes": 0,
        "report_retention": 0,
    }
    data.update(overrides)
    path = base / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path, Config.load(str(path), use_env=False)


def _raises(exc_types, fn) -> bool:
    try:
        fn()
    except exc_types:
        return True
    except Exception:
        return False
    return False


def _local_meta(path: Path) -> str:
    conn = sqlite3.connect(str(path))
    try:
        row = conn.execute("SELECT value FROM mdx_meta WHERE key='backend'").fetchone()
        return str(row[0]) if row else ""
    finally:
        conn.close()


def _count_history(path: Path) -> int:
    conn = sqlite3.connect(str(path))
    try:
        return int(conn.execute("SELECT COUNT(*) FROM organized_videos").fetchone()[0])
    finally:
        conn.close()


def _no_probe_files(*dirs: Path) -> bool:
    for d in dirs:
        if d.exists() and any(p.name.startswith(".mdx_doctor_probe_") for p in d.iterdir()):
            return False
    return True


class _FakeLocalTTY(io.StringIO):
    def isatty(self) -> bool:
        return True


def _config_validation_tests(check, base: Path):
    root = base / "config"
    root.mkdir(parents=True, exist_ok=True)
    cloud_doc = {
        "base_url": "http://127.0.0.1:5244", "token": "t",
        "source_root": "/云盘/待整理", "dest_root": "/云盘/已整理",
        "history_db": str(root / "cloud_h.sqlite3"), "spec_cache": str(root / "cloud_spec.json"),
        "runs_dir": "", "probe_specs": False,
    }
    cloud_p = root / "cloud.json"
    cloud_p.write_text(json.dumps(cloud_doc, ensure_ascii=False), encoding="utf-8")
    cloud_cfg = Config.load(str(cloud_p), use_env=False)
    check(cloud_cfg.backend == "openlist" and cloud_cfg.default_runs_dir.name == "runs",
          "缺省 backend 应保持 openlist 与原 runs 目录兼容")

    local_p, local_cfg = _write_local_config(root / "lc")
    check(local_cfg.backend == "local" and local_cfg.token == "" and local_cfg.base_url == "",
          "本地模式 token/base_url 必须为空，杜绝云盘凭据")
    check(local_cfg.request_interval == 0.0 and local_cfg.dir_settle_seconds == 0.0,
          "本地模式 request_interval 与 dir_settle_seconds 应自动放宽为 0")

    # 未显式指定 history/spec/runs 时落本地默认值（隔离 HOME 下常量）
    defaults_base = root / "defaults"
    for sub in ("src", "dst", "fail"):
        (defaults_base / sub).mkdir(parents=True)
    defaults_doc: dict = {
        "backend": "local",
        "source_root": str(defaults_base / "src"),
        "dest_root": str(defaults_base / "dst"),
        "failed_root": str(defaults_base / "fail"),
        "probe_specs": False,
    }
    defaults_p = defaults_base / "def.json"
    defaults_p.write_text(json.dumps(defaults_doc), encoding="utf-8")
    dcfg = Config.load(str(defaults_p), use_env=False)
    check(dcfg.history_db != cloud_cfg.history_db and "mdx_history_local.sqlite3" in dcfg.history_db
          and dcfg.spec_cache != cloud_cfg.spec_cache and "spec_cache_local.json" in dcfg.spec_cache,
          "本地模式默认历史库与规格缓存必须与云盘分离")
    check(dcfg.default_runs_dir.name == "runs-local" and not hasattr(dcfg, "local_trash_dir"),
          "本地默认 runs-local 生效且 Config 已无 local_trash_dir 字段")
    check(not hasattr(local_cfg, "local_trash_dir"), "local_trash_dir 字段已从 Config 移除")
    check(str(Path(DEFAULT_LOCAL_HISTORY_DB)) != str(Path(cloud_cfg.history_db))
          and str(Path(DEFAULT_LOCAL_SPEC_CACHE)) != str(Path(cloud_cfg.spec_cache))
          and Path(DEFAULT_LOCAL_RUNS_DIR).name == "runs-local",
          "隔离常量应指向本地专用默认路径")

    check(_raises(ConfigError, lambda: _load_override(root, {**defaults_doc, "backend": "ftp"})),
          "非法 backend 必须拒绝")
    no_backend_doc = {
        "base_url": "http://127.0.0.1:5244", "token": "t",
        "source_root": "/云盘/待整理", "dest_root": "/云盘/已整理",
        "history_db": str(root / "nb_h.sqlite3"), "spec_cache": str(root / "nb_s.json"), "probe_specs": False,
    }
    check(Config.load(str(_write_raw(root, "no_backend.json", no_backend_doc)), use_env=False).backend == "openlist",
          "配置未显式写 backend 时保持默认 openlist（本地模式不自动探测启用）")

    bad_cases = [
        ("相对路径 source_root", {**defaults_doc, "source_root": "relative/src"}),
        ("文件系统 POSIX 根", {**defaults_doc, "source_root": "/"}),
        ("Windows 盘根", {**defaults_doc, "source_root": "C:\\"}),
        ("包含 .. 段", {**defaults_doc, "dest_root": str(Path(defaults_doc["dest_root"]) / ".." / "outside")}),
        ("UNC 双反斜杠", {**defaults_doc, "source_root": "\\\\server\\share\\src"}),
        ("UNC 双斜杠", {**defaults_doc, "source_root": "//server/share/src"}),
        ("source/dest 相同", {**defaults_doc, "dest_root": defaults_doc["source_root"]}),
        ("source/dest 嵌套", {**defaults_doc, "dest_root": str(Path(defaults_doc["source_root"]) / "nested")}),
        ("failed 与 dest 嵌套", {**defaults_doc, "failed_root": str(Path(defaults_doc["dest_root"]) / "fail2")}),
    ]
    for label, doc in bad_cases:
        check(_raises(ConfigError, lambda d=doc: _load_override(root, d)), f"非法本地配置应拒绝：{label}")

    # 旧配置残留 local_trash_dir：按现有未知字段策略忽略，不作为新功能使用；保存/迁移时清理
    residual_cfg = _load_override(root, {**defaults_doc, "local_trash_dir": str(Path(defaults_doc["source_root"]) / "trash")})
    check(residual_cfg.backend == "local" and not hasattr(residual_cfg, "local_trash_dir"),
          "旧配置残留 local_trash_dir 按未知字段忽略且不挂载自建回收目录")
    pub_res = residual_cfg.to_public_dict()
    check("local_trash_dir" not in pub_res, "to_public_dict 不包含 local_trash_dir")

    if os.name == "nt":
        case_doc = {**defaults_doc, "dest_root": defaults_doc["source_root"].replace("src", "sRc")}
        check(_raises(ConfigError, lambda: _load_override(root, case_doc)), "Windows 根目录比较应大小写不敏感")

    with mock.patch.object(cli, "OpenListClient", side_effect=AssertionError("本地模式不得创建 OpenListClient")):
        client = cli.make_client(local_cfg)
    check(isinstance(client, LocalClient) and client.is_local is True and client.base == ""
          and client.token == "" and client.limiter is None and client.call_count == 0,
          "make_client(local) 应返回符合接口约定的 LocalClient 且不碰 OpenListClient")

    # 本地盘符/POSIX 绝对路径的文件夹版本规则、排除目录与 LocalClient 排除拦截
    fdir = f"{local_cfg.source_root}/保留版本"
    rules = [{"folder": fdir, "version": "LTX"}]
    hit_dir = folder_rule_for_dir(fdir, rules, local_cfg.source_root, "")
    hit_file = _match_folder_version_rule(f"{fdir}/ABCD-002.mp4", "保留版本/ABCD-002.mp4", rules, local_cfg.source_root, "")
    check(hit_dir is not None and hit_dir.get("version") == "LTX"
          and hit_file is not None and hit_file.get("version") == "LTX",
          "本地绝对路径 folder_version_rules 应命中目录本身及其中文件")
    check(folder_rule_for_dir(f"{fdir}/sub", rules, local_cfg.source_root, "") is None,
          "本地文件夹规则不应把保留语义外溢到子目录")
    if os.name == "nt":
        check(folder_rule_for_dir(fdir.swapcase(), rules, local_cfg.source_root, "") is not None,
              "Windows 本地文件夹规则路径匹配大小写不敏感")

    _exp_p, exp_cfg = _write_local_config(root / "exp_cfg", exclude_names=["跳过目录"])
    exp_client = LocalClient(exp_cfg)
    check(exp_cfg.is_excluded(f"{exp_cfg.source_root}/跳过目录")
          and _raises(ConfigError, lambda: exp_client.list_all(f"{exp_cfg.source_root}/跳过目录")),
          "本地模式 exclude_names/is_excluded/LocalClient 排除路径拦截一致生效")

    # 旧配置不读本地目录语义，to_public_dict/EXECUTION_CONFIG_KEYS 绑定 backend
    check("backend" in EXECUTION_CONFIG_KEYS and PLAN_VERSION == 18 and "backend" in local_cfg.to_public_dict(),
          "EXECUTION_CONFIG_KEYS 必须含 backend 且 PLAN_VERSION=18")


def _write_raw(root: Path, name: str, data: dict) -> Path:
    p = root / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return p


def _load_override(root: Path, data: dict) -> Config:
    p = root / f"bad_case_{abs(hash(json.dumps(data, sort_keys=True, default=str)))}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return Config.load(str(p), use_env=False)


def _fake_trash_mover(trash_dir: Path):
    """测试用模拟系统回收站：空目录 rmdir，非空项移入指定临时目录（不覆盖同名）。"""
    def _move(src_str: str) -> None:
        src = Path(src_str)
        trash_dir.mkdir(parents=True, exist_ok=True)
        if src.is_dir() and not src.is_symlink() and not any(os.scandir(src)):
            os.rmdir(src)
            return
        dst = trash_dir / src.name
        idx = 1
        while os.path.lexists(dst):
            dst = (trash_dir / f"{src.stem}_{idx}{src.suffix}") if src.suffix else (trash_dir / f"{src.name}_{idx}")
            idx += 1
        shutil.move(str(src), str(dst))

    return _move


def _client_and_trash_tests(check, base: Path):
    cbase = base / "client"
    cfgp, cfg = _write_local_config(cbase)
    trash = cbase / "mock_system_trash"
    client = LocalClient(cfg, trash_fn=_fake_trash_mover(trash))
    src, dst = Path(cfg.source_root), Path(cfg.dest_root)
    outside = cbase / "outside"
    outside.mkdir()

    (src / "a.mp4").write_bytes(b"alpha")
    (src / "sub").mkdir()
    items = client.list_all(cfg.source_root, refresh=True)
    by_name = {it["name"]: it for it in items or []}
    check(by_name["a.mp4"]["is_dir"] is False and by_name["a.mp4"]["size"] == 5,
          "list_all 应返回文件大小与非目录标记")
    check(by_name["sub"]["is_dir"] is True and by_name["sub"]["size"] == 0
          and isinstance(by_name["sub"]["modified"], str) and "T" in by_name["sub"]["modified"],
          "list_all 目录项 size=0 且 modified 为 ISO 字符串")
    check("id" in by_name["a.mp4"] and client.list_all(f"{cfg.source_root}/missing_dir") is None,
          "list_all 对不存在目录返回 None 且含 id 字段")

    perm_calls = {"n": 0}
    real_scandir = os.scandir

    def fake_scandir(path):
        if str(path) == str(src):
            perm_calls["n"] += 1
            raise PermissionError(errno.EACCES, "Permission denied")
        return real_scandir(path)

    with mock.patch("os.scandir", side_effect=fake_scandir):
        check(_raises(ApiError, lambda: client.list_all(cfg.source_root)),
              "list_all 遇到权限错误必须抛异常而不是吞成空列表")

    check(client.get_file_info(f"{cfg.source_root}/a.mp4")["size"] == 5,
          "get_file_info 返回本地 stat 大小")
    client.mkdir(f"{cfg.dest_root}/子目录/更深层")
    check((dst / "子目录" / "更深层").is_dir(), "mkdir 支持本地嵌套目录创建")

    client.move(cfg.source_root, f"{cfg.dest_root}/子目录", "a.mp4")
    check(not (src / "a.mp4").exists() and (dst / "子目录" / "a.mp4").read_bytes() == b"alpha",
          "move 应移动文件且不残留源")
    client.rename(f"{cfg.dest_root}/子目录/a.mp4", "renamed.mp4")
    check((dst / "子目录" / "renamed.mp4").exists() and not (dst / "子目录" / "a.mp4").exists(),
          "rename 应改成本地新名称")

    # 不覆盖：move/rename 目标已存在时报错且两边内容不变
    (src / "same.mp4").write_bytes(b"SRC")
    (dst / "same.mp4").write_bytes(b"DST")
    check(_raises(ApiError, lambda: client.move(cfg.source_root, cfg.dest_root, "same.mp4")),
          "move 同名目标已存在时必须报错不覆盖")
    check((src / "same.mp4").read_bytes() == b"SRC" and (dst / "same.mp4").read_bytes() == b"DST",
          "同名冲突后两文件内容均不得改变")
    (src / "other.mp4").write_bytes(b"OTHER")
    check(_raises(ApiError, lambda: client.rename(f"{cfg.source_root}/other.mp4", "same.mp4"))
          and (src / "other.mp4").read_bytes() == b"OTHER" and (dst / "same.mp4").read_bytes() == b"DST",
          "rename 同名目标已存在时必须报错不覆盖")

    # 越界路径、..、名称含盘符或斜杠拒绝
    (outside / "secret.mp4").write_bytes(b"OUT")
    check(_raises(ConfigError, lambda: client.list_all(str(outside)))
          and _raises(ConfigError, lambda: client.move(cfg.source_root, str(outside), "other.mp4"))
          and _raises(ConfigError, lambda: client.list_all(f"{cfg.source_root}/../outside"))
          and _raises(ConfigError, lambda: client.rename(f"{src}/other.mp4", "..\\evil.mp4")),
          "根外路径、.. 穿越和带路径分隔符名称必须拒绝")

    # 跨盘 EXDEV 回退：复制+校验+删源
    (src / "xdev.mp4").write_bytes(b"cross-device-data" * 100)
    real_rename = os.rename
    target_src = str(src / "xdev.mp4")

    def exdev_rename(a, b):
        if os.path.normcase(str(a)) == os.path.normcase(target_src):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real_rename(a, b)

    with mock.patch("os.rename", side_effect=exdev_rename):
        client.move(cfg.source_root, cfg.dest_root, "xdev.mp4")
    check(not (src / "xdev.mp4").exists() and (dst / "xdev.mp4").read_bytes() == b"cross-device-data" * 100,
          "EXDEV 回退应复制到目标、校验后删除源")

    # EXDEV 复制中途失败：清理临时文件、保留源文件
    (src / "xdev_fail.mp4").write_bytes(b"important-source" * 200)
    fail_src = str(src / "xdev_fail.mp4")

    def exdev_rename_fail(a, b):
        if os.path.normcase(str(a)) == os.path.normcase(fail_src):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real_rename(a, b)

    def failing_copy(_fin, fout, length=None):
        fout.write(b"partial")
        raise OSError(errno.ENOSPC, "No space left on device")

    with mock.patch("os.rename", side_effect=exdev_rename_fail), \
            mock.patch("shutil.copyfileobj", side_effect=failing_copy):
        check(_raises(ApiError, lambda: client.move(cfg.source_root, cfg.dest_root, "xdev_fail.mp4")),
              "跨盘复制失败必须抛清晰 ApiError")
    leftover_tmp = [p for p in dst.iterdir() if p.name.startswith(".mdx_tmp_")]
    check((src / "xdev_fail.mp4").read_bytes() == b"important-source" * 200
          and not (dst / "xdev_fail.mp4").exists() and leftover_tmp == [],
          "跨盘复制失败后源文件完整保留、目标无残文件、临时文件已清理")

    # remove 进入系统回收站（默认委托 system_trash.move_to_trash），失败保留源且不记成功
    (src / "recycle.txt").write_bytes(b"trash-v1")
    with mock.patch.object(system_trash, "move_to_trash", side_effect=client._trash_fn):
        client.remove(cfg.source_root, ["recycle.txt"])
    trashed = list(trash.rglob("recycle.txt"))
    check(not (src / "recycle.txt").exists() and len(trashed) == 1
          and trashed[0].read_bytes() == b"trash-v1",
          "remove 默认走系统回收站入口：源消失、文件进入系统回收站（mock）且内容一致")

    (src / "recycle.txt").write_bytes(b"trash-v2")
    client.remove(cfg.source_root, ["recycle.txt"])
    trashed2 = [p for p in trash.iterdir() if p.is_file()]
    check(len(trashed2) == 2 and {p.read_bytes() for p in trashed2} == {b"trash-v1", b"trash-v2"},
          "两次删除同名文件在回收站不互相覆盖（各自完整保留）")

    (src / "keep_fail.mp4").write_bytes(b"KEEP")
    def _fail_move(_s: str) -> None:
        raise system_trash.SystemTrashError("回收站剩余容量不足，已保留文件（mock）")

    check(_raises(ApiError, lambda: LocalClient(cfg, trash_fn=_fail_move).remove(cfg.source_root, ["keep_fail.mp4"])),
          "系统回收站失败时 LocalClient.remove 抛 ApiError")
    check((src / "keep_fail.mp4").read_bytes() == b"KEEP" and _raises(ConfigError, lambda: client.remove(str(outside), ["secret.mp4"])),
          "系统回收站失败后源文件完整保留，根外路径拒绝")

    # 确实为空的目录：LocalClient.remove 直接 os.rmdir（不经过回收站文件移动、无内容可丢）
    empty_d = src / "truly_empty"
    empty_d.mkdir()
    LocalClient(cfg).remove(cfg.source_root, ["truly_empty"])
    check(not empty_d.exists(), "LocalClient.remove 对确实为空的目录直接 rmdir 且不残留")

    # 符号链接：目录链接 is_dir=False 且不被递归；文件链接移动链接本体
    link_target = outside
    dir_link = src / "link_dir"
    try:
        os.symlink(link_target, dir_link, target_is_directory=True)
        dir_items = client.list_all(cfg.source_root) or []
        link_entry = next(it for it in dir_items if it["name"] == "link_dir")
        check(link_entry["is_dir"] is False, "目录符号链接 is_dir 必须不跟随（False）")
        check(_raises(ConfigError, lambda: client.fs_path(f"{cfg.source_root}/link_dir/secret.mp4")),
              "经符号链接目录向根外子文件访问应被拒绝")
        snap = scan_sources(cast(Any, client), cfg)
        check(all("secret" not in r["name"] for r in snap["files"] if isinstance(r, dict) and "name" in r)
              or all("secret" not in str(r) for r in snap.get("rows", [])),
              "扫描不得递归进入符号链接目录外的内容")
    except (OSError, NotImplementedError) as exc:
        check(True, f"当前环境不支持创建目录符号链接（跳过链接断言）：{type(exc).__name__}")

    file_link = src / "link_file.mp4"
    try:
        os.symlink(outside / "secret.mp4", file_link)
        client.move(cfg.source_root, cfg.dest_root, "link_file.mp4")
        check(os.path.islink(dst / "link_file.mp4") and (outside / "secret.mp4").read_bytes() == b"OUT",
              "文件符号链接应按链接本体移动而不解析复制目标内容")
    except (OSError, NotImplementedError) as exc:
        check(True, f"当前环境不支持创建文件符号链接（跳过链接断言）：{type(exc).__name__}")

    # 内部辅助方法/属性确认存在
    check(callable(client.fs_path) and callable(client.assert_under_roots) and callable(client.local_fs_path),
          "LocalClient 提供 fs_path/assert_under_roots/local_fs_path")
    check(_no_probe_files(src, dst, trash) is True and outside.exists(), "测试环境目录独立完整")


def _probe_local_tests(check, base: Path):
    pbase = base / "probe"
    cfgp, cfg = _write_local_config(pbase)
    client = LocalClient(cfg)
    f = Path(cfg.source_root) / "PROBE-001.mp4"
    f.write_bytes(b"fake-video")
    seen: list[tuple[str, str, float]] = []

    def fake_ffprobe(exe, target, timeout):
        seen.append((exe, target, timeout))
        return {"streams": [{"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080}],
                "format": {"duration": "1.0"}}

    class ForbiddenProxy:
        def __init__(self, *a, **kw):
            raise AssertionError("本地模式不得创建 LocalRangeProxy")

    with mock.patch.object(probe_module, "run_ffprobe_json", side_effect=fake_ffprobe), \
            mock.patch.object(probe_module, "LocalRangeProxy", ForbiddenProxy):
        entry = probe_module.probe_file(client, f"{cfg.source_root}/PROBE-001.mp4",
                                        ffprobe_path="ffprobe-fake", size=10, timeout=7.0)
    local_target = str(client.local_fs_path(f"{cfg.source_root}/PROBE-001.mp4"))
    check(entry.get("status") == "ok" and entry.get("schema") == probe_module.CACHE_SCHEMA,
          "本地 probe_file 返回既有 schema 的 ok 条目")
    check(len(seen) == 1 and os.path.normcase(os.path.normpath(seen[0][1])) == os.path.normcase(os.path.normpath(local_target))
          and seen[0][2] == 7.0, "本地 ffprobe 应直接收到本机文件路径与配置超时，不走代理 URL")

    with mock.patch.object(probe_module, "run_ffprobe_json", side_effect=RuntimeError("ffprobe failed")):
        bad_entry = probe_module.probe_file(client, f"{cfg.source_root}/PROBE-001.mp4",
                                            ffprobe_path="ffprobe-fake", size=10)
    check(bad_entry.get("status") == "unknown" and bad_entry.get("schema") == probe_module.CACHE_SCHEMA
          and local_target not in str(bad_entry.get("error")), "本地探测失败记 unknown 且不泄露完整本地路径")


def _history_isolation_tests(check, base: Path):
    hbase = base / "history"
    hbase.mkdir(parents=True, exist_ok=True)
    local_db = hbase / "local.sqlite3"
    h = HistoryDB(str(local_db), backend="local")
    h.close()
    check(_local_meta(local_db) == "local", "本地新建历史库 mdx_meta 应写入 backend=local")

    check(_raises(ConfigError, lambda: HistoryDB(str(local_db), backend="openlist")),
          "用 openlist 配置打开本地历史库必须 ConfigError")
    check(_raises(ConfigError, lambda: HistoryDB.open_existing(str(local_db), backend="openlist")),
          "open_existing 用 openlist 打开本地库同样拒绝")
    verify_history_backend_path(local_db, "local")

    # 旧库无 mdx_meta 视为 openlist
    legacy_db = hbase / "legacy.sqlite3"
    conn = sqlite3.connect(str(legacy_db))
    conn.execute("CREATE TABLE organized_videos (identity_key TEXT PRIMARY KEY, target_path TEXT)")
    conn.execute("PRAGMA user_version = 3")
    conn.commit()
    conn.close()
    check(_raises(ConfigError, lambda: HistoryDB(str(legacy_db), backend="local")),
          "本地模式打开无 meta 的旧历史库应视为 openlist 并拒绝")
    conn = sqlite3.connect(str(legacy_db))
    try:
        meta_still_missing = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='mdx_meta'"
        ).fetchone() is None
    finally:
        conn.close()
    check(meta_still_missing, "本地模式拒绝旧库时不得改写对方库（不补建 meta）")
    hold = HistoryDB.open_existing(str(legacy_db), backend="openlist")
    try:
        check(hold is not None and _local_meta(legacy_db) in ("", "openlist"),
              "openlist 可正常打开无 meta 旧库")
    finally:
        if hold is not None:
            hold.close()

    cloud_db = hbase / "cloud.sqlite3"
    ch = HistoryDB(str(cloud_db), backend="openlist")
    ch.close()
    cfg_local, lcfg = _write_local_config(hbase / "mix", history_db=str(cloud_db))
    rc, _out, err, code = _invoke(["organize", "--config", str(cfg_local), "--no-probe"])
    check(rc != 0 and "后端不匹配" in (_out + err) and code is None and _local_meta(cloud_db) == "openlist",
          f"CLI 本地配置指向云盘历史库应拒绝且不修改云盘库：rc={rc} err={(_out + err)[-120:]!r}")

    # history-rebuild --yes 也不能先清空再发现后端不符
    rc2, _o2, err2, _ = _invoke(["history-rebuild", "--config", str(cfg_local), "--yes"])
    check(rc2 == 2 and "后端不匹配" in err2 and _local_meta(cloud_db) == "openlist",
          "history-rebuild 在清空重建前必须先校验后端归属")


def _invoke(args):
    out, err = io.StringIO(), io.StringIO()
    rc = None
    code = None
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(args)
    except SystemExit as exc:
        code = exc.code
    return rc, out.getvalue(), err.getvalue(), code


def _doctor_tests(check, base: Path):
    dbase = base / "doctor"
    cfgp, cfg = _write_local_config(dbase)
    sys_patch = mock.patch.object(system_trash, "check_windows_trash_for_paths", return_value=(True, "mock win trash ok")), \
        mock.patch.object(system_trash, "check_linux_home_trash", return_value=(True, "mock linux trash ok"))
    with sys_patch[0], sys_patch[1]:
        forbidden_client = mock.patch.object(cli, "OpenListClient", side_effect=AssertionError("doctor 不得创建 OpenListClient"))
        with forbidden_client:
            rc, out, err, code = _invoke(["doctor", "--config", str(cfgp), "--json"])
    doc = json.loads(out) if out.strip().startswith("{") else {}
    checks = {c["name"]: c for c in doc.get("checks", [])}
    check(rc == 0 and code is None and doc.get("ok") is True and doc.get("backend") == "local",
          f"可写临时根的本地 doctor 应 ok=true 且 backend=local：rc={rc} err={err[:120]}")
    names_needed = {
        "source_root_read", "source_root_write", "dest_root_read", "dest_root_write",
        "failed_root_read", "failed_root_write",
    }
    check(names_needed <= set(checks) and all(checks[n]["ok"] and checks[n]["critical"] for n in names_needed),
          "本地 doctor 必须包含每个根的读写权限检查且均为关键项")
    check("local_trash_dir" not in checks and "local_trash_dir_write" not in checks and "local_trash_dir" not in doc,
          "doctor 已移除 local_trash_dir 字段与检查项")
    check("system_trash" in checks and checks["system_trash"]["ok"] is True,
          "doctor 新增 system_trash 系统回收站可用性检查")
    check(_no_probe_files(Path(cfg.source_root), Path(cfg.dest_root), Path(cfg.failed_root)),
          "doctor 读写探测后不得残留 .mdx_doctor_probe 临时文件")

    # 模拟写失败（mock os.open 对探测文件抛 PermissionError）
    orig_open = os.open

    def failing_os_open(path, flags, *a, **kw):
        if ".mdx_doctor_probe_" in str(path) and os.path.normcase(str(Path(path).parent)) == os.path.normcase(cfg.source_root):
            raise PermissionError(errno.EACCES, "Permission denied")
        return orig_open(path, flags, *a, **kw)

    with mock.patch("os.open", side_effect=failing_os_open), sys_patch[0], sys_patch[1], \
            mock.patch.object(cli, "OpenListClient", side_effect=AssertionError("不得创建 OpenListClient")):
        rc2, out2, _e2, _ = _invoke(["doctor", "--config", str(cfgp), "--json"])
    doc2 = json.loads(out2) if out2.strip().startswith("{") else {}
    checks2 = {c["name"]: c for c in doc2.get("checks", [])}
    check(rc2 == 1 and doc2.get("ok") is False and checks2.get("source_root_write", {}).get("ok") is False
          and checks2["source_root_write"]["critical"] is True
          and "权限" in checks2["source_root_write"]["detail"],
          f"写权限失败时 doctor 应关键项失败且说明权限原因：{checks2.get('source_root_write')}")
    check(_no_probe_files(Path(cfg.source_root)), "写权限失败时同样不得残留探测文件")

    # Windows 分支：回收站被禁用 → critical 失败 rc=1；Linux 分支：home trash 权限不足 → 非 critical rc=0
    with mock.patch.object(sys, "platform", "win32"), \
            mock.patch.object(system_trash, "check_windows_trash_for_paths", return_value=(False, "mock NukeOnDelete 禁用")):
        rc_w, out_w, _ew, _ = _invoke(["doctor", "--config", str(cfgp), "--json"])
    w_doc = json.loads(out_w) if out_w.strip().startswith("{") else {}
    w_sys: dict = next((c for c in w_doc.get("checks", []) if c["name"] == "system_trash"), {})
    check(rc_w == 1 and w_sys.get("ok") is False and w_sys.get("critical") is True,
          "Windows doctor 回收站被禁用/关闭时判 critical 失败且保留源风险说明")

    with mock.patch.object(sys, "platform", "linux"), \
            mock.patch.object(system_trash, "check_linux_home_trash",
                              return_value=(False, "Home trash 权限不足不可写（mock）")):
        rc_l, out_l, _el, _ = _invoke(["doctor", "--config", str(cfgp), "--json"])
    l_doc = json.loads(out_l) if out_l.strip().startswith("{") else {}
    l_sys: dict = next((c for c in l_doc.get("checks", []) if c["name"] == "system_trash"), {})
    check(rc_l == 0 and l_sys.get("ok") is False and l_sys.get("critical") is False and "权限" in l_sys.get("detail", ""),
          "Linux doctor home trash 权限不足为非关键提示且信息明确")

    # 隐私模式不泄露路径、用户名或上级目录名
    secret_parent = base / "SecretUser_98765"
    scfg_p, _scfg = _write_local_config(secret_parent)
    with sys_patch[0], sys_patch[1]:
        rc3, out3, _e3, _ = _invoke(["doctor", "--config", str(scfg_p), "--json", "--privacy"])
    pdoc = json.loads(out3) if out3.strip().startswith("{") else {}
    check(rc3 == 0 and pdoc.get("backend") == "local" and pdoc.get("source_root") == "已隐藏"
          and "SecretUser_98765" not in out3 and str(base) not in out3 and str(scfg_p.parent / "src") not in out3,
          "doctor --privacy 本地模式不得泄露真实路径或用户名目录名")


def _cli_and_e2e_tests(check, base: Path):
    ebase = base / "e2e"
    cfgp, cfg = _write_local_config(ebase, request_interval=0.7, dir_settle_seconds=12.0)
    src, dst = Path(cfg.source_root), Path(cfg.dest_root)
    trash = ebase / "mock_system_trash"
    mover = _fake_trash_mover(trash)
    with mock.patch.object(system_trash, "move_to_trash", side_effect=mover):
        _cli_and_e2e_body(check, ebase, cfgp, cfg, src, dst, trash)


def _cli_and_e2e_body(check, ebase: Path, cfgp: Path, cfg: Config, src: Path, dst: Path, trash: Path):
    # runner 对非 _real_ad_tests 已将 AD_VIDEO_MAX_BYTES 置 0；此处确保小文件按普通视频归档
    check(int(config_module.AD_VIDEO_MAX_BYTES) == 0, "本地小文件端到端测试预期自测环境广告阈值为 0")

    (src / "ABCD-001.mp4").write_bytes(b"v" * 4096)
    (src / "ABCD-001.srt").write_text("subtitle text", encoding="utf-8")
    with mock.patch.object(cli, "OpenListClient", side_effect=AssertionError("organize 不得创建 OpenListClient")):
        rc, _out, err, _code = _invoke(["organize", "--config", str(cfgp), "--no-probe"])
    videos = list(dst.rglob("ABCD-001.mp4"))
    srts = list(dst.rglob("ABCD-001.srt"))
    check(rc == 0 and len(videos) == 1 and len(srts) == 1 and not (src / "ABCD-001.mp4").exists(),
          f"本地 organize 应归档视频与字幕并移除来源：rc={rc} err={err[:160]}")
    hist_p = Path(cfg.history_db)
    check(_local_meta(hist_p) == "local" and _count_history(hist_p) >= 1,
          "本地 organize 写入独立本地历史库且带 backend=local 标记")

    # 幂等/空动作再跑一次
    rc2, _o2, _e2, _ = _invoke(["organize", "--config", str(cfgp), "--no-probe"])
    check(rc2 == 0 and len(list(dst.rglob("ABCD-001.mp4"))) == 1, "本地 organize 空动作幂等成功")

    rc_find, out_find, _ef, _ = _invoke(["find", "--number", "ABCD-001", "--config", str(cfgp), "--json"])
    check(rc_find == 0 and "ABCD-001" in out_find, "本地 find 可用并命中已归档番号")

    rc_audit, out_audit, _ea, _ = _invoke(["audit", "--config", str(cfgp), "--dup-size", "--json"])
    audit_doc = json.loads(out_audit) if out_audit.strip().startswith("{") else {}
    check(rc_audit == 0 and audit_doc.get("dup_size", {}).get("enabled") is True,
          "本地 audit --dup-size 走本地客户端和历史库且成功")

    # plan → apply 与计划绑定
    (src / "WXYZ-009.mp4").write_bytes(b"w" * 3000)
    plan_run = ebase / "plan_run_local"
    rc_plan, _op, err_plan, _ = _invoke(["plan", "--config", str(cfgp), "--no-probe", "--run-dir", str(plan_run)])
    plan_file = plan_run / "plan.json"
    check(rc_plan == 0 and plan_file.exists(), f"本地 plan 应生成计划文件：rc={rc_plan} err={err_plan[:120]}")
    if plan_file.exists():
        pdoc = json.loads(plan_file.read_text(encoding="utf-8"))
        check(pdoc.get("plan_version") == 18 and pdoc.get("config", {}).get("backend") == "local",
              "本地计划记录 backend 与 plan_version=18")
        rc_apply, _oa, err_apply, _ = _invoke(["apply", str(plan_file), "--config", str(cfgp), "--yes"])
        check(rc_apply == 0 and len(list(dst.rglob("WXYZ-009*.mp4"))) == 1,
              f"本地 apply 应能执行本地计划：rc={rc_apply} err={err_apply[:160]}")

        bad_backend_doc = {**pdoc, "config": {**pdoc["config"], "backend": "openlist"}}
        check(_raises(FatalAbort, lambda: validate_plan_compatibility(bad_backend_doc, cfg)),
              "云盘 backend 配置/计划不能 apply 本地计划（backend 绑定拒绝）")
        bad_ver_doc = {**pdoc, "plan_version": 17}
        check(_raises(FatalAbort, lambda: validate_plan_compatibility(bad_ver_doc, cfg)),
              "旧 plan_version=17 计划被拒绝")

    # 用本地计划（即便路径相同，仅 backend 改成 openlist）验证反向绑定
    local_pub = cfg.to_public_dict()
    check(execution_config_mismatches({**local_pub, "backend": "openlist"}, cfg) == ["backend"],
          "execution_config_mismatches 精确报告 backend 不一致")

    # purge --path 预览→确认执行→进系统回收站并删历史库记录
    target_rel = videos[0].relative_to(dst).as_posix()
    rc_pv, _o_pv, _e_pv, _ = _invoke(["purge", "--config", str(cfgp), "--path", target_rel])
    check(rc_pv == 0 and videos[0].exists(), "purge --path 默认预览不改动文件")
    rc_bad_pv, _o_bpv, _e_bpv, _ = _invoke(["purge", "--config", str(cfgp), "--path", "../escape.mp4"])
    check(rc_bad_pv != 0, "purge --path 拒绝 .. 越界相对路径")

    # 先验证回收站失败：源文件保留、历史库记录不删、返回码非 0
    def _fail_trash(_p: str) -> None:
        raise system_trash.SystemTrashError("回收站容量不足/不可用（mock 失败）")

    with mock.patch.object(system_trash, "move_to_trash", side_effect=_fail_trash):
        rc_pf, _o_pf, err_pf, _ = _invoke([
            "purge", "--config", str(cfgp), "--path", target_rel,
            "--yes", "--confirm-purge", "确认删除已整理文件", "--json",
        ])
    conn = sqlite3.connect(str(hist_p))
    try:
        remain_after_fail = [str(r[0]).replace("\\", "/") for r in conn.execute("SELECT target_path FROM organized_videos").fetchall()]
    finally:
        conn.close()
    check(rc_pf != 0 and videos[0].exists() and any(target_rel in row for row in remain_after_fail),
          f"系统回收站失败时 purge 退出码非 0、源文件保留、历史库记录不删：rc={rc_pf} err={err_pf[-120:]}")

    rc_pg, _o_pg, err_pg, _ = _invoke([
        "purge", "--config", str(cfgp), "--path", target_rel,
        "--yes", "--confirm-purge", "确认删除已整理文件", "--json",
    ])
    trash_copies = list(trash.rglob(videos[0].name))
    conn = sqlite3.connect(str(hist_p))
    try:
        remain_rows = conn.execute("SELECT target_path FROM organized_videos").fetchall()
    finally:
        conn.close()
    check(rc_pg == 0 and not videos[0].exists() and len(trash_copies) >= 1
          and all(target_rel not in str(r[0]).replace("\\", "/") for r in remain_rows)
          and "系统回收站" in err_pg and "local_trash_dir" not in err_pg,
          f"purge --path 在本地模式移入系统回收站并同步删历史库记录、警告文案更新：rc={rc_pg} err={err_pg[:120]}")

    # purge 绝不接受本地绝对路径
    rc_abs, _oa2, _ea2, _ = _invoke([
        "purge", "--config", str(cfgp), "--path", str(dst / "any.mp4"),
        "--yes", "--confirm-purge", "确认删除已整理文件",
    ])
    check(rc_abs != 0, "purge --path 拒绝本地绝对路径，防越界误删")

    # prune-small 用极小阈值生效并移入系统回收站
    small_dir = dst / "其他" / "SMALL" / "SMALL-001"
    small_dir.mkdir(parents=True, exist_ok=True)
    small_f = small_dir / "SMALL-001.mp4"
    small_f.write_bytes(b"s" * 500)
    rc_pr1, _opr1, _epr1, _ = _invoke(["prune-small", "--config", str(cfgp), "--below-gib", "0.000001"])
    rc_pr2, out_pr2, err_pr2, _ = _invoke([
        "prune-small", "--config", str(cfgp), "--below-gib", "0.000001",
        "--yes", "--confirm-prune", "确认清理已整理目录", "--json",
    ])
    pr_doc = json.loads(out_pr2) if out_pr2.strip().startswith("{") else {}
    check(rc_pr1 == 0 and rc_pr2 == 0 and small_f.exists() is False
          and len(list(trash.rglob("SMALL-001.mp4"))) >= 1 and pr_doc.get("removed_count", 0) >= 1,
          f"prune-small 本地模式清理低于阈值视频并进系统回收站：rc={rc_pr2} err={err_pr2[:120]}")

    # history-rebuild 预览→快照→执行后保留本地 backend 标记
    snap_path = ebase / "rebuild_snapshot.json"
    rc_h1, _oh1, _eh1, _ = _invoke(["history-rebuild", "--config", str(cfgp), "--dump-rows", str(snap_path)])
    rc_h2, _oh2, err_h2, _ = _invoke(["history-rebuild", "--config", str(cfgp), "--yes", "--from-rows", str(snap_path)])
    check(rc_h1 == 0 and snap_path.exists() and rc_h2 == 0 and _local_meta(hist_p) == "local"
          and _count_history(hist_p) >= 1,
          f"本地 history-rebuild 快照重建可用且保留 backend=local：rc={rc_h2} err={err_h2[:120]}")

    # repair 本地目录改名前清掉 purge/prune 测试残留的附属文件目录，避免触发 repair 孤儿目录 hold 拒绝保护
    for rel_cleanup in (Path("其他") / "ABCD", Path("其他") / "SMALL"):
        shutil.rmtree(dst / rel_cleanup, ignore_errors=True)
    folder_to_fix = next(p for p in dst.rglob("WXYZ-009") if p.is_dir())
    folder_to_fix = next(p for p in dst.rglob("WXYZ-009") if p.is_dir())
    weird = folder_to_fix.with_name("非标准旧目录名")
    folder_to_fix.rename(weird)
    _invoke(["history-rebuild", "--config", str(cfgp), "--yes"])
    repair_dir = ebase / "repair_run_local"
    rc_rep1, _or1, _er1, _ = _invoke(["repair", "--config", str(cfgp), "--json", "--run-dir", str(repair_dir)])
    rep_plan_file = repair_dir / "repair_plan.json"
    renamed_ok = False
    if rc_rep1 == 0 and rep_plan_file.exists():
        rp = json.loads(rep_plan_file.read_text(encoding="utf-8"))
        renames = rp.get("renames") or []
        rc_rep2, _or2, _er2, _ = _invoke(["repair", "--config", str(cfgp), "--yes", "--run-dir", str(repair_dir)])
        if rc_rep2 == 0 and renames:
            expected_dir = dst / renames[0]["parent_rel"] / renames[0]["new_name"]
            renamed_ok = expected_dir.is_dir() and not weird.exists()
    check(rc_rep1 == 0 and renamed_ok, "repair 在本地模式用 LocalClient rename 归一目录并同步历史库")


def _config_init_tests(check, base: Path):
    ibase = base / "init"
    ibase.mkdir(parents=True, exist_ok=True)
    iso_home_dir = (ibase / "home").resolve()
    with IsolatedHome(iso_home_dir):
        for sub in ("src", "dst", "fail"):
            (ibase / sub).mkdir(exist_ok=True)
        out_cfg = ibase / "custom_out.json"
        env_patch = {"OPENLIST_TOKEN": "ENV_TOKEN_SHOULD_NOT_BE_USED"}
        with mock.patch.dict(os.environ, env_patch, clear=False), \
                mock.patch("sys.stdin", io.StringIO("")):
            rc, out, err, code = _invoke([
                "config-init", "--backend", "local", "--output", str(out_cfg),
                "--source-root", str(ibase / "src"), "--dest-root", str(ibase / "dst"),
                "--failed-root", str(ibase / "fail"), "--token", "CLI_TOKEN_SHOULD_NOT_SAVE",
            ])
        saved = json.loads(out_cfg.read_text(encoding="utf-8")) if out_cfg.exists() else {}
        check(rc == 0 and code is None and "token" not in saved and "token_enc" not in saved
              and "base_url" not in saved and saved.get("backend") == "local",
              f"config-init --backend local 非交互不生成/保存 token 或 base_url：rc={rc} err={err[:120]}")
        loaded = Config.load(str(out_cfg), use_env=False)
        check(loaded.backend == "local" and loaded.token == ""
              and loaded.history_db.endswith("mdx_history_local.sqlite3")
              and "spec_cache_local.json" in loaded.spec_cache and "runs-local" in loaded.runs_dir,
              "config-init 本地模式写入本地默认 history/spec/runs-local 且可被 Config.load 读取")
        iso_prefix = str(iso_home_dir)
        check(os.path.normcase(loaded.history_db).startswith(os.path.normcase(iso_prefix))
              and os.path.normcase(str(Path(loaded.runs_dir))).startswith(os.path.normcase(iso_prefix))
              and "local_trash_dir" not in saved and not hasattr(loaded, "local_trash_dir"),
              "config-init 本地默认路径落在隔离 HOME 下且无 local_trash_dir 字段")
        with mock.patch.object(cli, "OpenListClient", side_effect=AssertionError("doctor 不得创建 OpenListClient")), \
                mock.patch.object(cli, "_resolve_ffprobe_for_doctor",
                                  return_value=(True, "mock ffprobe ok", "mock ffprobe ok")), \
                mock.patch.object(system_trash, "check_windows_trash_for_paths", return_value=(True, "ok")), \
                mock.patch.object(system_trash, "check_linux_home_trash", return_value=(True, "ok")):
            rc_doc, _od, _ed, _ = _invoke(["doctor", "--config", str(out_cfg), "--json"])
        check(rc_doc == 0, "config-init 生成的本地配置可直接通过 doctor")

        # config-init --local-trash-dir 已移除（argparse 退出码 2）
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            code_removed = None
            try:
                cli.main(["config-init", "--backend", "local", "--local-trash-dir", str(ibase / "lt")])
            except SystemExit as exc:
                code_removed = exc.code
        check(code_removed == 2, "config-init 不再接受已移除的 --local-trash-dir 参数")

        # config-set-dirs 本地路径校验 + 二次确认
        new_src = ibase / "src_new"
        new_src.mkdir()
        rc_bad, _ob, err_b, _ = _invoke([
            "config-set-dirs", "--config", str(out_cfg), "--source-root", str(ibase / "dst" / "nested"),
            "--confirm-change", PHRASE_CHANGE,
        ])
        check(rc_bad != 0 and Config.load(str(out_cfg), use_env=False).source_root == loaded.source_root,
              "config-set-dirs 本地模式拒绝嵌套目录且不修改配置")
        rc_bad_confirm, _oc, _ec, _ = _invoke([
            "config-set-dirs", "--config", str(out_cfg), "--source-root", str(new_src),
            "--confirm-change", "错误短语",
        ])
        check(rc_bad_confirm != 0, "config-set-dirs 本地模式仍要求准确“确认修改目录”")
        rc_set, _os, err_s, _ = _invoke([
            "config-set-dirs", "--config", str(out_cfg), "--source-root", str(new_src),
            "--confirm-change", PHRASE_CHANGE,
        ])
        check(rc_set == 0 and Config.load(str(out_cfg), use_env=False).source_root == str(new_src.resolve()).replace("\\", "/"),
              f"config-set-dirs 本地校验通过且确认短语正确时可更新：err={err_s[:100]}")

        # 本地交互模式：跳过 OpenList 地址/令牌，只问 6 个本地相关项
        src2 = ibase / "src_i"
        dst2 = ibase / "dst_i"
        src2.mkdir()
        dst2.mkdir()
        out_tty = ibase / "tty_local.json"
        prompts: list[str] = []
        answers = iter([str(src2), str(dst2), "", "", "", ""])
        fake_tty = _FakeLocalTTY("")

        def fake_input(prompt=""):
            prompts.append(str(prompt))
            return next(answers)

        with mock.patch("sys.stdin", fake_tty), mock.patch("builtins.input", side_effect=fake_input), \
                mock.patch("getpass.getpass", side_effect=AssertionError("本地模式不得调用 getpass 索要令牌")):
            rc_tty, _ot, err_tty, _ = _invoke(["config-init", "--backend", "local", "--output", str(out_tty)])
        tty_saved = json.loads(out_tty.read_text(encoding="utf-8")) if out_tty.exists() else {}
        check(rc_tty == 0 and not any("OpenList" in p or "令牌" in p or "地址" in p for p in prompts)
              and "token" not in tty_saved and len(prompts) == 6 and err_tty == "",
              f"config-init --backend local 交互模式跳过地址/令牌询问：rc={rc_tty} prompts={prompts} err={err_tty}")


class _FakeWinApi:
    """注入用 Windows 接口模拟器（绝不触碰真实注册表/Shell）。"""

    def __init__(self) -> None:
        self.guid = "{12345678-aaaa-bbbb-cccc-123456789012}"
        self.drive_type = 3
        self.vol_guid = "\\\\?\\Volume" + self.guid + "\\"
        self.total_bytes = 100 * 1024 * 1024 * 1024
        self.reg: dict[tuple[str, str, str], int] = {}
        self.used = (0, 0)
        self.after: tuple[int, int] | None = None
        self.sh_ret = (0, False)
        self.sh_calls: list[str] = []
        self.query_calls = 0
        self.on_sh: Callable[[str], None] | None = None

    def bkey(self) -> str:
        return rf"Software\Microsoft\Windows\CurrentVersion\Explorer\BitBucket\Volume\{self.guid}"

    @staticmethod
    def pkey() -> str:
        return r"Software\Microsoft\Windows\CurrentVersion\Policies\Explorer"

    def get_drive_type(self, root):
        return self.drive_type

    def get_volume_guid(self, root):
        return self.vol_guid

    def get_volume_total_bytes(self, root):
        return self.total_bytes

    def read_registry_dword(self, hive, key_path, value_name):
        return self.reg.get((hive, key_path, value_name))

    def query_recycle_bin(self, root):
        self.query_calls += 1
        if self.query_calls >= 2 and self.after is not None:
            return self.after
        return self.used

    def sh_file_delete(self, abs_path):
        self.sh_calls.append(abs_path)
        if self.on_sh is not None:
            self.on_sh(abs_path)
        return self.sh_ret


def _windows_system_trash_tests(check, base: Path) -> None:
    api = _FakeWinApi()
    target = "C:\\videos\\big file.mp4"
    mb = 1024 * 1024
    bkey = api.bkey()
    pkey = api.pkey()
    state = {"exists": True}

    def expect_fail(label: str, *, contains: str, precheck_only: bool = False, source_kept: bool = True,
                    used: tuple[int, int] | None = None) -> None:
        before_sh = len(api.sh_calls)
        state["exists"] = True
        if precheck_only:
            api.on_sh = None
        if used is not None:
            api.used = used
            api.query_calls = 0
        try:
            system_trash.move_to_trash_windows(
                target, api=api, platform="win32", measure_fn=_cur_measure["fn"],
                lexists_fn=lambda _p: state["exists"],
            )
            check(False, f"{label}：未抛 SystemTrashError")
        except system_trash.SystemTrashError as exc:
            msg = str(exc)
            check(contains in msg and "保留" in msg, f"{label}：错误信息清晰含原因与保留说明（{msg}）")
        except Exception as exc:
            check(False, f"{label}：抛出非预期异常 {type(exc).__name__}: {exc}")
        if precheck_only:
            check(len(api.sh_calls) == before_sh, f"{label}：预检阶段拦截，未调用 SHFileOperation")
        if source_kept:
            check(state["exists"] is True, f"{label}：源文件保持存在（未永久删除）")

    _cur_measure = {"fn": lambda _p: (100, 1)}

    # 1. NukeOnDelete / NoRecycleFiles / 非固定盘 / UNC / 平台不符
    api.reg = {("HKCU", bkey, "NukeOnDelete"): 1}
    expect_fail("NukeOnDelete=1 拒绝", contains="NukeOnDelete", precheck_only=True)
    api.reg = {("HKCU", pkey, "NoRecycleFiles"): 1}
    expect_fail("HKCU NoRecycleFiles=1 拒绝", contains="NoRecycleFiles", precheck_only=True)
    api.reg = {("HKLM", pkey, "NoRecycleFiles"): 1}
    expect_fail("HKLM NoRecycleFiles=1 拒绝", contains="NoRecycleFiles", precheck_only=True)
    api.reg = {}
    for dtype in (2, 4):
        api.drive_type = dtype
        expect_fail(f"非本地固定磁盘 drive_type={dtype} 拒绝", contains="本地固定磁盘", precheck_only=True)
    api.drive_type = 3
    check(_raises(system_trash.SystemTrashError, lambda: system_trash.move_to_trash_windows(
        r"\\nas\share\a.mp4", api=api, platform="win32")), "UNC 路径预检拒绝")
    check(_raises(system_trash.SystemTrashError, lambda: system_trash.move_to_trash_windows(
        target, api=api, platform="linux")), "非 win32 平台调用 Windows 回收站拒绝")

    # 2. MaxCapacity 精确值 + 边界相等拒绝、小 1 字节通过且参数/源/统计复核正确
    api.reg = {("HKCU", bkey, "MaxCapacity"): 500}
    cap = 500 * mb
    item_count = 3
    item_eq = cap - 4096 * item_count
    _cur_measure["fn"] = lambda _p: (item_eq, item_count)
    expect_fail("MaxCapacity=500MB 边界相等拒绝", contains="剩余容量不足", precheck_only=True)

    api.used = (0, 10)
    item_ok = item_eq - 1
    _cur_measure["fn"] = lambda _p: (item_ok, item_count)
    api.after = (item_ok, 10 + item_count)
    api.query_calls = 0
    api.sh_ret = (0, False)
    state["exists"] = True
    api.on_sh = lambda _p: state.update(exists=False)
    system_trash.move_to_trash_windows(
        target.replace("\\", "/"), api=api, platform="win32",
        measure_fn=_cur_measure["fn"], lexists_fn=lambda _p: state["exists"],
    )
    check(api.sh_calls[-1] == "C:\\videos\\big file.mp4" and not state["exists"] and api.query_calls == 2,
          "预检通过后调用 SHFileOperation 传完整绝对路径且源消失、统计增长判成功")

    # 3. 默认 5% 保守估算 + used 占用计入
    api.reg = {}
    api.total_bytes = 200 * 1024 * mb  # 200 GiB → 5% = 10 GiB
    def_cap = int(api.total_bytes * 0.05)
    _cur_measure["fn"] = lambda _p: (def_cap - 4096, 1)
    expect_fail("无 MaxCapacity 默认 5% 估算且相等边界拒绝", contains="剩余容量不足", precheck_only=True)
    api.after = None
    _cur_measure["fn"] = lambda _p: (def_cap // 2, 1)
    expect_fail("used + item 超 cap 拒绝（计入已占用）", contains="剩余容量不足", precheck_only=True,
                used=(def_cap // 2, 100))

    # 4. RecycleBinSize 策略取 min（MaxCapacity 500MB，策略 20% of 1000MB = 200MB → 用 200MB）
    api.reg = {("HKCU", bkey, "MaxCapacity"): 500, ("HKLM", pkey, "RecycleBinSize"): 20}
    api.total_bytes = 1000 * mb
    _cur_measure["fn"] = lambda _p: (210 * mb, 1)
    expect_fail("RecycleBinSize 策略与 MaxCapacity 取 min", contains="剩余容量不足", precheck_only=True,
                used=(0, 0))
    api.reg = {("HKLM", pkey, "RecycleBinSize"): 0}
    expect_fail("RecycleBinSize=0 视为禁用拒绝", contains="RecycleBinSize", precheck_only=True)

    # 5. SHFileOperation 返回非 0 / 中止 / 源仍在 → 报错保留源
    api.reg = {}
    api.used = (1000, 5)
    api.after = None
    api.query_calls = 0
    api.on_sh = None
    _cur_measure["fn"] = lambda _p: (100, 1)
    api.sh_ret = (5, False)
    state["exists"] = True
    expect_fail("SHFileOperation 返回非 0 报错且源保留", contains="返回码 5")
    api.sh_ret = (0, True)
    expect_fail("SHFileOperation 中止报错且源保留", contains="中止")
    api.sh_ret = (0, False)  # 返回 0 但源仍在
    expect_fail("SHFileOperation 后源仍存在报错", contains="源文件仍存在")

    # 6. 源消失但统计未增长 → 告警「未能确认进入回收站，可能已被永久删除」
    api.used = (5000, 7)
    api.after = (5000, 7)
    api.query_calls = 0
    state["exists"] = True
    api.on_sh = lambda _p: state.update(exists=False)
    api.sh_ret = (0, False)
    try:
        system_trash.move_to_trash_windows(
            target, api=api, platform="win32", measure_fn=_cur_measure["fn"],
            lexists_fn=lambda _p: state["exists"],
        )
        check(False, "统计未增长时应抛告警错误")
    except system_trash.SystemTrashError as exc:
        check("未能确认进入回收站，可能已被永久删除" in str(exc),
              f"统计未增长时上报未确认入站/可能已被永久删除告警：{exc}")

    # 7. 结构体字段/双 NUL/flags 校验（纯 ctypes，跨平台）
    op, from_buf = system_trash._build_delete_shfileop("C:\\dir\\file.mp4")
    chars = ctypes.wstring_at(ctypes.addressof(from_buf), size=len("C:\\dir\\file.mp4") + 2)
    flags = system_trash.WIN32_DELETE_FLAGS
    check(op.wFunc == system_trash.FO_DELETE and chars == "C:\\dir\\file.mp4\0\0" and op.pTo is None
          and op.fFlags == flags and int(op.fAnyOperationsAborted) == 0,
          "SHFILEOPSTRUCTW wFunc=FO_DELETE、pFrom 完整绝对路径双 NUL、pTo=None、中止标志初值 0")
    check(all(flags & f for f in (system_trash.FOF_ALLOWUNDO, system_trash.FOF_NOCONFIRMATION,
                                  system_trash.FOF_NOERRORUI, system_trash.FOF_SILENT))
          and not (flags & system_trash.FOF_WANTNUKEWARNING), "Windows 删除 flags 组合正确且不含 WANTNUKEWARNING")
    if ctypes.sizeof(ctypes.c_void_p) == 8:
        check(system_trash._SHFILEOPSTRUCTW.fFlags.offset == 32
              and system_trash._SHFILEOPSTRUCTW.fAnyOperationsAborted.offset == 36
              and ctypes.sizeof(system_trash._SHFILEOPSTRUCTW) == 56,
              "SHFILEOPSTRUCTW 64 位对齐偏移正确")

    # 8. Windows doctor 非破坏检查辅助函数
    api2 = _FakeWinApi()
    check(system_trash.check_windows_trash_for_paths(["C:\\s", "C:\\d"], api=api2)[0] is True,
          "Windows doctor 回收站检查：固定盘+已启用通过")
    api2.drive_type = 2
    check(system_trash.check_windows_trash_for_paths(["C:\\s"], api=api2)[0] is False,
          "Windows doctor 回收站检查：可移动盘不可用")
    api2.drive_type = 3
    api2.reg = {("HKCU", api2.bkey(), "NukeOnDelete"): 1}
    check(system_trash.check_windows_trash_for_paths(["C:\\s"], api=api2)[0] is False,
          "Windows doctor 回收站检查：NukeOnDelete 关闭不可用")


def _make_lstat_with_overrides(src_path: Path, mode_map: dict[Path, int], dev_shift: int = 10000):
    real_ls = os.lstat
    fake_dev = int(real_ls(src_path).st_dev) + dev_shift

    def _fn(p):
        st = real_ls(p)
        key = Path(p)
        mode = mode_map.get(key, st.st_mode)
        return SimpleNamespace(st_mode=mode, st_dev=fake_dev if key == src_path else st.st_dev, st_size=st.st_size)
    return _fn


def _freedesktop_trash_tests(check, base: Path) -> None:
    # 1. trashinfo 纯函数格式与编码
    fixed_now = datetime(2026, 12, 30, 9, 8, 7)
    raw = "/数据 目录/100% 文件.mp4"
    text = system_trash.build_trashinfo_text(raw, now=fixed_now)
    lines = text.splitlines()
    path_val = lines[1][len("Path="):]
    check(len(lines) == 3 and lines[0] == "[Trash Info]"
          and path_val == urllib.parse.quote(raw, safe="/")
          and "%20" in path_val and "%25" in path_val and urllib.parse.unquote(path_val) == raw,
          ".trashinfo [Trash Info] 头与 Path percent-encoded（空格/中文/%）正确")
    check(lines[2] == "DeletionDate=2026-12-30T09:08:07"
          and re.match(r"^DeletionDate=\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$", lines[2]) is not None,
          ".trashinfo DeletionDate 本地时间格式 YYYY-MM-DDThh:mm:ss 正确")

    ht_xdg = system_trash.get_home_trash_dir(env={"XDG_DATA_HOME": "/xdg/data"}, home=Path("/home/u"))
    ht_def = system_trash.get_home_trash_dir(env={"XDG_DATA_HOME": " "}, home=Path("/home/u"))
    check(ht_xdg == Path("/xdg/data/Trash") and ht_def == Path("/home/u/.local/share/Trash"),
          "Home trash 取 $XDG_DATA_HOME/Trash（未设/空则 ~/.local/share/Trash）")

    # 2. Home trash 真实移动（源消失、内容/mtime 保留、绝对 Path）
    wdir = base / "fd_suite"
    src_dir = wdir / "origin"
    src_dir.mkdir(parents=True)
    ht = wdir / "xdg" / "Trash"
    src1 = src_dir / "movie 中文 50%.mp4"
    src1.write_bytes(b"FD-CONTENT-123")
    os.utime(src1, (1700000000, 1700000000))
    ret1 = system_trash.move_to_trash_freedesktop(src1, home_trash=ht, uid=1234, now=fixed_now)
    f1 = ht / "files" / src1.name
    i1 = ht / "info" / f"{src1.name}.trashinfo"
    ilines1 = i1.read_text(encoding="utf-8").splitlines() if i1.is_file() else []
    expected_abs_path = "Path=" + urllib.parse.quote(Path(os.path.abspath(str(src1))).as_posix(), safe="/")
    check(ret1 == f1 and not src1.exists() and f1.read_bytes() == b"FD-CONTENT-123",
          "freedesktop 移入 home trash 后源消失、files 内容完整")
    check(ilines1 == ["[Trash Info]", expected_abs_path, "DeletionDate=2026-12-30T09:08:07"]
          and int(os.stat(f1).st_mtime) == 1700000000,
          "home trash .trashinfo 为绝对 Path（编码）且文件 mtime 保留、info/files 一一对应")

    # 3. 同名冲突 .1 不覆盖
    src2 = src_dir / src1.name
    src2.write_bytes(b"SECOND")
    ret2 = system_trash.move_to_trash_freedesktop(src2, home_trash=ht, uid=1234)
    check(ret2 is not None and ret2.name == "movie 中文 50%.1.mp4"
          and f1.read_bytes() == b"FD-CONTENT-123" and ret2.read_bytes() == b"SECOND"
          and (ht / "info" / "movie 中文 50%.1.mp4.trashinfo").is_file(),
          "同名冲突生成 <stem>.1 后缀且绝不覆盖回收站已有文件")

    # 4. 目录整体移动 + 空目录直接 rmdir（不建回收项）
    dsrc = src_dir / "adir"
    (dsrc / "nested").mkdir(parents=True)
    (dsrc / "nested" / "inside.mp4").write_bytes(b"DIR-DATA")
    dret = system_trash.move_to_trash_freedesktop(dsrc, home_trash=ht, uid=1234)
    check(dret == ht / "files" / "adir" and not dsrc.exists() and (dret / "nested" / "inside.mp4").read_bytes() == b"DIR-DATA",
          "非空目录整体移入回收站且子结构完整")

    ed = src_dir / "empty_sub"
    ed.mkdir()
    ht_brand_new = wdir / "unused_home_trash" / "Trash"
    eret = system_trash.move_to_trash_freedesktop(ed, home_trash=ht_brand_new, uid=1234)
    check(eret is None and not ed.exists() and not ht_brand_new.exists(),
          "确实为空的目录直接 os.rmdir（无需创建 .trashinfo/files 项）")

    # 5. info 先建失败回滚（源保留、无 files/info 残留）
    src3 = src_dir / "info_fail.mp4"
    src3.write_bytes(b"KEEP")
    ht_if = wdir / "if_trash" / "Trash"
    (ht_if / "files").mkdir(parents=True)
    (ht_if / "info").mkdir(parents=True)
    ok_if_raised = False
    with mock.patch("os.open", side_effect=PermissionError(errno.EACCES, "mock info open denied")):
        ok_if_raised = _raises(system_trash.SystemTrashError,
                               lambda: system_trash.move_to_trash_freedesktop(src3, home_trash=ht_if, uid=1234))
    check(ok_if_raised and src3.read_bytes() == b"KEEP"
          and list((ht_if / "files").iterdir()) == [] and list((ht_if / "info").iterdir()) == [],
          "info 创建失败时抛错回滚：源文件保留、files 与 info 均无残留")

    # 6. 移动失败删除已建 info 保留源
    src4 = src_dir / "move_fail.mp4"
    src4.write_bytes(b"MOVE-FAIL")
    ht_mf = wdir / "mf_trash" / "Trash"
    real_rename = os.rename
    with mock.patch("os.rename", side_effect=lambda s, d: (_ for _ in ()).throw(PermissionError(errno.EACCES, "deny"))
                    if Path(s) == src4 else real_rename(s, d)):
        mf_raised = _raises(system_trash.SystemTrashError,
                            lambda: system_trash.move_to_trash_freedesktop(src4, home_trash=ht_mf, uid=1234))
    check(mf_raised and src4.read_bytes() == b"MOVE-FAIL"
          and list((ht_mf / "files").iterdir()) == [] and list((ht_mf / "info").iterdir()) == [],
          "移动失败后删除刚建 .trashinfo 并保留源文件、无半成品")

    # 7. topdir .Trash / .Trash-<uid> 选择与相对 Path
    top = wdir / "mnt_usb"
    in_top = top / "incoming"
    in_top.mkdir(parents=True)
    ht_unused = wdir / "unused_ht" / "Trash"
    dot_trash = top / ".Trash"
    dot_trash.mkdir(exist_ok=True)

    src_a = in_top / "no_dot_trash.mp4"
    src_a.write_bytes(b"A")
    # .Trash 无 sticky（模拟 0755）→ .Trash-<uid>
    la = _make_lstat_with_overrides(src_a, {dot_trash: stat.S_IFDIR | 0o0755})
    ret_a = system_trash.move_to_trash_freedesktop(src_a, home_trash=ht_unused, topdir=top, uid=1001, lstat_fn=la)
    info_a = (top / ".Trash-1001" / "info" / f"{src_a.name}.trashinfo").read_text(encoding="utf-8").splitlines()[1]
    check(ret_a == top / ".Trash-1001" / "files" / src_a.name and ret_a.read_bytes() == b"A"
          and info_a == f"Path=incoming/{urllib.parse.quote(src_a.name, safe='/')}"
          and not info_a.startswith("Path=/") and ".." not in urllib.parse.unquote(info_a),
          ".Trash 无 sticky bit 时使用 .Trash-<uid> 且 Path 写不带前导 / 的相对路径编码")

    # sticky + 可写 → .Trash/<uid>
    src_b = in_top / "sticky_ok.mp4"
    src_b.write_bytes(b"B")
    lb = _make_lstat_with_overrides(src_b, {dot_trash: stat.S_IFDIR | 0o1777})
    rb = system_trash.move_to_trash_freedesktop(src_b, home_trash=ht_unused, topdir=top, uid=1002, lstat_fn=lb)
    check(rb is not None and rb.parent.parent == dot_trash / "1002" and rb.is_file() and not src_b.exists(),
          ".Trash 为带 sticky 的可写目录时选择 .Trash/<uid>")

    # 符号链接 .Trash → 跳过
    src_c = in_top / "dot_symlink.mp4"
    src_c.write_bytes(b"C")
    lc = _make_lstat_with_overrides(src_c, {dot_trash: stat.S_IFLNK | 0o777})
    rc = system_trash.move_to_trash_freedesktop(src_c, home_trash=ht_unused, topdir=top, uid=1003, lstat_fn=lc)
    check(rc is not None and rc.parent.parent.name == ".Trash-1003", ".Trash 是符号链接时跳过并用 .Trash-<uid>")

    # .Trash 不可写（access_fn 注入 False）→ 跳过
    src_d = in_top / "dot_no_write.mp4"
    src_d.write_bytes(b"D")
    ld = _make_lstat_with_overrides(src_d, {dot_trash: stat.S_IFDIR | 0o1777})
    rd = system_trash.move_to_trash_freedesktop(
        src_d, home_trash=ht_unused, topdir=top, uid=1004, lstat_fn=ld,
        access_fn=lambda p, flags: False if Path(p) == dot_trash else os.access(p, flags),
    )
    check(rd is not None and rd.parent.parent.name == ".Trash-1004", ".Trash 不可写时跳过并用 .Trash-<uid>")

    # find_mount_topdir 按 st_dev 查挂载根（路径键用 abspath 解析后的真实 Path，跨 Windows/Linux 一致）
    f_file = Path(os.path.abspath("/mnt/usb/file.mp4"))
    f_usb = f_file.parent
    f_mnt = f_usb.parent
    f_root = f_mnt.parent
    fake_lstat_nodes = {
        f_file: SimpleNamespace(st_mode=stat.S_IFREG | 0o644, st_dev=42),
        f_usb: SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_dev=42),
        f_mnt: SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_dev=1),
        f_root: SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_dev=1),
    }
    mp = system_trash.find_mount_topdir(f_file, lstat_fn=lambda p: fake_lstat_nodes[Path(p)])
    check(mp == f_usb, "find_mount_topdir 从文件目标按 st_dev 向上定位挂载根 topdir")

    # 8. topdir 全不可用回退 home trash 跨设备复制（os.rename EXDEV）文件+目录成功
    src_e = in_top / "fallback.mp4"
    src_e.write_bytes(b"FALLBACK-BYTES-12345")
    (top / ".Trash-1005").write_text("file blocks dir", encoding="utf-8")
    le = _make_lstat_with_overrides(src_e, {dot_trash: stat.S_IFDIR | 0o0755})
    ht_fb = wdir / "fb_home" / "Trash"

    def _exdev_for(target: Path):
        def _r(s, d):
            if Path(s) == target:
                raise OSError(errno.EXDEV, "EXDEV (mock)")
            return real_rename(s, d)
        return _r

    with mock.patch("os.rename", side_effect=_exdev_for(src_e)):
        ret_e = system_trash.move_to_trash_freedesktop(src_e, home_trash=ht_fb, topdir=top, uid=1005, lstat_fn=le)
    check(ret_e == ht_fb / "files" / src_e.name and ret_e.read_bytes() == b"FALLBACK-BYTES-12345" and not src_e.exists()
          and ("Path=" + urllib.parse.quote(Path(os.path.abspath(str(src_e))).as_posix(), safe="/"))
          in (ht_fb / "info" / f"{src_e.name}.trashinfo").read_text(encoding="utf-8"),
          "topdir 均不可用回退 home trash 跨设备复制成功、Path 绝对路径、源删除")

    src_ed = in_top / "dir_fb"
    (src_ed / "sub").mkdir(parents=True)
    (src_ed / "sub" / "f.bin").write_bytes(b"DIR-FB-DATA")
    (top / ".Trash-1006").write_text("x", encoding="utf-8")
    le6 = _make_lstat_with_overrides(src_ed, {dot_trash: stat.S_IFDIR | 0o0755})
    ht_fb6 = wdir / "fb_home6" / "Trash"
    with mock.patch("os.rename", side_effect=_exdev_for(src_ed)):
        ret_e6 = system_trash.move_to_trash_freedesktop(src_ed, home_trash=ht_fb6, topdir=top, uid=1006, lstat_fn=le6)
    check(ret_e6 is not None and (ret_e6 / "sub" / "f.bin").read_bytes() == b"DIR-FB-DATA" and not src_ed.exists(),
          "跨设备目录通过 copytree 复制并校验后落位删源")

    # 9. 复制中途失败（文件 & 目录）：源保留、无残留 info/半成品
    src_p = in_top / "partial.bin"
    src_p.write_bytes(b"0123456789ABCDEFGHIJ")
    (top / ".Trash-1007").write_text("x", encoding="utf-8")
    lp = _make_lstat_with_overrides(src_p, {dot_trash: stat.S_IFDIR | 0o0755})
    ht_p = wdir / "p_home" / "Trash"

    def _partial_write(fin, fout, _len=0):
        fout.write(fin.read(4))
        fout.flush()
        raise OSError(errno.ENOSPC, "mock ENOSPC")

    with mock.patch("os.rename", side_effect=_exdev_for(src_p)), \
            mock.patch("shutil.copyfileobj", side_effect=_partial_write):
        pf_raised = _raises(system_trash.SystemTrashError, lambda: system_trash.move_to_trash_freedesktop(
            src_p, home_trash=ht_p, topdir=top, uid=1007, lstat_fn=lp))
    check(pf_raised and src_p.read_bytes() == b"0123456789ABCDEFGHIJ"
          and list((ht_p / "files").iterdir()) == [] and list((ht_p / "info").iterdir()) == [],
          "跨设备文件复制中途失败：源完整保留、回收站 info/files 无残留半成品")

    src_pd = in_top / "dir_partial"
    src_pd.mkdir()
    (src_pd / "f1.bin").write_bytes(b"1111")
    (src_pd / "f2.bin").write_bytes(b"2222")
    (top / ".Trash-1008").write_text("x", encoding="utf-8")
    lpd = _make_lstat_with_overrides(src_pd, {dot_trash: stat.S_IFDIR | 0o0755})
    ht_pd = wdir / "pd_home" / "Trash"
    real_c2 = shutil.copy2

    def _fail_second_c2(s, d, *a, **kw):
        if Path(s).name == "f2.bin":
            raise OSError(errno.EIO, "mock dir copy fail")
        return real_c2(s, d, *a, **kw)

    with mock.patch("os.rename", side_effect=_exdev_for(src_pd)), \
            mock.patch("shutil.copy2", side_effect=_fail_second_c2):
        pd_raised = _raises(system_trash.SystemTrashError, lambda: system_trash.move_to_trash_freedesktop(
            src_pd, home_trash=ht_pd, topdir=top, uid=1008, lstat_fn=lpd))
    check(pd_raised and (src_pd / "f1.bin").read_bytes() == b"1111" and (src_pd / "f2.bin").read_bytes() == b"2222"
          and list((ht_pd / "files").iterdir()) == [] and list((ht_pd / "info").iterdir()) == [],
          "跨设备目录复制中途失败：源目录保留且无回收站副本/info 残留")

    # 10. 复制成功但删源失败：回滚回收站副本、保留源并报错
    src_ds = in_top / "del_src_fail.bin"
    src_ds.write_bytes(b"SOURCE-KEEP")
    (top / ".Trash-1009").write_text("x", encoding="utf-8")
    lds = _make_lstat_with_overrides(src_ds, {dot_trash: stat.S_IFDIR | 0o0755})
    ht_ds = wdir / "ds_home" / "Trash"
    real_unlink = os.unlink
    with mock.patch("os.rename", side_effect=_exdev_for(src_ds)), \
            mock.patch("os.unlink", side_effect=lambda p, *a, **kw: (_ for _ in ()).throw(PermissionError(errno.EACCES, "no del"))
                       if Path(p) == src_ds else real_unlink(p, *a, **kw)):
        ds_raised = _raises(system_trash.SystemTrashError, lambda: system_trash.move_to_trash_freedesktop(
            src_ds, home_trash=ht_ds, topdir=top, uid=1009, lstat_fn=lds))
    check(ds_raised and src_ds.read_bytes() == b"SOURCE-KEEP"
          and list((ht_ds / "files").iterdir()) == [] and list((ht_ds / "info").iterdir()) == [],
          "跨设备复制后删源失败：报错并回滚回收站副本、保留源文件")

    # 11. Home trash 不可写/不可用（同设备 & 跨设备回退）拒绝且源保留
    src_u = in_top / "home_blocked.bin"
    src_u.write_bytes(b"DO-NOT-ERASE")
    ht_blocked = wdir / "blocked_ht"
    ht_blocked.mkdir()
    (ht_blocked / "info").write_text("file blocks info dir", encoding="utf-8")
    lu_same = _make_lstat_with_overrides(src_u, {}, dev_shift=0)
    check(_raises(system_trash.SystemTrashError, lambda: system_trash.move_to_trash_freedesktop(
        src_u, home_trash=ht_blocked, topdir=top, uid=1011, lstat_fn=lu_same))
        and src_u.read_bytes() == b"DO-NOT-ERASE",
        "Home trash 不可用（同设备）拒绝删除且源文件保留")

    (top / ".Trash-1012").write_text("x", encoding="utf-8")
    lu_cross = _make_lstat_with_overrides(src_u, {dot_trash: stat.S_IFDIR | 0o0755}, dev_shift=77777)
    check(_raises(system_trash.SystemTrashError, lambda: system_trash.move_to_trash_freedesktop(
        src_u, home_trash=ht_blocked, topdir=top, uid=1012, lstat_fn=lu_cross))
        and src_u.read_bytes() == b"DO-NOT-ERASE",
        "Home trash 与 topdir 回收站均不可用（跨设备回退失败）拒绝且源文件保留")

    # 12. check_linux_home_trash doctor 检查辅助函数
    ok_ht1, _m1 = system_trash.check_linux_home_trash(home_trash=ht)
    ok_ht2, m2 = system_trash.check_linux_home_trash(home_trash=ht_blocked)
    check(ok_ht1 is True and ok_ht2 is False and ("不可写" in m2 or "不是目录" in m2 or "权限" in m2),
          "check_linux_home_trash 正确区分可用与权限不足/非目录（非破坏）")


def _platform_dispatch_tests(check, base: Path) -> None:
    f = base / "dispatch_keep.txt"
    f.write_text("keep", encoding="utf-8")
    for plat in ("darwin", "unknown-os"):
        ok = _raises(system_trash.SystemTrashError, lambda p=plat: system_trash.move_to_trash(f, platform=p))
        check(ok and f.read_text(encoding="utf-8") == "keep", f"不支持平台 {plat} 拒绝删除并保留源文件")

    d = base / "dispatch_keep_empty"
    d.mkdir(exist_ok=True)
    check(_raises(system_trash.SystemTrashError, lambda: system_trash.move_to_trash(d, platform="darwin"))
          and d.is_dir(), "不支持平台连空目录也不删除，报错保留")

    # Linux 统一入口在临时 XDG_DATA_HOME 下真实执行（不碰真实 HOME/真实回收站）
    with tempfile.TemporaryDirectory(prefix="mdx_xdg_real_") as td:
        xdg = Path(td) / "xdg_data"
        s = Path(td) / "entry.mp4"
        s.write_bytes(b"ENTRY")
        with mock.patch.dict(os.environ, {"XDG_DATA_HOME": str(xdg), "HOME": td}, clear=False), \
                mock.patch.object(system_trash, "find_mount_topdir", return_value=Path(td)):
            system_trash.move_to_trash(s, platform="linux")
        check(not s.exists() and (xdg / "Trash" / "files" / "entry.mp4").read_bytes() == b"ENTRY"
              and (xdg / "Trash" / "info" / "entry.mp4.trashinfo").is_file(),
              "统一入口 platform=linux 按 XDG_DATA_HOME 真实执行 freedesktop 回收")

    # Windows 真机自测绝不真实调用 SHFileOperation：本组所有 Windows 用例均使用注入 _FakeWinApi 完成
    migrated = config_module.prepare_config_document({
        "backend": "local", "local_trash_dir": str(base / "legacy_lt"),
        "profiles": {"p": {"local_trash_dir": str(base / "legacy_lt2")}},
    })
    check("local_trash_dir" not in migrated and "local_trash_dir" not in migrated.get("profiles", {}).get("p", {}),
          "配置保存/迁移时清理残留 local_trash_dir 字段（顶层与 profiles）")


def _run_local_mode_test(check):
    with tempfile.TemporaryDirectory() as td:
        base = Path(td).resolve()
        home = base / "home"
        with IsolatedHome(home):
            old_ad = config_module.AD_VIDEO_MAX_BYTES
            old_active = os.environ.get("MDX_SELFTEST_ACTIVE")
            config_module.AD_VIDEO_MAX_BYTES = 0
            os.environ["MDX_SELFTEST_ACTIVE"] = "1"
            try:
                _config_validation_tests(check, base)
                _client_and_trash_tests(check, base)
                _probe_local_tests(check, base)
                _history_isolation_tests(check, base)
                _doctor_tests(check, base)
                _cli_and_e2e_tests(check, base)
                _config_init_tests(check, base)
                _windows_system_trash_tests(check, base)
                _freedesktop_trash_tests(check, base)
                _platform_dispatch_tests(check, base)
            finally:
                config_module.AD_VIDEO_MAX_BYTES = old_ad
                if old_active is None:
                    os.environ.pop("MDX_SELFTEST_ACTIVE", None)
                else:
                    os.environ["MDX_SELFTEST_ACTIVE"] = old_active
