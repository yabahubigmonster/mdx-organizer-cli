"""MDx整理工具命令行入口：番号识别、归档计划、执行、复核与维护。"""
from __future__ import annotations

import argparse
import contextlib
import copy
import getpass
import json
import math
import os
import re
import signal
import sys
import tempfile
import threading
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any

from . import __version__, system_trash, task_summary
from . import config as config_module
from .config import (
    AD_VIDEO_MAX_BYTES,
    CATEGORY_DIRS,
    DEFAULT_THRESHOLD_BYTES,
    FOLDER_VERSION_LABELS,
    REPAIR_VERSION,
    Config,
    ConfigError,
    default_config_path,
    explicit_config_path,
    normalize_folder_pattern,
    normalize_folder_version,
    parse_below_gib_bytes,
    parse_folder_version_rules,
    prepare_config_document,
    read_config_document,
    resolve_config_path,
    save_config_document,
)
from .executor import PlanExecutor, validate_plan_compatibility
from .ffprobe import FfprobeResolution, resolve_ffprobe
from .history import HistoryDB, prepare_history_dest_change, reset_history_db
from .local_client import LocalClient
from .locking import RunDirLock
from .naming import (
    VIDEO_EXTS,
    folder_name_for,
    parse_media_name,
    resolve_category,
    series_prefix,
    split_ext,
)
from .openlist import FatalAbort, OpenListClient
from .planner import (
    FAILED_REASON_LABELS,
    build_plan,
    classify_rows,
    is_below_ad_video,
    is_below_threshold_video,
    write_plan_csv,
)
from .privacy import (
    append_exec_report,
    audit_public,
    display_path,
    find_public,
    history_public,
    is_env_enabled,
    plan_summary_public,
    prune_public,
    purge_public,
    redact_url_credentials,
    repair_plan_public,
    repair_summary_public,
    resolve_privacy,
    safe_error,
    scrub_obj,
    scrub_secrets,
    status_public,
    write_plan_report,
    write_repair_report,
)
from .probe import PROBE_ERROR_REASONS, SpecCache, probe_rows
from .rebuild_scan import default_snapshot_path, load_scan_snapshot, write_scan_snapshot
from .repair import _scan_terminal_folders, build_repair_plan, execute_repair
from .scanner import fetch_folder_files, scan_sources, scan_target_parents
from .secret_store import unprotect_secret
from .selftest import run_selftest
from .targeted import find_by_number, purge_dest, validate_purge_rel_path
from .tgto_sync import (
    group_id_problem,
    list_manual_groups,
    should_trigger_tgto_sync,
    trigger_strm_sync,
    write_sync_result,
)
from .verifier import audit_ltx, find_duplicate_size_groups, prune_small_ltx

GIB = 1024 ** 3
CONFIRM_PRUNE_PHRASE = "确认清理已整理目录"
CONFIRM_PURGE_PHRASE = "确认删除已整理文件"
PRUNE_WARNING_LINE = "警告：这是对已整理目录的删除操作，删除有风险，别拿一时圣贤当永久！！！"
PRUNE_WARNING_LINES = (
    PRUNE_WARNING_LINE,
    "视频及其外挂字幕会移入 123 云盘回收站（不永久删除，可在回收站恢复）",
    "本命令为单次清理，不写入/不保留任何阈值设置，不要当作永久规则",
)
PURGE_WARNING_LINES = (
    PRUNE_WARNING_LINE,
    "将调用 OpenList 删除接口（fs/remove）删除目标文件与目录；是否进入云盘回收站取决于云盘/OpenList 设置，"
    "请自行确认可恢复性（本命令不执行永久删除）",
    "本命令为单次定向删除，不写入/不保留任何规则设置",
)


def _print_purge_warning(*, to_stderr: bool = False, local_mode: bool = False) -> None:
    """purge 醒目警告：扫描/执行前打印；--json 模式写 stderr 保持 stdout 纯 JSON。"""
    stream = sys.stderr if to_stderr else sys.stdout
    lines = list(PURGE_WARNING_LINES)
    if local_mode:
        lines[1] = "本地直连模式：目标移入系统回收站（空目录直接移除；预检/容量/权限失败即拒绝并保留文件，绝不静默永久删）"
    print("!" * 61, file=stream)
    for line in lines:
        print(line, file=stream)
    print("!" * 61, file=stream)


def _print_prune_warning(*, to_stderr: bool = False, local_mode: bool = False) -> None:
    """prune-small 醒目警告：扫描/执行前打印；--json 模式写 stderr 以保持 stdout 为纯 JSON。"""
    stream = sys.stderr if to_stderr else sys.stdout
    lines = list(PRUNE_WARNING_LINES)
    if local_mode:
        lines[1] = "本地直连模式：视频及字幕移入系统回收站（预检/容量/权限失败即拒绝并保留文件，绝不静默永久删）"
    print("!" * 64, file=stream)
    for line in lines:
        print(line, file=stream)
    print("!" * 64, file=stream)


def _resolve_effective_threshold(cfg: Config, raw_below_gib) -> tuple[int, str]:
    """解析本次生效的可选低阈值与来源（cli/config/off）；不修改配置文件。"""
    if raw_below_gib is not None:
        below = parse_below_gib_bytes(raw_below_gib)
        return below, ("cli" if below > 0 else "off")
    value = int(cfg.threshold_bytes or 0)
    return value, ("config" if value > 0 else "off")


def _fmt_count_gib(count, gib) -> str:
    """条数用整数、体积保留 2 位小数 + GiB。"""
    try:
        c = int(count or 0)
    except (TypeError, ValueError):
        c = 0
    try:
        g = float(gib or 0)
    except (TypeError, ValueError):
        g = 0.0
    return f"{c} 条，{g:.2f} GiB"


def _fmt_int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _plan_skip_gib(plan_obj: dict) -> float:
    return sum(_fmt_int(r.get("size")) for r in (plan_obj.get("rows") or [])
               if r.get("action") == "skip") / GIB


def _plan_replace_gib(plan_obj: dict) -> float:
    return sum(_fmt_int(it.get("size")) for it in (plan_obj.get("replacement_items") or [])) / GIB


def _format_probe_unknown_breakdown(reasons: dict | None) -> str:
    """把 probe_unknown_reasons 格式化为固定顺序的中文标签分项（供计划终端输出）。"""
    counts = reasons or {}
    parts: list[str] = []
    for key in PROBE_ERROR_REASONS:
        try:
            count = int(counts.get(key) or 0)
        except (TypeError, ValueError):
            count = 0
        if count > 0:
            parts.append(f"{FAILED_REASON_LABELS.get(key, key)} {count}")
    return "、".join(parts)


def _format_probe_review_line(s: dict) -> str:
    """格式化计划输出的「规格探测人工复核」行；无需展示时返回空串。"""
    if not (s.get("resolution_manual_count") or s.get("probe_unknown_count")):
        return ""
    suffix = "列入识别失败迁入" if s.get("failed_root") else "列入识别失败原地加前缀保留"
    breakdown = _format_probe_unknown_breakdown(s.get("probe_unknown_reasons"))
    breakdown_text = f"（{breakdown}）" if breakdown else ""
    return (f"规格探测人工复核：分辨率无法分档 {s.get('resolution_manual_count', 0)} 条；"
            f"探测失败/未知 {s.get('probe_unknown_count', 0)} 条{breakdown_text}（均已{suffix}）")


def _record_plan_metrics(s: dict, plan_obj: dict) -> None:
    task_summary.add("文件总数", _fmt_count_gib(s.get("total_files"), s.get("total_GiB")))
    task_summary.add("待归档", _fmt_count_gib(s.get("archive_count"), s.get("archive_GiB")))
    task_summary.add("待回收", _fmt_count_gib(s.get("trash_count"), s.get("trash_GiB")))
    task_summary.add("广告小视频剔除",
                     _fmt_count_gib(s.get("ad_excluded_count", 0), s.get("ad_excluded_GiB", 0)))
    task_summary.add("低阈值剔除",
                     _fmt_count_gib(s.get("below_threshold_count", 0), s.get("below_threshold_GiB", 0)))
    task_summary.add("识别失败", _fmt_count_gib(s.get("failed_count", 0), s.get("failed_GiB", 0)))
    task_summary.add("更优替换",
                     _fmt_count_gib(s.get("replacement_count", 0), _plan_replace_gib(plan_obj)))
    task_summary.add("人工复核", _fmt_int(s.get("hold_count")))
    task_summary.add("跳过", _fmt_count_gib(s.get("skip_count"), _plan_skip_gib(plan_obj)))


def _record_plan_preview_metrics(s: dict, plan_obj: dict) -> None:
    task_summary.add("待归档", _fmt_count_gib(s.get("archive_count"), s.get("archive_GiB")))
    task_summary.add("待回收", _fmt_count_gib(s.get("trash_count"), s.get("trash_GiB")))
    task_summary.add("广告小视频剔除",
                     _fmt_count_gib(s.get("ad_excluded_count", 0), s.get("ad_excluded_GiB", 0)))
    task_summary.add("迁入识别失败", _fmt_count_gib(s.get("failed_count", 0), s.get("failed_GiB", 0)))
    task_summary.add("人工复核", _fmt_int(s.get("hold_count")))
    task_summary.add("跳过", _fmt_count_gib(s.get("skip_count"), _plan_skip_gib(plan_obj)))


def _record_exec_metrics(summary: dict) -> None:
    c = summary.get("counts") or {}
    task_summary.add("归档完成",
                     f"{_fmt_int(c.get('archive_files_done'))}/{_fmt_int(c.get('archive_files_total'))}")
    task_summary.add("回收完成", f"{_fmt_int(c.get('trash_done'))}/{_fmt_int(c.get('trash_total'))}")
    ad_done = _fmt_int(c.get("ad_excluded_trash_done",
                             summary.get("ad_excluded_trash_done", 0)))
    ad_total = _fmt_int(c.get("ad_excluded_trash_total",
                              summary.get("ad_excluded_trash_count", 0)))
    ad_bytes = _fmt_int(c.get("ad_excluded_trash_bytes",
                              summary.get("ad_excluded_trash_bytes", 0)))
    ad_gib = float(summary.get("ad_excluded_trash_GiB",
                               c.get("ad_excluded_trash_GiB", 0)) or 0)
    task_summary.add("广告小视频剔除（固定 50 MiB）",
                     f"{ad_done}/{ad_total}，{ad_bytes} B，{ad_gib:.2f} GiB")
    task_summary.add("识别失败迁入", f"{_fmt_int(c.get('failed_done'))}/{_fmt_int(c.get('failed_total'))}")
    bt_done = _fmt_int(c.get("below_threshold_trash_done",
                             summary.get("below_threshold_trash_done", 0)))
    bt_total = _fmt_int(c.get("below_threshold_trash_total",
                              summary.get("below_threshold_trash_count", 0)))
    bt_bytes = _fmt_int(c.get("below_threshold_trash_bytes",
                              summary.get("below_threshold_trash_bytes", 0)))
    bt_gib = float(summary.get("below_threshold_trash_GiB",
                               c.get("below_threshold_trash_GiB", 0)) or 0)
    task_summary.add("低阈值剔除", f"{bt_done}/{bt_total}，{bt_bytes} B，{bt_gib:.2f} GiB")
    task_summary.add("更优替换", f"{_fmt_int(c.get('replace_done'))}/{_fmt_int(c.get('replace_total'))}")
    task_summary.add("错误数", len(summary.get("errors") or []))
    task_summary.add("警告数", len(summary.get("warnings") or []))


def _add_privacy(p):
    p.add_argument("--privacy", action="store_true",
                   help="隐私模式：终端输出脱敏（保留番号/分类/属性/大小/原因/序号），本地运行目录的 plan/actions/report 仍保留完整明细")


def _add_tgto_sync(p):
    group = p.add_mutually_exclusive_group()
    group.add_argument(
        "--tgto-sync-strm", dest="tgto_sync_strm", action="store_true", default=None,
        help="本次整理有新增/替换时强制触发 TgtoDrive 指定同步组的立即同步（覆盖配置开关；默认按配置）"
             "（遗留功能，已停止维护）",
    )
    group.add_argument(
        "--no-tgto-sync-strm", dest="tgto_sync_strm", action="store_false", default=None,
        help="本次强制不触发 TgtoDrive 指定同步组的立即同步（覆盖配置开关）"
             "（遗留功能，已停止维护）",
    )


def _privacy_enabled(args, cfg=None, run_privacy=None):
    return resolve_privacy(bool(getattr(args, "privacy", False)), cfg=cfg,
                           run_privacy=run_privacy)


def _run_plan_privacy(run_dir: Path):
    for fn in ("plan.json", "repair_plan.json", "exec_summary.json"):
        p = Path(run_dir) / fn
        if p.exists():
            try:
                obj = json.loads(p.read_text(encoding="utf-8"))
                if "privacy" in obj:
                    return bool(obj.get("privacy"))
            except Exception:
                pass
    return None


def _best_effort_privacy(args) -> bool:
    if bool(getattr(args, "privacy", False)) or is_env_enabled():
        return True
    try:
        cfg = Config.load(getattr(args, "config", None), profile=getattr(args, "profile", None))
        if cfg.privacy:
            return True
    except Exception:
        pass
    for attr in ("plan", "run_dir"):
        val = getattr(args, attr, None)
        if val:
            p = Path(str(val)).expanduser()
            if p.is_file():
                p = p.parent
            rp = _run_plan_privacy(p)
            if rp is not None:
                return rp
    return False


