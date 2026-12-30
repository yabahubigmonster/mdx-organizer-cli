"""已整理目录定向管理：只读 find 与定向 purge（仅标准库，复用 verifier 设施）。"""
from __future__ import annotations

import os
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import CATEGORY_DIRS, Config, ConfigError
from .history import _sqlite_backup_snapshot, _unique_db_backup, verify_history_backend_path
from .naming import (
    SUBTITLE_EXTS,
    VIDEO_EXTS,
    number_match_keys,
    numbers_match,
    parse_media_name,
    split_subtitle_ext,
)
from .openlist import OpenListClient
from .privacy import scrub_secrets
from .verifier import (
    GIB,
    _folder_is_deletable,
    _norm_cloud_path,
    _remove_and_verify,
    _scan_dest_tree,
)

AUX_EXTS = {".nfo", ".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"}


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _history_file(cfg: Config, history_db: str | None = None) -> Path | None:
    raw = str(history_db if history_db is not None else cfg.history_db or "").strip()
    if not raw or raw.lower() in ("off", "none", "false", "0") or raw == ":memory:":
        return None
    path = Path(raw).expanduser()
    if path.exists():
        if path.is_file():
            verify_history_backend_path(path, getattr(cfg, "backend", "openlist"))
        return path
    return None


def _file_kind(name: str) -> str:
    ext = os.path.splitext(str(name or ""))[1].lower()
    if ext in VIDEO_EXTS:
        return "video"
    if ext in SUBTITLE_EXTS or split_subtitle_ext(name)[0] is not None:
        return "subtitle"
    if ext in AUX_EXTS:
        return "aux"
    return "other"


def _folder_number(name: str) -> str | None:
    value = parse_media_name(f"{name}.mp4").get("number")
    return str(value) if value else None


def _filename_number(name: str) -> str | None:
    stem = name.rsplit(".", 1)[0] if "." in name[1:] else name
    value = parse_media_name(f"{stem}.mp4").get("number")
    return str(value) if value else None


def _rel_of(abs_path: str, dest_root: str) -> str | None:
    p = _norm_cloud_path(abs_path)
    root = _norm_cloud_path(dest_root)
    if p == root:
        return ""
    prefix = root.rstrip("/") + "/"
    if p.startswith(prefix):
        return p[len(prefix):]
    return None


def _scan_file_entry(item: dict[str, Any]) -> dict[str, Any]:
    path = str(item["path"])
    name = str(item["name"])
    size = int(item.get("size") or 0)
    return {
        "path": path,
        "rel_path": str(item["rel_path"]),
        "name": name,
        "size": size,
        "kind": _file_kind(name),
    }


def _listed_file_entry(item: dict[str, Any], parent_path: str, parent_rel: str) -> dict[str, Any]:
    name = str(item["name"])
    child_rel = f"{parent_rel}/{name}" if parent_rel else name
    child_path = f"{parent_path.rstrip('/')}/{name}"
    return {
        "path": child_path,
        "rel_path": child_rel,
        "name": name,
        "size": int(item.get("size") or 0),
        "kind": _file_kind(name),
    }


def _public_dir_item(
    *, rel_path: str, path: str, number: str, in_history: bool, files: list[dict[str, Any]],
) -> dict[str, Any]:
    ordered = sorted(files, key=lambda f: f["name"])
    return {
        "rel_path": rel_path,
        "path": path,
        "number": number,
        "in_history": bool(in_history),
        "files": ordered,
        "file_count": len(ordered),
        "total_bytes": sum(int(f.get("size") or 0) for f in ordered),
    }


def _merge_dir_item(dirs_by_rel: dict[str, dict[str, Any]], entry: dict[str, Any]) -> None:
    key = entry["rel_path"]
    old = dirs_by_rel.get(key)
    if old is None:
        dirs_by_rel[key] = entry
        return
    old["in_history"] = bool(old.get("in_history") or entry.get("in_history"))
    merged = {f["name"]: f for f in (old.get("files") or [])}
    for f in entry.get("files") or []:
        merged[f["name"]] = f
    refreshed = _public_dir_item(
        rel_path=old["rel_path"], path=old["path"], number=old.get("number") or entry.get("number") or "",
        in_history=bool(old["in_history"]), files=list(merged.values()),
    )
    dirs_by_rel[key] = refreshed


