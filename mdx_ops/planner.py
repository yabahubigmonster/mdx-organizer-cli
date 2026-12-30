"""归档计划生成（纯逻辑，不联网）。

2026-12-30 规则（1.11.0-beta.1 / plan_version=19）：
- 固定广告小视频剔除：任何视频文件小于固定常量 AD_VIDEO_MAX_BYTES（50 MiB，不可配置、
  不可关闭）时直接 action=trash / reason=below_ad_threshold 走回收站剔除，判定优先级最高，
  覆盖假番号/失败前缀/本应 hold/无番号等全部视频，不进入归档/识别失败/同号择优/历史库查询/
  目标碰撞/规格探测；非视频文件不受影响；
- 可选低阈值剔除（默认 threshold_bytes=0 关闭）：threshold_bytes>0 或单次 --below-gib 时，
  任何视频小于阈值且未命中固定广告规则时 action=trash / reason=below_threshold；同样最先判定；
  同时命中固定广告与可选阈值时只记 below_ad_threshold，不重复计入可选阈值统计；
- 顶层分类：FC2 优先（FC2+LTX 仍归 FC2 且保留 -LTX）→ 国产（覆盖 LTX/破解/流出/无码/有码）→ LTX → 破解 → 其他/<番号族前缀>；
- 识别失败统一处理：视频文件番号无法识别（number_unrecognized）、视频扩展名暂不支持解析
  （number_unsupported_ext）或规格探测失败/无法自动分档（非视频容器、无视频流、数据无法解析、
  探测超时、缺少下载链接、网络/读取失败、探测工具异常、resolution_probe_unknown 兜底或
  resolution_manual_review）均转 action=failed，并在文件名最前加固定失败原因前缀；配置 failed_root 时
  带前缀迁入，未配置时原地加前缀保留并在最终报告告警；下次整理遇到已带前缀的视频直接按前缀恢复原因、
  跳过番号解析与规格探测（配置了 failed_root 则继续迁入，未配置则原地复核）；
- 版本属性：文件夹版本规则强制覆盖 → 文件名显式版本 → 直接父目录名回退（字幕永不由父目录推断）；
- 五档版本优先级：LTX > 破解 > 流出 > 无码 > 有码（流出不再人工 hold，输出 -流出）；
- 同一视频只留一份：判重身份 = number_key(番号)（系列 + 数字值）+ extra(FLAB 片段) + 分集 part；
  展示 number 与目录/文件名保持原串；同一身份按 `版本档位 > 分辨率 > 字幕 -C > 文件大小` 选最佳；
- 同字节跨番号兜底：历史库主记录未命中（或陈旧忽略）且候选大小严格大于 50 MiB（AD_VIDEO_MAX_BYTES），
  若历史库存在同 size_bytes 且 number_key 不同的有番号记录，则 action=hold /
  reason=possible_duplicate_same_size（附 possible_duplicates），需人工核对后再处置，不归档/不删除/不替换；
- 待整理批次内较差候选、以及比对本地历史库/既有归档后较差或相同的候选，一律入回收站；
- 外挂字幕随视频归档并同步为目标视频同名（保留原语言/版本余段）；淘汰/替换时仅当接手视频为 -C 或自带字幕才回收旧字幕，否则保留并改名接续；
  图片/nfo 等非视频非字幕附属文件不归档，清理阶段直接移入回收站；
- 目标目录/<number>[mosaic][-C]；文件 <number>[mosaic][-分辨率][-C][-cdN]。
"""
from __future__ import annotations

import csv
import os
import re
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

from . import __version__
from . import config as config_module
from .config import NAMING_MODEL, PLAN_VERSION
from .failed_marker import failed_marked_name, split_failed_marker
from .history import compare_rank, rank_tuple
from .naming import (
    SUBTITLE_EXTS,
    VIDEO_EXTS,
    content_key,
    folder_name_for,
    number_key,
    parse_media_name,
    resolve_category,
    series_prefix,
    split_ext,
    split_subtitle_ext,
    subtitle_remainder_for_video,
    subtitle_target_name,
    version_tier_from_mosaic,
)
from .privacy import redact_url_credentials

# 规格探测阶段失败或无法自动分档的 hold 原因：执行时迁入 failed_root（识别失败）；
# 若未配置 failed_root，则在原目录加失败原因前缀保留；下次整理凭前缀跳过，并在最终报告持续提示。
FAILED_PROBE_REASONS = (
    "not_video_container", "no_video_stream", "probe_invalid_data", "probe_timeout",
    "probe_missing_raw_url", "probe_network_error", "probe_tool_error",
    "resolution_probe_unknown", "resolution_manual_review",
)
# 识别失败原因统一中文标签（报告/告警使用；reason 原值继续写入 plan/exec_summary）
FAILED_REASON_LABELS = {
    "number_unrecognized": "番号无法识别",
    "number_unsupported_ext": "视频格式暂不支持解析",
    "not_video_container": "非视频容器（压缩包/图片等）",
    "no_video_stream": "无视频流",
    "probe_invalid_data": "探测数据无法解析",
    "probe_timeout": "探测超时",
    "probe_missing_raw_url": "缺少下载链接",
    "probe_network_error": "网络或读取失败",
    "probe_tool_error": "探测工具异常",
    "resolution_probe_unknown": "分辨率探测失败/未知",
    "resolution_manual_review": "分辨率无法自动分档",
}
_RES_LABEL_RE = re.compile(r"(?i)-(8K|4K|1080P|720P)(?=-C|-cd\d+|$)")
_RES_HEIGHT = {"720P": 720, "1080P": 1080, "4K": 2160, "8K": 4320}


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _match_folder_version_rule(file_path: str, rel_path: str, rules: list[dict] | list[str],
                               source_root: str, temp_root: str) -> dict | None:
    """匹配源文件命中的文件夹→版本规则；命中多条时取路径最具体（层级/长度最大）的一条。"""
    if not rules:
        return None
    rel = str(rel_path or "").replace("\\", "/").strip("/")
    path = str(file_path or "").replace("\\", "/")
    source_root = str(source_root or "").rstrip("/")
    temp_root = str(temp_root or "").rstrip("/")
    rel_from_temp = path[len(temp_root) + 1:] if temp_root and path.startswith(temp_root + "/") else ""
    best = None
    best_score = -1

    for raw in rules:
        if isinstance(raw, str):
            pattern, version = raw, "LTX"
        elif isinstance(raw, dict):
            pattern = raw.get("folder", raw.get("path", ""))
            version = raw.get("version") or "LTX"
        else:
            continue
        pattern = str(pattern or "").strip().replace("\\", "/")
        if not pattern:
            continue
        score = None
        if pattern in ("*", "."):
            score = 0
        elif pattern.startswith("/") or config_module.is_drive_local_path(pattern):
            norm = ("/" + pattern.strip("/")) if pattern.startswith("/") else pattern.rstrip("/")
            path_cmp = config_module._local_cmp(path)
            norm_cmp = config_module._local_cmp(norm)
            src_cmp = config_module._local_cmp(source_root)
            if path_cmp == norm_cmp or path_cmp.startswith(norm_cmp + "/"):
                if source_root and (norm_cmp == src_cmp or norm_cmp.startswith(src_cmp + "/")):
                    folder_rel = norm[len(source_root) + 1:] if norm_cmp.startswith(src_cmp + "/") else ""
                else:
                    folder_rel = norm.strip("/")
                score = len(folder_rel.split("/")) * 1000 + len(folder_rel) if folder_rel else 1
        else:
            f = pattern.strip("/")
            if not f:
                continue
            matched_folder = None
            if rel == f or rel.startswith(f + "/"):
                matched_folder = f
            elif rel_from_temp and (rel_from_temp == f or rel_from_temp.startswith(f + "/")):
                matched_folder = f
            else:
                for root in (source_root, temp_root):
                    if root:
                        abs_candidate = f"{root}/{f}"
                        if path == abs_candidate or path.startswith(abs_candidate + "/"):
                            matched_folder = f
                            break
            if matched_folder is not None:
                score = len(matched_folder.split("/")) * 1000 + len(matched_folder)
        if score is not None and score > best_score:
            best_score = score
            best = {"folder": pattern if pattern in ("*", ".") else pattern.strip("/"),
                    "version": version}
    return best