def _print(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def _known_secrets(args=None, cfg=None) -> list[str]:
    """收集当前可能出现的真实令牌（环境变量/显式配置/默认新配置），用于输出脱敏。"""
    vals: list[str] = []

    def add(v):
        s = str(v or "")
        if s and s not in vals:
            vals.append(s)

    def add_decrypted(enc):
        if enc:
            try:
                add(unprotect_secret(str(enc)))
            except Exception:
                pass

    if cfg is not None:
        add(getattr(cfg, "token", ""))
        add(getattr(cfg, "tgto_token", ""))
    add(os.environ.get("OPENLIST_TOKEN"))
    add(os.environ.get("TGTODRIVE_TOKEN"))
    try:
        path = explicit_config_path(getattr(args, "config", None) if args is not None else None)
        if path is None:
            path = default_config_path()
        if path.exists():
            raw = read_config_document(path)
            add(raw.get("token"))
            add_decrypted(raw.get("token_enc"))
            add(raw.get("tgto_token"))
            add_decrypted(raw.get("tgto_token_enc"))
            profs = raw.get("profiles")
            if isinstance(profs, dict):
                for v in profs.values():
                    if isinstance(v, dict):
                        add(v.get("token"))
                        add_decrypted(v.get("token_enc"))
                        add(v.get("tgto_token"))
                        add_decrypted(v.get("tgto_token_enc"))
    except Exception:
        pass
    return vals


def _redact(text, secrets=None, args=None, cfg=None) -> str:
    vals = list(secrets or [])
    if args is not None or cfg is not None:
        vals.extend(_known_secrets(args=args, cfg=cfg))
    return scrub_secrets(text, secrets=vals)


def make_client(cfg: Config) -> Any:
    """客户端工厂：backend=local 用原生本地直连，否则用 OpenListClient（绝不触网于本地模式）。"""
    if getattr(cfg, "backend", "openlist") == "local":
        return LocalClient(cfg)
    return OpenListClient(cfg)


def _open_history_read(cfg: Config):
    if not cfg.history_db:
        return None
    try:
        return HistoryDB.open_existing(cfg.history_db, backend=cfg.backend)
    except Exception as exc:
        raise ConfigError(f"打开历史库失败 {cfg.history_db}: {exc}") from exc


def _open_history_write(cfg: Config):
    if not cfg.history_db:
        return None
    try:
        return HistoryDB(cfg.history_db, backend=cfg.backend)
    except Exception as exc:
        raise ConfigError(f"打开历史库失败 {cfg.history_db}: {exc}") from exc


def _add_config(p):
    p.add_argument("--config", default=None, help="配置文件路径（默认 ~/.config/mdx-tool/config.json 或环境变量）")
    p.add_argument("--profile", default=None, help="配置 profile 名称（如 bt）")


def cmd_selftest(_args):
    return run_selftest()


def cmd_parse(args):
    ltx_suffix = bool(getattr(args, "ltx", False))
    parent_name = str(getattr(args, "parent_name", "") or "")
    source_dirs = list(getattr(args, "source_dir", None) or [])
    forced_version = getattr(args, "folder_version", None)
    try:
        cfg = Config.load(getattr(args, "config", None), profile=getattr(args, "profile", None))
    except Exception:
        if getattr(args, "config", None) or getattr(args, "profile", None):
            raise
        cfg = None
    privacy = _privacy_enabled(args, cfg=cfg)
    out = []
    for idx, name in enumerate(args.names, 1):
        r = parse_media_name(name, ltx_suffix=ltx_suffix, parent_name=parent_name,
                             source_dirs=source_dirs, forced_version=forced_version)
        num = r["number"]
        category, hold_reason = resolve_category(r) if num else (None, None)
        prefix = series_prefix(num) if num and category == "其他" else None
        parent_rel = (f"其他/{prefix}" if category == "其他" else category) if category else None
        folder = folder_name_for(num, mosaic=r["mosaic"], subtitle=bool(r["subtitle"])) if num else None
        item = {
            "source": f"#{idx}" if privacy else name,
            "number": num,
            "category": category,
            "hold_reason": hold_reason,
            "series_prefix": prefix,
            "folder": folder,
            "folder_rel": f"{parent_rel}/{folder}" if parent_rel and folder else None,
            "target_name": r["target_name"],
            "kind": r["kind"],
            "mosaic": r["mosaic"],
            "version_tier": r.get("version_tier"),
            "version_label": r.get("version_label"),
            "version_source": r.get("version_source"),
            "subtitle": r["subtitle"],
            "part": r["part"],
            "version_suffix": r["version_suffix"],
            "attributes": r["attributes"],
            "domestic": bool(r.get("domestic")),
            "domestic_reasons": list(r.get("domestic_reasons") or []),
        }
        if privacy:
            item["folder"] = "已隐藏"
            item["folder_rel"] = "已隐藏"
            item["target_name"] = "已隐藏"
        out.append(item)
    if out:
        task_summary.add("番号", ",".join(str(r.get("number") or "未识别") for r in out))
        task_summary.add("分类", ",".join(str(r.get("category") or "HOLD") for r in out))
        if not privacy:
            names = [str(r.get("target_name") or "") for r in out if r.get("target_name")]
            if names:
                task_summary.note("目标名：" + "；".join(names))
    if args.json:
        _print(out)
    else:
        for r in out:
            if privacy:
                print(f"{r['source']}\n  番号={r['number']}  分类={r['category'] or 'HOLD'}  "
                      f"kind={r['kind']}  mosaic={r['mosaic'] or '无'}  subtitle={r['subtitle']}  part={r['part']}"
                      f"  国产={r['domestic']}  version_source={r.get('version_source')}")
            else:
                print(f"{r['source']}\n  番号={r['number']}  分类={r['category'] or 'HOLD'}  "
                      f"目标目录={r['folder_rel']}  目标名={r['target_name']}  "
                      f"kind={r['kind']}  mosaic={r['mosaic'] or '无'}  subtitle={r['subtitle']}  part={r['part']}"
                      f"  国产={r['domestic']}")
    return 0


def _resolve_ffprobe(cfg: Config) -> FfprobeResolution:
    resolved = resolve_ffprobe(cfg.ffprobe_path)
    if not resolved.ok:
        raise ConfigError(resolved.error_message())
    return resolved


def _open_spec_cache(cfg: Config, privacy: bool = False):
    if not cfg.spec_cache:
        return None
    try:
        cache = SpecCache(cfg.spec_cache)
    except Exception as exc:
        raise ConfigError(f"打开规格缓存失败 {cfg.spec_cache}: {exc}") from exc
    if cache.load_warning:
        if privacy:
            print("      规格缓存提示：缓存读取异常，已忽略旧缓存重建（详情已隐藏）", flush=True)
        else:
            print(f"      规格缓存提示：{cache.load_warning}（将忽略旧缓存重建）", flush=True)
    return cache


def cmd_plan(args):
    task_summary.set_stage("加载配置")
    cfg = Config.load(args.config, profile=args.profile)
    threshold_bytes, threshold_source = _resolve_effective_threshold(cfg, getattr(args, "below_gib", None))
    cfg.threshold_bytes = threshold_bytes
    privacy = _privacy_enabled(args, cfg=cfg)
    probe_enabled = bool(cfg.probe_specs and not getattr(args, "no_probe", False))
    ffprobe_info = ""
    if probe_enabled:
        # 计划开始前先校验 ffprobe 可用，并固定本次实际使用的可执行文件路径，避免后续重复解析/回退不一致
        resolved_ffprobe = _resolve_ffprobe(cfg)
        cfg.ffprobe_path = resolved_ffprobe.path
        ffprobe_info = resolved_ffprobe.privacy_detail() if privacy else resolved_ffprobe.detail()
    client = make_client(cfg)
    task_summary.set_stage("扫描源目录")
    if privacy:
        print(f"[1/5] 只读扫描源目录（路径已隐藏；排除规则 {len(cfg.exclude_names)} 条；分类根 {list(CATEGORY_DIRS)}）...", flush=True)
    else:
        print(f"[1/5] 只读扫描源目录 {cfg.source_root}（排除 {cfg.exclude_names}；分类根 {list(CATEGORY_DIRS)}）...", flush=True)
    snapshot = scan_sources(client, cfg)
    if snapshot["errors"]:
        if privacy:
            raise FatalAbort(f"扫描存在错误，共 {len(snapshot['errors'])} 条，未生成计划（详情已隐藏）")
        raise FatalAbort("扫描存在错误，未生成计划：\n" + "\n".join(snapshot["errors"][:20]))
    print(f"      扫描完成：{snapshot['file_count']} 个文件，{snapshot['total_bytes']/GIB:.3f} GiB，"
          f"{len(snapshot['source_dirs'])} 个源目录", flush=True)

    pre_rows = classify_rows(snapshot, threshold_bytes, cfg.to_public_dict())
    # 低于固定广告阈值/可选阈值的视频会被直接剔除：不参与历史库查询/目标碰撞/规格探测。
    active_rows = [
        r for r in pre_rows
        if not is_below_ad_video(r) and not is_below_threshold_video(r, threshold_bytes)
    ]
    probe_summary = None
    task_summary.set_stage("规格探测")
    if probe_enabled:
        print("[2/5] 串行规格探测（ffprobe，只读，仅输出分辨率与 -C 进命名，其余规格入缓存）...", flush=True)
        if ffprobe_info:
            print(f"      ffprobe：{ffprobe_info}", flush=True)
        cache = _open_spec_cache(cfg, privacy=privacy)
        last_report = {"n": 0}

        def _progress(idx, total, s):
            if idx == total or idx - last_report["n"] >= 10 or idx == 1:
                last_report["n"] = idx
                print(f"      探测 {idx}/{total}：ok={s.get('ok', 0)} unknown={s.get('unknown', 0)} "
                      f"缓存命中={s.get('cache_hits', 0)} 分辨率={json.dumps(s.get('resolution_counts') or {}, ensure_ascii=False)}",
                      flush=True)

        try:
            probe_summary = probe_rows(active_rows, client, cfg, cache=cache, progress_cb=_progress)
        finally:
            if cache is not None:
                try:
                    cache.close()
                except Exception:
                    pass
        ps = probe_summary
        print(f"      探测完成：候选 {ps['candidates']}，实探 {ps['probed']}，缓存命中 {ps['cache_hits']}；"
              f"成功 {ps['ok']}，失败/未知 {ps['unknown']}；分辨率分布="
              f"{json.dumps(ps['resolution_counts'], ensure_ascii=False)}（其中无法分档转人工 "
              f"{ps.get('resolution_manual', 0)} 条）；"
              f"内封补出 -C {ps['subtitle_embedded_added']} 条；读取 {ps['bytes_used']} B，"
              f"上游 Range {ps['upstream_requests']} 次，耗时 {ps['duration_seconds']} 秒", flush=True)
    else:
        print("[2/5] 规格探测已跳过（--no-probe 或 probe_specs=false）", flush=True)

    task_summary.set_stage("读取历史库与目标目录")
    if privacy:
        print("[3/5] 只读读取内部历史库与候选目标父目录（路径已隐藏）...", flush=True)
    else:
        print(f"[3/5] 只读读取内部历史库与候选目标父目录（目标根 {cfg.dest_root}）...", flush=True)
    history = _open_history_read(cfg)
    try:
        if history is not None and getattr(history, "migration_backup", None):
            if privacy:
                print("      历史库已自动备份并迁移到 v2（路径已隐藏）", flush=True)
            else:
                print(f"      历史库已自动备份并迁移到 v2：{history.migration_backup}", flush=True)
        history_old_folders: dict[str, str] = {}
        if history is not None:
            for r in active_rows:
                if not r.get("number") or r.get("action") == "failed":
                    continue
                best = history.lookup(r)
                if not best:
                    continue
                fr = str(best.get("folder_rel") or "")
                if not fr and best.get("target_path"):
                    tp = str(best["target_path"]).replace("\\", "/")
                    if tp.startswith(cfg.dest_root + "/"):
                        rel = tp[len(cfg.dest_root) + 1:]
                        fr = rel.rsplit("/", 1)[0] if "/" in rel else ""
                if fr:
                    history_old_folders[r["path"]] = fr
        parent_rels = sorted(
            {r["parent_rel"] for r in active_rows if r.get("parent_rel")}
            | {cfg.ltx_dir_name}
            | {fr.rsplit("/", 1)[0] for fr in history_old_folders.values() if "/" in fr}
        )
        target_before = scan_target_parents(client, cfg, parent_rels)
        existing_parents = target_before.get("parents") or {}
        print(f"      目标父目录 {len(parent_rels)} 个（已存在 "
              f"{sum(1 for p in existing_parents.values() if p.get('exists'))} 个）", flush=True)

        collisions = []
        for r in active_rows:
            if not r.get("folder_rel") or r.get("action") == "hold":
                continue
            pinfo = existing_parents.get(r["parent_rel"]) or {}
            item = (pinfo.get("items") or {}).get(r["folder"])
            if item and item.get("is_dir") and r["folder_rel"] not in collisions:
                collisions.append(r["folder_rel"])
        for fr in history_old_folders.values():
            if fr and fr not in collisions:
                collisions.append(fr)
        collisions.sort()
        folder_files_map = {}
        if collisions:
            print(f"[4/5] 只读检查既有碰撞/历史旧档目录 {len(collisions)} 个...", flush=True)
            for folder_rel in collisions:
                folder_files_map[folder_rel] = fetch_folder_files(client, cfg, folder_rel)
        else:
            print("[4/5] 无既有碰撞或历史旧档目录", flush=True)

        task_summary.set_stage("生成整理计划")
        print("[5/5] 生成 dry-run 计划...", flush=True)
        plan = build_plan(snapshot, target_before, threshold_bytes, folder_files_map,
                          cfg.to_public_dict(), history_db=history,
                          probe_summary=probe_summary, probe_enabled=probe_enabled,
                          rows=pre_rows, privacy=privacy,
                          threshold_source=threshold_source)
    finally:
        if history is not None:
            history.close()

    if args.run_dir:
        run_dir = Path(args.run_dir).expanduser().resolve()
    else:
        base = cfg.default_runs_dir
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        run_dir = base / stamp
        idx = 1
        while run_dir.exists():
            run_dir = base / f"{stamp}_{idx}"
            idx += 1
    run_dir.mkdir(parents=True, exist_ok=True)
    plan_path = run_dir / "plan.json"
    plan_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    csv_path = run_dir / "plan.csv"
    write_plan_csv(csv_path, plan["rows"])
    report_path = write_plan_report(run_dir, plan)

    s = plan["summary"]
    task_summary.set_run_dir(run_dir)
    task_summary.set_report(report_path)
    _record_plan_metrics(s, plan)
    if args.json:
        _print({
            "run_dir": display_path(run_dir) if privacy else str(run_dir),
            "plan": display_path(plan_path) if privacy else str(plan_path),
            "csv": display_path(csv_path) if privacy else str(csv_path),
            "report": display_path(report_path) if privacy else str(report_path),
            "privacy": bool(privacy),
            "summary": plan_summary_public(s) if privacy else s,
        })
        return 0
    print()
    if privacy:
        print(f"计划已生成：{display_path(plan_path)}")
        print(f"明细 CSV ：{display_path(csv_path)}")
        print(f"完整报告：{display_path(report_path)}（本机文件，请自行查看）")
    else:
        print(f"计划已生成：{plan_path}")
        print(f"明细 CSV ：{csv_path}")
    print(f"文件总数：{s['total_files']}（{s['total_GiB']} GiB）")
    print(f"待归档  ：{s['archive_count']} 条，{s['archive_GiB']} GiB，{s['archive_folder_unique_count']} 个目标目录；"
          f"分类={json.dumps(s['archive_category_counts'], ensure_ascii=False)}")
    print(f"待回收  ：{s['trash_count']} 条，{s['trash_GiB']} GiB  原因={json.dumps(s['trash_reasons'], ensure_ascii=False)}")
    print(f"  广告小视频剔除（固定 50 MiB，原因=below_ad_threshold）："
          f"{s.get('ad_excluded_count', 0)} 条，{s.get('ad_excluded_bytes', 0)} B"
          f"（{s.get('ad_excluded_GiB', 0)} GiB）")
    if s.get("below_threshold_count", 0):
        print(f"  其中低于阈值视频直接剔除（动作=trash/入回收站，原因=below_threshold）："
              f"{s.get('below_threshold_count', 0)} 条，{s.get('below_threshold_bytes', 0)} B"
              f"（{s.get('below_threshold_GiB', 0)} GiB）")
    failed_where = ("已隐藏" if privacy else (s.get("failed_root") or "未配置 failed_root（原地加失败前缀保留，下次整理凭前缀跳过）"))
    print(f"识别失败：{s.get('failed_count', 0)} 条，{s.get('failed_GiB', 0)} GiB  原因={json.dumps(s.get('failed_reasons', {}), ensure_ascii=False)}  迁入={failed_where}")
    print(f"人工复核：{s['hold_count']} 条  原因={json.dumps(s['hold_reasons'], ensure_ascii=False)}")
    print(f"跳过未动：{s['skip_count']} 条  原因={json.dumps(s['skip_reasons'], ensure_ascii=False)}")
    if s.get("history_trash_count"):
        print(f"  其中历史库判定较差/重复入回收站：{s['history_trash_count']} 条（原因含 history_lower_spec / duplicate_existing_equal）")
    if (s.get("subtitle_archive_count") or s.get("subtitle_trash_count")
            or s.get("subtitle_replaced_count") or s.get("subtitle_carryover_count")
            or s.get("subtitle_donations_count")):
        print(f"外挂字幕：随片归档 {s.get('subtitle_archive_count', 0)} 条"
              f"（{s.get('subtitle_archive_bytes', 0) / 1024 ** 3:.3f} GiB，"
              f"含接续旧档/淘汰同番号 {s.get('subtitle_carryover_count', 0)} 条）；"
              f"补给既有归档 {s.get('subtitle_donations_count', 0)} 条；"
              f"随淘汰视频回收 {s.get('subtitle_trash_count', 0)} 条；"
              f"随旧档替换回收 {s.get('subtitle_replaced_count', 0)} 条")
    print("附属文件：图片/nfo/说明等非视频非字幕文件不归档，执行清理阶段移入 123 回收站（不永久删除）。")
    if s.get("replacement_count"):
        print(f"更优替换旧档：{s['replacement_count']} 条（旧档视频移入回收站；旧字幕仅在新档自带字幕或为 -C 时回收，否则改名接续）")
    if s.get("failed_root"):
        print("识别失败的候选（番号无法识别/视频格式暂不支持解析，以及分辨率探测失败/无法分档）先给视频与匹配字幕加失败原因前缀，再迁入「识别失败」目录（动作=failed），保留原文件名待人工确认。")
    else:
        print("识别失败的候选（番号无法识别/视频格式暂不支持解析，以及分辨率探测失败/无法分档）将在原目录加失败原因前缀保留（未配置 failed_root，动作=failed）；下次整理识别前缀后跳过重复解析/探测，最终报告仍会提醒。")
    probe_review_line = _format_probe_review_line(s)
    if probe_review_line:
        print(probe_review_line)
    hdb = plan.get("config", {}).get("history_db") or "未启用"
    print(f"内部历史库：{'已隐藏' if privacy else hdb}")
    print(f"同番号重复组：{s['duplicate_group_count']}；分集组：{s['split_group_count']}；"
          f"既有碰撞目录：{len(s['existing_collision_folders'])} 个")
    if privacy:
        rules = plan.get("folder_version_rules") or []
        print(f"命名策略：LTX 不再默认追加；文件夹版本规则={len(rules)} 条（文件夹名已隐藏）；"
              f"顶层=FC2优先→国产→LTX→破解→其他/<番号前缀>；同号优先级=版本(LTX>破解>流出>无码>有码)>分辨率>字幕>大小")
    else:
        rules = plan.get("folder_version_rules") or []
        print("命名策略：LTX 不再默认追加；文件夹版本规则="
              + (json.dumps(rules, ensure_ascii=False) if rules else "未指定")
              + "；顶层=FC2优先→国产→LTX→破解→其他/<番号前缀>；同号优先级=版本(LTX>破解>流出>无码>有码)>分辨率>字幕>大小")
    if s.get("trash_numbered_videos"):
        print(f"\n[待移入回收站的番号视频] 共 {len(s['trash_numbered_videos'])} 条（完成后也会逐条通知）：")
        for i, item in enumerate(plan.get("trash_numbered_videos") or [], 1):
            if privacy:
                print(f"  - #{i} | {item['number']} | {item['size_GiB']} GiB | 原因={item['reason']} | 原路径=已隐藏")
            else:
                print(f"  - {item['number']} | {item['size_GiB']} GiB | 原因={item['reason']} | 原路径={item['path']}")
    if s.get("replaced_numbered_videos"):
        print(f"\n[待被新档替换并移入回收站的旧番号视频] 共 {len(s['replaced_numbered_videos'])} 条（完成后也会逐条通知）：")
        for i, item in enumerate(plan.get("replaced_numbered_videos") or [], 1):
            if privacy:
                print(f"  - #{i} | {item['number']} | {item['size_GiB']} GiB | 原因={item['reason']} | 原路径=已隐藏 | 新目标=已隐藏")
            else:
                print(f"  - {item['number']} | {item['size_GiB']} GiB | 原因={item['reason']} | 原路径={item['path']} | 新目标={item.get('new_target')}")
    if s["hold_count"]:
        print("\n[人工复核项]")
        if "possible_duplicate_same_size" in (s.get("hold_reasons") or {}):
            print("  说明：possible_duplicate_same_size = 同字节跨番号疑似重复，需人工核对后再处置（不归档、不删除、不替换）")
        for i, r in enumerate([x for x in plan["rows"] if x.get("action") == "hold"][:30], 1):
            if privacy:
                print(f"  - #{i} | 番号={r.get('number') or '-'} | 原因={r.get('reason')} | 大小={r['size']/GIB:.3f} GiB")
            else:
                print(f"  - {r['path']}  原因={r.get('reason')}  大小={r['size']/GIB:.3f} GiB")
    if s["skip_count"]:
        print("\n[跳过未动项]")
        shown = 0
        for r in plan["rows"]:
            if r.get("action") == "skip" and not str(r.get("reason", "")).endswith("unsupported_ext"):
                if privacy:
                    print(f"  - #{shown + 1} | 原因={r.get('reason')}")
                else:
                    print(f"  - {r['path']}  原因={r.get('reason')}")
                shown += 1
                if shown >= 30:
                    print("  - ...（仅显示前 30 条）")
                    break
        if shown == 0:
            print("  - 均为未识别的非视频/不支持扩展名文件，保持原样")
    print(f"\n广告小视频剔除（固定 50 MiB）：{s.get('ad_excluded_count', 0)} 条 —— 始终启用，"
          f"任何视频文件小于 {AD_VIDEO_MAX_BYTES} 字节（{AD_VIDEO_MAX_BYTES / 1024 / 1024:.1f} MiB）"
          "直接移入回收站剔除（原因 below_ad_threshold，不可配置、不可关闭）")
    if plan.get("threshold_enabled", False):
        thr = int(plan.get("threshold_bytes") or 0)
        src_label = "单次 --below-gib 覆盖" if plan.get("threshold_source") == "cli" else "配置"
        print(f"可选低阈值剔除：已启用 —— {s.get('below_threshold_count', 0)} 条；任何视频文件小于 "
              f"{thr} 字节（{round(thr / 1024 ** 3, 3)} GiB）直接移入回收站剔除"
              f"（来源：{src_label}；不重复计入更小的固定广告剔除）")
    else:
        print("\n可选低阈值剔除：已关闭（threshold_bytes=0；仍执行固定 50 MiB 广告小视频剔除）")
    plan_display = display_path(plan_path) if privacy else plan_path
    below_hint = ""
    raw_below = getattr(args, "below_gib", None)
    if raw_below is not None:
        below_hint = f" --below-gib {raw_below}"
    print(f"\n确认无误后执行：python mdx_tool.py apply \"{plan_display}\" --yes{below_hint}")
    return 0


def _tgto_sync_requested(args, cfg: Config) -> bool:
    """本次是否开启 TgtoDrive STRM 同步钩子：CLI 开关优先，未传时按配置/环境变量。"""
    if getattr(cfg, "backend", "openlist") == "local":
        return False
    flag = getattr(args, "tgto_sync_strm", None)
    if flag is None:
        return bool(getattr(cfg, "tgto_sync_enabled", False))
    return bool(flag)


def _tgto_skip_warning_needed(summary: dict) -> bool:
    """本次确有归档/旧档替换完成，却因复核 errors 导致同步被跳过时返回 True（纯失败迁入不算）。"""
    if not summary or not summary.get("errors"):
        return False
    counts = summary.get("counts") or {}
    try:
        archive_done = int(counts.get("archive_files_done") or 0)
        replace_done = int(counts.get("replace_done") or 0)
    except (TypeError, ValueError):
        return False
    return archive_done > 0 or replace_done > 0


def _maybe_tgto_sync(args, cfg: Config, summary: dict, run_dir: Path, privacy: bool, secrets=None) -> None:
    """整理成功后按开关与触发条件调用一次 TgtoDrive 增量同步。

    钩子任何失败只警告、不改退出码；HTTP 409 视为同步正在进行，只输出提示不警告、不重试。
    本次配置/开关要求同步但存在 errors（且确有归档/旧档替换完成）被跳过时，显式警告提示。
    """
    try:
        if bool(getattr(args, "_defer_tgto_sync", False)):
            return
        if not _tgto_sync_requested(args, cfg):
            task_summary.add("同步钩子", "未启用")
            return
        if not should_trigger_tgto_sync(summary):
            if _tgto_skip_warning_needed(summary):
                n = len(summary.get("errors") or [])
                print(
                    f"\n警告：本次存在错误（{n} 条），已跳过 TgtoDrive 同步；"
                    "不影响整理结果，修复错误后可手动补触发。",
                    flush=True,
                )
                task_summary.add("同步钩子", "已跳过（有错误）")
            else:
                task_summary.add("同步钩子", "未触发（无新增）")
            return
        vals = secrets if secrets is not None else _known_secrets(args, cfg)
        result = trigger_strm_sync(cfg, privacy=privacy, secrets=vals)
        write_sync_result(run_dir, result)
        msg = _redact(result.get("message") or "", secrets=vals)
        if result.get("ok"):
            task_id = _redact(str(result.get("task_id") or "") or "未返回 task_id", secrets=vals)
            group_id = _redact(str(result.get("group_id") or "") or "未配置", secrets=vals)
            print(f"\nTgtoDrive 同步组立即同步已触发：task_id={task_id}；组ID={group_id}；"
                  "可用 `tgto-groups` 查看手动同步组。", flush=True)
            task_summary.add("同步钩子", "已触发")
        elif result.get("busy"):
            print(f"\n提示：{msg}（不影响本次整理结果）", flush=True)
            task_summary.add("同步钩子", "同步进行中(409) 已停手")
        elif result.get("attempted"):
            print(f"\n警告：TgtoDrive 同步组立即同步触发失败：{msg}（不影响本次整理结果）", flush=True)
            task_summary.add("同步钩子", "触发失败")
        else:
            print(f"\n警告：TgtoDrive 同步组立即同步未执行：{msg}（不影响本次整理结果）", flush=True)
            task_summary.add("同步钩子", "未执行")
    except Exception as exc:
        try:
            secret_vals = secrets if secrets is not None else _known_secrets(args, cfg)
            detail = safe_error(exc) if privacy else _redact(str(exc), secrets=secret_vals)
        except Exception:
            detail = "未知错误"
        print(f"\n警告：TgtoDrive STRM 增量同步钩子异常：{detail}（不影响本次整理结果）", flush=True)
        task_summary.add("同步钩子", "钩子异常")


def cmd_apply(args):
    task_summary.set_stage("校验计划")
    cfg = Config.load(args.config, profile=args.profile)
    # 单次 --below-gib 仅内存覆盖生效阈值（不写配置），再走现有计划配置一致性校验
    raw_below = getattr(args, "below_gib", None)
    if raw_below is not None:
        below_bytes = parse_below_gib_bytes(raw_below)
        if below_bytes != cfg.threshold_bytes:
            cfg = copy.copy(cfg)
            cfg.threshold_bytes = below_bytes
    plan_path = Path(args.plan).expanduser().resolve()
    if not plan_path.exists():
        raise ConfigError(f"计划文件不存在：{plan_path}")
    plan_obj = json.loads(plan_path.read_text(encoding="utf-8"))
    privacy = _privacy_enabled(args, cfg=cfg, run_privacy=plan_obj.get("privacy"))
    validate_plan_compatibility(plan_obj, cfg)
    run_dir = plan_path.parent
    task_summary.set_run_dir(run_dir)
    task_summary.set_report(run_dir / "report.md")
    if not args.yes:
        s = plan_obj["summary"]
        _record_plan_preview_metrics(s, plan_obj)
        task_summary.note("仅预览，未执行写操作；确认后加 --yes 执行")
        task_summary.set_outcome("success")
        print(f"待执行计划：{display_path(plan_path) if privacy else plan_path}")
        print(f"待归档 {s['archive_count']} 条 / 待回收 {s['trash_count']} 条 / 迁入识别失败 {s.get('failed_count', 0)} 条 / 人工复核 {s['hold_count']} 条 / 跳过 {s['skip_count']} 条")
        print("这是写操作，未执行。确认无误后加 --yes 再运行。")
        return 2
    task_summary.set_stage("执行整理")
    lock = RunDirLock(run_dir, "apply.lock").acquire()
    client = None
    history = None
    executor = None
    try:
        client = make_client(cfg)
        history = _open_history_write(cfg)
        executor = PlanExecutor(client, cfg, plan_path, workers=args.workers, history_db=history,
                                privacy=privacy)
        summary = executor.run()
    finally:
        try:
            if executor is not None:
                executor.actions_fh.close()
        except Exception:
            pass
        if history is not None:
            try:
                history.close()
            except Exception:
                pass
        lock.release()
    task_summary.set_stage("复核与写报告")
    try:
        report_path = append_exec_report(run_dir, plan_obj, summary)
    except Exception:
        report_path = run_dir / "report.md"
        if privacy:
            print("\n提示：执行完成，但本机 report.md 写入失败（详情已隐藏）", flush=True)
    task_summary.set_report(report_path)
    _record_exec_metrics(summary)
    if summary["errors"]:
        task_summary.set_error(f"复核存在错误：{len(summary['errors'])} 条")
        if privacy:
            print(f"\n复核存在错误：{len(summary['errors'])} 条（详情已隐藏，见本机 report.md）")
        else:
            print("\n复核存在错误：")
            err_secrets = _known_secrets(args, cfg)
            for e in summary["errors"]:
                print(f"  - {_redact(e, secrets=err_secrets)}")
        _print_trash_numbered(summary, privacy)
        _print_replaced_numbered(summary, privacy)
        _print_failed_moved(summary, privacy)
        _print_warnings(summary, privacy, secrets=_known_secrets(args, cfg))
        if privacy:
            print(f"完整明细报告：{display_path(report_path)}（本机文件，请自行查看）")
        _maybe_tgto_sync(args, cfg, summary, run_dir, privacy, secrets=_known_secrets(args, cfg))
        return 1
    print("\n执行并复核通过。")
    _print_trash_numbered(summary, privacy)
    _print_replaced_numbered(summary, privacy)
    _print_failed_moved(summary, privacy)
    _print_subtitle_aux(summary)
    _print_warnings(summary, privacy, secrets=_known_secrets(args, cfg))
    if privacy:
        print(f"\n完整明细报告：{display_path(report_path)}（本机文件，请自行查看）")
    _maybe_tgto_sync(args, cfg, summary, run_dir, privacy, secrets=_known_secrets(args, cfg))
    return 0


def _print_replaced_numbered(summary: dict, privacy: bool = False):
    items = summary.get("replaced_numbered_videos") or []
    print(f"\n[被更优新档替换并移入回收站的旧番号视频] 共 {len(items)} 条：")
    if not items:
        print("  - 无")
        return
    for i, item in enumerate(items, 1):
        state = "已移入" if item.get("done", True) else "未完成"
        if privacy:
            print(f"  - #{i} | {item.get('number')} | {item.get('size_GiB')} GiB | 原因={_reason_text(item.get('reason'))} | "
                  f"{state} | 原路径=已隐藏 | 新目标=已隐藏")
        else:
            print(f"  - {item.get('number')} | {item.get('size_GiB')} GiB | 原因={_reason_text(item.get('reason'))} | "
                  f"{state} | 原路径={item.get('path')} | 新目标={item.get('new_target')}")


def _print_subtitle_aux(summary: dict):
    c = summary.get("counts") or {}
    print("\n[外挂字幕与附属文件]")
    print(f"  - 随片归档字幕：完成 {c.get('subtitle_files_done', 0)}/{c.get('subtitle_files_total', 0)} 条")
    print(f"  - 补给既有归档字幕：完成 {c.get('subtitle_donations_done', 0)}/{c.get('subtitle_donations_total', 0)} 条")
    print(f"  - 随淘汰/旧档移入回收站的字幕：已完成 {c.get('trash_extra_done', 0)}/{c.get('trash_extra_total', 0)} 条")
    print(f"  - 舍弃图片/nfo 等附属文件（移入回收站）：{summary.get('discarded_aux_count', 0)} 条"
          f"（失败 {len(summary.get('discard_aux_failed') or [])} 条）")
    carried = summary.get("skip_files_carried_to_recycle") or {}
    carried_count = int(summary.get("skip_files_carried_count", carried.get("count", 0)) or 0)
    carried_bytes = int(summary.get("skip_files_carried_bytes", carried.get("bytes", 0)) or 0)
    print(f"  - 随空目录回收的附属文件：{carried_count} 个 / {carried_bytes / GIB:.3f} GiB")


def _print_warnings(summary: dict, privacy: bool = False, secrets=None):
    warnings = summary.get("warnings") or []
    if not warnings:
        return
    vals = secrets if secrets is not None else _known_secrets()
    print("\n[提示]")
    for w in warnings:
        print(f"  - {_redact(w, secrets=vals)}")


def _reason_text(reason: str) -> str:
    label = FAILED_REASON_LABELS.get(str(reason or ""))
    return f"{label}（{reason}）" if label else str(reason or "")


def _print_failed_moved(summary: dict, privacy: bool = False):
    items = summary.get("failed_items") or []
    configured = bool(summary.get("failed_root"))
    in_place = (not configured) or (
        bool(items) and all(item.get("mode") == "in_place" for item in items)
    )
    if in_place:
        print(f"\n[识别失败文件（原地加失败前缀保留，未配置 failed_root）] 共 {len(items)} 条：")
        if not items:
            print("  - 无")
            return
        for i, item in enumerate(items, 1):
            ok = bool(item.get("done", False)) and bool(item.get("verified", True))
            state = "已原地加前缀保留" if ok else "复核未通过"
            if privacy:
                print(f"  - #{i} | {_reason_text(item.get('reason'))} | {int(item.get('size') or 0) / GIB:.3f} GiB | {state} | "
                      f"原路径=已隐藏 | 目标=原地加失败前缀保留（路径已隐藏）")
            else:
                mark_note = "已加失败标记" if (item.get("renamed") or item.get("already_marked")) else "原文件名"
                print(f"  - {_reason_text(item.get('reason'))} | {int(item.get('size') or 0) / GIB:.3f} GiB | {state} | "
                      f"路径={item.get('target') or item.get('path')} | {mark_note}")
        return
    where = "目标路径已隐藏" if privacy else summary.get('failed_root', '')
    print(f"\n[迁入识别失败目录] {where} 共 {len(items)} 条：")
    if not items:
        print("  - 无")
        return
    for i, item in enumerate(items, 1):
        state = "已迁入" if item.get("done", False) else "未完成"
        if privacy:
            print(f"  - #{i} | {_reason_text(item.get('reason'))} | {int(item.get('size') or 0) / GIB:.3f} GiB | {state} | "
                  f"原路径=已隐藏 | 目标=已隐藏")
        else:
            print(f"  - {_reason_text(item.get('reason'))} | {int(item.get('size') or 0) / GIB:.3f} GiB | {state} | "
                  f"原路径={item.get('path')} | 目标={item.get('target')}")


def _print_trash_numbered(summary: dict, privacy: bool = False):
    items = summary.get("trash_numbered_videos") or []
    print(f"\n[移入回收站的番号视频] 共 {len(items)} 条：")
    if not items:
        print("  - 无")
        return
    for i, item in enumerate(items, 1):
        state = "已移入" if item.get("done", True) else "未完成"
        if privacy:
            print(f"  - #{i} | {item.get('number')} | {item.get('size_GiB')} GiB | 原因={_reason_text(item.get('reason'))} | "
                  f"{state} | 原路径=已隐藏")
        else:
            print(f"  - {item.get('number')} | {item.get('size_GiB')} GiB | 原因={_reason_text(item.get('reason'))} | "
                  f"{state} | 原路径={item.get('path')}")


def cmd_status(args):
    run_dir = Path(args.run_dir).expanduser().resolve()
    if run_dir.is_file():
        run_dir = run_dir.parent
    try:
        cfg = Config.load(getattr(args, "config", None), profile=getattr(args, "profile", None))
    except Exception:
        cfg = None
    privacy = _privacy_enabled(args, cfg=cfg, run_privacy=_run_plan_privacy(run_dir))
    progress_path = run_dir / "progress.json"
    summary_path = run_dir / "exec_summary.json"
    out: dict[str, Any] = {"run_dir": str(run_dir), "progress_file": str(progress_path), "summary_file": str(summary_path)}
    if progress_path.exists():
        p = json.loads(progress_path.read_text(encoding="utf-8"))
        out["progress"] = {
            "updated_at": p.get("updated_at"),
            "counts": p.get("counts"),
            "move_retries": p.get("move_retries"),
            "trash_failed": p.get("trash_failed"),
            "move_failed": p.get("move_failed"),
            "failed_failed": p.get("failed_failed"),
        }
    else:
        out["progress"] = None
    if summary_path.exists():
        s = json.loads(summary_path.read_text(encoding="utf-8"))
        out["summary"] = {
            "finished_at": s.get("finished_at"), "duration_seconds": s.get("duration_seconds"),
            "counts": s.get("counts"), "move_retries": s.get("move_retries"),
            "api_calls": s.get("api_calls"), "precreated_dirs": s.get("precreated_dirs"),
            "history_record_failed": s.get("history_record_failed"),
            "errors": s.get("errors"), "ltx_dirs_before": s.get("ltx_dirs_before"),
            "ltx_dirs_after": s.get("ltx_dirs_after"), "expected_ltx_dirs_after": s.get("expected_ltx_dirs_after"),
            "cleanup_removed_count": s.get("cleanup_removed_count", len(s.get("cleanup_removed_dirs") or [])),
            "cleanup_failed_count": s.get("cleanup_failed_count", 0),
            "discarded_aux_count": s.get("discarded_aux_count", 0),
            "trash_extra_done": (s.get("counts") or {}).get("trash_extra_done", 0),
            "subtitle_files_done": (s.get("counts") or {}).get("subtitle_files_done", 0),
            "subtitle_files_total": (s.get("counts") or {}).get("subtitle_files_total", 0),
            "subtitle_donations_done": (s.get("counts") or {}).get("subtitle_donations_done", 0),
            "subtitle_donations_total": (s.get("counts") or {}).get("subtitle_donations_total", 0),
            "trash_numbered_videos": s.get("trash_numbered_videos"),
            "trash_numbered_video_count": s.get("trash_numbered_videos_count", len(s.get("trash_numbered_videos") or [])),
            "failed_root": s.get("failed_root"),
            "failed_items": s.get("failed_items"),
            "failed_items_count": s.get("failed_items_count", len(s.get("failed_items") or [])),
        }
    else:
        out["summary"] = None
    if privacy:
        out = status_public(out)
    out = scrub_obj(out, secrets=_known_secrets(args, cfg))
    task_summary.set_run_dir(run_dir)
    if out.get("summary") is not None:
        task_summary.add("状态", "已完成")
    elif out.get("progress") is not None:
        task_summary.add("状态", "进行中")
    else:
        task_summary.add("状态", "未开始")
    pr_meta = out.get("progress")
    if isinstance(pr_meta, dict) and isinstance(pr_meta.get("counts"), dict):
        pc = pr_meta["counts"]
        task_summary.add("归档进度", f"{_fmt_int(pc.get('move_done'))}/{_fmt_int(pc.get('move_total'))}")
        task_summary.add("回收进度", f"{_fmt_int(pc.get('trash_done'))}/{_fmt_int(pc.get('trash_total'))}")
        task_summary.add("识别失败迁入",
                         f"{_fmt_int(pc.get('failed_done'))}/{_fmt_int(pc.get('failed_total'))}")
    sum_meta = out.get("summary")
    if isinstance(sum_meta, dict):
        errs_meta = sum_meta.get("errors")
        err_count = len(errs_meta) if isinstance(errs_meta, list) else _fmt_int(errs_meta)
        task_summary.add("错误数", err_count)
    if args.json:
        _print(out)
    elif privacy:
        s = None
        print(f"运行目录：{out['run_dir']}")
        pr = out.get("progress")
        if pr:
            print(f"更新时间：{pr['updated_at']}  计数：{json.dumps(pr['counts'], ensure_ascii=False)}  "
                  f"重试：{pr.get('move_retries') if pr.get('move_retries') is not None else '未记录'}")
            for label, key in (("回收失败", "trash_failed"), ("归档失败", "move_failed"),
                               ("识别失败迁入失败", "failed_failed")):
                if pr.get(key):
                    print(f"{label}：{len(pr[key])} 条（详情已隐藏，原因：{json.dumps(pr[key], ensure_ascii=False)}）")
        else:
            print("尚无进度文件（可能尚未 apply）")
        s = out.get("summary")
        if s:
            dur = s.get("duration_seconds")
            print(f"完成时间：{s.get('finished_at')}  耗时：{dur if dur is not None else '未记录'}")
            print(f"移动重试：{s.get('move_retries', '未记录')}  重试 API：{s.get('api_calls', '未记录')}  "
                  f"空目录清理：成功 {s.get('cleanup_removed_count', 0)} / 失败 {s.get('cleanup_failed_count', 0)}")
            print(f"错误：{len(s.get('errors') or [])} 条" + (f"（{'; '.join(s.get('errors') or [])}）" if s.get('errors') else ""))
            print(f"移入回收站的番号视频：{s.get('trash_numbered_video_count', 0)} 条（详见本机 report.md / exec_summary.json）")
            print(f"外挂字幕归档 {s.get('subtitle_files_done', 0)}/{s.get('subtitle_files_total', 0)} 条；"
                  f"补给既有归档 {s.get('subtitle_donations_done', 0)}/{s.get('subtitle_donations_total', 0)} 条；"
                  f"随片回收字幕 {s.get('trash_extra_done', 0)} 条；舍弃附属文件 {s.get('discarded_aux_count', 0)} 条")
            print(f"迁入识别失败目录：{s.get('failed_items_count', 0)} 条（目标路径已隐藏）")
        else:
            print("尚未生成完成汇总（进行中或未执行）")
    else:
        print(f"运行目录：{run_dir}")
        if out["progress"]:
            pr = out["progress"]
            pr_retries = pr.get("move_retries")
            pr_retries_text = f"{pr_retries}" if pr_retries is not None else "未记录"
            print(f"更新时间：{pr['updated_at']}  计数：{json.dumps(pr['counts'], ensure_ascii=False)}  重试：{pr_retries_text}")
            if pr.get("trash_failed"):
                print(f"回收失败：{json.dumps(pr['trash_failed'], ensure_ascii=False)}")
            if pr.get("move_failed"):
                print(f"归档失败：{json.dumps(pr['move_failed'], ensure_ascii=False)}")
            if pr.get("failed_failed"):
                print(f"识别失败迁入失败：{json.dumps(pr['failed_failed'], ensure_ascii=False)}")
        else:
            print("尚无进度文件（可能尚未 apply）")
        if out["summary"]:
            s = out["summary"]
            dur = s.get("duration_seconds")
            dur_text = f"{dur} 秒" if dur is not None else "未记录"
            retries = s.get("move_retries")
            retry_text = f"{retries} 次" if retries is not None else "未记录"
            api_calls = s.get("api_calls")
            api_text = f"{api_calls} 次" if api_calls is not None else "未记录"
            clean_ok = s.get("cleanup_removed_count")
            if clean_ok is None:
                clean_ok = len(s.get("cleanup_removed_dirs") or [])
            clean_fail = s.get("cleanup_failed_count")
            if clean_fail is None:
                clean_fail = 0
            print(f"完成时间：{s['finished_at']}  耗时：{dur_text}  LTX 目录：{s['ltx_dirs_before']} -> {s['ltx_dirs_after']}（预期 {s['expected_ltx_dirs_after']}）")
            print(f"移动重试：{retry_text}  API 调用：{api_text}  "
                  f"空目录清理：成功 {clean_ok} / 失败 {clean_fail}")
            print(f"错误：{s['errors']}")
            tr = s.get("trash_numbered_video_count", 0)
            print(f"移入回收站的番号视频：{tr} 条（详见 exec_summary.json / apply 完成通知）")
            print(f"外挂字幕归档 {s.get('subtitle_files_done', 0)}/{s.get('subtitle_files_total', 0)} 条；"
                  f"补给既有归档 {s.get('subtitle_donations_done', 0)}/{s.get('subtitle_donations_total', 0)} 条；"
                  f"随片回收字幕 {s.get('trash_extra_done', 0)} 条；舍弃附属文件 {s.get('discarded_aux_count', 0)} 条")
            fm = s.get("failed_items_count", 0)
            print(f"迁入识别失败目录：{fm} 条（{s.get('failed_root') or '-'}）")
        else:
            print("尚未生成完成汇总（进行中或未执行）")
    return 0


def _print_audit(a: dict, privacy: bool = False):
    print(f"目标根：{'已隐藏' if privacy else a['ltx_root']}")
    print(f"目录数：{a['folder_count']}，总大小：{a['total_GiB']} GiB")
    print(f"最小目录：{a['min_folder_GiB']} GiB，最大目录：{a['max_folder_GiB']} GiB，平均：{a['avg_folder_GiB']} GiB")
    print(f"低于阈值目录（{a['threshold_bytes']} B）：{a['below_threshold_count']} 个，共 {a['below_threshold_GiB']} GiB")
    print("体积分布：")
    for k in ["<1G", "1-2G", "2-3G", "3-5G", "5-10G", ">=10G"]:
        print(f"  {k:>6}: {a['size_buckets'][k]} 个，{a['size_buckets_GiB'][k]} GiB")
    if privacy:
        print(f"目标根散放文件：{a['root_files']['count']} 个（名称已隐藏）")
    else:
        print(f"目标根散放文件：{len(a['root_files'])}")
        for f in a["root_files"][:20]:
            print(f"  - {f['name']} ({f['size']} B)")
    print("命名策略：MDx 标准命名规范 v1（FC2/国产/LTX/破解/其他/<前缀>；目录=<番号>[mosaic][-C]，文件=<番号>[mosaic][-分辨率][-C][-cdN]）")
    if a["deep"]:
        d = a["deep_result"]
        if privacy:
            print(f"深度巡检：已检查 {d['folders_checked']} 个目录；空目录 {d['empty_folders']['count']} 个；问题 {d['problems']['count']} 条（名称已隐藏）")
        else:
            print(f"深度巡检：已检查 {d['folders_checked']} 个目录；空目录 {len(d['empty_folders'])} 个；问题 {len(d['problems'])} 条")
            for e in d["empty_folders"][:30]:
                print(f"  - 空目录: {e}")
            for pr in d["problems"][:30]:
                print(f"  - 问题: {pr}")
    if a["below_threshold_count"]:
        print("低于阈值明细预览：")
        for i, b in enumerate(a["below_threshold"][:50], 1):
            if privacy:
                print(f"  - #{i}  {b['GiB']} GiB")
            else:
                print(f"  - {b['name']}  {b['GiB']} GiB")
    if "dup_size" in a:
        ds = a.get("dup_size") or {}
        print("\n同字节跨番号检查（历史库，大小严格大于 50 MiB）：")
        if not ds.get("enabled"):
            print(f"  - 未执行：{ds.get('reason') or '内部历史库不可用'}")
        else:
            groups = ds.get("groups") or []
            if not groups:
                print("未发现同字节跨番号记录")
            for g in groups:
                nums = "、".join(str(n) for n in (g.get("numbers") or []))
                print(f"  - 大小 {g.get('size_bytes')} B；番号：{nums}")
                for r in g.get("rows") or []:
                    if privacy:
                        print(f"      * {r.get('number')} | {r.get('size_bytes')} B（路径/文件名已隐藏）")
                    else:
                        print(f"      * {r.get('number')} | {r.get('size_bytes')} B | {r.get('target_path') or r.get('target_name') or '-'}")


def _audit_dup_size(cfg: Config) -> dict:
    """读取内部历史库统计同字节跨番号组；库未启用/不存在/不可读时不算巡检错误。"""
    if not cfg.history_db:
        return {"enabled": False, "reason": "内部历史库未启用（history_db 为空或 off）"}
    db = None
    try:
        db = HistoryDB.open_existing(cfg.history_db, backend=cfg.backend)
        if db is None:
            return {"enabled": False, "reason": "内部历史库文件不存在"}
        rows = db.all_records()
    except Exception:
        return {"enabled": False, "reason": "内部历史库不可读取（未执行同字节跨番号统计）"}
    finally:
        if db is not None:
            db.close()
    groups = find_duplicate_size_groups(rows, include_paths=True)
    return {"enabled": True, "group_count": len(groups), "groups": groups}


def cmd_audit(args):
    task_summary.set_stage("加载配置")
    cfg = Config.load(args.config, profile=args.profile)
    privacy = _privacy_enabled(args, cfg=cfg)
    client = make_client(cfg)
    task_summary.set_stage("只读巡检")
    a = scrub_obj(audit_ltx(client, cfg, deep=args.deep), secrets=_known_secrets(args, cfg))
    if args.dup_size:
        a["dup_size"] = _audit_dup_size(cfg)
    if args.out:
        out_path = Path(args.out).expanduser().resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(a, ensure_ascii=False, indent=2), encoding="utf-8")
    view = audit_public(a) if privacy else a
    task_summary.add("已整理目录数", _fmt_int(a.get("folder_count")))
    if args.dup_size:
        task_summary.add("同字节跨番号组数", _fmt_int((a.get("dup_size") or {}).get("group_count", 0)))
    task_summary.add("总大小", f"{float(a.get('total_GiB') or 0):.2f} GiB")
    task_summary.add("低于阈值目录数", _fmt_int(a.get("below_threshold_count")))
    task_summary.add("低于阈值体积", f"{float(a.get('below_threshold_GiB') or 0):.2f} GiB")
    root_files = a.get("root_files")
    task_summary.add("目标根散放文件", len(root_files) if isinstance(root_files, list) else _fmt_int(
        (root_files or {}).get("count") if isinstance(root_files, dict) else 0))
    if a.get("deep"):
        d = a.get("deep_result") or {}
        task_summary.add("深度检查目录数", _fmt_int(d.get("folders_checked")))
        empty_folders = d.get("empty_folders")
        problems = d.get("problems")
        task_summary.add("空目录数", len(empty_folders) if isinstance(empty_folders, list)
                         else _fmt_int((empty_folders or {}).get("count")
                                       if isinstance(empty_folders, dict) else 0))
        task_summary.add("问题数", len(problems) if isinstance(problems, list)
                         else _fmt_int((problems or {}).get("count")
                                       if isinstance(problems, dict) else 0))
    if args.json:
        _print(view)
    else:
        _print_audit(view, privacy=privacy)
        if args.out:
            print(f"\n已保存巡检 JSON：{display_path(args.out) if privacy else args.out}")
    return 0