def _read_history_rows(hist_path: Path) -> list[dict[str, Any]]:
    uri = hist_path.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10.0)
    try:
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='organized_videos'"
        ).fetchone() is not None
        if not has_table:
            return []
        cur = conn.execute("SELECT * FROM organized_videos")
        cols = [str(d[0]) for d in (cur.description or ())]
        return [dict(zip(cols, row)) for row in cur.fetchall()]
    finally:
        conn.close()


def find_by_number(
    client: OpenListClient,
    cfg: Config,
    number_query: str,
    *,
    scan: bool = False,
    history_db: str | None = None,
) -> dict[str, Any]:
    """只读定位已整理文件：历史库核验 + 可选/兜底 dest_root 扫描，绝不发写请求。"""
    query = str(number_query or "").strip()
    dest_root = _norm_cloud_path(cfg.dest_root)
    errors: list[str] = []
    secrets = [cfg.token]
    hist_path = _history_file(cfg, history_db)
    history_enabled = hist_path is not None
    all_rows: list[dict[str, Any]] = []
    if hist_path is not None:
        try:
            all_rows = _read_history_rows(hist_path)
        except Exception as exc:
            errors.append("历史库读取失败：" + scrub_secrets(str(exc), secrets=secrets))

    matched_rows = [r for r in all_rows if numbers_match(str(r.get("number") or ""), query)]
    history_matches: list[dict[str, Any]] = []
    dirs_by_rel: dict[str, dict[str, Any]] = {}
    loose_by_path: dict[str, dict[str, Any]] = {}
    history_parent_paths: set[str] = set()

    for row in matched_rows:
        match_info = dict(row)
        target_path = str(row.get("target_path") or "").strip()
        target_name = str(row.get("target_name") or "").strip()
        if not target_path and row.get("folder_rel") and target_name:
            target_path = f"{dest_root}/{str(row['folder_rel']).strip('/')}/{target_name}"
        target_path = _norm_cloud_path(target_path)
        if not target_name:
            target_name = target_path.rsplit("/", 1)[-1]
        if not target_path or target_path == ".":
            match_info["cloud_status"] = "unknown"
            history_matches.append(match_info)
            continue
        parent_path = target_path.rsplit("/", 1)[0] or "/"
        parent_rel = _rel_of(parent_path, dest_root)
        if parent_rel is None:
            parent_rel = str(row.get("folder_rel") or "").strip("/")
        history_parent_paths.add(parent_path)
        try:
            items = client.list_all(parent_path, refresh=True)
        except Exception as exc:
            match_info["cloud_status"] = "error"
            history_matches.append(match_info)
            errors.append(f"历史目标父目录列举失败：{scrub_secrets(str(exc), secrets=secrets)}")
            continue
        current = None
        if items is not None:
            current = next(
                (it for it in items if str(it.get("name")) == target_name and not it.get("is_dir")),
                None,
            )
        if current is None:
            match_info["cloud_status"] = "missing"
        else:
            match_info["cloud_status"] = "present"
            if parent_rel:
                listed_files = [
                    _listed_file_entry(it, parent_path, parent_rel)
                    for it in items or []
                    if not it.get("is_dir")
                ]
                _merge_dir_item(dirs_by_rel, _public_dir_item(
                    rel_path=parent_rel, path=parent_path,
                    number=str(row.get("number") or query), in_history=True, files=listed_files,
                ))
            else:
                loose_by_path[target_path] = _listed_file_entry(current, parent_path, parent_rel or "")
        history_matches.append(match_info)

    scan_used = bool(scan or not matched_rows)
    if scan_used:
        try:
            files, dirs, scan_errors, root_exists = _scan_dest_tree(client, dest_root)
        except Exception as exc:
            files, dirs, root_exists = [], [], False
            scan_errors = [
                "目录扫描失败：" + scrub_secrets(str(exc), secrets=secrets)
            ]
        errors.extend(scan_errors)
        if not root_exists and not scan_errors:
            errors.append(f"已整理目录不存在或无法列举：{dest_root}")
        matching_dirs = [
            d for d in dirs
            if numbers_match(str(_folder_number(str(d["name"])) or ""), query)
        ]
        matching_dirs.sort(key=lambda d: (str(d["rel"]).count("/"), str(d["rel"])))
        covered: list[str] = []
        accepted: list[dict[str, Any]] = []
        for d in matching_dirs:
            rel = str(d["rel"])
            if any(rel.startswith(prefix + "/") for prefix in covered):
                continue
            covered.append(rel)
            accepted.append(d)
        for d in accepted:
            rel = str(d["rel"])
            path = str(d["path"])
            dir_files = [
                _scan_file_entry(f) for f in files
                if str(f["rel_path"]).startswith(rel + "/")
            ]
            _merge_dir_item(dirs_by_rel, _public_dir_item(
                rel_path=rel, path=path, number=str(_folder_number(str(d["name"])) or query),
                in_history=_norm_cloud_path(path) in history_parent_paths, files=dir_files,
            ))
        dir_paths = [_norm_cloud_path(d["path"]) for d in dirs_by_rel.values()]
        for f in files:
            if not numbers_match(str(_filename_number(str(f["name"])) or ""), query):
                continue
            abs_norm = _norm_cloud_path(str(f["path"]))
            if any(abs_norm.startswith(p + "/") for p in dir_paths):
                continue
            loose_by_path[abs_norm] = _scan_file_entry(f)

    directories = [dirs_by_rel[k] for k in sorted(dirs_by_rel)]
    listed_paths = {
        _norm_cloud_path(f"{d['path']}/{f['name']}")
        for d in directories for f in d["files"]
    }
    loose_files = [
        loose_by_path[k] for k in sorted(loose_by_path)
        if k not in listed_paths
    ]
    total_files = sum(int(d["file_count"]) for d in directories) + len(loose_files)
    total_bytes = sum(int(d["total_bytes"]) for d in directories) + sum(
        int(f["size"]) for f in loose_files
    )
    return {
        "generated_at": _now_iso(),
        "number_query": query,
        "number_keys": sorted(number_match_keys(query)),
        "history_enabled": history_enabled,
        "history_matches": history_matches,
        "scan_used": scan_used,
        "directories": directories,
        "loose_files": loose_files,
        "total_files": total_files,
        "total_bytes": total_bytes,
        "errors": errors,
    }