def folder_rule_for_dir(dir_path: str, rules: list[dict] | list[str],
                        source_root: str, temp_root: str = "") -> dict | None:
    """判断一个源目录本身是否正好是某条文件夹版本规则指定的文件夹（精确匹配）。

    与文件命中规则不同，这里不再前缀命中子目录：规则 A 只命中 A 本身，不命中 A/sub、B/A、A (1)；
    规则 A/B 只命中 A/B 本身，不命中 A、A/B/sub、B/A；绝对路径规则仅在路径精确相等时命中。
    通配符规则 * / . 仍视为「所有目录都算被指定文件夹」，任意目录本身都命中（显式通配才会全部保留）。
    相对路径按 source_root 锚定（temp_root 回退）；目录等于 source_root/temp_root 时相对路径为 ""。
    多条命中取路径最具体（层级/长度最大）的一条；字符串规则按 LTX 处理。命中返回规则 dict，否则 None。
    """
    if not rules:
        return None
    path = str(dir_path or "").replace("\\", "/").rstrip("/")
    root = str(source_root or "").replace("\\", "/").rstrip("/")
    temp = str(temp_root or "").replace("\\", "/").rstrip("/")
    if root and path == root:
        rel = ""
    elif root and path.startswith(root + "/"):
        rel = path[len(root) + 1:]
    elif temp and path == temp:
        rel = ""
    elif temp and path.startswith(temp + "/"):
        rel = path[len(temp) + 1:]
    else:
        rel = path
    rel_from_temp = path[len(temp) + 1:] if temp and path.startswith(temp + "/") else ""
    best = None
    best_score = -1
    for raw in rules:
        if isinstance(raw, str):
            pattern, version = raw, "LTX"
        elif isinstance(raw, dict):
            pattern = raw.get("folder", raw.get("path", ""))
            version = raw.get("version") or "LTX"
        else:
            continue
        pattern = str(pattern or "").strip().replace("\\", "/")
        if not pattern:
            continue
        score = None
        if pattern in ("*", "."):
            score = 0
        elif pattern.startswith("/") or config_module.is_drive_local_path(pattern):
            norm = ("/" + pattern.strip("/")) if pattern.startswith("/") else pattern.rstrip("/")
            if config_module._local_cmp(path) == config_module._local_cmp(norm):
                score = len(norm.strip("/").split("/")) * 1000 + len(norm.strip("/"))
        else:
            f = pattern.strip("/")
            if not f:
                continue
            matched = rel == f or bool(rel_from_temp and rel_from_temp == f)
            if not matched:
                for anchor in (root, temp):
                    if anchor and path == f"{anchor}/{f}":
                        matched = True
                        break
            if matched:
                score = len(f.split("/")) * 1000 + len(f)
        if score is not None and score > best_score:
            best_score = score
            best = {"folder": pattern if pattern in ("*", ".") else pattern.strip("/"),
                    "version": version}
    return best


def _is_ltx_source(file_path: str, rel_path: str, folders: list[str], source_root: str, temp_root: str) -> bool:
    """兼容旧调用：判断源文件是否位于使用者指定的 LTX 来源文件夹内。"""
    return _match_folder_version_rule(
        file_path, rel_path, [{"folder": f, "version": "LTX"} for f in (folders or [])],
        source_root, temp_root,
    ) is not None


def _parent_dir_name(parent: str, path: str) -> str:
    p = str(parent or "").replace("\\", "/").rstrip("/")
    if p:
        return p.rsplit("/", 1)[-1]
    q = str(path or "").replace("\\", "/").rstrip("/")
    return q.rsplit("/", 2)[-2] if "/" in q else ""


def row_is_video(row: dict) -> bool:
    """判断计划/扫描行是否视频文件：优先用 ext，缺失时从文件名兜底（含失败前缀名）。"""
    ext = str(row.get("ext") or "").strip().lower()
    if not ext:
        ext = os.path.splitext(str(row.get("name") or ""))[1].lower()
    return ext in VIDEO_EXTS


