"""LTX 巡检、体积分布与已整理目录低体积视频单次清理。"""
from __future__ import annotations

import os
import sqlite3
import time
from collections import deque
from datetime import datetime
from pathlib import Path

from . import config as config_module
from .config import Config
from .history import _sqlite_backup_snapshot, _unique_db_backup
from .naming import (
    VIDEO_EXTS,
    number_key,
    split_ext,
    split_subtitle_ext,
    subtitle_remainder_for_video,
)
from .openlist import OpenListClient
from .privacy import scrub_secrets
from .scanner import scan_ltx_root

GIB = 1024 ** 3


def find_duplicate_size_groups(
    rows: list[dict],
    *,
    min_exclusive_size: int | None = None,
    include_paths: bool = True,
) -> list[dict]:
    """找出同字节（严格大于阈值，默认 AD_VIDEO_MAX_BYTES）但 `number_key` 不同的分组。

    - 无番号行与 hold 行不参与；同 `number_key` 的不同分集/片段（同 size）不触发；
    - `include_paths=True` 时 rows 含 number/target_path/target_name/size_bytes（本地展示）；
      `include_paths=False` 时只含 size_bytes/numbers/row_count（不含路径与文件名）。
    """
    threshold = int(config_module.AD_VIDEO_MAX_BYTES if min_exclusive_size is None else min_exclusive_size)
    by_size: dict[int, dict[str, list[dict]]] = {}
    for r in rows or []:
        num = str(r.get("number") or "").strip()
        if not num or r.get("action") == "hold":
            continue
        try:
            size = int(r.get("size_bytes", r.get("size", 0)) or 0)
        except (TypeError, ValueError):
            continue
        if size <= threshold:
            continue
        nk = number_key(num)
        if not nk:
            continue
        tname = str(r.get("target_name") or "")
        tpath = str(r.get("target_path") or "")
        if not tname and tpath:
            tname = tpath.replace("\\", "/").rsplit("/", 1)[-1]
        by_size.setdefault(size, {}).setdefault(nk, []).append({
            "number": num, "target_path": tpath, "target_name": tname, "size_bytes": size,
        })

    groups: list[dict] = []
    for size in sorted(by_size):
        nk_map = by_size[size]
        if len(nk_map) < 2:
            continue
        all_rows = [item for nk in sorted(nk_map) for item in nk_map[nk]]
        all_rows.sort(key=lambda x: (x["number"], x["target_path"]))
        numbers = sorted({x["number"] for x in all_rows})
        if include_paths:
            groups.append({"size_bytes": size, "numbers": numbers, "rows": all_rows})
        else:
            groups.append({"size_bytes": size, "numbers": numbers, "row_count": len(all_rows)})
    return groups


def now_iso():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _bucket(size: int) -> str:
    if size < 1 * GIB:
        return "<1G"
    if size < 2 * GIB:
        return "1-2G"
    if size < 3 * GIB:
        return "2-3G"
    if size < 5 * GIB:
        return "3-5G"
    if size < 10 * GIB:
        return "5-10G"
    return ">=10G"