def validate_purge_rel_path(raw_path: str) -> str:
    """校验并规范化 --path（相对 dest_root）；非法或静态保护层路径抛 ConfigError。"""
    raw = str(raw_path or "").strip().replace("\\", "/")
    if not raw:
        raise ConfigError("purge --path 不能为空，必须为相对 dest_root 的路径")
    if raw.startswith("/"):
        raise ConfigError("purge --path 必须是相对路径，拒绝以 / 或反斜杠开头的绝对路径")
    if re.match(r"^[A-Za-z]:", raw):
        raise ConfigError("purge --path 拒绝盘符绝对路径")
    norm = re.sub(r"/+", "/", raw).rstrip("/")
    if not norm:
        raise ConfigError("purge --path 不能指向 dest_root 本身")
    parts = norm.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ConfigError("purge --path 拒绝空段、'.' 段或 '..' 段")
    rel = "/".join(parts)
    if rel in CATEGORY_DIRS:
        raise ConfigError(f"purge --path 受保护层目录不可作为目录删除目标：{rel}")
    last_ext = os.path.splitext(parts[-1])[1].lower()
    if len(parts) == 2 and parts[0] == "其他" and last_ext not in (VIDEO_EXTS | SUBTITLE_EXTS | AUX_EXTS):
        raise ConfigError(f"purge --path 受保护层目录不可作为目录删除目标：{rel}")
    return rel