def cmd_prune_small(args):
    task_summary.set_stage("加载配置")
    cfg = Config.load(args.config, profile=args.profile)
    privacy = _privacy_enabled(args, cfg=cfg)
    if args.below_gib is None:
        raise ConfigError("--below-gib 必须由使用者显式指定（工具不设默认阈值）")
    try:
        below_gib = float(str(args.below_gib).strip())
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"--below-gib 非法：{args.below_gib!r}（必须为 > 0 的数字，单位 GiB）") from exc
    if not math.isfinite(below_gib) or below_gib <= 0:
        raise ConfigError("--below-gib 必须大于 0")
    below_bytes = int(round(below_gib * GIB))
    if below_bytes <= 0:
        raise ConfigError("--below-gib 过小：换算后不足 1 字节")
    apply = bool(args.yes)
    if apply and str(getattr(args, "confirm_prune", "") or "") != CONFIRM_PRUNE_PHRASE:
        raise ConfigError(
            f"--yes 执行清理已整理目录必须同时提供 --confirm-prune \"{CONFIRM_PRUNE_PHRASE}\"（原样输入确认短语）"
        )
    _print_prune_warning(
        to_stderr=bool(args.json), local_mode=(cfg.backend == "local")
    )
    client = make_client(cfg)
    task_summary.set_stage("扫描已整理目录")
    res = scrub_obj(
        prune_small_ltx(client, cfg, below_bytes, apply=apply, history_db=cfg.history_db),
        secrets=_known_secrets(args, cfg),
    )
    view = prune_public(res) if privacy else res
    task_summary.add("阈值", f"{float(res.get('below_GiB') or 0):.2f} GiB")
    task_summary.add("候选视频", _fmt_count_gib(res.get("candidate_count"), res.get("candidate_GiB")))
    task_summary.add("候选外挂字幕", _fmt_int(res.get("subtitle_candidate_count")))
    if apply:
        task_summary.add("已回收视频", _fmt_count_gib(res.get("removed_count"), res.get("removed_GiB")))
        task_summary.add("已回收字幕", _fmt_int(res.get("removed_subtitle_count")))
        task_summary.add("已回收空目录", _fmt_int(res.get("removed_folder_count")))
        if res.get("history_enabled"):
            task_summary.add("历史库删除", _fmt_int(res.get("history_removed_count")))
        else:
            task_summary.add("历史库删除", "未启用/跳过")
        task_summary.add("失败", _fmt_int(res.get("failed_count")))
        task_summary.add("跳过", _fmt_int(res.get("skipped_count")))
        if res.get("errors"):
            task_summary.set_error(f"清理存在错误：{len(res.get('errors') or [])} 条")
        elif res.get("failed"):
            task_summary.set_error(f"清理失败 {res.get('failed_count', 0)} 项")
    else:
        task_summary.note("仅预览，未做修改")
        if res.get("errors"):
            task_summary.set_error(f"清理扫描存在错误：{len(res.get('errors') or [])} 条")
    if args.json:
        _print(view)
    else:
        print(f"已整理目录：{'已隐藏' if privacy else res['dest_root']}")
        print(f"阈值：严格小于 {res['below_GiB']} GiB（{res['below_bytes']} B）")
        print(f"候选视频：{res['candidate_count']} 条，共 {res['candidate_GiB']} GiB；"
              f"候选外挂字幕 {res.get('subtitle_candidate_count', 0)} 条")
        preview_list = (view.get("candidates_preview") if privacy else res.get("candidates_preview")) or []
        for i, c in enumerate(preview_list[:50], 1):
            if privacy:
                print(f"  - #{i}  {c['size_GiB']:.3f} GiB  字幕 {c.get('subtitle_count', 0)} 条")
            else:
                print(f"  - {c['rel_path']}  {c['size'] / GIB:.3f} GiB  字幕 {c.get('subtitle_count', 0)} 条")
        if not apply:
            if res.get("errors"):
                err_list = (view.get("errors") if privacy else res.get("errors")) or []
                for i, e in enumerate(err_list[:20], 1):
                    print(f"  - 错误 #{i}：{e}")
            dest_label = "系统回收站" if cfg.backend == "local" else "123 云盘回收站"
            print("\n当前为预览模式，未做任何修改；确认后加 --yes --confirm-prune "
                  f"\"{CONFIRM_PRUNE_PHRASE}\" 才会移入{dest_label}。")
        else:
            print(f"已回收视频：{res.get('removed_count', 0)} 条；已回收字幕：{res.get('removed_subtitle_count', 0)} 条；"
                  f"已回收空目录：{res.get('removed_folder_count', 0)} 个")
            hist_line = (f"删除 {res.get('history_removed_count', 0)} 条" if res.get("history_enabled")
                         else "未启用/跳过")
            if res.get("history_backup"):
                backup_shown = display_path(res.get("history_backup")) if privacy else res.get("history_backup")
                hist_line += f"；备份：{backup_shown}"
            print(f"历史库：{hist_line}")
            print(f"失败：{res.get('failed_count', 0)} 条；跳过：{res.get('skipped_count', 0)} 条")
            if res.get("failed"):
                fail_list = (view.get("failed") if privacy else res.get("failed")) or []
                for i, f in enumerate(fail_list[:20], 1):
                    if privacy:
                        print(f"  - 失败 #{i}：{f.get('error')}")
                    else:
                        print(f"  - 失败 {f.get('rel_path') or f.get('path')}：{f.get('error')}")
            if res.get("errors"):
                err_list = (view.get("errors") if privacy else res.get("errors")) or []
                for i, e in enumerate(err_list[:20], 1):
                    print(f"  - 错误 #{i}：{e}")
        if args.out:
            out_path = Path(args.out).expanduser().resolve()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
            if not args.json:
                print(f"\n已保存结果 JSON：{display_path(args.out) if privacy else args.out}")
    if res.get("errors") or (apply and res.get("failed")):
        return 1
    return 0