def audit_ltx(client: OpenListClient, cfg: Config, deep: bool = False) -> dict:
    state = scan_ltx_root(client, cfg)
    folders = state["folders"]
    buckets = {"<1G": 0, "1-2G": 0, "2-3G": 0, "3-5G": 0, "5-10G": 0, ">=10G": 0}
    buckets_bytes = {k: 0 for k in buckets}
    below = []
    # MDx 标准命名模式：目录只使用番号本体，不再要求以 _LTX 结尾；旧 _LTX 目录按需显式修复。
    suspicious: list[str] = []
    sizes = []
    for name, info in sorted(folders.items()):
        sz = int(info["size"])
        sizes.append(sz)
        b = _bucket(sz)
        buckets[b] += 1
        buckets_bytes[b] += sz
        if sz < cfg.threshold_bytes:
            below.append({"name": name, "size": sz, "GiB": round(sz / GIB, 3)})
    if sizes:
        min_size = min(sizes)
        max_size = max(sizes)
        avg_size = int(sum(sizes) / len(sizes))
    else:
        min_size = max_size = avg_size = 0
    audit = {
        "generated_at": now_iso(),
        "ltx_root": cfg.ltx_root,
        "naming_model": "mdx-standard-v1",
        "folder_count": state["folder_count"],
        "total_bytes": state["total_bytes"],
        "total_GiB": round(state["total_bytes"] / GIB, 3),
        "min_folder_bytes": min_size,
        "min_folder_GiB": round(min_size / GIB, 3),
        "max_folder_GiB": round(max_size / GIB, 3),
        "avg_folder_GiB": round(avg_size / GIB, 3),
        "threshold_bytes": cfg.threshold_bytes,
        "below_threshold_count": len(below),
        "below_threshold_GiB": round(sum(x["size"] for x in below) / GIB, 3),
        "below_threshold": below,
        "root_files": state["root_files"],
        "suspicious_folder_names": suspicious,
        "size_buckets": buckets,
        "size_buckets_GiB": {k: round(v / GIB, 3) for k, v in buckets_bytes.items()},
        "deep": bool(deep),
    }
    if deep:
        problems = []
        empty_folders = []
        checked = 0
        for name in sorted(folders):
            items = client.list_all(f"{cfg.ltx_root}/{name}", refresh=True)
            checked += 1
            if items is None:
                problems.append({"folder": name, "issue": "folder_unreadable"})
                continue
            files = [x for x in items if not x.get("is_dir")]
            if not files:
                empty_folders.append(name)
                continue
            file_sum = sum(int(x.get("size") or 0) for x in files)
            if file_sum != int(folders[name]["size"]):
                problems.append({
                    "folder": name, "issue": "aggregate_size_mismatch",
                    "folder_size": int(folders[name]["size"]), "file_sum": file_sum,
                })
        audit["deep_result"] = {
            "folders_checked": checked,
            "empty_folders": empty_folders,
            "problems": problems,
        }
    return audit


def _is_video_name(name: str) -> bool:
    _, ext = split_ext(str(name or ""))
    if not ext:
        ext = os.path.splitext(str(name or ""))[1].lower()
    return ext in VIDEO_EXTS


def _is_subtitle_name(name: str) -> bool:
    stem, _ext = split_subtitle_ext(str(name or ""))
    return stem is not None


def _norm_cloud_path(path) -> str:
    """归一化云盘路径用于历史库匹配（统一 /、压缩重复斜杠、去尾部斜杠）。"""
    s = str(path or "").strip().replace("\\", "/")
    while "//" in s:
        s = s.replace("//", "/")
    return s.rstrip("/") or "/"


def _scan_dest_tree(client: OpenListClient, dest_root: str):
    """递归只读扫描 dest_root 下的全部文件与目录（返回 files/dirs/errors/root_exists）。"""
    files: list[dict] = []
    dirs: list[dict] = []
    errors: list[str] = []
    queue: deque[tuple[str, str]] = deque([("", dest_root)])
    root_exists = False
    while queue:
        rel, path = queue.popleft()
        items = client.list_all(path, refresh=True)
        if items is None:
            if rel == "":
                continue
            errors.append(f"目录读取失败：{path}")
            continue
        if rel == "":
            root_exists = True
        for item in items:
            name = item["name"]
            child_rel = f"{rel}/{name}" if rel else name
            child_path = f"{path}/{name}"
            if item.get("is_dir"):
                dirs.append({"rel": child_rel, "path": child_path, "parent_rel": rel, "name": name})
                queue.append((child_rel, child_path))
            else:
                files.append({
                    "path": child_path, "parent": path, "parent_rel": rel,
                    "rel_path": child_rel, "name": name,
                    "size": int(item.get("size") or 0),
                })
    return files, dirs, errors, root_exists


def _assign_dir_subtitles(video_names: list[str], sub_names: list[str]) -> dict[str, list[str]]:
    """按归档字幕归属规则把同目录字幕分配给视频：同名+受控语言余段；仅一个视频时其余字幕也归它。"""
    out: dict[str, list[str]] = {v: [] for v in video_names}
    assigned: set[str] = set()
    for v in video_names:
        for s in sub_names:
            if s in assigned:
                continue
            rem = subtitle_remainder_for_video(s, v)
            if rem is None:
                continue
            assigned.add(s)
            out[v].append(s)
    if len(video_names) == 1:
        v = video_names[0]
        for s in sub_names:
            if s in assigned:
                continue
            assigned.add(s)
            out[v].append(s)
    return out


