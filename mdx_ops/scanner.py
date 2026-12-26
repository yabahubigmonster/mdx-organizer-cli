"""只读扫描：用户指定的源目录 source_root 与目标分类父目录 dest_root。"""
from __future__ import annotations

from collections import deque

from .config import CATEGORY_DIRS, Config
from .openlist import FatalAbort, OpenListClient


def _is_dir(item: dict) -> bool:
    return bool(item.get("is_dir"))


def _size(item: dict) -> int:
    try:
        return int(item.get("size") or 0)
    except Exception:
        return 0


def scan_sources(client: OpenListClient, cfg: Config) -> dict:
    """递归只读扫描 source_root 中除 dest_root / failed_root 与排除目录外的全部内容。"""
    source_root = cfg.source_root
    top_items = client.list_all(source_root, refresh=True)
    if top_items is None:
        raise FatalAbort(f"源目录不存在：{source_root}")

    files: list[dict] = []
    source_dirs: list[dict] = []  # 所有扫描过的子目录（含顶层），用于写后空目录清理
    errors: list[str] = []
    excluded_seen: list[str] = []

    def is_dest_path(p: str) -> bool:
        # 目标根与源根分离时，目标根不应被扫描；同根时跳过分类目录。
        return cfg.dest_root != source_root and (p == cfg.dest_root or p.startswith(cfg.dest_root + "/"))

    def is_failed_path(p: str) -> bool:
        # 配置了识别失败收容目录时，它永远不参与待整理扫描；未配置时无收容目录可跳过。
        fr = cfg.failed_root
        return bool(fr) and (p == fr or p.startswith(fr + "/"))

    queue: deque[tuple[str, int]] = deque()
    for item in top_items:
        name = item["name"]
        path = f"{source_root}/{name}"
        if path == cfg.dest_root or is_dest_path(path) or is_failed_path(path):
            continue
        if cfg.dest_root == source_root and name in CATEGORY_DIRS:
            continue
        if cfg.is_excluded(path):
            excluded_seen.append(name)
            continue
        if _is_dir(item):
            source_dirs.append({"path": path, "depth": 1, "name": name})
            queue.append((path, 1))
        else:
            files.append({
                "path": path, "parent": source_root, "name": name, "size": _size(item),
                "modified": item.get("modified"), "id": item.get("id"), "rel_path": name,
            })

    while queue:
        dir_path, depth = queue.popleft()
        items = client.list_all(dir_path, refresh=True)
        if items is None:
            errors.append(f"目录读取失败：{dir_path}")
            continue
        for item in items:
            name = item["name"]
            path = f"{dir_path}/{name}"
            if is_dest_path(path) or is_failed_path(path):
                continue
            if cfg.is_excluded(path):
                continue
            if _is_dir(item):
                source_dirs.append({"path": path, "depth": depth + 1, "name": name})
                queue.append((path, depth + 1))
            else:
                rel = path[len(source_root) + 1:]
                files.append({
                    "path": path, "parent": dir_path, "name": name, "size": _size(item),
                    "modified": item.get("modified"), "id": item.get("id"), "rel_path": rel,
                })

    total_bytes = sum(int(f["size"]) for f in files)
    return {
        "generated_at": _now_iso(),
        "temp_root": cfg.temp_root,
        "source_root": source_root,
        "dest_root": cfg.dest_root,
        "ltx_root": cfg.ltx_root,
        "exclude_names": list(cfg.exclude_names),
        "excluded_seen": excluded_seen,
        "source_dirs": source_dirs,
        "files": files,
        "file_count": len(files),
        "total_bytes": total_bytes,
        "errors": errors,
    }


def scan_ltx_root(client: OpenListClient, cfg: Config) -> dict:
    items = client.list_all(cfg.ltx_root, refresh=True)
    if items is None:
        return {
            "folders": {},
            "root_files": [],
            "folder_count": 0,
            "total_bytes": 0,
            "exists": False,
        }
    folders: dict[str, dict] = {}
    root_files: list[dict] = []
    for item in items:
        name = item["name"]
        if _is_dir(item):
            folders[name] = {
                "name": name, "size": _size(item), "modified": item.get("modified"),
            }
        else:
            root_files.append({
                "name": name, "size": _size(item), "modified": item.get("modified"),
            })
    total_bytes = sum(int(x["size"]) for x in folders.values()) + sum(int(x["size"]) for x in root_files)
    return {
        "folders": folders,
        "root_files": root_files,
        "folder_count": len(folders),
        "total_bytes": total_bytes,
        "exists": True,
    }


def scan_target_parents(client: OpenListClient, cfg: Config, parent_rels: list[str]) -> dict:
    """只读读取候选目标父目录（如 LTX、FC2、国产、破解、其他/ABC）的现状。

    返回 `{"parents": {rel: {"exists": bool, "items": {name: {is_dir, size, modified}}}}}`。
    """
    parents: dict[str, dict] = {}
    for rel in sorted({str(x).strip("/") for x in parent_rels if str(x).strip()}):
        path = f"{cfg.dest_root}/{rel}"
        items = client.list_all(path, refresh=True)
        if items is None:
            parents[rel] = {"exists": False, "items": {}}
            continue
        mapping = {}
        for item in items:
            name = item["name"]
            mapping[name] = {
                "is_dir": _is_dir(item),
                "size": _size(item),
                "modified": item.get("modified"),
            }
        parents[rel] = {"exists": True, "items": mapping}
    return {"temp_root": cfg.temp_root, "dest_root": cfg.dest_root,
            "category_dirs": list(CATEGORY_DIRS), "parents": parents}


def fetch_folder_files(client: OpenListClient, cfg: Config, folder_rel: str):
    """返回某个目标子目录（相对根目录，如 LTX/ABC-123-LTX）的文件映射；不存在返回 None。"""
    items = client.list_all(f"{cfg.dest_root}/{str(folder_rel).strip('/')}", refresh=True)
    if items is None:
        return None
    out = {}
    for item in items:
        out[item["name"]] = {
            "size": _size(item),
            "is_dir": _is_dir(item),
            "modified": item.get("modified"),
        }
    return out


def _now_iso() -> str:
    from datetime import datetime
    return datetime.now().astimezone().isoformat(timespec="seconds")