def _print_find_text(res: dict[str, Any], view: dict[str, Any], *, privacy: bool) -> None:
    print(f"查询番号：{res['number_query']}（匹配键：{', '.join(res['number_keys'])}）")
    print(f"历史库：{'已启用' if res['history_enabled'] else '未启用或不存在'}；命中 {len(res['history_matches'])} 条")
    hist_items = view.get("history_matches") or []
    for i, row in enumerate(hist_items, 1):
        status = row.get("cloud_status")
        if privacy:
            print(f"  - 历史 #{i}：云端状态 {status}，{int(row.get('size_bytes') or 0)} B")
        else:
            shown_target = row.get("target_path") or row.get("target_name") or "（未记录路径）"
            print(f"  - 历史记录：{shown_target}  云端状态：{status}")

    dirs_view = view.get("directories") or []
    if dirs_view:
        print(f"目录清单（{len(dirs_view)} 个）：")
        if privacy:
            for d in dirs_view:
                print(
                    f"  - 目录 #{d['index']}：{d['file_count']} 个文件，{d['total_bytes']} B，"
                    f"in_history={str(d['in_history']).lower()}"
                )
                for f in d.get("files") or []:
                    print(f"      文件 #{f['index']}：{f['kind']}  {f['size']} B")
        else:
            for d in dirs_view:
                print(
                    f"  - {d['path']}（番号 {d['number']}，{d['file_count']} 个文件，"
                    f"{d['total_bytes']} B，历史库内：{'是' if d['in_history'] else '否'}）"
                )
                for f in d.get("files") or []:
                    print(f"      - {f['name']}  {f['size']} B  {f['kind']}")

    loose_view = view.get("loose_files") or []
    if loose_view:
        print(f"散文件清单（{len(loose_view)} 个）：")
        for i, f in enumerate(loose_view, 1):
            if privacy:
                print(f"  - 散文件 #{f.get('index', i)}：{f['size']} B  {f['kind']}")
            else:
                print(f"  - {f['path']}  {f['size']} B  {f['kind']}")

    if int(res.get("total_files") or 0) == 0:
        print("未找到匹配该番号的已整理目录或散文件。")
    else:
        print(f"合计：{res['total_files']} 个文件，{res['total_bytes']} B")

    err_view = view.get("errors") or []
    for i, err in enumerate(err_view, 1):
        print(f"错误 #{i}：{err}")


def cmd_find(args: Any) -> int:
    task_summary.set_stage("加载配置")
    cfg = Config.load(args.config, profile=args.profile)
    privacy = _privacy_enabled(args, cfg=cfg)
    query = str(getattr(args, "number", "") or "").strip()
    if not query:
        raise ConfigError("find --number 必须提供非空番号")
    client = make_client(cfg)
    task_summary.set_stage("只读定位已整理文件")
    res = scrub_obj(
        find_by_number(
            client, cfg, query, scan=bool(args.scan), history_db=cfg.history_db,
        ),
        secrets=_known_secrets(args, cfg),
    )
    view = find_public(res) if privacy else res
    task_summary.add("番号", query)
    task_summary.add("历史库命中", _fmt_int(len(res.get("history_matches") or [])))
    task_summary.add("命中目录数", _fmt_int(len(res.get("directories") or [])))
    task_summary.add(
        "文件数与体积",
        f"{_fmt_int(res.get('total_files'))} 个，{int(res.get('total_bytes') or 0) / GIB:.2f} GiB",
    )
    if res.get("errors"):
        task_summary.set_error(f"定位存在读取错误：{len(res['errors'])} 条")
    if args.json:
        _print(view)
    else:
        _print_find_text(res, view, privacy=privacy)
    return 1 if res.get("errors") else 0


def _print_purge_text(
    res: dict[str, Any], view: dict[str, Any], *, privacy: bool, apply: bool,
) -> None:
    mode_label = "按番号整目录/散文件" if res["mode"] == "number" else "按相对路径"
    print(f"模式：{mode_label}（{'执行' if apply else '预览'}）")
    print(f"已整理目录：{'已隐藏' if privacy else res['dest_root']}")
    if res["mode"] == "number":
        print(f"查询番号：{res['number_query']}")
    elif not privacy:
        print(f"目标相对路径：{res['path_rel']}")
    else:
        print("目标相对路径：已隐藏")
    print(
        f"目标文件：{res['target_count']} 个，共 {res['targets_bytes']} B（{res['target_bytes_GiB']} GiB）；"
        f"目标目录：{len(res['target_dirs'])} 个；已不存在：{res['already_absent_count']} 个"
    )
    if res["target_count"] == 0 and not res.get("already_absent") and not res.get("target_dirs"):
        print("未找到匹配的删除目标。")

    target_view = view.get("targets") or []
    for i, item in enumerate(target_view, 1):
        if privacy:
            print(f"  - 目标 #{item.get('index', i)}：{item['size']} B  {item['kind']}")
        else:
            print(f"  - {item['rel_path']}  {item['size']} B  {item['kind']}")
    if not privacy and res.get("target_dirs"):
        print("待回收目录（从深到浅、仅空目录）：")
        for d in res["target_dirs"][:50]:
            print(f"  - 目录：{d['rel_path']}")

    if not apply:
        for i, err in enumerate(view.get("errors") or [], 1):
            print(f"  - 错误 #{i}：{err}")
        print(
            f"\n当前为预览模式，未做任何修改；确认后加 --yes --confirm-purge \"{CONFIRM_PURGE_PHRASE}\" "
            "才会执行删除。"
        )
        return

    print(
        f"已删除文件：{res['removed_count']} 个（{res['removed_bytes']} B，{res['removed_GiB']} GiB）；"
        f"已不存在：{res['already_absent_count']} 个；已回收目录：{res['removed_folder_count']} 个"
    )
    hist_line = (
        f"删除 {res['history_removed_count']} 条记录"
        if res.get("history_enabled") else "未启用/跳过"
    )
    if res.get("history_backup"):
        backup_shown = display_path(res["history_backup"]) if privacy else res["history_backup"]
        hist_line += f"；备份：{backup_shown}"
    elif res.get("history_skipped_reason"):
        hist_line += f"（{res['history_skipped_reason']}）"
    print(f"历史库：{hist_line}")
    print(f"失败：{res['failed_count']} 条；跳过：{res['skipped_count']} 条")
    if view.get("failed"):
        for i, f in enumerate(view["failed"][:20], 1):
            if privacy:
                print(f"  - 失败 #{f.get('index', i)}：{f.get('error')}")
            else:
                print(f"  - 失败 {f.get('rel_path') or f.get('path')}：{f.get('error')}")
    if view.get("skipped"):
        for i, s in enumerate(view["skipped"][:20], 1):
            if privacy:
                print(f"  - 跳过 #{s.get('index', i)}：reason={s.get('reason')}")
            else:
                print(f"  - 跳过 {s.get('rel_path') or s.get('path')}：reason={s.get('reason')}")
    for i, err in enumerate(view.get("errors") or [], 1):
        print(f"  - 错误 #{i}：{err}")
    run_dir = res.get("run_dir") or ""
    if run_dir:
        shown_run = display_path(run_dir) if privacy else run_dir
        print(f"运行目录：{shown_run}")