def _folder_is_deletable(parent_rel: str) -> bool:
    """可删目录判定：dest_root 本身、任意分类根（1 段）与 其他/<番号族>（其他+2 段）不可删。"""
    rel = str(parent_rel or "").strip("/")
    if not rel:
        return False
    parts = rel.split("/")
    if len(parts) == 1:
        return False
    if parts[0] == "其他" and len(parts) == 2:
        return False
    return True


def _remove_and_verify(client: OpenListClient, parent: str, name: str,
                       attempts: int = 3, delay: float = 0.1) -> bool:
    """移入回收站后回读父目录确认条目消失；容忍云盘列表短暂延迟。"""
    client.remove(parent, [name])
    for attempt in range(attempts):
        if attempt:
            time.sleep(delay)
        items = client.list_all(parent, refresh=True)
        if items is None:
            return True
        if name not in {x["name"] for x in items}:
            return True
    return False


def _finalize_prune_counts(result: dict) -> dict:
    cands = result.get("candidates") or []
    result["candidate_count"] = len(cands)
    result["candidate_bytes"] = sum(int(c.get("size") or 0) for c in cands)
    result["candidate_GiB"] = round(result["candidate_bytes"] / GIB, 3)
    result["subtitle_candidate_count"] = sum(int(c.get("subtitle_count") or 0) for c in cands)
    result["subtitle_candidate_bytes"] = sum(int(c.get("subtitle_bytes") or 0) for c in cands)
    result["candidates_preview"] = cands[:100]
    removed = result.get("removed") or []
    result["removed_count"] = len(removed)
    result["removed_bytes"] = sum(int(x.get("size") or 0) for x in removed)
    result["removed_GiB"] = round(result["removed_bytes"] / GIB, 3)
    subs = result.get("removed_subtitles") or []
    result["removed_subtitle_count"] = len(subs)
    result["removed_subtitle_bytes"] = sum(int(x.get("size") or 0) for x in subs)
    result["removed_folder_count"] = len(result.get("removed_folders") or [])
    result["failed_count"] = len(result.get("failed") or [])
    result["skipped_count"] = len(result.get("skipped") or [])
    result["history_removed_count"] = len(result.get("history_removed") or [])
    return result