def _resolve_number_targets(
    client: OpenListClient, dest_root: str, query: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str], bool]:
    try:
        files, dirs, errors, root_exists = _scan_dest_tree(client, dest_root)
    except Exception as exc:
        token = str(getattr(client, "token", "") or "")
        return [], [], ["目标扫描失败：" + scrub_secrets(str(exc), secrets=[token])], False
    matched_dirs = [
        d for d in dirs
        if numbers_match(str(_folder_number(str(d["name"])) or ""), query)
    ]
    matched_rels = [str(d["rel"]) for d in matched_dirs]
    targets_by_path: dict[str, dict[str, Any]] = {}
    for f in files:
        parent_rel = str(f.get("parent_rel") or "")
        under_matched = any(str(f["rel_path"]).startswith(r + "/") for r in matched_rels)
        parts = parent_rel.split("/") if parent_rel else []
        loose_protected_parent = len(parts) == 1 or (len(parts) == 2 and parts[0] == "其他")
        loose_match = bool(loose_protected_parent and numbers_match(
            str(_filename_number(str(f["name"])) or ""), query,
        ))
        if under_matched or loose_match:
            targets_by_path[_norm_cloud_path(str(f["path"]))] = _scan_file_entry(f)

    dir_rels_to_remove = {
        str(d["rel"]) for d in dirs
        if _folder_is_deletable(str(d["rel"])) and (
            str(d["rel"]) in matched_rels
            or any(str(d["rel"]).startswith(r + "/") for r in matched_rels)
        )
    }
    dir_by_rel = {str(d["rel"]): d for d in dirs}
    target_dirs = [
        {"rel_path": rel, "path": str(dir_by_rel[rel]["path"])}
        for rel in sorted(dir_rels_to_remove)
    ]
    targets = sorted(targets_by_path.values(), key=lambda t: str(t["rel_path"]))
    return targets, target_dirs, errors, root_exists


def _resolve_path_targets(
    client: OpenListClient, dest_root: str, rel: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    full_path = _norm_cloud_path(f"{dest_root.rstrip('/')}/{rel}")
    parent_path = full_path.rsplit("/", 1)[0] or dest_root
    name = rel.rsplit("/", 1)[-1]
    absent_item = {
        "path": full_path, "rel_path": rel, "name": name,
        "size": 0, "kind": _file_kind(name),
    }
    try:
        items = client.list_all(parent_path, refresh=True)
    except Exception as exc:
        token = str(getattr(client, "token", "") or "")
        return [], [], [], [f"目标父目录读取失败：{scrub_secrets(str(exc), secrets=[token])}"]
    current = None if items is None else next(
        (it for it in items if str(it.get("name")) == name), None,
    )
    if current is None:
        return [], [], [absent_item], []
    if not current.get("is_dir"):
        entry = {
            "path": full_path, "rel_path": rel, "name": name,
            "size": int(current.get("size") or 0), "kind": _file_kind(name),
        }
        return [entry], [], [], []

    if not _folder_is_deletable(rel):
        raise ConfigError(f"purge --path 受保护层目录不可删除：{rel}")
    try:
        sub_files, sub_dirs, scan_errors, root_exists = _scan_dest_tree(client, full_path)
    except Exception as exc:
        token = str(getattr(client, "token", "") or "")
        return [], [], [], ["目标目录扫描失败：" + scrub_secrets(str(exc), secrets=[token])]
    errors = list(scan_errors)
    if not root_exists:
        errors.append(f"目标目录读取失败：{full_path}")
    targets = []
    for f in sub_files:
        child_rel = f"{rel}/{f['rel_path']}" if f.get("rel_path") else rel
        targets.append({
            "path": str(f["path"]), "rel_path": child_rel, "name": str(f["name"]),
            "size": int(f.get("size") or 0), "kind": _file_kind(str(f["name"])),
        })
    targets.sort(key=lambda t: str(t["rel_path"]))
    target_dirs = [{"rel_path": rel, "path": full_path}]
    for d in sub_dirs:
        child_dir_rel = f"{rel}/{d['rel']}"
        if _folder_is_deletable(child_dir_rel):
            target_dirs.append({"rel_path": child_dir_rel, "path": str(d["path"])})
    return targets, target_dirs, [], errors


def _new_run_dir(base_dir: Path) -> Path:
    base_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    for idx in range(10000):
        name = f"{stamp}_purge" if idx == 0 else f"{stamp}_purge_{idx}"
        candidate = base_dir / name
        try:
            candidate.mkdir()
            return candidate
        except FileExistsError:
            continue
    raise RuntimeError("无法创建唯一的 purge 运行目录")


def _finalize_purge(result: dict[str, Any]) -> dict[str, Any]:
    targets = result.get("targets") or []
    result["target_count"] = len(targets)
    result["targets_bytes"] = sum(int(t.get("size") or 0) for t in targets)
    result["target_bytes_GiB"] = round(result["targets_bytes"] / GIB, 3)
    removed = result.get("removed") or []
    result["removed_count"] = len(removed)
    result["removed_bytes"] = sum(int(x.get("size") or 0) for x in removed)
    result["removed_GiB"] = round(result["removed_bytes"] / GIB, 3)
    result["already_absent_count"] = len(result.get("already_absent") or [])
    result["skipped_count"] = len(result.get("skipped") or [])
    result["failed_count"] = len(result.get("failed") or [])
    result["removed_folder_count"] = len(result.get("removed_folders") or [])
    result["history_removed_count"] = len(result.get("history_removed") or [])
    return result


def _sync_history_records(
    hist_path: Path,
    eligible: list[dict[str, Any]],
    result: dict[str, Any],
    secrets: list[str],
) -> None:
    abs_set = {_norm_cloud_path(str(x["path"])) for x in eligible if x.get("path")}
    rel_set = {
        _norm_cloud_path(str(x["rel_path"])) for x in eligible if str(x.get("rel_path") or "")
    }
    if not abs_set and not rel_set:
        result["history_skipped_reason"] = "无已删除或已不存在的目标文件，跳过历史库清理"
        return
    try:
        conn = sqlite3.connect(str(hist_path), timeout=10.0)
        try:
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='organized_videos'"
            ).fetchone() is not None
            to_delete: list[dict[str, Any]] = []
            if has_table:
                cols = {r[1] for r in conn.execute("PRAGMA table_info(organized_videos)").fetchall()}
                if {"identity_key", "target_path"} <= cols:
                    has_folder = {"folder_rel", "target_name"} <= cols
                    sql = (
                        "SELECT identity_key, target_path, folder_rel, target_name FROM organized_videos"
                        if has_folder else
                        "SELECT identity_key, target_path, NULL, NULL FROM organized_videos"
                    )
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
        result["history_removed"] = []
        result["errors"].append(
            "历史库记录删除失败，已回滚：" + scrub_secrets(str(exc), secrets=secrets)
        )