def cmd_purge(args: Any) -> int:
    task_summary.set_stage("加载配置")
    cfg = Config.load(args.config, profile=args.profile)
    privacy = _privacy_enabled(args, cfg=cfg)
    number_arg = getattr(args, "number", None)
    path_arg = getattr(args, "path", None)
    if (number_arg is None) == (path_arg is None):
        raise ConfigError("purge 必须且只能指定 --number 或 --path 之一")
    number_query: str | None = None
    path_rel: str | None = None
    if number_arg is not None:
        number_query = str(number_arg).strip()
        if not number_query:
            raise ConfigError("purge --number 不能为空")
    else:
        path_rel = validate_purge_rel_path(str(path_arg or ""))

    apply = bool(args.yes)
    if apply and str(getattr(args, "confirm_purge", "") or "") != CONFIRM_PURGE_PHRASE:
        raise ConfigError(
            f"--yes 执行定向删除必须同时提供 --confirm-purge \"{CONFIRM_PURGE_PHRASE}\"（原样输入确认短语）"
        )

    _print_purge_warning(
        to_stderr=bool(args.json), local_mode=(cfg.backend == "local")
    )
    client = make_client(cfg)
    task_summary.set_stage("执行定向删除" if apply else "扫描删除目标")
    res = scrub_obj(
        purge_dest(
            client, cfg, number=number_query, path=path_rel,
            apply=apply, history_db=cfg.history_db,
        ),
        secrets=_known_secrets(args, cfg),
    )

    if args.out:
        try:
            out_path = Path(args.out).expanduser().resolve()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(
                json.dumps(res, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
            )
        except Exception as exc:
            res["errors"].append(
                "写入 --out 结果失败：" + scrub_secrets(str(exc), secrets=_known_secrets(args, cfg))
            )

    if apply and res.get("run_dir"):
        try:
            run_dir_path = Path(str(res["run_dir"]))
            purge_json = run_dir_path / "purge.json"
            purge_json.write_text(
                json.dumps(res, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
            )
            task_summary.set_run_dir(run_dir_path)
            task_summary.set_report(purge_json)
        except Exception as exc:
            res["errors"].append(
                "写入 purge.json 失败：" + scrub_secrets(str(exc), secrets=_known_secrets(args, cfg))
            )

    view = purge_public(res) if privacy else res
    task_summary.add("模式", "番号" if res["mode"] == "number" else "相对路径")
    task_summary.add("目标文件", _fmt_count_gib(res.get("target_count"), res.get("target_bytes_GiB")))
    task_summary.add("已删除", _fmt_count_gib(res.get("removed_count"), res.get("removed_GiB")))
    task_summary.add("已不存在", _fmt_int(res.get("already_absent_count")))
    task_summary.add("失败", _fmt_int(res.get("failed_count")))
    task_summary.add("跳过", _fmt_int(res.get("skipped_count")))
    task_summary.add("已删目录", _fmt_int(res.get("removed_folder_count")))
    task_summary.add(
        "历史库删除",
        _fmt_int(res.get("history_removed_count")) if res.get("history_enabled") else "未启用/跳过",
    )
    task_summary.add("备份", "已生成" if res.get("history_backup") else "未生成")
    if not apply:
        task_summary.note("仅预览，未做修改")
    if res.get("errors"):
        task_summary.set_error(f"purge 存在错误：{len(res['errors'])} 条")
    elif apply and res.get("failed"):
        task_summary.set_error(f"purge 删除失败 {res.get('failed_count', 0)} 项")

    if args.json:
        _print(view)
    else:
        _print_purge_text(res, view, privacy=privacy, apply=apply)
        if args.out:
            print(f"\n已保存结果 JSON：{display_path(args.out) if privacy else args.out}")
    return 1 if res.get("errors") or (apply and res.get("failed")) else 0


def cmd_repair(args):
    task_summary.set_stage("加载配置")
    cfg = Config.load(args.config, profile=args.profile)
    if not args.yes:
        task_summary.set_stage("生成修复计划")
        privacy = _privacy_enabled(args, cfg=cfg)
        client = make_client(cfg)
        history = _open_history_read(cfg)
        try:
            plan = build_repair_plan(client, cfg, history)
        finally:
            if history is not None:
                history.close()
        plan["privacy"] = privacy
        if args.run_dir:
            run_dir = Path(args.run_dir).expanduser().resolve()
        else:
            base = cfg.default_runs_dir
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            run_dir = base / f"{stamp}_repair"
            idx = 1
            while run_dir.exists():
                run_dir = base / f"{stamp}_repair_{idx}"
                idx += 1
        run_dir.mkdir(parents=True, exist_ok=True)
        plan_path = run_dir / "repair_plan.json"
        plan_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
        report_path = write_repair_report(run_dir, plan)
        c = plan["counts"]
        task_summary.set_run_dir(run_dir)
        task_summary.set_report(report_path)
        task_summary.add("待改名目录", _fmt_int(c.get("rename_folders")))
        task_summary.add("人工复核", _fmt_int(c.get("hold_count")))
        task_summary.note("仅预览，未执行（加 --yes --run-dir 执行）")
        if args.json:
            _print({
                "run_dir": display_path(run_dir) if privacy else str(run_dir),
                "plan": display_path(plan_path) if privacy else str(plan_path),
                "report": display_path(report_path) if privacy else str(report_path),
                "privacy": bool(privacy),
                "counts": c,
                "holds": (repair_plan_public(plan)["holds"] if privacy
                          else (plan.get("holds") or [])),
            })
            return 0
        if privacy:
            print(f"修复计划已生成：{display_path(plan_path)}")
            print(f"完整报告：{display_path(report_path)}（本机文件，请自行查看）")
            print("已整理根：已隐藏")
        else:
            print(f"修复计划已生成：{plan_path}")
            print(f"已整理根：{plan['dest_root']}")
        print(f"终端存档目录：{c['terminal_folders']} 个；已符合默认规则跳过：{c['already_default_folders']} 个；"
              f"待改名：{c['rename_folders']} 个 {json.dumps(c['rename_by_top'], ensure_ascii=False)}")
        print(f"视频文件名校验：{c['file_names_checked']} 条，非默认待改：{c['file_name_mismatches']} 条")
        print(f"历史库记录：{c['history_records']} 条；需同步目录路径记录：{c['renamed_history_rows_expected']} 条；"
              f"库中缺失目录：{c['history_orphan_folders']} 个")
        print(f"人工复核项：{c['hold_count']} 个")
        if plan.get("holds"):
            print("[人工复核项预览]")
            for i, h in enumerate((plan.get("holds") or [])[:30], 1):
                if privacy:
                    print(f"  - #{i}  原因={h.get('reason')}")
                else:
                    print(f"  - {h.get('folder_rel')}  原因={h.get('reason')}")
        run_display = display_path(run_dir) if privacy else run_dir
        print(f"\n本命令只读预览，未做任何修改；确认后执行：python mdx_tool.py repair --yes --run-dir \"{run_display}\"")
        return 0

    if not args.run_dir:
        raise ConfigError("repair --yes 需要配合 --run-dir 指定已生成的修复计划目录")
    run_dir = Path(args.run_dir).expanduser().resolve()
    plan_path = run_dir / "repair_plan.json"
    if not plan_path.exists():
        raise ConfigError(f"修复计划不存在：{plan_path}（请先不加 --yes 生成预览计划）")
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    privacy = _privacy_enabled(args, cfg=cfg, run_privacy=plan.get("privacy"))
    if plan.get("repair_version") != REPAIR_VERSION:
        if privacy:
            raise ConfigError("修复计划版本不兼容，请重新生成预览计划（详情已隐藏）")
        raise ConfigError(f"修复计划版本不兼容：{plan.get('repair_version')!r}；请重新生成预览计划")
    if plan.get("dest_root") != cfg.dest_root:
        if privacy:
            raise ConfigError("配置目标根与修复计划不一致（详情已隐藏）")
        raise ConfigError(f"配置目标根与计划不一致：{cfg.dest_root} != {plan.get('dest_root')}")
    if str(plan.get("history_db") or "") != str(cfg.history_db or ""):
        if privacy:
            raise ConfigError("配置历史库与修复计划不一致（详情已隐藏）")
        raise ConfigError(
            f"配置历史库与修复计划不一致：{cfg.history_db} != {plan.get('history_db')}"
        )
    lock = RunDirLock(run_dir, "repair.lock").acquire()
    task_summary.set_stage("执行修复")
    report_path = run_dir / "report.md"
    try:
        client = make_client(cfg)
        summary = execute_repair(client, cfg, plan, run_dir, privacy=privacy)
        try:
            report_path = write_repair_report(run_dir, plan, summary)
        except Exception:
            report_path = run_dir / "report.md"
    finally:
        lock.release()
    task_summary.set_run_dir(run_dir)
    if report_path.exists():
        task_summary.set_report(report_path)
    task_summary.add("本次改名", _fmt_int(summary.get("renamed_now")))
    task_summary.add("已提前完成", _fmt_int(summary.get("already_done")))
    task_summary.add("历史库更新", _fmt_int(summary.get("history_updated")))
    task_summary.add("待复核", _fmt_int((plan.get("counts") or {}).get("hold_count")))
    task_summary.add("错误数", len(summary.get("errors") or []))
    if summary.get("status") not in ("done", "nothing_to_do"):
        task_summary.set_error(f"修复未全部完成：{summary.get('status')}，错误/待复核 "
                               f"{len(summary.get('errors') or [])} 个")
    if args.json:
        _print(repair_summary_public(summary) if privacy else scrub_obj(summary, secrets=_known_secrets(args, cfg)))
    elif privacy:
        print(f"修复运行目录：{display_path(run_dir)}")
        print(f"状态：{summary.get('status')}")
        c = summary.get("counts") or {}
        print(f"计划待改名：{c.get('rename_folders', 0)} 个；本次改名：{summary.get('renamed_now', 0)} 个；"
              f"已提前完成：{summary.get('already_done', 0)} 个；历史库更新：{summary.get('history_updated', 0)} 条")
        if summary.get("verified"):
            print("复核：所有新目录名已回读确认，旧目录名已消失")
        if summary.get("backup_path"):
            print("历史库备份：路径已隐藏（见本机 report.md）")
        if summary.get("errors"):
            print(f"错误/待复核项：{len(summary['errors'])} 个（详情已隐藏，见本机 report.md）")
        print(f"完整明细报告：{display_path(report_path)}（本机文件，请自行查看）")
    else:
        print(f"修复运行目录：{run_dir}")
        print(f"状态：{summary.get('status')}")
        c = summary.get("counts") or {}
        print(f"计划待改名：{c.get('rename_folders', 0)} 个；本次改名：{summary.get('renamed_now', 0)} 个；"
              f"已提前完成：{summary.get('already_done', 0)} 个；历史库更新：{summary.get('history_updated', 0)} 条")
        if summary.get("verified"):
            print("复核：所有新目录名已回读确认，旧目录名已消失")
        if summary.get("backup_path"):
            print(f"历史库备份：{summary['backup_path']}")
        if summary.get("errors"):
            print(f"错误/待复核项：{len(summary['errors'])} 个（详见 repair_summary.json）")
    return 0 if summary.get("status") in ("done", "nothing_to_do") else 1


def cmd_history(args):
    task_summary.set_stage("加载配置")
    cfg = Config.load(args.config, profile=args.profile)
    privacy = _privacy_enabled(args, cfg=cfg)
    if not cfg.history_db:
        raise ConfigError("内部历史库未启用（history_db 为空或 off）")
    history = _open_history_read(cfg)
    if history is None:
        task_summary.add("记录总数", 0)
        task_summary.note("历史库尚不存在")
        print("内部历史库尚不存在" + ("（路径已隐藏）" if privacy else f"：{cfg.history_db}"))
        return 0
    try:
        records = history.list_records(args.number, args.limit)
        total = history.count()
    finally:
        history.close()
    task_summary.add("记录总数", _fmt_int(total))
    task_summary.add("显示条数", len(records))
    if args.json:
        if privacy:
            _print(history_public(records, total))
        else:
            _print({"history_db": cfg.history_db, "total": total, "records": records})
        return 0
    print(f"内部历史库：{'已隐藏' if privacy else cfg.history_db}")
    print(f"记录总数：{total}（显示 {len(records)} 条）")
    if not records:
        print("  - 暂无记录（只有归档并复核成功的视频才会入库）")
        return 0
    for i, r in enumerate(records, 1):
        part = f"-cd{int(r['part'])}" if r.get("part") else ""
        sub = "-C" if r.get("subtitle") else ""
        size_gib = int(r.get("size_bytes") or 0) / GIB
        try:
            spec = json.loads(r.get("spec_json") or "{}")
        except Exception:
            spec = {}
        res_label = spec.get("resolution")
        res = f" {res_label}" if res_label else (
            f" {r.get('resolution_height')}p" if r.get("resolution_height") else ""
        )
        if privacy:
            print(f"  - #{i} {r.get('number')}{r.get('mosaic') or ''}{sub}{part} | {size_gib:.3f} GiB{res} | "
                  f"类别={r.get('category') or '-'} | 目标=已隐藏 | 更新={r.get('updated_at')}")
        else:
            print(f"  - {r.get('number')}{r.get('mosaic') or ''}{sub}{part} | {size_gib:.3f} GiB{res} | "
                  f"类别={r.get('category') or '-'} | 目标={r.get('target_path') or '-'} | 更新={r.get('updated_at')}")
    return 0


def cmd_history_import(args):
    task_summary.set_stage("加载配置")
    cfg = Config.load(args.config, profile=args.profile)
    privacy = _privacy_enabled(args, cfg=cfg)
    if not cfg.history_db:
        raise ConfigError("内部历史库未启用（history_db 为空或 off）")
    plan_path = Path(args.plan).expanduser().resolve()
    if plan_path.is_dir():
        plan_path = plan_path / "plan.json"
    if not plan_path.exists():
        raise ConfigError(f"计划文件不存在：{plan_path}")
    run_dir = plan_path.parent
    summary_path = run_dir / "exec_summary.json"
    if not summary_path.exists():
        raise ConfigError(f"缺少执行汇总，拒绝回填未确认成功的运行：{summary_path}")
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    if summary.get("errors"):
        if privacy:
            raise ConfigError(f"该运行存在复核错误，拒绝回填历史库（共 {len(summary.get('errors'))} 条，详情已隐藏）")
        raise ConfigError(f"该运行存在复核错误，拒绝回填历史库：{summary.get('errors')}")
    counts = summary.get("counts") or {}
    if counts.get("archive_files_done") != counts.get("archive_files_total"):
        raise ConfigError("该运行归档未全部完成，拒绝回填历史库")
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    rows = [r for r in plan.get("rows") or [] if r.get("action") == "archive"]
    if not args.yes:
        task_summary.add("待回填记录", len(rows))
        task_summary.note("仅预览，未写入历史库；加 --yes 执行")
        task_summary.set_outcome("success")
        where = "已隐藏" if privacy else cfg.history_db
        print(f"回填预览：将把 {len(rows)} 条已成功归档记录写入 {where}；加 --yes 执行。")
        return 2
    task_summary.set_stage("回填历史库")
    history = _open_history_write(cfg)
    try:
        stats = history.import_archive_rows(rows)
        total = history.count()
    finally:
        history.close()
    task_summary.add("计划归档记录", len(rows))
    task_summary.add("新增", _fmt_int(stats.get("inserted")))
    task_summary.add("更新", _fmt_int(stats.get("updated")))
    task_summary.add("保留库内更优", _fmt_int(stats.get("kept_existing")))
    task_summary.add("库内总记录", _fmt_int(total))
    print(f"历史库回填完成：{'已隐藏' if privacy else cfg.history_db}")
    print(f"计划归档记录 {len(rows)} 条；新增 {stats.get('inserted', 0)}，更新 {stats.get('updated', 0)}，"
          f"保留库内更优 {stats.get('kept_existing', 0)}；当前库内总记录 {total} 条。")
    return 0


def _resolve_ffprobe_for_doctor(cfg: Config):
    if not cfg.probe_specs:
        return True, "已关闭规格探测（probe_specs=false）", "已关闭规格探测（probe_specs=false）"
    resolved = resolve_ffprobe(cfg.ffprobe_path)
    if resolved.ok:
        return True, resolved.detail(), resolved.privacy_detail()
    return False, resolved.error_message(), resolved.privacy_detail()


def _local_dir_read_probe(directory: Path) -> tuple[bool, str]:
    """真实 os.scandir 遍历并关闭目录（不只看 os.access）。"""
    try:
        with os.scandir(directory) as it:
            count = sum(1 for _ in it)
        return True, f"目录存在且可读取（{count} 个直接条目）"
    except PermissionError as exc:
        return False, f"目录不可读/权限不足（{exc.strerror or 'PermissionError'}）"
    except OSError as exc:
        return False, f"目录遍历读取失败（{type(exc).__name__}: {exc.strerror or 'OSError'}）"


def _local_dir_write_probe(directory: Path) -> tuple[bool, str]:
    """独占创建临时文件→写入→fsync→读回校验→无论成败自动删除。"""
    probe_path = directory / f".mdx_doctor_probe_{os.getpid()}_{os.urandom(8).hex()}.tmp"
    payload = b"mdx-doctor-local-rw-v1\n"
    fd: int | None = None
    created = False
    result: tuple[bool, str] = (True, f"写入/读回/自动删除成功（{len(payload)} B）")
    try:
        fd = os.open(str(probe_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        created = True
        fh = os.fdopen(fd, "wb")
        fd = None
        with fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        with open(probe_path, "rb") as rf:
            read_back = rf.read()
        if read_back != payload:
            result = (False, "探测文件读回内容不一致")
    except PermissionError as exc:
        result = (False, f"目录不可写/权限不足（{exc.strerror or 'PermissionError'}）")
    except OSError as exc:
        result = (False, f"目录写入/读回探测失败（{type(exc).__name__}: {exc.strerror or 'OSError'}）")
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if created:
            try:
                probe_path.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                result = (False, f"探测临时文件删除失败，请手动检查隐藏临时文件（{type(exc).__name__}）")
    return result


def _finish_doctor(res: dict, checks_out: list[dict], privacy: bool, as_json: bool) -> int:
    task_summary.add("检查项总数", len(checks_out))
    task_summary.add("通过", sum(1 for c in checks_out if c.get("ok")))
    task_summary.add("未通过（非关键）",
                     sum(1 for c in checks_out if not c.get("ok") and not c.get("critical")))
    task_summary.add("失败（关键）",
                     sum(1 for c in checks_out if not c.get("ok") and c.get("critical")))
    failed_names = [str(c.get("name")) for c in checks_out if not c.get("ok")]
    if failed_names:
        task_summary.note("未通过项：" + "、".join(failed_names))
    if not res["ok"]:
        task_summary.set_error(f"体检未通过：关键检查失败 "
                               f"{sum(1 for c in checks_out if not c.get('ok') and c.get('critical'))} 项")
    if as_json:
        _print(res)
    else:
        print(f"MDx整理工具 {__version__} 环境自检：{'通过' if res['ok'] else '未通过'}{'（隐私模式）' if privacy else ''}")
        for c in checks_out:
            mark = "OK" if c["ok"] else ("FAIL" if c["critical"] else "WARN")
            print(f"  [{mark}] {c['name']}: {c['detail']}")
    return 0 if res["ok"] else 1


def _cmd_doctor_local(args, cfg: Config) -> int:
    """本地模式 doctor：不创建 OpenListClient、不触网；实测各根读写权限并非破坏检查系统回收站。"""
    task_summary.set_stage("检查本地目录与读写权限")
    privacy = _privacy_enabled(args, cfg=cfg)
    secrets = _known_secrets(args, cfg)
    checks: list[dict] = []

    def add(name: str, ok: bool, detail: str, critical: bool = True, privacy_detail: str | None = None):
        checks.append({
            "name": name, "ok": bool(ok), "critical": bool(critical), "detail": detail,
            "privacy_detail": privacy_detail if privacy_detail is not None else ("详情已隐藏" if privacy else None),
        })

    add("config", True, f"配置有效：{cfg.profile or 'default'}；backend=local（原生本地直连）",
        privacy_detail=f"配置有效：{cfg.profile or 'default'}；backend=local")
    add("backend", True, 'backend="local"：不创建 OpenList 客户端、不使用 OpenList 令牌、不发起网络请求',
        privacy_detail='backend="local"：本地直连隔离生效')

    ff_ok, ff_detail, ff_priv = _resolve_ffprobe_for_doctor(cfg)
    add("ffprobe", ff_ok, ff_detail, critical=cfg.probe_specs, privacy_detail=ff_priv)

    for label, raw in (("history_db", cfg.history_db), ("spec_cache", cfg.spec_cache)):
        if not raw:
            add(label, True, "已停用", critical=False, privacy_detail="已停用")
            continue
        target = Path(raw)
        probe = target.parent
        while not probe.exists() and probe.parent != probe:
            probe = probe.parent
        writable = probe.exists() and os.access(probe, os.W_OK)
        add(label, writable, f"{target}（父目录{'可写' if writable else '不可写或不存在'}）",
            critical=True,
            privacy_detail=f"{'可写' if writable else '不可写或不存在'}（路径已隐藏）")

    runs = cfg.default_runs_dir
    probe = runs
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    runs_writable = probe.exists() and os.access(probe, os.W_OK)
    add("runs_dir", runs_writable, str(runs), critical=False,
        privacy_detail="可写（路径已隐藏）" if runs_writable else "不可写或不存在（路径已隐藏）")

    if cfg.report_retention <= 0:
        add("report_retention", True, "全部保留（测试期默认 0；可设为 3 只保留最近 3 次）", critical=False,
            privacy_detail="全部保留")
    else:
        add("report_retention", True, f"仅保留最近 {cfg.report_retention} 次运行目录（旧目录移入 runs/_recycle）",
            critical=False, privacy_detail=f"仅保留最近 {cfg.report_retention} 次")

    add("ad_video_threshold", True,
        f"固定广告小视频剔除：50 MiB（{AD_VIDEO_MAX_BYTES} B，固定启用、不可配置、不可关闭）",
        critical=False,
        privacy_detail=f"固定广告小视频剔除：50 MiB（{AD_VIDEO_MAX_BYTES} B，固定启用）")
    tb = int(cfg.threshold_bytes or 0)
    opt_detail = (f"可选低阈值剔除：已启用，{tb} B（{tb / 1024 ** 3:.3f} GiB）" if tb > 0
                  else "可选低阈值剔除：已关闭（threshold_bytes=0）")
    add("threshold_bytes", True, opt_detail, critical=False, privacy_detail=opt_detail)

    # 系统回收站可用性：只做非破坏性检查（不删文件、不写探测文件、不弹 UI）
    local_root_list = [r for r in (cfg.source_root, cfg.dest_root, cfg.failed_root) if r]
    if sys.platform == "win32":
        ts_ok, ts_detail = system_trash.check_windows_trash_for_paths(local_root_list)
        add("system_trash", ts_ok, ts_detail, critical=True,
            privacy_detail=("系统回收站已启用且三个根位于本地固定磁盘（路径已隐藏；未做删除探测）" if ts_ok
                            else "系统回收站不可用/被禁用或根不在本地固定磁盘（路径已隐藏；本地删除会失败并保留文件）"))
    else:
        ts_ok, ts_detail = system_trash.check_linux_home_trash()
        add("system_trash", ts_ok, ts_detail, critical=False,
            privacy_detail=("桌面/会话 Home trash 可用（路径已隐藏；遵循 freedesktop 规范）" if ts_ok
                            else "桌面/会话 Home trash 不可写/权限不足（路径已隐藏；本地删除可能被拒绝并保留文件）"))

    for label, path_str, optional in (
        ("source_root", cfg.source_root, False),
        ("dest_root", cfg.dest_root, False),
        ("failed_root", cfg.failed_root, True),
    ):
        if not path_str and optional:
            add(label, True, "未配置：识别失败文件原地加失败前缀保留", critical=False,
                privacy_detail="未配置（识别失败文件原地加前缀保留）")
            continue
        root_path = Path(path_str)
        exists_dir = root_path.is_dir()
        add(label, exists_dir,
            f"目录存在：{path_str}" if exists_dir else f"本地目录不存在或不是目录（请先创建）：{path_str}",
            critical=True,
            privacy_detail="目录存在（路径已隐藏）" if exists_dir else "本地目录不存在或不是目录（路径已隐藏）")
        if not exists_dir:
            add(f"{label}_read", False, "目录不存在，无法实测读权限", critical=True,
                privacy_detail="目录不存在，无法实测读权限（路径已隐藏）")
            add(f"{label}_write", False, "目录不存在，无法实测写权限", critical=True,
                privacy_detail="目录不存在，无法实测写权限（路径已隐藏）")
            continue
        r_ok, r_msg = _local_dir_read_probe(root_path)
        add(f"{label}_read", r_ok, f"{path_str}：{r_msg}", critical=True,
            privacy_detail=r_msg if r_ok else f"{r_msg}（路径已隐藏）")
        w_ok, w_msg = _local_dir_write_probe(root_path)
        add(f"{label}_write", w_ok, f"{path_str}：{w_msg}", critical=True,
            privacy_detail=w_msg if w_ok else f"{w_msg}（路径已隐藏）")

    checks_out = [{k: v for k, v in c.items() if k != "privacy_detail"} for c in checks]
    if privacy:
        checks_out = [
            {"name": c["name"], "ok": c["ok"], "critical": c["critical"], "detail": c["privacy_detail"]}
            for c in checks
        ]
    checks_out = scrub_obj(checks_out, secrets=secrets)
    res = {
        "tool": "MDx整理工具",
        "version": __version__,
        "backend": "local",
        "ok": all(c["ok"] for c in checks if c["critical"]),
        "base_url": "已隐藏" if privacy else "",
        "source_root": "已隐藏" if privacy else cfg.source_root,
        "dest_root": "已隐藏" if privacy else cfg.dest_root,
        "failed_root": "已隐藏" if privacy else cfg.failed_root,
        "ad_threshold_bytes": AD_VIDEO_MAX_BYTES,
        "ad_threshold_mib": AD_VIDEO_MAX_BYTES // (1024 * 1024),
        "ad_threshold_fixed_enabled": True,
        "threshold_bytes": tb,
        "threshold_enabled": tb > 0,
        "threshold_GiB": round(tb / 1024 ** 3, 3),
        "privacy": privacy,
        "checks": checks_out,
    }
    task_summary.note("本地模式 doctor 已执行可逆临时文件读写探测（探测文件已自动删除）与系统回收站非破坏检查")
    return _finish_doctor(res, checks_out, privacy, bool(getattr(args, "json", False)))


def cmd_doctor(args):
    """环境自检：云盘模式只读检查 OpenList；本地模式实测各根读写并非破坏检查系统回收站。"""
    task_summary.set_stage("加载配置")
    cfg = Config.load(args.config, args.profile)
    if cfg.backend == "local":
        return _cmd_doctor_local(args, cfg)
    task_summary.set_stage("检查环境")
    privacy = _privacy_enabled(args, cfg=cfg)
    secrets = _known_secrets(args, cfg)
    base_display = redact_url_credentials(cfg.base_url)
    checks: list[dict] = []

    def add(name: str, ok: bool, detail: str, critical: bool = True, privacy_detail: str | None = None):
        checks.append({
            "name": name, "ok": bool(ok), "critical": bool(critical), "detail": detail,
            "privacy_detail": privacy_detail if privacy_detail is not None else (
                "详情已隐藏" if privacy else None),
        })

    add("config", True, f"配置有效：{cfg.profile or 'default'}",
        privacy_detail=f"配置有效：{cfg.profile or 'default'}")
    ff_ok, ff_detail, ff_priv = _resolve_ffprobe_for_doctor(cfg)
    add("ffprobe", ff_ok, ff_detail, critical=cfg.probe_specs, privacy_detail=ff_priv)

    # 本地状态目录：检查最近存在的父目录是否可写，不主动创建用户目录
    for label, raw in (("history_db", cfg.history_db), ("spec_cache", cfg.spec_cache)):
        if not raw:
            add(label, True, "已停用", critical=False, privacy_detail="已停用")
            continue
        target = Path(raw)
        parent = target.parent
        probe = parent
        while not probe.exists() and probe.parent != probe:
            probe = probe.parent
        writable = probe.exists() and os.access(probe, os.W_OK)
        add(label, writable, f"{target}（父目录{'可写' if writable else '不可写或不存在'}）",
            critical=True,
            privacy_detail=f"{'可写' if writable else '不可写或不存在'}（路径已隐藏）")

    runs = cfg.default_runs_dir
    probe = runs
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    runs_writable = probe.exists() and os.access(probe, os.W_OK)
    add("runs_dir", runs_writable, str(runs), critical=False,
        privacy_detail="可写（路径已隐藏）" if runs_writable else "不可写或不存在（路径已隐藏）")
    if cfg.report_retention <= 0:
        add("report_retention", True, "全部保留（测试期默认 0；可设为 3 只保留最近 3 次）", critical=False,
            privacy_detail="全部保留")
    else:
        add("report_retention", True, f"仅保留最近 {cfg.report_retention} 次运行目录（旧目录移入 runs/_recycle）",
            critical=False, privacy_detail=f"仅保留最近 {cfg.report_retention} 次")

    add("ad_video_threshold", True,
        f"固定广告小视频剔除：50 MiB（{AD_VIDEO_MAX_BYTES} B，固定启用、不可配置、不可关闭）",
        critical=False,
        privacy_detail=f"固定广告小视频剔除：50 MiB（{AD_VIDEO_MAX_BYTES} B，固定启用）")
    tb = int(cfg.threshold_bytes or 0)
    if tb > 0:
        opt_detail = f"可选低阈值剔除：已启用，{tb} B（{tb / 1024 ** 3:.3f} GiB）"
    else:
        opt_detail = "可选低阈值剔除：已关闭（threshold_bytes=0）"
    add("threshold_bytes", True, opt_detail, critical=False, privacy_detail=opt_detail)

    client = make_client(cfg)
    source_items = None
    try:
        source_items = client.list_all(cfg.source_root, refresh=True)
        if source_items is None:
            add("openlist", True, f"已连接 {base_display}", privacy_detail="已连接")
            add("source_root", False, f"待整理目录不存在，请先在云盘创建：{cfg.source_root}", critical=True,
                privacy_detail="待整理目录不存在，请先在云盘创建（路径已隐藏）")
        else:
            add("openlist", True, f"已连接 {base_display}；source_root 可列举（{len(source_items)} 项）",
                privacy_detail=f"已连接；source_root 可列举（{len(source_items)} 项）")
            add("source_root", True, f"可列举（{len(source_items)} 项）：{cfg.source_root}", critical=True,
                privacy_detail=f"可列举（{len(source_items)} 项）")
    except Exception as exc:
        add("openlist", False, f"连接或列举 source_root 失败：{_redact(str(exc), secrets=secrets)}",
            privacy_detail=f"连接或列举失败：{safe_error(exc)}")
        add("source_root", False, "OpenList 未连接，无法检查", critical=True,
            privacy_detail="OpenList 未连接，无法检查")

    def check_cloud_dir(label: str, path: str, critical: bool, title: str):
        if source_items is None:
            add(label, False, "OpenList 未连接或读取失败，无法检查", critical=critical,
                privacy_detail="OpenList 未连接或读取失败，无法检查")
            return
        try:
            items = client.list_all(path, refresh=True)
        except Exception as exc:
            add(label, False, f"{title}读取失败：{_redact(str(exc), secrets=secrets)}", critical=critical,
                privacy_detail=f"{title}读取失败：{safe_error(exc)}")
            return
        if items is None:
            add(label, False, f"{title}不存在，请先在云盘创建：{path}", critical=critical,
                privacy_detail=f"{title}不存在，请先在云盘创建（路径已隐藏）")
        else:
            add(label, True, f"{title}可列举（{len(items)} 项）：{path}", critical=critical,
                privacy_detail=f"{title}可列举（{len(items)} 项）")

    check_cloud_dir("dest_root", cfg.dest_root, True, "已整理目录")
    if cfg.failed_root:
        check_cloud_dir("failed_root", cfg.failed_root, True, "识别失败目录")
    else:
        add("failed_root", True, "未配置：识别失败文件将原地加失败前缀保留，下次整理凭前缀跳过，最终报告持续提示", critical=False,
            privacy_detail="未配置（识别失败文件原地加失败前缀保留）")

    checks_out = [{k: v for k, v in c.items() if k != "privacy_detail"} for c in checks]
    if privacy:
        checks_out = [
            {"name": c["name"], "ok": c["ok"], "critical": c["critical"], "detail": c["privacy_detail"]}
            for c in checks
        ]
    checks_out = scrub_obj(checks_out, secrets=secrets)
    res = {
        "tool": "MDx整理工具",
        "version": __version__,
        "backend": "openlist",
        "ok": all(c["ok"] for c in checks if c["critical"]),
        "base_url": "已隐藏" if privacy else base_display,
        "source_root": "已隐藏" if privacy else cfg.source_root,
        "dest_root": "已隐藏" if privacy else cfg.dest_root,
        "failed_root": "已隐藏" if privacy else cfg.failed_root,
        "ad_threshold_bytes": AD_VIDEO_MAX_BYTES,
        "ad_threshold_mib": AD_VIDEO_MAX_BYTES // (1024 * 1024),
        "ad_threshold_fixed_enabled": True,
        "threshold_bytes": tb,
        "threshold_enabled": tb > 0,
        "threshold_GiB": round(tb / 1024 ** 3, 3),
        "privacy": privacy,
        "checks": checks_out,
    }
    return _finish_doctor(res, checks_out, privacy, bool(getattr(args, "json", False)))


CONFIRM_CHANGE_PHRASE = "确认修改目录"


def _validate_config_doc(data: dict, profile: str | None = None) -> Config:
    """用临时文件按纯文档校验配置（忽略当前环境变量覆盖），不触碰真实配置文件。

    临时文件先按保存规则加密令牌（本地模式不含 token），避免明文令牌落盘。
    """
    fd, tmp_name = tempfile.mkstemp(prefix="mdx_cfg_", suffix=".json")
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        prepared = prepare_config_document(data)
        tmp.write_text(json.dumps(prepared, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return Config.load(str(tmp), profile=profile, use_env=False)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def _require_directory_change_confirmation(args, old_cfg: Config, new_cfg: Config) -> list[str]:
    changed: list[tuple[str, str, str]] = []
    if old_cfg.source_root != new_cfg.source_root:
        changed.append(("source_root", old_cfg.source_root, new_cfg.source_root))
    if old_cfg.dest_root != new_cfg.dest_root:
        changed.append(("dest_root", old_cfg.dest_root, new_cfg.dest_root))
    if old_cfg.failed_root != new_cfg.failed_root:
        changed.append(("failed_root", old_cfg.failed_root or "（未配置）", new_cfg.failed_root or "（未配置）"))
    if not changed:
        return []
    print("即将修改已锁定的目录配置：")
    for key, old, new in changed:
        print(f"  - {key}: {old} -> {new}")
    if any(k == "dest_root" for k, _, _ in changed):
        print("注意：修改 dest_root 可能使历史库中旧归档路径失效；工具会先备份旧历史库，再按 new/migrate 方式处理。")
    phrase = getattr(args, "confirm_change", None)
    if phrase is not None:
        if str(phrase).strip() != CONFIRM_CHANGE_PHRASE:
            raise ConfigError(f"二次确认文本不正确：必须原样输入 {CONFIRM_CHANGE_PHRASE}；配置未修改")
        return [k for k, _, _ in changed]
    if sys.stdin.isatty():
        got = input(f"目录修改必须二次确认，请输入“{CONFIRM_CHANGE_PHRASE}”（其他输入取消）：").strip()
        if got != CONFIRM_CHANGE_PHRASE:
            raise ConfigError("已取消：未输入“确认修改目录”，配置未修改")
        return [k for k, _, _ in changed]
    raise ConfigError(
        f"修改目录需要二次确认：请加参数 --confirm-change {CONFIRM_CHANGE_PHRASE}（未修改配置）"
    )


def _handle_history_dest_change(old_cfg: Config, new_cfg: Config, args) -> dict | None:
    if old_cfg.dest_root == new_cfg.dest_root:
        return None
    if not new_cfg.history_db:
        return {"skipped": True, "mode": "", "backup": "", "updated": 0,
                "history_path": "", "note": "历史库已停用，无需处理"}
    mode = getattr(args, "history_mode", None)
    if mode is None and sys.stdin.isatty():
        print("修改 dest_root 涉及本地历史库：")
        print("  new    ：备份旧库并新建空历史库（默认；不修改旧记录）")
        print("  migrate：备份旧库并把 target_path 前缀迁移到新 dest_root（仅归档整体搬迁且结构不变时）")
        got = input("请选择历史库处理方式 [直接回车=new / migrate]：").strip().lower()
        mode = "migrate" if got == "migrate" else "new"
    mode = mode or "new"
    if mode not in ("new", "migrate"):
        raise ConfigError("--history-mode 只能是 new 或 migrate")
    try:
        info = prepare_history_dest_change(
            old_cfg.history_db, new_cfg.history_db, old_cfg.dest_root, new_cfg.dest_root, mode,
            backend=new_cfg.backend,
        )
    except Exception as exc:
        raise ConfigError(f"处理历史库失败，配置未修改：{exc}") from exc
    info["mode"] = mode
    return info


def _print_history_change_info(info: dict | None):
    if not info:
        return
    if info.get("skipped"):
        print(f"历史库：{info.get('note') or '无需处理'}")
        return
    if info.get("backup"):
        print(f"旧历史库已备份：{info['backup']}")
    if info.get("mode") == "migrate":
        print(f"历史库已按新 dest_root 迁移 target_path：{info.get('updated', 0)} 条")
    else:
        print(f"历史库：已新建空库：{info.get('history_path')}")
    print("如新 dest_root 下已有旧归档文件且需要历史库识别，请手动运行 history-rebuild --yes（只读扫描、不跑 ffprobe）。")


def _parse_tgto_toggle(value, default: bool) -> bool:
    """解析 config-init 的 --tgto-sync-enabled 取值（on/off）；空值保留默认。"""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text == "":
        return default
    if text in ("on", "true", "yes", "1"):
        return True
    if text in ("off", "false", "no", "0"):
        return False
    raise ConfigError("--tgto-sync-enabled 只能是 on 或 off")


def cmd_config_init(args):
    explicit_env = explicit_config_path(None)
    if args.output:
        out = Path(args.output).expanduser()
    elif explicit_env is not None:
        out = explicit_env
    else:
        out = default_config_path()
    existing = None
    existing_raw: dict = {}
    if out.exists():
        if not args.force:
            raise ConfigError(
                f"配置文件已存在：{out}；如仅修改目录请使用 config-set-dirs，"
                "如确需重新初始化请加 --force（修改目录仍需输入“确认修改目录”二次确认）"
            )
        try:
            existing = Config.load(str(out), use_env=False)
        except Exception:
            existing = None
        try:
            existing_raw = read_config_document(out)
        except Exception:
            existing_raw = {}

    def ask(value, prompt, default=None, secret=False, required=False):
        if value is not None:
            return str(value).strip()
        if sys.stdin.isatty():
            shown = f"{prompt}"
            if default not in (None, ""):
                shown += f"（默认 {default}）"
            shown += "："
            got = getpass.getpass(shown) if secret else input(shown)
            got = got.strip()
            if got:
                return got
        if default is not None:
            return str(default).strip()
        if required:
            raise ConfigError(f"缺少必要参数：{prompt}")
        return ""

    is_interactive = sys.stdin.isatty()
    backend = str(getattr(args, "backend", None) or (existing.backend if existing is not None else "openlist")).strip().lower()
    if backend not in ("openlist", "local"):
        raise ConfigError(f'非法的 backend：{backend!r}（只能是 "openlist" 或 "local"）')
    is_local = backend == "local"

    if is_interactive:
        if is_local:
            print("本地直连模式提示：请使用本机原生绝对路径（Windows 如 D:\\Media\\待整理，POSIX 如 /mnt/media/待整理）；"
                  "请先在本机创建三个根目录（工具不会自动创建根目录，也不支持 UNC/网络路径）。")
        else:
            print("首次配置提示：请先在云盘中手动创建待整理目录与已整理目录（本工具不会自动创建根目录，也不会应用未指定目录）。")
        print("识别失败目录为可选项：留空则识别失败文件在原目录加失败原因前缀保留，下次整理凭前缀跳过重复解析/探测并在最终报告持续提示；指定后须先手动创建该目录。")

    if is_local:
        # 本地直连不询问、不读取、不保存任何 OpenList 地址或令牌
        base_url = ""
        token = ""
        src_prompt = "待整理目录 source_root（本机原生绝对路径，如 D:\\Media\\待整理 或 /mnt/media/待整理，须非根目录且互不嵌套）"
        dst_prompt = "已整理目录 dest_root（本机原生绝对路径，如 D:\\Media\\已整理 或 /mnt/media/已整理）"
        fail_prompt = "识别失败目录 failed_root（可选本机绝对路径；留空=原地加失败前缀保留）"
    else:
        base_url = ask(args.base_url, "OpenList 地址（如 http://127.0.0.1:5244）", "http://127.0.0.1:5244")
        token = ask(args.token or os.environ.get("OPENLIST_TOKEN"), "OpenList 令牌", secret=True, required=True)
        src_prompt = "待整理目录 source_root（云盘绝对路径，必须先创建）"
        dst_prompt = "已整理目录 dest_root（云盘绝对路径，必须先创建）"
        fail_prompt = "识别失败目录 failed_root（可选；留空=失败文件在原目录加前缀保留、下次整理凭前缀跳过并在报告提示）"

    source_root = ask(args.source_root, src_prompt, required=True)
    dest_root = ask(args.dest_root, dst_prompt, required=True)
    failed_root = ask(args.failed_root, fail_prompt, default="")
    if is_local:
        default_hist = (existing.history_db if existing and existing.backend == "local" and existing.history_db
                        else config_module.DEFAULT_LOCAL_HISTORY_DB)
        default_spec = (existing.spec_cache if existing and existing.backend == "local" and existing.spec_cache
                        else config_module.DEFAULT_LOCAL_SPEC_CACHE)
        default_runs = (existing.runs_dir if existing and existing.backend == "local" and existing.runs_dir
                        else config_module.DEFAULT_LOCAL_RUNS_DIR)
    else:
        default_hist = existing.history_db if existing and existing.history_db else (
            "off" if existing is not None else "~/.config/mdx-tool/mdx_history.sqlite3"
        )
        default_spec = existing.spec_cache if existing and existing.spec_cache else (
            "off" if existing is not None else "~/.config/mdx-tool/spec_cache.json"
        )
        default_runs = ""
    default_ff = existing.ffprobe_path if existing and existing.ffprobe_path else "auto"
    history_db = ask(args.history_db, "历史库路径", default_hist)
    spec_cache = ask(args.spec_cache, "规格缓存路径", default_spec)
    ffprobe_path = ask(args.ffprobe_path, "ffprobe 路径（auto 表示系统 PATH 优先、内置兜底）", default_ff)
    runs_dir = str(getattr(args, "runs_dir", None) or default_runs).strip() if is_local else ""
    report_retention = getattr(args, "report_retention", None)
    if report_retention is None:
        report_retention = existing.report_retention if existing is not None else 0

    # TgtoDrive STRM 同步钩子（可选；只取显式命令行参数，未传时保留旧配置/默认值，不参与任何交互式问答）
    tgto_enabled_default = bool(existing.tgto_sync_enabled) if existing is not None else False
    tgto_sync_enabled = _parse_tgto_toggle(getattr(args, "tgto_sync_enabled", None), tgto_enabled_default)
    tgto_base_url_arg = getattr(args, "tgto_base_url", None)
    tgto_base_url = (
        str(tgto_base_url_arg).strip() if tgto_base_url_arg is not None
        else (existing.tgto_base_url if existing is not None else "")
    )
    tgto_group_id_arg = getattr(args, "tgto_group_id", None)
    tgto_group_id = (
        str(tgto_group_id_arg).strip() if tgto_group_id_arg is not None
        else (existing.tgto_group_id if existing is not None else "")
    )
    if tgto_group_id:
        group_problem = group_id_problem(tgto_group_id)
        if group_problem:
            raise ConfigError(group_problem)
    tgto_token_new: str | None = None
    if getattr(args, "tgto_token", None) is not None:
        tgto_token_new = str(args.tgto_token).strip()

    data = {
        "base_url": base_url,
        "token": token,
        "source_root": source_root,
        "dest_root": dest_root,
        "failed_root": failed_root,
        "ltx_dir_name": existing.ltx_dir_name if existing else "LTX",
        "folder_version_rules": list(existing.folder_version_rules) if existing else [],
        "privacy": bool(existing.privacy) if existing else False,
        "exclude_names": list(existing.exclude_names) if existing else [],
        "threshold_bytes": existing.threshold_bytes if existing else DEFAULT_THRESHOLD_BYTES,
        "request_interval": existing.request_interval if existing else 0.7,
        "workers": existing.workers if existing else 3,
        "dir_settle_seconds": existing.dir_settle_seconds if existing else 12.0,
        "history_db": history_db,
        "probe_specs": existing.probe_specs if existing else True,
        "ffprobe_path": ffprobe_path,
        "probe_timeout_seconds": existing.probe_timeout_seconds if existing else 60.0,
        "spec_cache": spec_cache,
        "report_retention": int(report_retention),
        "tgto_sync_enabled": bool(tgto_sync_enabled),
        "tgto_base_url": str(tgto_base_url).strip(),
        "tgto_group_id": str(tgto_group_id).strip(),
    }
    if is_local:
        # 明确不落 OpenList 地址/令牌字段；使用独立本地历史库/缓存/runs-local 默认值
        data.pop("base_url", None)
        data.pop("token", None)
        data["backend"] = "local"
        data["runs_dir"] = runs_dir
        data["request_interval"] = 0.0
        data["dir_settle_seconds"] = 0.0
    else:
        data["backend"] = "openlist"
    if tgto_token_new is not None:
        if tgto_token_new:
            data["tgto_token"] = tgto_token_new
        # 显式传入空串表示清空 tgto 令牌（不写 token / token_enc）
    elif isinstance(existing_raw.get("tgto_token_enc"), str) and existing_raw.get("tgto_token_enc"):
        data["tgto_token_enc"] = existing_raw["tgto_token_enc"]
    elif isinstance(existing_raw.get("tgto_token"), str) and existing_raw.get("tgto_token"):
        data["tgto_token"] = existing_raw["tgto_token"]
    new_cfg = _validate_config_doc(data)
    hist_info = None
    if existing is not None:
        changed = _require_directory_change_confirmation(args, existing, new_cfg)
        if "dest_root" in changed:
            hist_info = _handle_history_dest_change(existing, new_cfg, args)
    backup = save_config_document(out, data)
    task_summary.note("配置已保存")
    if backup:
        task_summary.note("原配置已备份")
    print(f"已生成配置：{out}")
    if backup:
        print(f"原配置已备份：{backup}")
    _print_history_change_info(hist_info)
    if is_local:
        print("下一步：运行 `python mdx_tool.py doctor` 实测本地三个根目录读写权限并检查系统回收站可用性（探测文件自动删除）；"
              "日常整理直接运行 `python mdx_tool.py organize`（本地直连附属模式，不访问 OpenList）。")
    else:
        print("下一步：运行 `python mdx_tool.py doctor` 检查 OpenList 与三个目录是否存在；日常整理直接运行 `python mdx_tool.py organize`。")
    return 0


def cmd_config_tgto(args):
    """非交互更新 TgtoDrive 同步钩子配置（不改 OpenList 令牌与三个目录，不创建/修改同步组）。"""
    path = resolve_config_path(args.config)
    if not path.exists():
        raise ConfigError("尚未配置：请先运行 config-init 生成配置，再用 config-tgto 设置 TgtoDrive 钩子")
    raw = read_config_document(path)
    target = _profile_section(raw, args.profile)
    changed: list[str] = []
    enabled_arg = getattr(args, "tgto_sync_enabled", None)
    if enabled_arg is not None:
        target["tgto_sync_enabled"] = _parse_tgto_toggle(enabled_arg, False)
        changed.append("tgto_sync_enabled")
    base_url_arg = getattr(args, "tgto_base_url", None)
    if base_url_arg is not None:
        tgto_base_url = str(base_url_arg).strip().rstrip("/")
        if tgto_base_url and not (tgto_base_url.startswith("http://") or tgto_base_url.startswith("https://")):
            raise ConfigError("--tgto-base-url 必须以 http:// 或 https:// 开头")
        target["tgto_base_url"] = tgto_base_url
        changed.append("tgto_base_url")
    group_arg = getattr(args, "tgto_group_id", None)
    if group_arg is not None:
        group_id = str(group_arg).strip()
        if group_id:
            problem = group_id_problem(group_id)
            if problem:
                raise ConfigError(problem)
        target["tgto_group_id"] = group_id
        changed.append("tgto_group_id")
    token_arg = getattr(args, "tgto_token", None)
    if token_arg is not None:
        token_val = str(token_arg).strip()
        target.pop("tgto_token_enc", None)
        target.pop("tgto_token", None)
        if token_val:
            target["tgto_token"] = token_val
        changed.append("tgto_token")
    if not changed:
        raise ConfigError("未提供要修改的项：--tgto-sync-enabled on|off / --tgto-base-url / --tgto-token / --tgto-group-id")
    backup = save_config_document(path, raw, profile=args.profile)
    task_summary.note("已修改字段：" + ",".join(changed))
    task_summary.note("配置已保存")
    print(f"已更新 TgtoDrive 同步钩子配置（{'、'.join(changed)}）" + (f"；原配置已备份：{backup}" if backup else ""))
    print("提示：CLI 不创建/修改 TgtoDrive 同步组；请先在 TgtoDrive「手动 STRM 同步」手动创建组，"
          "再用 `tgto-groups` 查到组 ID 并填入 tgto_group_id。")
    return 0


def cmd_config_threshold(args):
    """非交互设置/关闭可选低阈值剔除：只改 threshold_bytes 一个字段，其它字段与加密令牌保留。"""
    path = resolve_config_path(args.config)
    if not path.exists():
        raise ConfigError("尚未配置：请先运行 config-init 生成配置，再用 config-threshold 设置可选低阈值")
    raw = read_config_document(path)
    target = _profile_section(raw, args.profile)
    below = getattr(args, "below_gib", None)
    off = bool(getattr(args, "off", False))
    if (below is not None) == off:
        raise ConfigError("必须且只能指定 --below-gib <GiB> 或 --off 之一")
    if off:
        target["threshold_bytes"] = 0
        backup = save_config_document(path, raw, profile=args.profile)
        task_summary.note("threshold_bytes=0（关闭）")
        task_summary.note("配置已保存")
        print("可选低阈值剔除已关闭（threshold_bytes=0）"
              + (f"；原配置已备份：{backup}" if backup else ""))
        return 0
    bytes_val = parse_below_gib_bytes(below)
    if bytes_val <= 0:
        raise ConfigError("--below-gib 必须大于 0（如需关闭请使用 --off）")
    target["threshold_bytes"] = bytes_val
    backup = save_config_document(path, raw, profile=args.profile)
    task_summary.note("threshold_bytes 已设置")
    task_summary.note("配置已保存")
    print(f"可选低阈值剔除已启用：{bytes_val} B（{bytes_val / 1024 ** 3:.3f} GiB，严格小于阈值）"
          + (f"；原配置已备份：{backup}" if backup else ""))
    return 0


def cmd_tgto_groups(args):
    """只读查询 TgtoDrive 手动同步组（provider=123），供使用者选择要立即同步的组。"""
    cfg = Config.load(args.config, profile=args.profile)
    if cfg.backend == "local":
        raise ConfigError("tgto-groups 属于 OpenList/TgtoDrive 网盘同步功能，本地 backend=local 模式不调用")
    res = list_manual_groups(cfg, secrets=_known_secrets(args, cfg))
    if not res.get("ok"):
        task_summary.set_error("查询 TgtoDrive 同步组失败")
        print(f"查询 TgtoDrive 同步组失败：{res.get('message') or '未知错误'}", file=sys.stderr)
        return 1
    groups = res.get("groups") or []
    task_summary.add("同步组数量", len(groups))
    if getattr(args, "json", False):
        print(json.dumps({"ok": True, "provider": "123", "groups": groups}, ensure_ascii=False, indent=2))
        return 0
    if not groups:
        print("TgtoDrive 当前没有 provider=123 的手动同步组。")
        print("请先在 TgtoDrive 的「手动 STRM 同步」中手动创建并保存同步组（CLI 不会创建组）。")
        return 0
    print(f"TgtoDrive 手动同步组（provider=123，共 {len(groups)} 个）：")
    for idx, group in enumerate(groups, 1):
        print(f"  {idx}. 组ID={group.get('id') or '-'} | 名称={group.get('folder_name') or '-'}"
              f" | folder_id={group.get('folder_id') or '-'} | strm_dir={group.get('strm_dir') or '-'}")
    print("查到组 ID 后写入配置：python mdx_tool.py config-tgto --tgto-group-id <组ID>"
          "（CLI 不创建/修改/删除组，只触发所选组的立即同步）。")
    return 0


def cmd_config_set_dirs(args):
    """修改持久锁定的三个目录；必须二次确认输入“确认修改目录”。"""
    path = resolve_config_path(args.config)
    raw = read_config_document(path)
    old_cfg = Config.load(args.config, args.profile, use_env=False)
    all_none = args.source_root is None and args.dest_root is None and args.failed_root is None
    if all_none:
        if not sys.stdin.isatty():
            raise ConfigError("请至少指定一个目录参数：--source-root / --dest-root / --failed-root")
        print("当前目录配置：")
        print(f"  source_root = {old_cfg.source_root}")
        print(f"  dest_root   = {old_cfg.dest_root}")
        print(f"  failed_root = {old_cfg.failed_root or '（未配置，失败文件原地加前缀保留）'}")
        src_in = input(f"新 source_root（回车保持不变 [{old_cfg.source_root}]）：").strip()
        dst_in = input(f"新 dest_root（回车保持不变 [{old_cfg.dest_root}]）：").strip()
        failed_label = old_cfg.failed_root or "未配置"
        failed_in = input(
            f"新 failed_root（回车保持不变 [{failed_label}]；输入 - 清空=失败文件原地加前缀保留）："
        ).strip()
        new_src = src_in or old_cfg.source_root
        new_dst = dst_in or old_cfg.dest_root
        if failed_in == "":
            new_failed = old_cfg.failed_root
        elif failed_in in ("-", "off", "none"):
            new_failed = ""
        else:
            new_failed = failed_in
    else:
        new_src = args.source_root if args.source_root is not None else old_cfg.source_root
        new_dst = args.dest_root if args.dest_root is not None else old_cfg.dest_root
        if args.failed_root is not None:
            new_failed = "" if args.failed_root.strip().lower() in ("off", "none", "-", "") else args.failed_root
        else:
            new_failed = old_cfg.failed_root

    candidate = json.loads(json.dumps(raw))
    section = _profile_section(candidate, args.profile)
    section["source_root"] = new_src
    section["dest_root"] = new_dst
    section["failed_root"] = new_failed
    section.pop("temp_root", None)
    new_cfg = _validate_config_doc(candidate, profile=args.profile)
    if (new_cfg.source_root == old_cfg.source_root and new_cfg.dest_root == old_cfg.dest_root
            and new_cfg.failed_root == old_cfg.failed_root):
        task_summary.note("目录配置未变化，未写入配置")
        print("目录配置未发生变化，未写入配置。")
        return 0
    changed_keys = _require_directory_change_confirmation(args, old_cfg, new_cfg)
    hist_info = _handle_history_dest_change(old_cfg, new_cfg, args)
    backup = save_config_document(path, candidate, profile=args.profile)
    task_summary.note("配置已保存")
    if changed_keys:
        task_summary.note("已修改字段：" + ",".join(changed_keys))
    print("目录配置已更新并持久锁定（后续更改仍需二次确认输入“确认修改目录”）。")
    print(f"  source_root = {new_cfg.source_root}")
    print(f"  dest_root   = {new_cfg.dest_root}")
    print(f"  failed_root = {new_cfg.failed_root or '（未配置，识别失败文件原地加前缀保留）'}")
    if backup:
        print(f"原配置已备份：{backup}")
    _print_history_change_info(hist_info)
    return 0


def _new_run_dir(cfg: Config) -> Path:
    base = cfg.default_runs_dir
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    run_dir = base / stamp
    idx = 1
    while run_dir.exists():
        run_dir = base / f"{stamp}_{idx}"
        idx += 1
    return run_dir


def _prune_old_runs(cfg: Config, current_run_dir: Path) -> dict:
    """按 report_retention 保留最近 N 次运行目录；旧目录移入 runs/_recycle（可恢复，不永久删除）。"""
    keep_n = int(cfg.report_retention or 0)
    if keep_n <= 0:
        return {"enabled": False, "moved": [], "kept": 0}
    base = cfg.default_runs_dir
    if not base.exists():
        return {"enabled": True, "moved": [], "kept": 0}
    runs = []
    for p in base.iterdir():
        if not p.is_dir() or p.name == "_recycle":
            continue
        if (p / "plan.json").exists() or (p / "organize.log").exists() or (p / "repair_plan.json").exists():
            runs.append(p)
    runs.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
    keep = set(runs[:keep_n])
    cur = current_run_dir.resolve()
    if cur not in {p.resolve() for p in keep} and current_run_dir in runs:
        keep.add(current_run_dir)
    recycle = base / "_recycle"
    moved = []
    for p in runs:
        if p in keep:
            continue
        recycle.mkdir(parents=True, exist_ok=True)
        target = recycle / p.name
        idx = 1
        while target.exists():
            target = recycle / f"{p.name}_{idx}"
            idx += 1
        p.replace(target)
        moved.append(p.name)
    return {"enabled": True, "moved": moved, "kept": len(keep)}


def _preflight_roots(client, cfg: Config):
    root_kind = "本机目录" if cfg.backend == "local" else "云盘目录"
    for label, root in (("待整理目录 source_root", cfg.source_root),
                        ("已整理目录 dest_root", cfg.dest_root)):
        if client.list_all(root, refresh=True) is None:
            raise FatalAbort(f"{label} 不存在：{root}；请先在{root_kind}创建，工具不会自动创建根目录")
    if cfg.failed_root and client.list_all(cfg.failed_root, refresh=True) is None:
        raise FatalAbort(
            f"识别失败目录 failed_root 不存在：{cfg.failed_root}；请先在{root_kind}创建该目录，"
            "或在配置中留空 failed_root 让识别失败文件原地加失败前缀保留"
        )


def _emit_final_report(summary: dict, privacy: bool, run_dir: Path, report_path: Path | None, log_path: Path,
                       secrets=None):
    secrets = secrets if secrets is not None else _known_secrets()
    errors = summary.get("errors") or []
    if errors:
        print(f"\n整理完成，但复核存在错误：{len(errors)} 条")
        if privacy:
            print("  - 错误详情已隐藏，见本机 report.md")
        else:
            for e in errors:
                print(f"  - {_redact(e, secrets=secrets)}")
    else:
        print("\n整理完成，自动执行并复核通过。")
    _print_trash_numbered(summary, privacy)
    _print_replaced_numbered(summary, privacy)
    _print_failed_moved(summary, privacy)
    _print_subtitle_aux(summary)
    _print_warnings(summary, privacy, secrets=secrets)
    if privacy:
        print(f"\n运行目录：{display_path(run_dir)}")
        print(f"过程日志：{display_path(log_path)}（本机文件）")
        if report_path is not None:
            print(f"完整明细报告：{display_path(report_path)}（本机文件，请自行查看）")
    else:
        print(f"\n运行目录：{run_dir}")
        print(f"过程日志：{log_path}")
        if report_path is not None:
            print(f"完整明细报告：{report_path}")


def cmd_organize(args):
    """一条龙整理：轻量预检 → 自动只读计划 → 自动 apply → 最终统一报告；中途输出仅落本地日志。"""
    task_summary.set_stage("预检根目录")
    cfg = Config.load(args.config, args.profile)
    raw_below = getattr(args, "below_gib", None)
    if raw_below is not None:
        parse_below_gib_bytes(raw_below)  # 提前校验单次阈值参数，非法直接报 ConfigError
    privacy = _privacy_enabled(args, cfg=cfg)
    probe_enabled = bool(cfg.probe_specs and not getattr(args, "no_probe", False))
    if probe_enabled:
        _resolve_ffprobe(cfg)
    client = make_client(cfg)
    _preflight_roots(client, cfg)
    run_dir = _new_run_dir(cfg)
    run_dir.mkdir(parents=True, exist_ok=True)
    log_path = run_dir / "organize.log"
    task_summary.set_run_dir(run_dir)
    task_summary.set_log(log_path)
    plan_args = argparse.Namespace(
        config=args.config, profile=args.profile, privacy=bool(getattr(args, "privacy", False)),
        no_probe=bool(getattr(args, "no_probe", False)), run_dir=str(run_dir), json=False,
        below_gib=raw_below,
    )
    apply_args = argparse.Namespace(
        plan=str(run_dir / "plan.json"), config=args.config, profile=args.profile,
        privacy=bool(getattr(args, "privacy", False)), yes=True, workers=getattr(args, "workers", None),
        below_gib=raw_below,
    )
    # organize 自行在最终报告后触发一次 TgtoDrive 钩子，避免内部 apply 重复触发
    apply_args._defer_tgto_sync = True
    failure = None
    secrets = _known_secrets(args, cfg)
    with open(log_path, "a", encoding="utf-8") as lf, contextlib.redirect_stdout(lf), contextlib.redirect_stderr(lf):
        print(f"=== organize 开始 {datetime.now().astimezone().isoformat(timespec='seconds')} ===")
        try:
            task_summary.set_stage("生成整理计划")
            rc_plan = cmd_plan(plan_args)
            if rc_plan != 0:
                raise FatalAbort("整理计划生成失败")
            task_summary.set_stage("执行整理")
            rc_apply = cmd_apply(apply_args)
            print(f"=== organize 结束 plan_rc={rc_plan} apply_rc={rc_apply} ===")
        except Exception as exc:
            print(_redact(traceback.format_exc(), secrets=secrets).rstrip(), file=sys.stderr)
            failure = exc
    summary = None
    summary_path = run_dir / "exec_summary.json"
    if summary_path.exists():
        try:
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
        except Exception:
            summary = None
    report_path = run_dir / "report.md"
    task_summary.set_run_dir(run_dir)
    task_summary.set_log(log_path)
    task_summary.clear_metrics()
    if failure is not None or summary is None:
        detail = safe_error(failure) if privacy and failure is not None else _redact(
            str(failure or "未生成执行汇总"), secrets=secrets
        )
        task_summary.set_error(detail)
        if report_path.exists():
            task_summary.set_report(report_path)
        if privacy:
            print(f"整理未完成：{detail}")
            print(f"运行目录：{display_path(run_dir)}；过程日志：{display_path(log_path)}（本机文件）")
        else:
            print(f"整理未完成：{detail}")
            print(f"运行目录：{run_dir}")
            print(f"过程日志：{log_path}")
            print(f"完整明细报告：{report_path if report_path.exists() else '未生成'}")
        return 1
    if report_path.exists():
        task_summary.set_report(report_path)
    _record_exec_metrics(summary)
    if summary.get("errors"):
        task_summary.set_error(f"复核存在错误：{len(summary['errors'])} 条")
    else:
        task_summary.set_stage("输出最终报告")
    _emit_final_report(summary, privacy, run_dir, report_path if report_path.exists() else None, log_path, secrets=secrets)
    _maybe_tgto_sync(args, cfg, summary, run_dir, privacy, secrets=secrets)
    prune_info = _prune_old_runs(cfg, run_dir)
    if prune_info.get("moved"):
        print(f"按 report_retention={cfg.report_retention} 将 {len(prune_info['moved'])} 个更早运行目录移入 runs/_recycle（未永久删除）。")
    try:
        with open(log_path, "a", encoding="utf-8") as lf:
            lf.write(f"\nprune={json.dumps(prune_info, ensure_ascii=False)}\n")
    except OSError:
        pass
    return 1 if (summary.get("errors") or []) else 0


def _record_rebuild_metrics(folders_scanned: int, rows: list, unparsed: int,
                            stats: dict | None = None, *, from_snapshot: bool = False) -> None:
    task_summary.add("归档目录数", _fmt_int(folders_scanned))
    task_summary.add("解析视频数", len(rows))
    task_summary.add("未能解析", _fmt_int(unparsed))
    if stats is None:
        task_summary.note("仅预览，未写库")
    else:
        task_summary.add("写入新增", _fmt_int(stats.get("inserted")))
        task_summary.add("写入更新", _fmt_int(stats.get("updated")))
        task_summary.add("写入保留", _fmt_int(stats.get("kept_existing")))
        task_summary.note("复用扫描快照写库" if from_snapshot else "重新扫描并写库")


def _dup_size_hint_line(dup_groups: list[dict]) -> str:
    if not dup_groups:
        return "同字节跨番号检查（大小严格大于 50 MiB）：未发现同字节跨番号记录"
    return (f"同字节跨番号检查（大小严格大于 50 MiB）：发现 {len(dup_groups)} 组同字节跨番号记录"
            "（仅提示，不阻断重建，请人工核对）")


def cmd_history_rebuild(args):
    """手动限速只读扫描 dest_root 并重建本地历史库；不运行 ffprobe、不下载视频，默认预览。

    预览扫描会原子落盘本地扫描快照；确认后用 ``--yes --from-rows <快照>`` 直接写库，不再访问云盘。
    """
    task_summary.set_stage("加载配置")
    cfg = Config.load(args.config, args.profile)
    privacy = _privacy_enabled(args, cfg=cfg)
    if not cfg.history_db:
        raise ConfigError("history_db 未启用，无法重建历史库")
    from_rows = getattr(args, "from_rows", None)
    dump_rows = getattr(args, "dump_rows", None)
    allow_stale = bool(getattr(args, "allow_stale", False))
    if from_rows and dump_rows:
        raise ConfigError("--from-rows 与 --dump-rows 互斥：不能同时复用已有快照和另存新快照")
    from_snapshot = bool(from_rows)
    snapshot_path: Path | None = None
    snapshot_created_at = None
    rows: list[dict] = []
    folders_scanned = 0
    unparsed = 0
    api_calls = 0

    def _enrich_dup_summary(summary_dict: dict) -> list[dict]:
        groups = find_duplicate_size_groups(rows, include_paths=False)
        summary_dict["duplicate_size_groups"] = groups
        summary_dict["duplicate_size_group_count"] = len(groups)
        return groups

    if from_rows:
        snapshot_path = Path(str(from_rows)).expanduser()
        snapshot = load_scan_snapshot(snapshot_path, cfg.dest_root, allow_stale=allow_stale)
        rows = list(snapshot.get("rows") or [])
        snap_summary = snapshot.get("summary") or {}
        folders_scanned = int(snap_summary.get("folders_scanned") or 0)
        unparsed = int(snap_summary.get("videos_unparsed") or 0)
        snapshot_created_at = snapshot.get("created_at")
        summary = {
            "dest_root": "已隐藏" if privacy else cfg.dest_root,
            "folders_scanned": folders_scanned,
            "videos_parsed": len(rows),
            "videos_unparsed": unparsed,
            "api_calls": 0,
            "from_snapshot": True,
            "snapshot_created_at": snapshot_created_at,
        }
        dup_groups = _enrich_dup_summary(summary)
        if not args.yes:
            shown_snapshot = display_path(snapshot_path) if privacy else str(snapshot_path)
            _record_rebuild_metrics(folders_scanned, rows, unparsed, from_snapshot=True)
            print("历史库只读扫描预览（复用扫描快照，未访问云盘；不跑 ffprobe）：")
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            print(_dup_size_hint_line(dup_groups))
            print(f"使用扫描快照：{shown_snapshot}")
            print(f"确认后加 --yes --from-rows {shown_snapshot} 直接写库（不重扫）。")
            return 0
    else:
        task_summary.set_stage("扫描已整理目录")
        client = make_client(cfg)
        if client.list_all(cfg.dest_root, refresh=True) is None:
            raise FatalAbort(f"已整理目录不存在：{cfg.dest_root}")
        scan = _scan_terminal_folders(client, cfg)
        res_map = {"8K": ("8K", 4320), "4K": ("4K", 2160), "1080P": ("1080P", 1080), "720P": ("720P", 720)}
        for folder in scan["folders"]:
            folders_scanned += 1
            folder_rel = folder["folder_rel"]
            top = folder_rel.split("/", 1)[0]
            items = client.list_all(f"{cfg.dest_root}/{folder_rel}", refresh=True)
            if items is None:
                continue
            for it in items:
                if it.get("is_dir"):
                    continue
                name = str(it.get("name") or "")
                stem, ext = split_ext(name)
                if not ext or ext not in VIDEO_EXTS:
                    continue
                parsed = parse_media_name(name, ltx_suffix=(top == "LTX"), parent_name=folder.get("name") or "")
                number = str(parsed.get("number") or "")
                if not number:
                    unparsed += 1
                    continue
                attrs = dict(parsed.get("attributes") or {})
                res_label = None
                res_height = None
                m = re.search(r"-(8K|4K|1080P|720P)(?=-|\.|$)", stem, re.I)
                if m:
                    res_label, res_height = res_map.get(m.group(1).upper(), (None, None))
                size = int(it.get("size") or 0)
                target_path = f"{cfg.dest_root}/{folder_rel}/{name}"
                rows.append({
                    "path": target_path, "name": name, "size": size,
                    "number": number, "extra": parsed.get("extra"), "part": parsed.get("part"),
                    "kind": parsed.get("kind"), "mosaic": parsed.get("mosaic") or "",
                    "subtitle": bool(parsed.get("subtitle")), "attributes": attrs,
                    "version_tier": int(parsed.get("version_tier") or 1),
                    "version_label": parsed.get("version_label") or "unknown",
                    "version_source": parsed.get("version_source") or "default",
                    "domestic": bool(parsed.get("domestic")),
                    "domestic_reasons": list(parsed.get("domestic_reasons") or []),
                    "category": top if top in CATEGORY_DIRS else "其他",
                    "folder_rel": folder_rel, "target_name": name, "target_path": target_path,
                    "resolution_height": res_height, "resolution": res_label, "ext": ext,
                    "spec_summary": None,
                })
        api_calls = getattr(client, "call_count", 0)
        summary = {
            "dest_root": "已隐藏" if privacy else cfg.dest_root,
            "folders_scanned": folders_scanned,
            "videos_parsed": len(rows),
            "videos_unparsed": unparsed,
            "api_calls": api_calls,
        }
        dup_groups = _enrich_dup_summary(summary)
        snapshot_path = Path(str(dump_rows)).expanduser() if dump_rows else default_snapshot_path(cfg)
        write_scan_snapshot(snapshot_path, cfg.dest_root, rows, summary)
        if not args.yes:
            _record_rebuild_metrics(folders_scanned, rows, unparsed)
            print("历史库只读扫描预览（未写入；不跑 ffprobe，只按已整理目录/文件名与大小重建近似记录）：")
            print(json.dumps({**summary, "folders_scanned": folders_scanned}, ensure_ascii=False, indent=2))
            print(_dup_size_hint_line(dup_groups))
            if cfg.backend == "local":
                print("确认后加 --yes 执行：会先备份旧历史库并新建空库（本地扫描，无 OpenList 请求或 0.7s 限速）。")
            else:
                print("确认后加 --yes 执行：会先备份旧历史库并新建空库。注意：会逐目录请求 OpenList，受 0.7s 限速。")
            shown_snapshot = display_path(snapshot_path) if privacy else str(snapshot_path)
            print(f"扫描快照已保存：{shown_snapshot}（仅本机，含真实路径/文件名，请勿上传云盘）。")
            print(f"推荐确认命令：history-rebuild --yes --from-rows {shown_snapshot}（直接写库，不重扫）")
            return 0
    task_summary.set_stage("写入历史库")
    reset_info = reset_history_db(cfg.history_db, backend=cfg.backend)
    history = HistoryDB(cfg.history_db, backend=cfg.backend)
    stats = {"inserted": 0, "updated": 0, "kept_existing": 0}
    try:
        for row in rows:
            outcome = history.record_success(row, row["target_path"])
            stats[outcome] = stats.get(outcome, 0) + 1
    finally:
        history.close()
    _record_rebuild_metrics(folders_scanned, rows, unparsed, stats, from_snapshot=from_snapshot)
    if from_snapshot:
        print(f"历史库已重建（复用扫描快照，未访问云盘）：快照记录 {folders_scanned} 个归档目录，"
              f"解析 {len(rows)} 条视频（未能解析 {unparsed} 条）。")
    else:
        print(f"历史库已重建：扫描 {folders_scanned} 个归档目录，解析 {len(rows)} 条视频（未能解析 {unparsed} 条）。")
    result_payload = {
        **stats,
        "duplicate_size_groups": dup_groups,
        "duplicate_size_group_count": len(dup_groups),
    }
    if cfg.backend == "local":
        print(f"写入结果：{json.dumps(result_payload, ensure_ascii=False)}；本地直连后端（OpenList 调用 0 次）。")
    else:
        print(f"写入结果：{json.dumps(result_payload, ensure_ascii=False)}；OpenList 调用 {api_calls} 次。")
    print(_dup_size_hint_line(dup_groups))
    if reset_info.get("backup"):
        bp = display_path(reset_info["backup"]) if privacy else reset_info["backup"]
        print(f"旧历史库已备份：{bp}")
    if privacy:
        print(f"历史库路径：{display_path(cfg.history_db)}（本机文件）")
    else:
        print(f"历史库路径：{cfg.history_db}")
    if from_snapshot and snapshot_path is not None:
        shown_snapshot = display_path(snapshot_path) if privacy else str(snapshot_path)
        print(f"本次复用扫描快照：{shown_snapshot}（创建时间 {snapshot_created_at}）")
    print("提示：重建记录的分辨率仅从文件名档位推断；未跑 ffprobe，旧目录名不保证符合标准模板。")
    return 0


def cmd_privacy(args):
    path = resolve_config_path(args.config)
    raw = read_config_document(path)
    if args.profile:
        profiles = raw.get("profiles")
        if not isinstance(profiles, dict) or not isinstance(profiles.get(args.profile), dict):
            raise ConfigError(f"配置中不存在 profile：{args.profile}")
        target = profiles[args.profile]
    else:
        target = raw
    target["privacy"] = (args.state == "on")
    save_config_document(path, raw, profile=args.profile)
    task_summary.add("隐私模式", "开启" if target["privacy"] else "关闭")
    print(f"隐私模式已{'开启' if target['privacy'] else '关闭'}（原配置已备份）")
    return 0


def _profile_section(raw: dict, profile: str | None):
    if not profile:
        return raw
    profiles = raw.get("profiles")
    if not isinstance(profiles, dict) or not isinstance(profiles.get(profile), dict):
        raise ConfigError(f"配置中不存在 profile：{profile}")
    return profiles[profile]


def _inherited_list(section: dict, raw: dict, profile: str | None, key: str) -> list:
    if key in section:
        return list(section.get(key) or [])
    if profile:
        return list(raw.get(key) or [])
    return []


def cmd_folder_rule(args):
    if args.folder_rule_cmd == "list":
        cfg = Config.load(args.config, profile=args.profile)
        rules = cfg.effective_folder_version_rules()
        privacy = _privacy_enabled(args, cfg=cfg)
        task_summary.add("规则数量", len(rules))
        if args.json:
            _print(
                [{"folder": "已隐藏", "version": r["version"]} for r in rules]
                if privacy else rules
            )
            return 0
        if not rules:
            print("未配置文件夹版本规则")
            return 0
        for i, r in enumerate(rules, 1):
            if privacy:
                print(f"  #{i} | {r['version']} | 文件夹=已隐藏")
            else:
                print(f"  #{i} | {r['version']} | {r['folder']}")
        return 0

    path = resolve_config_path(args.config)
    raw = read_config_document(path)
    profile = getattr(args, "profile", None)
    section = _profile_section(raw, profile)
    explicit = parse_folder_version_rules(
        _inherited_list(section, raw, profile, "folder_version_rules")
    )
    folder = normalize_folder_pattern(getattr(args, "folder", ""))
    if not folder:
        raise ConfigError("文件夹规则不能为空")
    key = folder.casefold()

    if args.folder_rule_cmd == "add":
        version = normalize_folder_version(args.version)
        replaced = False
        for r in explicit:
            if r["folder"].casefold() == key:
                r["version"] = version
                replaced = True
                break
        if not replaced:
            explicit.append({"folder": folder, "version": version})
        section["folder_version_rules"] = explicit
        save_config_document(path, raw, profile=profile)
        try:
            privacy = _privacy_enabled(args, cfg=Config.load(str(path), profile=profile))
        except Exception:
            privacy = bool(getattr(args, "privacy", False)) or is_env_enabled()
        shown = "已隐藏" if privacy else folder
        task_summary.add("规则数量", len(explicit))
        task_summary.note("已更新规则" if replaced else "已添加规则")
        print(f"文件夹版本规则已{'更新' if replaced else '添加'}：{shown} -> {version}（原配置已备份）")
        return 0

    if args.folder_rule_cmd == "remove":
        kept_explicit = [r for r in explicit if r["folder"].casefold() != key]
        if len(kept_explicit) == len(explicit):
            raise ConfigError(f"未找到文件夹版本规则：{folder}")
        section["folder_version_rules"] = kept_explicit
        save_config_document(path, raw, profile=profile)
        try:
            privacy = _privacy_enabled(args, cfg=Config.load(str(path), profile=profile))
        except Exception:
            privacy = bool(getattr(args, "privacy", False)) or is_env_enabled()
        shown = "已隐藏" if privacy else folder
        task_summary.add("规则数量", len(kept_explicit))
        task_summary.note("已移除规则")
        print(f"文件夹版本规则已移除：{shown}（原配置已备份）")
        return 0
    raise ConfigError(f"未知 folder-rule 子命令：{args.folder_rule_cmd}")


def build_parser():
    ap = argparse.ArgumentParser(prog="mdx_tool", description="MDx整理工具（OpenList API；独立维护的番号识别与命名规则）")
    ap.add_argument("--version", action="version", version=f"MDx整理工具 {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("plan", help="只读扫描并生成 dry-run 整理计划（不写入云盘）")
    _add_config(p)
    p.add_argument("--run-dir", default=None, help="指定本次运行目录（默认 runs/<时间戳>）")
    p.add_argument("--no-probe", action="store_true", help="本次跳过 ffprobe 规格探测（默认按配置 probe_specs）")
    p.add_argument("--below-gib", default=None,
                   help="本次可选低阈值剔除阈值（GiB；>0 启用，0 关闭；不写入配置；不传则用配置 threshold_bytes）")
    _add_privacy(p)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_plan)

    p = sub.add_parser("apply", help="执行计划（写操作，需加 --yes，且使用与生成计划时相同的 --profile）")
    p.add_argument("plan", help="plan.json 路径")
    _add_config(p)
    p.add_argument("--yes", action="store_true", help="确认执行写操作")
    p.add_argument("--workers", type=int, default=None, help="并发 worker（1-4，默认取配置）")
    p.add_argument("--below-gib", default=None,
                   help="本次执行绑定的可选低阈值剔除阈值（GiB；须与 plan 时一致，未传则校验配置值）")
    _add_tgto_sync(p)
    _add_privacy(p)
    p.set_defaults(func=cmd_apply)

    p = sub.add_parser("organize", help="一条龙整理：轻量预检→自动只读计划→自动执行→最终统一报告（默认全自动）")
    _add_config(p)
    p.add_argument("--no-probe", action="store_true", help="本次跳过 ffprobe 规格探测（默认按配置 probe_specs）")
    p.add_argument("--workers", type=int, default=None, help="并发 worker（1-4，默认取配置）")
    p.add_argument("--below-gib", default=None,
                   help="本次可选低阈值剔除阈值（GiB；>0 启用，0 关闭；不写入配置；内部 plan/apply 使用同一值）")
    _add_tgto_sync(p)
    _add_privacy(p)
    p.set_defaults(func=cmd_organize)

    p = sub.add_parser("status", help="查看某个运行目录的执行进度")
    p.add_argument("run_dir", help="运行目录或 plan.json 路径")
    _add_config(p)
    _add_privacy(p)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("audit", help="只读巡检目标目录：体积分布、低于阈值、命名等")
    _add_config(p)
    p.add_argument("--deep", action="store_true", help="逐目录读取复核（较慢）")
    p.add_argument("--dup-size", action="store_true",
                   help="附加只读检查内部历史库中同字节（>50 MiB）但归一番号不同的疑似重复组")
    p.add_argument("--out", default=None, help="保存巡检结果 JSON")
    _add_privacy(p)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_audit)

    p = sub.add_parser("prune-small",
                       help="单次清理已整理目录 dest_root 内低于指定 GiB 的视频及外挂字幕（破坏性；默认只预览；不持久化阈值）")
    _add_config(p)
    p.add_argument("--below-gib", type=float, default=None,
                   help="阈值 GiB，严格小于；必须由使用者显式指定，工具不设默认；本命令为单次清理不写入配置")
    p.add_argument("--yes", action="store_true", help="确认移入回收站（openlist 模式为云盘回收站，local 模式为系统回收站）并同步删除历史库记录")
    p.add_argument("--confirm-prune", default=None,
                   help=f"执行清理必须原样输入确认短语：{CONFIRM_PRUNE_PHRASE}")
    p.add_argument("--out", default=None, help="保存结果 JSON")
    _add_privacy(p)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_prune_small)

    p = sub.add_parser("find", help="按番号只读定位历史库与 dest_root 中的已整理目录/散文件")
    _add_config(p)
    p.add_argument("--number", default=None, help="要定位的番号（支持 LUXU-254 / 259LUXU-0254 等写法，非空必填）")
    p.add_argument("--scan", action="store_true", help="即使历史库有命中也扫描 dest_root 兜底")
    _add_privacy(p)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_find)

    p = sub.add_parser(
        "purge",
        help="定向删除 dest_root 内指定番号目录/散文件或相对路径（破坏性；默认只预览；单次操作不保留规则）",
    )
    _add_config(p)
    p.add_argument("--number", default=None, help="按番号定位：删匹配番号目录全部内容并回收空目录，另删分类根同名散文件")
    p.add_argument("--path", default=None, help="按相对 dest_root 的路径：删单个文件或递归删除目录（受保护层除外）")
    p.add_argument("--yes", action="store_true", help="执行删除（须同时给出正确 --confirm-purge 短语）")
    p.add_argument("--confirm-purge", default=None,
                   help=f"执行删除必须原样输入确认短语：{CONFIRM_PURGE_PHRASE}")
    p.add_argument("--out", default=None, help="额外保存完整结果 JSON")
    _add_privacy(p)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_purge)

    p = sub.add_parser("repair", help="对已整理目录按默认命名规则原地归一（默认只读预览；--yes --run-dir 执行）")
    _add_config(p)
    p.add_argument("--run-dir", default=None, help="修复运行目录（预览默认 runs/<时间戳>_repair；执行时指定预览生成的目录）")
    p.add_argument("--yes", action="store_true", help="确认执行目录改名（写操作）")
    _add_privacy(p)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_repair)

    p = sub.add_parser("history", help="查看内部历史库（只读）：已成功归档的视频与最佳规格记录")
    _add_config(p)
    p.add_argument("--number", default=None, help="按番号归一化筛选（如 LUXU-254 可匹配库中 259LUXU-0254）")
    p.add_argument("--limit", type=int, default=50, help="最多显示条数（默认 50）")
    _add_privacy(p)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_history)

    p = sub.add_parser("history-import", help="把某次已完整成功运行的归档记录回填进内部历史库（仅写本地库）")
    p.add_argument("plan", help="该次运行的 plan.json 或运行目录路径")
    _add_config(p)
    p.add_argument("--yes", action="store_true", help="确认写入本地历史库")
    _add_privacy(p)
    p.set_defaults(func=cmd_history_import)

    p = sub.add_parser("history-rebuild", help="手动限速只读扫描 dest_root 并重建历史库（不跑 ffprobe；默认预览并保存扫描快照）")
    _add_config(p)
    p.add_argument("--yes", action="store_true", help="确认重建：先备份旧库并新建空库再写入")
    p.add_argument("--dump-rows", default=None, metavar="PATH",
                   help="扫描快照写入路径（可选；默认历史库同目录的 history_rebuild_scan.json）")
    p.add_argument("--from-rows", default=None, metavar="PATH",
                   help="复用已有扫描快照（与 --dump-rows 互斥；不访问云盘、不重扫，需配合 --yes 才写库）")
    p.add_argument("--allow-stale", action="store_true",
                   help="允许复用超过 24 小时的扫描快照")
    _add_privacy(p)
    p.set_defaults(func=cmd_history_rebuild)

    p = sub.add_parser("parse", help="离线解析文件名、分类与目标路径（只读）")
    p.add_argument("names", nargs="+")
    _add_config(p)
    p.add_argument("--ltx", action="store_true", help="模拟 LTX 来源：强制加 -LTX 属性（默认不默认追加）")
    p.add_argument("--folder-version", choices=list(FOLDER_VERSION_LABELS), default=None,
                   help="模拟文件夹版本规则：强制指定版本档位（覆盖文件名/父目录版本标记）")
    p.add_argument("--parent-name", default="", help="模拟直接父目录名（文件名无版本标注时回退参考）")
    p.add_argument("--source-dir", action="append", default=[], help="模拟 source_root 以下目录名（可重复，参与国产识别）")
    _add_privacy(p)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_parse)

    p = sub.add_parser("privacy", help="开启/关闭持久隐私模式（终端输出脱敏，本地明细仍完整保留）")
    p.add_argument("state", choices=["on", "off"])
    _add_config(p)
    p.set_defaults(func=cmd_privacy)

    p = sub.add_parser("folder-rule", help="管理文件夹→版本规则（LTX/破解/流出/无码/有码）")
    fr_sub = p.add_subparsers(dest="folder_rule_cmd", required=True)
    fr_list = fr_sub.add_parser("list", help="列出当前生效的文件夹版本规则")
    _add_config(fr_list)
    fr_list.add_argument("--json", action="store_true")
    _add_privacy(fr_list)
    fr_list.set_defaults(func=cmd_folder_rule)
    fr_add = fr_sub.add_parser("add", help="添加/更新文件夹版本规则")
    fr_add.add_argument("folder", help="相对 source_root 的文件夹路径或顶层文件夹名")
    fr_add.add_argument("--version", required=True, choices=list(FOLDER_VERSION_LABELS))
    _add_config(fr_add)
    _add_privacy(fr_add)
    fr_add.set_defaults(func=cmd_folder_rule)
    fr_rm = fr_sub.add_parser("remove", help="移除文件夹版本规则")
    fr_rm.add_argument("folder")
    _add_config(fr_rm)
    _add_privacy(fr_rm)
    fr_rm.set_defaults(func=cmd_folder_rule)

    p = sub.add_parser("config-init", help="首次配置向导（默认 openlist 网盘主力模式；--backend local 为默认关闭的附属本地模式）")
    p.add_argument("--backend", choices=["openlist", "local"], default=None,
                   help="后端类型：openlist（默认主力网盘模式；覆盖本地配置时未传则沿用原 backend）或 local（附属本地直连，默认关闭）")
    p.add_argument("--output", default=None, help="输出配置文件路径（默认 ~/.config/mdx-tool/config.json；也可用 MDX_TOOL_CONFIG 指定）")
    p.add_argument("--base-url", default=None)
    p.add_argument("--token", default=None,
                   help="OpenList 令牌（仅 backend=openlist 使用；本地模式忽略且不写入配置）")
    p.add_argument("--source-root", default=None, help="待整理目录（必须由用户指定；工具不会应用默认目录）")
    p.add_argument("--dest-root", default=None, help="已整理目录（必须由用户指定；工具不会应用默认目录）")
    p.add_argument("--failed-root", default=None, help="识别失败目录（可选；留空=失败文件原地加前缀保留、下次整理凭前缀跳过并在报告提示）")
    p.add_argument("--history-db", default=None)
    p.add_argument("--spec-cache", default=None)
    p.add_argument("--runs-dir", default=None, help="本地模式运行记录目录（默认工具安装目录下 runs-local）")
    p.add_argument("--ffprobe-path", default=None)
    p.add_argument("--report-retention", type=int, default=None, help="运行目录保留数量（0=全部保留；测试期默认 0，之后可设 3）")
    p.add_argument("--tgto-sync-enabled", choices=["on", "off"], default=None,
                   help="TgtoDrive STRM 同步钩子开关（on/off；默认关闭；--force 未传时保留旧配置值）")
    p.add_argument("--tgto-base-url", default=None,
                   help="TgtoDrive 服务地址（可选，如 http://tgto-drive.local:12366）")
    p.add_argument("--tgto-token", default=None,
                   help="TgtoDrive OpenAPI Token（保存时加密为 tgto_token_enc；可能出现在命令历史，自动化推荐用 TGTODRIVE_TOKEN 环境变量）")
    p.add_argument("--tgto-group-id", default=None,
                   help="要立即同步的 TgtoDrive 手动同步组 ID（可选；须先在 TgtoDrive 手动创建组，可用 tgto-groups 查询）")
    p.add_argument("--force", action="store_true", help="允许覆盖已有配置文件（修改目录仍需 --confirm-change 二次确认）")
    p.add_argument("--confirm-change", default=None, help=f"修改已锁定目录时必须原样输入：{CONFIRM_CHANGE_PHRASE}")
    p.add_argument("--history-mode", choices=["new", "migrate"], default=None,
                   help="修改 dest_root 时历史库处理：new=备份旧库并新建空库（默认）；migrate=备份后迁移 target_path 前缀")
    p.set_defaults(func=cmd_config_init)

    p = sub.add_parser("config-set-dirs", help="修改已锁定的 source_root/dest_root/failed_root（必须输入“确认修改目录”）")
    _add_config(p)
    p.add_argument("--source-root", default=None)
    p.add_argument("--dest-root", default=None)
    p.add_argument("--failed-root", default=None, help="留空字符串或 off 表示清空（识别失败文件原地加前缀保留）")
    p.add_argument("--confirm-change", default=None, help=f"必须原样输入：{CONFIRM_CHANGE_PHRASE}")
    p.add_argument("--history-mode", choices=["new", "migrate"], default=None,
                   help="修改 dest_root 时历史库处理：new=备份旧库并新建空库（默认）；migrate=备份后迁移 target_path 前缀")
    p.set_defaults(func=cmd_config_set_dirs)

    p = sub.add_parser("tgto-groups", help="只读查询 TgtoDrive 手动同步组（遗留功能，已停止维护；CLI 不创建/修改组）")
    _add_config(p)
    p.add_argument("--json", action="store_true", help="以 JSON 输出同步组列表")
    p.set_defaults(func=cmd_tgto_groups)

    p = sub.add_parser("config-tgto", help="非交互更新 TgtoDrive 同步钩子配置（遗留功能，已停止维护；不建组、不改 OpenList 令牌与三个目录）")
    _add_config(p)
    p.add_argument("--tgto-sync-enabled", choices=["on", "off"], default=None,
                   help="TgtoDrive 同步钩子开关（on/off）")
    p.add_argument("--tgto-base-url", default=None,
                   help="TgtoDrive 服务地址（如 http://192.168.1.1:12366）")
    p.add_argument("--tgto-token", default=None,
                   help="TgtoDrive OpenAPI Token（保存时加密为 tgto_token_enc，终端不回显；传空串表示清空）")
    p.add_argument("--tgto-group-id", default=None,
                   help="要立即同步的手动同步组 ID（须先在 TgtoDrive 手动创建组并用 tgto-groups 查询；传空串表示清空）")
    p.set_defaults(func=cmd_config_tgto)

    p = sub.add_parser("config-threshold",
                       help="设置/关闭可选低阈值剔除（只改 threshold_bytes 一个字段；--below-gib 与 --off 二选一）")
    _add_config(p)
    p.add_argument("--below-gib", default=None,
                   help="启用可选低阈值剔除的阈值（GiB，>0；换算为字节四舍五入后写入 threshold_bytes）")
    p.add_argument("--off", action="store_true", help="关闭可选低阈值剔除（threshold_bytes=0）")
    p.set_defaults(func=cmd_config_threshold)

    p = sub.add_parser("doctor", help="环境自检：云盘模式只读检查 OpenList；本地模式实测三个根读写权限并非破坏检查系统回收站（探测文件自动删除）")
    _add_config(p)
    _add_privacy(p)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("selftest", help="运行离线自测")
    p.set_defaults(func=cmd_selftest)
    return ap