def prune_small_ltx(client: OpenListClient, cfg: Config, below_bytes: int,
                    apply: bool = False, history_db: str | None = None) -> dict:
    """用途1（单次清理）：清理已整理目录 dest_root 内严格小于 below_bytes 的视频及外挂字幕。

    默认只读预览；apply=True 时先备份历史库（启用且存在时），再逐个重新核对并移入回收站，
    随后回收外挂字幕、空的可删直接父目录，并同步删除历史库对应记录（事务，失败回滚）。
    不写入/不保留任何阈值设置。
    """
    below_int = int(below_bytes)
    dest_root = cfg.dest_root
    files, dirs, scan_errors, root_exists = _scan_dest_tree(client, dest_root)
    errors: list[str] = list(scan_errors)
    if not root_exists:
        errors.append(f"已整理目录不存在或无法列举：{dest_root}")

    by_parent: dict[str, list[dict]] = {}
    for f in files:
        by_parent.setdefault(f["parent_rel"], []).append(f)

    candidates: list[dict] = []
    for parent_rel in sorted(by_parent):
        pfiles = by_parent[parent_rel]
        video_names = sorted(f["name"] for f in pfiles if _is_video_name(f["name"]))
        if not video_names:
            continue
        sub_names = sorted(f["name"] for f in pfiles if _is_subtitle_name(f["name"]))
        assign = _assign_dir_subtitles(video_names, sub_names)
        by_name = {f["name"]: f for f in pfiles}
        for vf in sorted((f for f in pfiles if _is_video_name(f["name"])), key=lambda x: x["rel_path"]):
            size = int(vf.get("size") or 0)
            if size >= below_int:
                continue
            sub_entries = []
            for sname in assign.get(vf["name"], []):
                sf = by_name.get(sname)
                if sf is None:
                    continue
                sub_entries.append({
                    "path": sf["path"], "rel_path": sf["rel_path"],
                    "name": sf["name"], "size": int(sf.get("size") or 0),
                })
            candidates.append({
                "path": vf["path"], "rel_path": vf["rel_path"],
                "parent": vf["parent"], "parent_rel": vf["parent_rel"],
                "name": vf["name"], "size": size,
                "size_GiB": round(size / GIB, 3),
                "subtitles": sub_entries,
                "subtitle_count": len(sub_entries),
                "subtitle_bytes": sum(int(s["size"]) for s in sub_entries),
            })
    candidates.sort(key=lambda x: x["rel_path"])

    result: dict = {
        "generated_at": now_iso(),
        "dest_root": dest_root,
        "below_bytes": below_int,
        "below_GiB": round(below_int / GIB, 3),
        "apply": bool(apply),
        "candidates": candidates,
        "removed": [],
        "removed_subtitles": [],
        "removed_folders": [],
        "failed": [],
        "skipped": [],
        "history_enabled": False,
        "history_backup": "",
        "history_removed": [],
        "history_skipped_reason": "",
        "errors": errors,
    }
    _finalize_prune_counts(result)
    if not apply:
        return result

    # 历史库启用状态与删除前备份（备份失败立即中止，不删任何视频/字幕/目录）
    raw_db = str(history_db if history_db is not None else getattr(cfg, "history_db", "") or "").strip()
    hist_path: Path | None = None
    if raw_db and raw_db.lower() not in ("off", "none", "false", "0") and raw_db != ":memory:":
        hp = Path(raw_db).expanduser()
        if hp.exists():
            hist_path = hp
    result["history_enabled"] = hist_path is not None
    if hist_path is None:
        result["history_skipped_reason"] = "历史库未启用或不存在，已跳过"
    else:
        try:
            bp = _unique_db_backup(hist_path, "prune")
            _sqlite_backup_snapshot(hist_path, bp)
            result["history_backup"] = str(bp)
        except Exception as exc:
            result["errors"].append(
                "历史库备份失败，已中止清理未删除任何文件："
                + scrub_secrets(str(exc), secrets=[cfg.token])
            )
            _finalize_prune_counts(result)
            return result

    removed_video_abs: list[str] = []
    removed_video_rel: list[str] = []
    for cand in candidates:
        parent = cand["parent"]
        parent_rel = cand["parent_rel"]
        name = cand["name"]
        expected_size = int(cand["size"])
        base = {"path": cand["path"], "rel_path": cand["rel_path"], "name": name}
        try:
            items = client.list_all(parent, refresh=True)
        except Exception as exc:
            result["failed"].append(dict(base, kind="video",
                                         error=scrub_secrets(str(exc), secrets=[cfg.token])))
            continue
        if items is None:
            result["skipped"].append(dict(base, reason="parent_missing"))
            continue
        cur = {x["name"]: x for x in items}
        cur_item = cur.get(name)
        if cur_item is None or cur_item.get("is_dir"):
            result["skipped"].append(dict(base, reason="video_missing"))
            continue
        cur_size = int(cur_item.get("size") or 0)
        if cur_size >= below_int:
            result["skipped"].append(dict(base, reason="recheck_size_not_below", size=cur_size))
            continue
        if cur_size != expected_size:
            result["skipped"].append(dict(base, reason="size_changed",
                                          expected_size=expected_size, size=cur_size))
            continue
        try:
            ok = _remove_and_verify(client, parent, name)
        except Exception as exc:
            result["failed"].append(dict(base, kind="video",
                                         error=scrub_secrets(str(exc), secrets=[cfg.token])))
            continue
        if not ok:
            result["failed"].append(dict(base, kind="video", error="remove_verify_failed"))
            continue
        result["removed"].append(dict(base, size=cur_size, size_GiB=round(cur_size / GIB, 3),
                                      subtitle_count=len(cand["subtitles"])))
        removed_video_abs.append(cand["path"])
        removed_video_rel.append(cand["rel_path"])

        # 视频删除成功后：回收其匹配外挂字幕（同样回读确认）
        for sub in cand["subtitles"]:
            sbase = {"path": sub["path"], "rel_path": sub["rel_path"], "name": sub["name"],
                     "video_rel_path": cand["rel_path"]}
            try:
                ok_sub = _remove_and_verify(client, parent, sub["name"])
            except Exception as exc:
                result["failed"].append(dict(sbase, kind="subtitle",
                                             error=scrub_secrets(str(exc), secrets=[cfg.token])))
                continue
            if ok_sub:
                result["removed_subtitles"].append(dict(sbase, size=int(sub["size"])))
            else:
                result["failed"].append(dict(sbase, kind="subtitle", error="remove_verify_failed"))

        # 清空目录：仅当直接父目录为空且属于可删目录时移入回收站（不递归清上层）
        if _folder_is_deletable(parent_rel):
            try:
                remaining = client.list_all(parent, refresh=True)
            except Exception as exc:
                remaining = None
                result["failed"].append({
                    "path": parent, "rel_path": parent_rel, "name": os.path.basename(parent_rel),
                    "kind": "folder", "error": scrub_secrets(str(exc), secrets=[cfg.token]),
                })
            if remaining is not None and len(remaining) == 0:
                grand_rel, _, folder_name = parent_rel.rpartition("/")
                grand_path = f"{dest_root}/{grand_rel}" if grand_rel else dest_root
                try:
                    ok_dir = _remove_and_verify(client, grand_path, folder_name)
                except Exception as exc:
                    result["failed"].append({
                        "path": parent, "rel_path": parent_rel, "name": folder_name,
                        "kind": "folder", "error": scrub_secrets(str(exc), secrets=[cfg.token]),
                    })
                else:
                    if ok_dir:
                        result["removed_folders"].append({
                            "path": parent, "rel_path": parent_rel, "name": folder_name,
                        })
                    else:
                        result["failed"].append({
                            "path": parent, "rel_path": parent_rel, "name": folder_name,
                            "kind": "folder", "error": "remove_verify_failed",
                        })

    # 历史库同步：只删除实际删除成功视频对应的记录（事务，失败回滚）
    if hist_path is not None and removed_video_abs:
        abs_set = {_norm_cloud_path(p) for p in removed_video_abs}
        rel_set = {_norm_cloud_path(p) for p in removed_video_rel}
        try:
            conn = sqlite3.connect(str(hist_path), timeout=10.0)
            try:
                has_table = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='organized_videos'"
                ).fetchone() is not None
                to_delete: list[dict] = []
                if has_table:
                    cols = {r[1] for r in conn.execute("PRAGMA table_info(organized_videos)").fetchall()}
                    if {"identity_key", "target_path"} <= cols:
                        has_folder = {"folder_rel", "target_name"} <= cols
                        sql = ("SELECT identity_key, target_path, folder_rel, target_name FROM organized_videos"
                               if has_folder else
                               "SELECT identity_key, target_path, NULL, NULL FROM organized_videos")
                        for key, tp, fr, tn in conn.execute(sql).fetchall():
                            matched = bool(tp) and _norm_cloud_path(tp) in abs_set
                            if not matched and fr and tn:
                                rel = _norm_cloud_path(f"{str(fr).strip('/')}/{tn}")
                                matched = rel in rel_set
                            if matched:
                                to_delete.append({
                                    "identity_key": key, "target_path": tp,
                                    "folder_rel": fr, "target_name": tn,
                                })
                if to_delete:
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        for rec in to_delete:
                            conn.execute(
                                "DELETE FROM organized_videos WHERE identity_key = ?",
                                (rec["identity_key"],),
                            )
                        conn.commit()
                        result["history_removed"] = to_delete
                    except Exception:
                        conn.rollback()
                        raise
            finally:
                conn.close()
        except Exception as exc:
            result["errors"].append(
                "历史库记录删除失败，已回滚："
                + scrub_secrets(str(exc), secrets=[cfg.token])
            )
            result["history_removed"] = []

    _finalize_prune_counts(result)
    return result