def is_below_threshold_video(row: dict, threshold_bytes) -> bool:
    """视频文件体积严格小于可选阈值时返回 True；阈值 <= 0 表示显式关闭。"""
    try:
        threshold = int(threshold_bytes or 0)
    except (TypeError, ValueError):
        threshold = 0
    if threshold <= 0:
        return False
    if not row_is_video(row):
        return False
    try:
        size = int(row.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    return size < threshold


def is_below_ad_video(row: dict) -> bool:
    """视频文件体积严格小于固定广告阈值（AD_VIDEO_MAX_BYTES，恒定不可关闭）时返回 True。"""
    if not row_is_video(row):
        return False
    try:
        size = int(row.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    return size < int(config_module.AD_VIDEO_MAX_BYTES)


def classify_rows(snapshot: dict, threshold_bytes: int, config_public: dict | None = None) -> list[dict]:
    config_public = config_public or {}
    threshold_bytes = int(threshold_bytes or 0)
    temp_root = str(config_public.get("temp_root") or "").rstrip("/")
    source_root = str(config_public.get("source_root") or temp_root).rstrip("/")
    dest_root = str(config_public.get("dest_root") or temp_root).rstrip("/")
    rules = list(config_public.get("folder_version_rules") or [])
    rows: list[dict] = []
    for f in snapshot.get("files", []):
        name = f["name"]
        stem, ext = split_ext(name)
        rel_path = f.get("rel_path", name)
        path = f.get("path", "")
        parent_name = _parent_dir_name(f.get("parent") or "", path)
        source_dirs = [seg for seg in str(rel_path or "").replace("\\", "/").split("/")[:-1] if seg]
        matched_rule = _match_folder_version_rule(path, rel_path, rules, source_root, temp_root)
        forced_version = matched_rule.get("version") if matched_rule else None
        marker_reason, marker_base_name = split_failed_marker(name)
        _, marker_base_ext = split_ext(marker_base_name)
        if not marker_base_ext:
            _, raw_ext = os.path.splitext(marker_base_name)
            marker_base_ext = raw_ext.lower()
        marked_failed_video = marker_reason is not None and marker_base_ext in VIDEO_EXTS
        if marked_failed_video:
            # 已带固定失败前缀的视频：直接凭前缀恢复原因并跳过番号解析/规格探测。
            ext = marker_base_ext
            parsed: dict[str, Any] = {
                "number": None, "target_name": None, "kind": "failed_marked",
                "part": None, "extra": None, "mosaic": "", "resolution": None,
                "subtitle": False, "subtitle_from_name": False, "version_suffix": "",
                "variant_key": None, "attributes": {}, "version_tier": 1,
                "version_label": "unknown", "version_source": "default",
                "domestic": False, "domestic_reasons": [],
            }
        else:
            parse_target = marker_base_name if marker_reason is not None else name
            parsed = parse_media_name(parse_target, parent_name=parent_name, source_dirs=source_dirs,
                                      forced_version=forced_version)
        number = parsed["number"]
        target_name = parsed["target_name"]
        kind = parsed["kind"]
        variant_key = parsed["variant_key"]
        mosaic = parsed["mosaic"]
        subtitle = parsed["subtitle"]
        part = parsed["part"]
        extra = parsed["extra"]
        version_suffix = parsed["version_suffix"]
        attrs = dict(parsed.get("attributes") or {})
        category = None
        hold_reason = None
        if number:
            category, hold_reason = resolve_category(parsed)

        series = series_prefix(number) if number and category == "其他" else None
        parent_rel = (f"其他/{series}" if category == "其他" else category) if category else None
        folder = folder_name_for(number, mosaic=mosaic, subtitle=bool(subtitle)) if number else None
        folder_rel = f"{parent_rel}/{folder}" if category and folder else None
        target_path = (
            f"{dest_root}/{folder_rel}/{target_name}"
            if dest_root and folder_rel and target_name else None
        )
        size = int(f.get("size") or 0)
        row = {
            "path": f["path"], "parent": f["parent"], "name": name, "rel_path": rel_path,
            "size": size, "modified": f.get("modified"), "ext": ext,
            "number": number, "kind": kind,
            "category": category, "series_prefix": series,
            "parent_rel": parent_rel, "folder": folder, "folder_rel": folder_rel,
            "target_name": target_name, "target_path": target_path,
            "mosaic": mosaic, "resolution": None, "resolution_manual": False,
            "resolution_reason": None, "resolution_height": None,
            "width": None, "height": None, "spec_summary": None,
            "subtitle": bool(subtitle), "subtitle_from_name": bool(parsed.get("subtitle_from_name", subtitle)),
            "subtitle_source": "name" if subtitle else None, "subtitle_evidence": [],
            "probe_status": None, "probe_error": None,
            "part": part,
            "extra": extra,
            "version_suffix": version_suffix, "variant_key": variant_key,
            "version_tier": int(parsed.get("version_tier") or 1),
            "version_label": parsed.get("version_label") or "unknown",
            "version_source": parsed.get("version_source") or "default",
            "domestic": bool(parsed.get("domestic")),
            "domestic_reasons": list(parsed.get("domestic_reasons") or []),
            "content_key": content_key(number, extra, part) if number else None,
            "attributes": attrs,
            "below_threshold": False,
            "below_ad_threshold": False,
            "action": None, "reason": None,
        }
        if marked_failed_video:
            row["failed_marker_reason"] = marker_reason
            row["failed_already_marked"] = True
        if number and hold_reason:
            row["action"] = "hold"
            row["reason"] = hold_reason
        rows.append(row)

    # 外挂字幕归属：同目录内与视频同名/带受控语言标签的字幕；若同目录只有一个视频，其余字幕也归它。
    files_by_parent: dict[str, list[dict]] = defaultdict(list)
    for f in snapshot.get("files", []):
        files_by_parent[f.get("parent") or ""].append(f)
    row_by_path = {r["path"]: r for r in rows}
    for parent, pfiles in files_by_parent.items():
        subs = []
        for f in pfiles:
            stem, ext = split_subtitle_ext(f["name"])
            if stem is not None:
                subs.append((f, ext))
        if not subs:
            continue
        videos = []
        for f in pfiles:
            _, vext = split_ext(f["name"])
            if not vext:
                _, vext = os.path.splitext(f["name"])
                vext = vext.lower()
            if vext in VIDEO_EXTS and f.get("path") in row_by_path:
                videos.append(f)
        if not videos:
            continue
        assigned: set[str] = set()
        for vf in videos:
            vr = row_by_path[vf["path"]]
            for sf, _ext in subs:
                if sf["path"] in assigned:
                    continue
                rem = subtitle_remainder_for_video(sf["name"], vf["name"])
                if rem is None:
                    continue
                assigned.add(sf["path"])
                vr.setdefault("subtitle_sources", []).append({
                    "path": sf["path"], "parent": parent, "name": sf["name"],
                    "size": int(sf.get("size") or 0), "remainder": rem,
                })
                sr = row_by_path.get(sf["path"])
                if sr is not None:
                    sr["attached_subtitle_to"] = vf["path"]
        if len(videos) == 1:
            vr = row_by_path[videos[0]["path"]]
            for sf, _ext in subs:
                if sf["path"] in assigned:
                    continue
                assigned.add(sf["path"])
                vr.setdefault("subtitle_sources", []).append({
                    "path": sf["path"], "parent": parent, "name": sf["name"],
                    "size": int(sf.get("size") or 0), "remainder": "",
                })
                sr = row_by_path.get(sf["path"])
                if sr is not None:
                    sr["attached_subtitle_to"] = videos[0]["path"]
    return rows


def _parent_item(target_before: dict, folder_rel: str) -> dict | None:
    parents = (target_before or {}).get("parents") or {}
    if "/" not in folder_rel:
        return None
    parent_rel, folder_name = folder_rel.rsplit("/", 1)
    pinfo = parents.get(parent_rel) or {}
    return (pinfo.get("items") or {}).get(folder_name)


def _has_subtitle_file(files: dict | None) -> bool:
    if not files:
        return False
    for name, info in files.items():
        if info.get("is_dir"):
            continue
        _, ext = split_ext(name)
        if not ext:
            ext = os.path.splitext(name)[1].lower()
        if ext in SUBTITLE_EXTS:
            return True
    return False


def _existing_record_from_name(folder_rel: str, folder_stem: str, name: str, size: int,
                               fallback: dict | None = None) -> dict | None:
    """把既有归档文件名解析为可比较记录（兼容目标命名 <number>[mosaic][-分辨率][-C][-cdN]）。"""
    stem, ext = split_ext(name)
    if stem is None:
        stem = name.rsplit(".", 1)[0]
    parsed = parse_media_name(name, parent_name=folder_stem)
    if not parsed.get("number") and fallback:
        parsed = dict(fallback)
        parsed["number"] = fallback.get("number")
    if not parsed.get("number"):
        return None
    m = _RES_LABEL_RE.search(stem)
    label = m.group(1).upper() if m else ""
    res_h = _RES_HEIGHT.get(label) if label else None
    sub = bool(parsed.get("subtitle")) or bool(re.search(r"(?i)-C(?:-cd\d+)?$", stem))
    part = parsed.get("part")
    if part is None:
        pm = re.search(r"(?i)-cd(\d+)$", stem)
        if pm:
            part = int(pm.group(1))
    extra = parsed.get("extra")
    mosaic = parsed.get("mosaic") or ""
    tier = int(parsed.get("version_tier") or version_tier_from_mosaic(mosaic))
    if "-LTX" in stem and tier < 5:
        tier = 5
    elif "-破解" in stem and tier < 4:
        tier = 4
    elif "-流出" in stem and tier < 3:
        tier = 3
    elif "-无码" in stem and tier < 2:
        tier = 2
    return {
        "number": parsed.get("number"),
        "extra": extra,
        "part": part,
        "version_tier": tier,
        "mosaic": mosaic,
        "subtitle": 1 if sub else 0,
        "size_bytes": int(size),
        "resolution_height": res_h,
        "resolution": label,
        "kind": parsed.get("kind"),
        "target_name": name,
        "folder_rel": folder_rel,
        "target_path": None,
        "content_key": content_key(parsed.get("number"), extra, part),
    }


def _loss_reason(loser: dict, winner: dict, prefix: str = "same_number") -> str:
    lt = int(loser.get("version_tier") or 1)
    wt = int(winner.get("version_tier") or 1)
    if lt != wt:
        return f"{prefix}_lower_version"
    lr = int(loser.get("resolution_height") or 0)
    wr = int(winner.get("resolution_height") or 0)
    if lr != wr:
        return f"{prefix}_lower_resolution"
    if bool(loser.get("subtitle")) != bool(winner.get("subtitle")):
        return f"{prefix}_no_subtitle"
    lsize = int(loser.get("size") or loser.get("size_bytes") or 0)
    wsize = int(winner.get("size") or winner.get("size_bytes") or 0)
    if lsize != wsize:
        return f"{prefix}_smaller_size"
    return prefix


def _old_subtitle_items(folder_rel: str, old_name: str, files: dict | None, dest_root: str) -> list[dict]:
    """旧归档视频同目录的外挂字幕：视频同名/语言标签匹配；目录内只有一个视频则其余字幕也归旧档。"""
    if not files:
        return []
    sub_names = []
    video_names = []
    for name, info in files.items():
        if info.get("is_dir"):
            continue
        stem, ext = split_subtitle_ext(name)
        if stem is not None:
            sub_names.append(name)
            continue
        _, vext = split_ext(name)
        if not vext:
            vext = os.path.splitext(name)[1].lower()
        if vext in VIDEO_EXTS:
            video_names.append(name)
    matched = []
    for n in sub_names:
        rem = subtitle_remainder_for_video(n, old_name)
        if rem is not None:
            matched.append((n, rem))
    if not matched and len(video_names) == 1 and video_names[0] == old_name:
        matched = [(n, "") for n in sub_names]
    return [
        {
            "path": f"{dest_root}/{folder_rel}/{name}".replace("//", "/"),
            "folder_rel": folder_rel,
            "name": name,
            "size": int((files.get(name) or {}).get("size") or 0),
            "remainder": rem,
            "reuse": False,
        }
        for name, rem in matched
    ]


def _rank_order_key(r: dict):
    rt = rank_tuple(r)
    return (-rt[0], -rt[1], -rt[2], -rt[3], len(r.get("name") or ""), r.get("name") or "", r.get("path") or "")


def _subtitle_move_entry(src: dict, video_target_name: str, origin: str) -> dict:
    return {
        "path": src["path"], "parent": src.get("parent"), "name": src["name"],
        "size": int(src.get("size") or 0),
        "target_name": subtitle_target_name(video_target_name, src["name"], src.get("remainder") or ""),
        "origin": origin,
    }


def _existing_receiver_info(folder_rel: str, old_name: str, old_size: int, old_subtitle: bool,
                            folder_files: dict | None, dest_root: str) -> dict:
    subs = (
        _old_subtitle_items(folder_rel, old_name, folder_files, dest_root)
        if folder_rel and old_name and folder_files is not None else []
    )
    accepts = bool(folder_rel and old_name and folder_files is not None and not old_subtitle and not subs)
    return {
        "folder_rel": folder_rel,
        "target_name": old_name,
        "path": f"{dest_root}/{folder_rel}/{old_name}".replace("//", "/"),
        "size_bytes": int(old_size or 0),
        "subtitle": bool(old_subtitle),
        "external_subtitles": [x["name"] for x in subs],
        "accepts_subtitle_donation": accepts,
    }


def _remove_owner_subtitle(owner: dict, src: dict):
    path = src["path"]
    owner["subtitle_sources"] = [x for x in (owner.get("subtitle_sources") or []) if x.get("path") != path]
    owner.setdefault("donated_subtitles", []).append(dict(src))


def _replacement_info(winner: dict, old: dict, old_folder_rel: str, old_name: str, old_size: int,
                      dest_root: str, folder_files: dict | None = None) -> dict:
    old_subs = _old_subtitle_items(old_folder_rel, old_name, folder_files, dest_root)
    return {
        "path": f"{dest_root}/{old_folder_rel}/{old_name}".replace("//", "/"),
        "folder_rel": old_folder_rel,
        "name": old_name,
        "size": int(old_size),
        "subtitles": old_subs,
        "subtitle_count": len(old_subs),
        "subtitle_bytes": sum(int(x["size"]) for x in old_subs),
        "number": winner.get("number"),
        "reason": "replaced_by_better_version",
        "old_version_tier": int(old.get("version_tier") or 1),
        "old_resolution_height": old.get("resolution_height"),
        "old_subtitle": bool(old.get("subtitle")),
        "new_version_tier": int(winner.get("version_tier") or 1),
        "new_resolution_height": winner.get("resolution_height"),
        "new_subtitle": bool(winner.get("subtitle")),
        "new_size": int(winner.get("size") or 0),
        "new_target_name": winner.get("target_name"),
    }


def _finalize_subtitle_plan(row: dict, folder_files_map: dict, dest_root: str,
                            existing_parents: dict, sibling_rows: list[dict] | None = None):
    """生成外挂字幕计划：新档自带字幕或为 -C 时舍弃旧字幕；非 -C 且无自带字幕则接续旧/淘汰字幕。"""
    sibling_rows = list(sibling_rows or [])
    own_sources = list(row.get("subtitle_sources") or [])
    moves: list[dict] = []
    seen_targets: set[str] = set()

    def add_move(src: dict, origin: str, donor_path: str | None = None):
        tname = subtitle_target_name(row.get("target_name") or "", src["name"], src.get("remainder") or "")
        key = tname.casefold()
        if not tname or key in seen_targets:
            return None
        m = _subtitle_move_entry(src, row.get("target_name") or "", origin)
        if donor_path:
            m["donor_path"] = donor_path
        seen_targets.add(key)
        return m

    # 新档自带字幕优先；同名冲突照旧转人工
    for src in own_sources:
        m = add_move(src, "winner")
        if m is None:
            row["action"] = "hold"
            row["reason"] = "subtitle_target_conflict"
            row.pop("replace_target", None)
            row["subtitle_moves"] = moves
            return []
        moves.append(m)

    reused_old: list[dict] = []
    sibling_commit: list[tuple[dict, dict]] = []
    # 仅当新档不带外挂字幕且不是 -C 时，才接续旧字幕/同批淘汰字幕
    if row.get("action") == "archive" and not own_sources and not bool(row.get("subtitle")):
        rt = row.get("replace_target") or {}
        if rt:
            old_parent = f"{dest_root}/{str(rt.get('folder_rel') or '').strip('/')}".rstrip("/")
            for src in rt.get("subtitles") or []:
                m = add_move(src, "old_archive")
                if m is not None:
                    m["parent"] = old_parent
                    moves.append(m)
                    reused_old.append(src)
        for sib in sorted(sibling_rows, key=_rank_order_key):
            for src in list(sib.get("subtitle_sources") or []):
                m = add_move(src, "batch_loser", sib.get("path"))
                if m is not None:
                    moves.append(m)
                    sibling_commit.append((sib, src))

    row["subtitle_moves"] = moves

    # 被淘汰/较差候选：若既有归档视频非 -C 且没有外挂字幕，则把候选字幕补给既有归档
    if row.get("action") == "trash":
        recv = row.get("existing_receiver") or {}
        donations: list[dict] = []
        if recv.get("accepts_subtitle_donation"):
            recv_folder = str(recv.get("folder_rel") or "")
            recv_files = folder_files_map.get(recv_folder) or {}
            recv_target = str(recv.get("target_name") or "")
            seen_d: set[str] = set()
            owners: list[tuple[dict, dict]] = [(row, src) for src in list(row.get("subtitle_sources") or [])]
            for sib in sorted(sibling_rows, key=_rank_order_key):
                owners.extend((sib, src) for src in list(sib.get("subtitle_sources") or []))
            for owner, src in owners:
                tname = subtitle_target_name(recv_target, src["name"], src.get("remainder") or "")
                key = tname.casefold()
                if not tname or key in seen_d:
                    continue
                if tname in recv_files and not recv_files[tname].get("is_dir"):
                    continue
                seen_d.add(key)
                donations.append({
                    "path": src["path"], "parent": src.get("parent"), "name": src["name"],
                    "size": int(src.get("size") or 0), "target_name": tname,
                    "dest_folder_rel": recv_folder, "receiver_path": recv.get("path"),
                    "number": row.get("number"), "origin": "trash_candidate",
                })
                _remove_owner_subtitle(owner, src)
        return donations

    if row.get("action") != "archive" or not moves:
        return []

    # 目标目录已有同名文件冲突检查（旧档字幕若正被替换/复用则允许）
    folder_rel = row.get("folder_rel")
    files = folder_files_map.get(folder_rel)
    if files is not None:
        rt = row.get("replace_target") or {}
        replace_old_subs = set()
        if rt.get("folder_rel") == folder_rel:
            replace_old_subs = {
                str(x.get("name") or "").casefold() for x in (rt.get("subtitles") or [])
            }
        for m in moves:
            tname = m["target_name"]
            if tname in files and not files[tname].get("is_dir") and tname.casefold() not in replace_old_subs:
                row["action"] = "hold"
                row["reason"] = "existing_subtitle_conflict"
                row["existing_subtitle_conflict"] = f"{folder_rel}/{tname}"
                row.pop("replace_target", None)
                return []

    # 提交旧档字幕复用标记与淘汰字幕归属转移（仅上面冲突检查通过后）
    rt = row.get("replace_target") or {}
    if rt:
        reused_paths = {x["path"] for x in reused_old}
        for sub in rt.get("subtitles") or []:
            sub["reuse"] = sub.get("path") in reused_paths
        rt["reused_subtitles"] = [sub for sub in (rt.get("subtitles") or []) if sub.get("reuse")]
        rt["reused_subtitle_count"] = len(rt["reused_subtitles"])
        rt["reused_subtitle_bytes"] = sum(int(x.get("size") or 0) for x in rt["reused_subtitles"])
    for sib, src in sibling_commit:
        _remove_owner_subtitle(sib, src)
    return []


def _check_folder_is_dir_or_new(winner: dict, existing_parents: dict):
    """返回 (ok, hold_reason)。既有同名非目录 -> conflict。"""
    pinfo = existing_parents.get(winner.get("parent_rel")) or {"exists": False, "items": {}}
    item = (pinfo.get("items") or {}).get(winner.get("folder"))
    if item is not None and not item.get("is_dir"):
        return False, "existing_folder_conflict"
    return True, None


def _evaluate_against_existing(
    winner: dict,
    *,
    history_db,
    folder_files_map: dict,
    existing_parents: dict,
    dest_root: str,
) -> None:
    """将批次内胜出候选与历史库/既有归档比较，原地设置 winner 的 action/reason/replace_target。"""
    ok, why = _check_folder_is_dir_or_new(winner, existing_parents)
    if not ok:
        winner["action"] = "hold"
        winner["reason"] = why
        return

    # 1) 历史库（主记录）
    best = history_db.lookup(winner) if history_db is not None else None
    if best is not None:
        old_folder_rel = str(best.get("folder_rel") or "")
        old_name = str(best.get("target_name") or "")
        if not old_name and best.get("target_path"):
            tp = str(best["target_path"]).replace("\\", "/")
            old_name = tp.rsplit("/", 1)[-1]
            if not old_folder_rel and dest_root and tp.startswith(dest_root + "/"):
                rel = tp[len(dest_root) + 1:]
                old_folder_rel = rel.rsplit("/", 1)[0] if "/" in rel else ""
        old_size = int(best.get("size_bytes") or 0)
        exists_verified = True
        if old_folder_rel:
            if old_folder_rel in folder_files_map:
                files = folder_files_map.get(old_folder_rel)
                if files is None or not old_name or old_name not in files or files[old_name].get("is_dir"):
                    exists_verified = False  # 历史库指向的旧档已不在，忽略陈旧的更优记录
                elif int(files[old_name].get("size") or 0) != old_size:
                    winner["action"] = "hold"
                    winner["reason"] = "history_target_changed"
                    winner["history_guard"] = {"best_target": best.get("target_path"), "best_size": old_size}
                    return
        if exists_verified:
            cmp_res = compare_rank(winner, best)
            old_files = folder_files_map.get(old_folder_rel) if old_folder_rel else None
            if cmp_res < 0:
                winner["action"] = "trash"
                winner["reason"] = "history_lower_spec"
                winner["history_guard"] = {
                    "best_size": old_size,
                    "best_resolution_height": best.get("resolution_height"),
                    "best_version_tier": best.get("version_tier"),
                    "best_target": best.get("target_path"),
                    "best_updated_at": best.get("updated_at"),
                }
                if old_folder_rel and old_name:
                    winner["existing_receiver"] = _existing_receiver_info(
                        old_folder_rel, old_name, old_size, bool(best.get("subtitle")), old_files, dest_root
                    )
                return
            if cmp_res == 0:
                winner["action"] = "trash"
                winner["reason"] = "duplicate_existing_equal"
                winner["history_guard"] = {"best_target": best.get("target_path"), "best_size": old_size}
                if old_folder_rel and old_name:
                    winner["existing_receiver"] = _existing_receiver_info(
                        old_folder_rel, old_name, old_size, bool(best.get("subtitle")), old_files, dest_root
                    )
                return
            # 新候选更优：准备替换旧档
            if not old_folder_rel or not old_name:
                winner["action"] = "hold"
                winner["reason"] = "history_replace_target_unknown"
                return
            files = old_files
            winner["action"] = "archive"
            winner["replace_target"] = _replacement_info(
                winner, best, old_folder_rel, old_name, old_size, dest_root, files
            )
            winner["replaced_history"] = {
                "best_size": old_size,
                "best_resolution_height": best.get("resolution_height"),
                "best_version_tier": best.get("version_tier"),
                "best_target": best.get("target_path"),
            }
            return
        # 陈旧记录：忽略，继续按当前目标目录核查

    # 1b) 同字节跨番号兜底：候选严格大于 50 MiB（AD_VIDEO_MAX_BYTES）且历史库存在同字节但
    #     number_key 不同的有番号记录时，hold 人工复核；同 number_key 分集/片段不触发。
    size = int(winner.get("size") or winner.get("size_bytes") or 0)
    win_nk = number_key(str(winner.get("number") or ""))
    if size > int(config_module.AD_VIDEO_MAX_BYTES) and win_nk and history_db is not None:
        finder = getattr(history_db, "find_by_size", None)
        size_rows = finder(size) if callable(finder) else []
        possible: list[dict] = []
        seen_possible: set[tuple[str, str, int]] = set()
        for rec in size_rows or []:
            rnum = str(rec.get("number") or "").strip()
            if not rnum or rec.get("action") == "hold":
                continue
            rnk = number_key(rnum)
            if not rnk or rnk == win_nk:
                continue
            rec_size = int(rec.get("size_bytes") or 0)
            rpath = str(rec.get("target_path") or "")
            dedup_key = (rnum, rpath, rec_size)
            if dedup_key in seen_possible:
                continue
            seen_possible.add(dedup_key)
            possible.append({
                "number": rec.get("number"),
                "target_path": rec.get("target_path"),
                "size_bytes": rec_size,
            })
        if possible:
            winner["action"] = "hold"
            winner["reason"] = "possible_duplicate_same_size"
            winner["possible_duplicates"] = possible
            return

    # 2) 目标目录既有归档碰撞（历史库没有或陈旧）
    folder_rel = winner["folder_rel"]
    pinfo = existing_parents.get(winner.get("parent_rel")) or {"exists": False, "items": {}}
    existing_item = (pinfo.get("items") or {}).get(winner.get("folder"))
    if existing_item is None:
        winner["action"] = "archive"
        return
    if not existing_item.get("is_dir"):
        winner["action"] = "hold"
        winner["reason"] = "existing_folder_conflict"
        return
    existing_files = folder_files_map.get(folder_rel)
    if existing_files is None:
        winner["action"] = "hold"
        winner["reason"] = "existing_folder_details_unavailable"
        return
    non_dir_files = {k: v for k, v in existing_files.items() if not v.get("is_dir")}
    if not non_dir_files:
        winner["reused_existing_empty_folder"] = True
        winner["action"] = "archive"
        return

    key = winner.get("content_key") or content_key(winner.get("number"), winner.get("extra"), winner.get("part"))
    folder_stem = folder_rel.rsplit("/", 1)[-1]
    competitors = []
    for name, info in non_dir_files.items():
        sz = int(info.get("size") or 0)
        exact = name == winner.get("target_name")
        if exact:
            rec = _existing_record_from_name(folder_rel, folder_stem, name, sz, fallback=winner)
            if rec and rec.get("content_key") == key:
                competitors.append(rec)
            continue
        _, ext = split_ext(name)
        if not ext:
            ext = os.path.splitext(name)[1].lower()
        if ext not in VIDEO_EXTS:
            continue
        rec = _existing_record_from_name(folder_rel, folder_stem, name, sz)
        if rec and rec.get("content_key") == key:
            competitors.append(rec)

    if not competitors:
        winner["action"] = "archive"
        return
    if len(competitors) > 1:
        winner["action"] = "hold"
        winner["reason"] = "multiple_existing_versions"
        winner["existing_folder_files"] = sorted(c["target_name"] for c in competitors)
        return
    old = competitors[0]
    cmp_res = compare_rank(winner, old)
    if cmp_res <= 0:
        winner["existing_receiver"] = _existing_receiver_info(
            folder_rel, old["target_name"], int(old["size_bytes"]), bool(old.get("subtitle")),
            existing_files, dest_root
        )
    if cmp_res < 0:
        winner["action"] = "trash"
        if int(old.get("version_tier") or 1) > int(winner.get("version_tier") or 1):
            winner["reason"] = "existing_higher_version"
        elif int(old.get("resolution_height") or 0) > int(winner.get("resolution_height") or 0):
            winner["reason"] = "existing_higher_resolution"
        elif bool(old.get("subtitle")) and not bool(winner.get("subtitle")):
            winner["reason"] = "existing_has_subtitle"
        elif winner.get("target_name") == old.get("target_name") and int(old["size_bytes"]) > int(winner["size"]):
            winner["reason"] = "existing_larger_keep_existing"
        else:
            winner["reason"] = "existing_better_or_equal"
        winner["existing_target_size"] = int(old.get("size_bytes") or 0)
        return
    if cmp_res == 0:
        winner["action"] = "trash"
        winner["reason"] = "existing_same_size" if winner.get("target_name") == old.get("target_name") else "duplicate_existing_equal"
        winner["existing_target_size"] = int(old.get("size_bytes") or 0)
        return
    # 新候选更优（旧档外挂字幕随旧档一起入回收站）
    winner["action"] = "archive"
    winner["replace_target"] = _replacement_info(
        winner, old, folder_rel, old["target_name"], int(old["size_bytes"]), dest_root, existing_files
    )


def build_plan(
    snapshot: dict,
    target_before: dict,
    threshold_bytes: int,
    folder_files_map: dict[str, dict | None],
    config_public: dict,
    history_db=None,
    probe_summary: dict | None = None,
    probe_enabled: bool = False,
    rows: list[dict] | None = None,
    privacy: bool = False,
    threshold_source: str | None = None,
) -> dict:
    if rows is None:
        rows = classify_rows(snapshot, threshold_bytes, config_public)
    else:
        rows = list(rows)
    folder_files_map = folder_files_map or {}
    temp_root = str(config_public.get("temp_root") or "").rstrip("/")
    source_root = str(config_public.get("source_root") or temp_root).rstrip("/")
    dest_root = str(config_public.get("dest_root") or source_root or temp_root).rstrip("/")
    failed_root = str(config_public.get("failed_root") or "").rstrip("/")

    by_content: dict[str, list[dict]] = defaultdict(list)
    split_candidates: dict[str, list[dict]] = defaultdict(list)
    threshold_int = int(threshold_bytes or 0)
    if threshold_source not in ("cli", "config", "off"):
        threshold_source = "config" if threshold_int > 0 else "off"
    for r in rows:
        # rows= 可能来自旧快照或外部传入：按 size/阈值/视频扩展名重新判定，不只信任旧 below_threshold 字段。
        r["below_ad_threshold"] = False
        r["below_threshold"] = False
        if is_below_ad_video(r):
            # 固定广告小视频剔除（50 MiB，不可配置不可关闭）：最先判定，优先于失败前缀/无番号/
            # hold/同号分组/历史库/碰撞/探测；同时小于可选阈值时只记广告，不重复计入可选阈值。
            r["below_ad_threshold"] = True
            r["action"] = "trash"
            r["reason"] = "below_ad_threshold"
            for key in (
                "failed_marker_reason", "failed_marked_name", "failed_already_marked",
                "failed_target_path", "failed_mode",
            ):
                r.pop(key, None)
            continue
        if is_below_threshold_video(r, threshold_int):
            # 可选低阈值剔除（threshold_bytes>0 或单次 --below-gib）：同样先于失败前缀、
            # 无番号 failed、hold 与同号分组；即使能解析出假番号也不进入后续流程。
            r["below_threshold"] = True
            r["action"] = "trash"
            r["reason"] = "below_threshold"
            for key in (
                "failed_marker_reason", "failed_marked_name", "failed_already_marked",
                "failed_target_path", "failed_mode",
            ):
                r.pop(key, None)
            continue
        if r.get("failed_marker_reason"):
            r["action"] = "failed"
            r["reason"] = r["failed_marker_reason"]
            r["failed_marked_name"] = r["name"]
            r["failed_already_marked"] = True
            r["failed_target_path"] = f"{failed_root}/{r['name']}" if failed_root else None
            r["failed_mode"] = "move" if failed_root else "in_place"
            continue
        if not r["number"]:
            # 只有真实视频文件进入识别失败流程；字幕、图片、nfo/txt 等非视频仍按原规则跳过/清理。
            raw_ext = r.get("ext") or os.path.splitext(r.get("name") or "")[1]
            raw_ext = str(raw_ext or "").lower()
            if raw_ext in VIDEO_EXTS:
                kind = str(r.get("kind") or "no_number")
                reason = "number_unrecognized" if kind == "no_number" else "number_unsupported_ext"
                marked = failed_marked_name(r["name"], reason)
                r["action"] = "failed"
                r["reason"] = reason
                r["failed_marked_name"] = marked
                r["failed_already_marked"] = False
                r["failed_target_path"] = f"{failed_root}/{marked}" if failed_root else None
                r["failed_mode"] = "move" if failed_root else "in_place"
            else:
                r["action"] = "skip"
                r["reason"] = f"unparsed:{r['kind']}"
            continue
        if r.get("action") == "hold" and r.get("reason") in FAILED_PROBE_REASONS:
            reason = str(r.get("reason") or "")
            marked = failed_marked_name(r["name"], reason)
            r["action"] = "failed"
            r["failed_marked_name"] = marked
            r["failed_already_marked"] = False
            r["failed_target_path"] = f"{failed_root}/{marked}" if failed_root else None
            r["failed_mode"] = "move" if failed_root else "in_place"
            continue
        if r.get("action") == "hold":
            continue
        # 始终按当前 number_key 规则重算 content_key，避免外部传入旧格式 content_key。
        key = content_key(r.get("number"), r.get("extra"), r.get("part"))
        r["content_key"] = key
        by_content[key].append(r)
        if r.get("part") is not None or r.get("extra"):
            split_key = number_key(str(r["number"])) or str(r["number"])
            split_candidates[split_key].append(r)

    duplicate_groups: list[dict] = []
    split_groups: list[dict] = []
    subtitle_donations: list[dict] = []

    for split_key, entries in sorted(split_candidates.items()):
        if len(entries) > 1:
            split_groups.append({
                "number": str(entries[0].get("number") or ""),
                "entries": [{"path": e["path"], "name": e["name"], "size": e["size"],
                             "part": e.get("part"), "extra": e.get("extra"),
                             "target_name": e.get("target_name"), "content_key": e.get("content_key")}
                            for e in entries],
            })

    for key in sorted(by_content):
        entries = by_content[key]
        number = entries[0]["number"]
        # 防御性兜底：低体积视频应已在最前面被剔除，正常不会再出现在同号分组里。
        below = [e for e in entries if is_below_ad_video(e) or is_below_threshold_video(e, threshold_int)]
        eligible = [e for e in entries if not (is_below_ad_video(e) or is_below_threshold_video(e, threshold_int))]
        for e in below:
            e["action"] = "trash"
            if is_below_ad_video(e):
                e["below_ad_threshold"] = True
                e["below_threshold"] = False
                e["reason"] = "below_ad_threshold"
            else:
                e["below_threshold"] = True
                e["reason"] = "below_threshold"
        if not eligible:
            continue
        eligible.sort(key=lambda x: (
            -rank_tuple(x)[0], -rank_tuple(x)[1], -rank_tuple(x)[2], -rank_tuple(x)[3],
            len(x["name"]), x["name"], x["path"],
        ))
        winner = eligible[0]
        losers = eligible[1:]
        for e in losers:
            e["action"] = "trash"
            e["reason"] = _loss_reason(e, winner, "same_number")
        siblings = [e for e in entries if e is not winner]
        _evaluate_against_existing(
            winner, history_db=history_db, folder_files_map=folder_files_map,
            existing_parents=(target_before or {}).get("parents") or {}, dest_root=dest_root,
        )
        subtitle_donations.extend(_finalize_subtitle_plan(
            winner, folder_files_map, dest_root, (target_before or {}).get("parents") or {},
            sibling_rows=siblings,
        ))
        if len(entries) > 1:
            group_info = {
                "number": number, "content_key": key,
                "kept": winner["path"] if winner.get("action") == "archive" else None,
                "winner_action": winner.get("action"), "winner_reason": winner.get("reason"),
                "entries": [],
            }
            for e in entries:
                group_info["entries"].append({
                    "path": e["path"], "name": e["name"], "size": e["size"], "number": number,
                    "version_tier": e.get("version_tier"),
                    "resolution_height": e.get("resolution_height"),
                    "subtitle": bool(e.get("subtitle")),
                    "outcome": "trash" if e.get("action") == "trash" else e.get("action"),
                    "reason": e.get("reason"),
                })
            duplicate_groups.append(group_info)

    # 汇总
    def total_size(items):
        return sum(int(x["size"]) for x in items)

    by_action: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by_action[r["action"]].append(r)
    trash_reasons = Counter(r["reason"] for r in by_action["trash"])
    hold_reasons = Counter(r["reason"] for r in by_action["hold"])
    failed_reasons = Counter(r["reason"] for r in by_action["failed"])
    skip_reasons = Counter(r["reason"] for r in by_action["skip"])
    history_trash_count = sum(1 for r in by_action["trash"] if r.get("reason") == "history_lower_spec")
    history_skip_count = sum(1 for r in by_action["skip"] if r.get("reason") == "history_lower_spec")
    archive = by_action["archive"]
    trash = by_action["trash"]
    failed = by_action["failed"]
    below_threshold_trash = [r for r in trash if r.get("reason") == "below_threshold"]
    below_threshold_trash_bytes = total_size(below_threshold_trash)
    ad_excluded_trash = [r for r in trash if r.get("reason") == "below_ad_threshold"]
    ad_excluded_bytes = total_size(ad_excluded_trash)
    archive_folders = [r["folder_rel"] for r in archive]
    existing_parents: dict = (target_before or {}).get("parents") or {}
    existing_archive_folders = sorted({r["folder_rel"] for r in archive if r.get("reused_existing_empty_folder")})
    collision_folders = sorted({
        r["folder_rel"] for r in archive + [x for x in by_action["hold"] if x.get("folder_rel")]
        if _parent_item(target_before, r["folder_rel"]) is not None
    })
    new_archive_folders = sorted(set(archive_folders) - set(existing_archive_folders) - set(collision_folders))
    same_size_collisions = sum(1 for r in rows if r.get("reason") == "existing_same_size")
    archive_category_counts = dict(Counter(r.get("category") for r in archive))
    for r in rows:
        if "subtitle_moves" not in r:
            if r.get("subtitle_sources"):
                r["subtitle_moves"] = [{
                    "path": src["path"], "parent": src.get("parent"), "name": src["name"],
                    "size": int(src.get("size") or 0),
                    "target_name": subtitle_target_name(
                        r.get("target_name") or "", src["name"], src.get("remainder") or ""
                    ),
                } for src in r["subtitle_sources"]]
            else:
                r["subtitle_moves"] = []
    archive_subtitle_moves = [m for r in archive for m in (r.get("subtitle_moves") or [])]
    carryover_subtitle_moves = [
        m for m in archive_subtitle_moves if m.get("origin") in ("old_archive", "batch_loser")
    ]
    trash_subtitle_sources = [
        src for r in trash for src in (r.get("subtitle_sources") or [])
    ]
    trash_numbered_videos = [
        {
            "path": r["path"], "number": r["number"], "size": int(r["size"]),
            "size_GiB": round(int(r["size"]) / 1024 ** 3, 3),
            "reason": r.get("reason"), "category": r.get("category"),
        }
        for r in trash if r.get("number")
    ]
    replacements = []
    for r in archive:
        rt = r.get("replace_target")
        if not rt:
            continue
        item = dict(rt)
        item["size_GiB"] = round(int(rt.get("size") or 0) / 1024 ** 3, 3)
        item["new_target"] = r.get("target_path")
        item["new_category"] = r.get("category")
        replacements.append(item)
    for it in replacements:
        subs = it.get("subtitles") or []
        it["subtitle_trash_count"] = len([x for x in subs if not x.get("reuse")])
        it["subtitle_trash_bytes"] = sum(int(x.get("size") or 0) for x in subs if not x.get("reuse"))
        it["subtitle_reused_count"] = len([x for x in subs if x.get("reuse")])
        it["subtitle_reused_bytes"] = sum(int(x.get("size") or 0) for x in subs if x.get("reuse"))
    replaced_numbered_videos = [
        {
            "path": it["path"], "number": it.get("number"), "size": int(it.get("size") or 0),
            "size_GiB": it.get("size_GiB"), "reason": it.get("reason"),
            "category": it.get("new_category"), "new_target": it.get("new_target"),
            "subtitle_count": it.get("subtitle_trash_count", 0),
            "subtitle_bytes": it.get("subtitle_trash_bytes", 0),
            "subtitle_reused_count": it.get("subtitle_reused_count", 0),
            "subtitle_reused_bytes": it.get("subtitle_reused_bytes", 0),
        }
        for it in replacements
    ]

    ltx_items = ((existing_parents.get("LTX") or {}).get("items") or {})
    ltx_dirs = {k: v for k, v in ltx_items.items() if v.get("is_dir")}
    ltx_root_files = [
        {"name": k, "size": int(v.get("size") or 0)}
        for k, v in ltx_items.items() if not v.get("is_dir")
    ]
    collision_folder_sizes = {}
    for fr in collision_folders:
        parent_item = _parent_item(target_before, fr)
        if parent_item is not None:
            collision_folder_sizes[fr] = int(parent_item.get("size") or 0)

    summary = {
        "generated_at": now_iso(),
        "total_files": len(rows),
        "total_bytes": total_size(rows),
        "total_GiB": round(total_size(rows) / 1024 ** 3, 3),
        "archive_count": len(archive),
        "archive_bytes": total_size(archive),
        "archive_GiB": round(total_size(archive) / 1024 ** 3, 3),
        "archive_category_counts": archive_category_counts,
        "trash_count": len(trash),
        "trash_bytes": total_size(trash),
        "trash_GiB": round(total_size(trash) / 1024 ** 3, 3),
        "trash_reasons": dict(trash_reasons),
        "trash_numbered_video_count": len(trash_numbered_videos),
        "subtitle_archive_count": len(archive_subtitle_moves),
        "subtitle_archive_bytes": total_size(archive_subtitle_moves),
        "subtitle_trash_count": len(trash_subtitle_sources),
        "subtitle_trash_bytes": total_size(trash_subtitle_sources),
        "subtitle_attached_video_count": sum(1 for r in rows if r.get("subtitle_sources")),
        "subtitle_carryover_count": len(carryover_subtitle_moves),
        "subtitle_carryover_bytes": total_size(carryover_subtitle_moves),
        "subtitle_donations_count": len(subtitle_donations),
        "subtitle_donations_bytes": total_size(subtitle_donations),
        "subtitle_replaced_count": sum(int(it.get("subtitle_trash_count") or 0) for it in replacements),
        "subtitle_replaced_bytes": sum(int(it.get("subtitle_trash_bytes") or 0) for it in replacements),
        "subtitle_replaced_reused_count": sum(int(it.get("subtitle_reused_count") or 0) for it in replacements),
        "subtitle_replaced_reused_bytes": sum(int(it.get("subtitle_reused_bytes") or 0) for it in replacements),
        "replacement_count": len(replacements),
        "replaced_numbered_video_count": len(replaced_numbered_videos),
        "below_threshold_count": len(below_threshold_trash),
        "below_threshold_bytes": below_threshold_trash_bytes,
        "below_threshold_GiB": round(below_threshold_trash_bytes / 1024 ** 3, 3),
        "ad_excluded_count": len(ad_excluded_trash),
        "ad_excluded_bytes": ad_excluded_bytes,
        "ad_excluded_GiB": round(ad_excluded_bytes / 1024 ** 3, 3),
        "hold_count": len(by_action["hold"]),
        "hold_reasons": dict(hold_reasons),
        "failed_count": len(failed),
        "failed_bytes": total_size(failed),
        "failed_GiB": round(total_size(failed) / 1024 ** 3, 3),
        "failed_reasons": dict(failed_reasons),
        "failed_root": failed_root,
        "failed_root_configured": bool(failed_root),
        "failed_in_place_count": len(failed) if not failed_root else 0,
        "skip_count": len(by_action["skip"]),
        "skip_reasons": dict(skip_reasons),
        "history_skip_count": history_skip_count,
        "history_trash_count": history_trash_count,
        "duplicate_group_count": len(duplicate_groups),
        "split_group_count": len(split_groups),
        "existing_collision_folders": collision_folders,
        "existing_empty_folders_used": existing_archive_folders,
        "archive_folder_new_count": len(new_archive_folders),
        "existing_same_size_count": same_size_collisions,
        "archive_folder_unique_count": len(set(archive_folders)),
        "ltx_before_folder_count": len(ltx_dirs),
        "ltx_before_total_bytes": sum(int(v.get("size") or 0) for v in ltx_items.values()),
        "ltx_before_root_files": len(ltx_root_files),
        "source_top_dir_count": len([d for d in snapshot.get("source_dirs", []) if d.get("depth") == 1]),
    }
    if probe_summary is not None or probe_enabled:
        ps = probe_summary or {}
        summary.update({
            "probe_candidates": int(ps.get("candidates") or 0),
            "probe_ok_count": int(ps.get("ok") or 0),
            "probe_unknown_count": int(ps.get("unknown") or 0),
            "probe_cache_hits": int(ps.get("cache_hits") or 0),
            "resolution_counts": dict(ps.get("resolution_counts") or {}),
            "resolution_manual_count": int(ps.get("resolution_manual") or 0),
            "probe_unknown_reasons": dict(ps.get("unknown_reasons") or {}),
            "subtitle_total": int(ps.get("subtitle_total") or 0),
            "subtitle_embedded_added": int(ps.get("subtitle_embedded_added") or 0),
        })

    plan_config = dict(config_public)
    if "base_url" in plan_config:
        plan_config["base_url"] = redact_url_credentials(plan_config.get("base_url"))
    plan = {
        "tool": "MDx整理工具",
        "tool_version": __version__,
        "plan_version": PLAN_VERSION,
        "naming_model": NAMING_MODEL,
        "generated_at": now_iso(),
        "privacy": bool(privacy),
        "config": plan_config,
        "probe": {
            "enabled": bool(probe_enabled),
            "ffprobe_path": config_public.get("ffprobe_path") or "",
            "spec_cache": config_public.get("spec_cache") or "",
            "summary": probe_summary or {},
        },
        "threshold_bytes": int(threshold_bytes),
        "threshold_enabled": bool(int(threshold_bytes or 0) > 0),
        "threshold_source": threshold_source,
        "ad_threshold_bytes": int(config_module.AD_VIDEO_MAX_BYTES),
        "temp_root": config_public.get("temp_root") or "",
        "source_root": config_public.get("source_root") or config_public.get("temp_root") or "",
        "dest_root": config_public.get("dest_root") or config_public.get("temp_root") or "",
        "failed_root": failed_root,
        "failed_root_configured": bool(failed_root),
        "category_dirs": list(config_public.get("category_dirs") or []),
        "ltx_root": f"{config_public.get('dest_root') or config_public.get('source_root') or config_public.get('temp_root') or ''}/LTX",
        "folder_version_rules": list(config_public.get("folder_version_rules") or []),
        "exclude_names": list(config_public.get("exclude_names") or []),
        "excluded_seen": list(snapshot.get("excluded_seen") or []),
        "source_dirs": list(snapshot.get("source_dirs") or []),
        "scan_errors": list(snapshot.get("errors") or []),
        "target_before": target_before,
        "folder_files_before": {k: v for k, v in folder_files_map.items()},
        "ltx_before": {
            "folder_count": len(ltx_dirs),
            "total_bytes": sum(int(v.get("size") or 0) for v in ltx_items.values()),
            "root_files": ltx_root_files,
            "existing_archive_folders": existing_archive_folders,
            "collision_folder_sizes": collision_folder_sizes,
        },
        "summary": summary,
        "trash_numbered_videos": trash_numbered_videos,
        "replacement_items": replacements,
        "replaced_numbered_videos": replaced_numbered_videos,
        "subtitle_donations": subtitle_donations,
        "duplicate_groups": duplicate_groups,
        "split_groups": split_groups,
        "rows": rows,
    }
    return plan


def write_plan_csv(path: Path, rows: list[dict]):
    cols = [
        "action", "reason", "category", "series_prefix", "number", "kind", "mosaic",
        "domestic", "domestic_reasons",
        "version_tier", "version_label", "version_source", "resolution", "resolution_reason",
        "width", "height", "subtitle", "subtitle_source",
        "subtitle_targets",
        "part", "folder", "folder_rel", "parent_rel", "target_name", "failed_target_path",
        "name", "size", "size_GiB", "existing_target_size", "probe_status", "path",
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in sorted(rows, key=lambda x: (str(x.get("action")), str(x.get("category") or ""), str(x.get("number") or ""), x["path"])):
            out = dict(r)
            out["size_GiB"] = round(int(r["size"]) / 1024 ** 3, 3)
            out["subtitle_targets"] = ";".join(m.get("target_name", "") for m in (r.get("subtitle_moves") or []))
            out["domestic"] = 1 if r.get("domestic") else 0
            out["domestic_reasons"] = ";".join(str(x) for x in (r.get("domestic_reasons") or []))
            w.writerow(out)