def purge_dest(
    client: OpenListClient,
    cfg: Config,
    *,
    number: str | None = None,
    path: str | None = None,
    apply: bool = False,
    history_db: str | None = None,
) -> dict[str, Any]:
    """定向删除 dest_root 目标：默认预览；apply=True 时备份历史库、复核删除并同步删历史记录。"""
    if (number is None) == (path is None):
        raise ConfigError("purge 的 --number 与 --path 必须且只能指定一个")
    if number is not None and not str(number).strip():
        raise ConfigError("purge --number 不能为空")
    path_rel: str | None = None
    if path is not None:
        path_rel = validate_purge_rel_path(path)

    dest_root = _norm_cloud_path(cfg.dest_root)
    mode = "number" if number is not None else "path"
    secrets = [cfg.token, str(getattr(client, "token", "") or "")]
    hist_path = _history_file(cfg, history_db)
    if mode == "number":
        query = str(number or "").strip()
        targets, target_dirs, errors, _root_exists = _resolve_number_targets(
            client, dest_root, query,
        )
        # dest_root 不存在视为无目标（幂等目标态）；真实 API/列举异常已由 _scan_dest_tree 记入 errors
        already_absent: list[dict[str, Any]] = []
    else:
        assert path_rel is not None
        query = ""
        targets, target_dirs, already_absent, errors = _resolve_path_targets(
            client, dest_root, path_rel,
        )

    result: dict[str, Any] = {
        "generated_at": _now_iso(),
        "mode": mode,
        "apply": bool(apply),
        "dest_root": dest_root,
        "targets": targets,
        "target_dirs": target_dirs,
        "removed": [],
        "already_absent": already_absent,
        "skipped": [],
        "failed": [],
        "removed_folders": [],
        "history_enabled": hist_path is not None,
        "history_backup": "",
        "history_removed": [],
        "history_skipped_reason": "" if hist_path is not None else "历史库未启用或不存在，已跳过",
        "run_dir": "",
        "errors": errors,
    }
    if mode == "number":
        result["number_query"] = query
        result["number_keys"] = sorted(number_match_keys(query))
    else:
        result["path_rel"] = path_rel

    if not apply:
        return _finalize_purge(result)

    try:
        run_dir = _new_run_dir(Path(cfg.default_runs_dir).expanduser())
        result["run_dir"] = str(run_dir)
    except Exception as exc:
        result["errors"].append("创建 purge 运行目录失败：" + scrub_secrets(str(exc), secrets=secrets))
        return _finalize_purge(result)

    if hist_path is None:
        result["history_skipped_reason"] = "历史库未启用或不存在，已跳过"
    else:
        try:
            bp = _unique_db_backup(hist_path, "purge")
            _sqlite_backup_snapshot(hist_path, bp)
            result["history_backup"] = str(bp)
        except Exception as exc:
            result["history_skipped_reason"] = "历史库备份失败，已中止删除"
            result["errors"].append(
                "历史库备份失败，已中止删除未删除任何文件："
                + scrub_secrets(str(exc), secrets=secrets)
            )
            return _finalize_purge(result)

    for target in targets:
        full_path = str(target["path"])
        parent = full_path.rsplit("/", 1)[0] or dest_root
        name = str(target["name"])
        expected_size = int(target.get("size") or 0)
        base = {
            "path": full_path, "rel_path": str(target["rel_path"]),
            "name": name, "kind": str(target.get("kind") or "other"),
        }
        try:
            items = client.list_all(parent, refresh=True)
        except Exception as exc:
            result["failed"].append(dict(
                base, size=expected_size,
                error=scrub_secrets(str(exc), secrets=secrets),
            ))
            continue
        cur_item = None if items is None else next(
            (it for it in items if str(it.get("name")) == name), None,
        )
        if cur_item is None:
            result["already_absent"].append(dict(base, size=expected_size))
            continue
        if cur_item.get("is_dir"):
            result["skipped"].append(dict(base, size=0, reason="type_changed"))
            continue
        cur_size = int(cur_item.get("size") or 0)
        if cur_size != expected_size:
            result["skipped"].append(dict(
                base, size=cur_size, expected_size=expected_size, reason="size_changed",
            ))
            continue
        try:
            ok = _remove_and_verify(client, parent, name)
        except Exception as exc:
            result["failed"].append(dict(
                base, size=cur_size, error=scrub_secrets(str(exc), secrets=secrets),
            ))
            continue
        if ok:
            result["removed"].append(dict(base, size=cur_size))
        else:
            result["failed"].append(dict(base, size=cur_size, error="remove_verify_failed"))

    sorted_dirs = sorted(
        target_dirs,
        key=lambda d: (str(d["rel_path"]).count("/"), str(d["rel_path"])),
        reverse=True,
    )
    for folder in sorted_dirs:
        rel = str(folder["rel_path"])
        full_path = str(folder["path"])
        folder_name = rel.rsplit("/", 1)[-1]
        parent_path = full_path.rsplit("/", 1)[0] or dest_root
        fbase = {"path": full_path, "rel_path": rel, "name": folder_name, "kind": "folder"}
        if not _folder_is_deletable(rel):
            result["skipped"].append(dict(fbase, reason="protected_folder"))
            continue
        try:
            remaining = client.list_all(full_path, refresh=True)
        except Exception as exc:
            result["failed"].append(dict(
                fbase, error=scrub_secrets(str(exc), secrets=secrets),
            ))
            continue
        if remaining is None:
            continue
        if len(remaining) > 0:
            result["skipped"].append(dict(fbase, reason="not_empty"))
            continue
        try:
            ok_dir = _remove_and_verify(client, parent_path, folder_name)
        except Exception as exc:
            result["failed"].append(dict(
                fbase, error=scrub_secrets(str(exc), secrets=secrets),
            ))
            continue
        if ok_dir:
            result["removed_folders"].append({
                "path": full_path, "rel_path": rel, "name": folder_name,
            })
        else:
            result["failed"].append(dict(fbase, error="remove_verify_failed"))

    if hist_path is not None:
        eligible = list(result["removed"]) + list(result["already_absent"])
        _sync_history_records(hist_path, eligible, result, secrets)

    return _finalize_purge(result)