def _sigterm_to_keyboard_interrupt(signum, frame):
    """信号处理器：把 SIGTERM 转为现有 KeyboardInterrupt 可控中断路径。"""
    raise KeyboardInterrupt


def _install_sigterm_handler():
    """POSIX 主线程注册 SIGTERM → KeyboardInterrupt；返回恢复函数（未注册返回 None）。

    幂等且尽量不改变现场：Windows、非主线程、SIGTERM 被忽略或注册失败时不安装；
    恢复函数把原处理器还原，避免同进程多轮调用（如 selftest）互相污染。
    """
    if os.name != "posix":
        return None
    if threading.current_thread() is not threading.main_thread():
        return None
    sig = getattr(signal, "SIGTERM", None)
    if sig is None:
        return None
    try:
        prev = signal.getsignal(sig)
        if prev == signal.SIG_IGN:
            return None
        signal.signal(sig, _sigterm_to_keyboard_interrupt)
    except (ValueError, OSError, RuntimeError):
        return None

    def _restore():
        try:
            signal.signal(sig, prev)
        except (ValueError, OSError, RuntimeError):
            pass

    return _restore


def _task_summary_enabled(args) -> bool:
    """task_summary 是否启用：selftest 自身跳过（避免嵌套调用/已有输出被总结块干扰）。"""
    return (getattr(args, "cmd", "") or "") != "selftest"


def main(argv=None):
    ap = build_parser()
    args = ap.parse_args(argv)
    command = getattr(args, "cmd", "") or "unknown"
    summary_enabled = _task_summary_enabled(args)
    if summary_enabled:
        task_summary.begin(
            command,
            config_path=getattr(args, "config", None),
            profile=getattr(args, "profile", None),
        )
    secrets = _known_secrets(args)
    restore_sigterm = _install_sigterm_handler()
    privacy_cache: list[bool] = []

    def _priv() -> bool:
        if not privacy_cache:
            try:
                privacy_cache.append(bool(_best_effort_privacy(args)))
            except Exception:
                privacy_cache.append(False)
        return privacy_cache[0]

    exit_code = 1
    outcome: str | None = None
    error_text: str | None = None
    try:
        try:
            exit_code = int(args.func(args) or 0)
            return exit_code
        except ConfigError as exc:
            if _priv():
                error_text = safe_error(exc)
                print(f"配置错误：{error_text}", file=sys.stderr)
            else:
                error_text = scrub_secrets(str(exc), secrets=secrets)
                print(f"配置错误：{error_text}", file=sys.stderr)
            exit_code, outcome = 2, "config_error"
            return exit_code
        except FatalAbort as exc:
            if _priv():
                error_text = safe_error(exc)
                print(f"中止：{error_text}", file=sys.stderr)
            else:
                error_text = scrub_secrets(str(exc), secrets=secrets)
                print(f"中止：{error_text}", file=sys.stderr)
            exit_code, outcome = 1, "failed"
            return exit_code
        except KeyboardInterrupt:
            if _priv():
                print("\n用户中断。进度已保存，可用同样命令续跑（详情已隐藏）。", file=sys.stderr)
                error_text = "用户中断（详情已隐藏）"
            else:
                print("\n用户中断。已完成的进度保存在运行目录的 progress.json，可用同样命令续跑。", file=sys.stderr)
                error_text = "用户中断"
            exit_code, outcome = 130, "interrupted"
            return exit_code
        except Exception as exc:
            if _priv():
                error_text = safe_error(exc)
                print(f"运行失败：{error_text}", file=sys.stderr)
            else:
                print(scrub_secrets(traceback.format_exc(), secrets=secrets).rstrip(), file=sys.stderr)
                error_text = scrub_secrets(str(exc), secrets=secrets)
            exit_code, outcome = 1, "failed"
            return exit_code
    finally:
        try:
            if summary_enabled:
                try:
                    summary = task_summary.finish(exit_code, outcome=outcome, error=error_text)
                    task_summary.emit(
                        summary,
                        privacy=_priv(),
                        secrets=secrets,
                        json_mode=bool(getattr(args, "json", False)),
                    )
                except Exception:
                    pass
        finally:
            if restore_sigterm is not None:
                restore_sigterm()
