"""离线自测公共支撑：内存版 OpenList 客户端与计划辅助。"""
from __future__ import annotations

import threading

from ..config import Config
from ..openlist import ApiError
from ..planner import build_plan, classify_rows
from ..scanner import (
    scan_sources,
    scan_target_parents,
)


class _MockClient:
    """内存版 OpenList，用于离线验证执行器全流程；写方法严格限制在根目录内且拒绝排除目录。"""

    def __init__(self, cfg: Config, files: dict[str, int | None], *,
                 mkdir_existing_raises: bool = False, remove_fail_names: list[str] | None = None):
        self.cfg = cfg
        self.lock = threading.Lock()
        self.mkdir_existing_raises = mkdir_existing_raises
        self.remove_fail_names = set(remove_fail_names or [])
        self.nodes: dict[str, int | None] = {"/": None}
        self.mkdir_calls: list[str] = []

        def ensure_dir(path: str):
            parts = [p for p in path.strip("/").split("/") if p]
            cur = ""
            for part in parts:
                cur = f"{cur}/{part}"
                self.nodes.setdefault(cur, None)

        for r in cfg.allowed_roots():
            ensure_dir(r)
        if cfg.temp_root:
            ensure_dir(cfg.temp_root)
        for fpath, value in files.items():
            ensure_dir(fpath.rsplit("/", 1)[0])
            self.nodes[fpath] = value
        self.ops: list[tuple] = []

    def _guard(self, path):
        self.cfg.assert_under_temp(path)

    def _children(self, d):
        prefix = d.rstrip("/") + "/"
        names = {}
        for p in self.nodes:
            if p.startswith(prefix) and p != d:
                rest = p[len(prefix):]
                if "/" not in rest:
                    names[rest] = self.nodes[p]
        return names

    def _agg(self, d):
        prefix = d.rstrip("/") + "/"
        total = 0
        for p, v in self.nodes.items():
            if p.startswith(prefix) and v is not None:
                if p.count("/") >= d.count("/") + 1:
                    total += int(v)
        return total

    def list_all(self, path, refresh=True, per_page=1000):
        self._guard(path)
        with self.lock:
            if path not in self.nodes or self.nodes[path] is not None:
                return None
            out = []
            for name, v in sorted(self._children(path).items()):
                child = f"{path}/{name}"
                if v is None:
                    out.append({"name": name, "is_dir": True, "size": self._agg(child)})
                else:
                    out.append({"name": name, "is_dir": False, "size": v})
            return out

    def mkdir(self, path):
        self._guard(path)
        with self.lock:
            self.mkdir_calls.append(path)
            if self.mkdir_existing_raises and path in self.nodes:
                raise ApiError("500", f"file exists: {path}")
            parts = [p for p in path.strip("/").split("/") if p]
            cur = ""
            for part in parts:
                cur = f"{cur}/{part}"
                if cur not in self.nodes:
                    self.nodes[cur] = None
                    self.ops.append(("mkdir", cur))
            return {}

    def move(self, src_dir, dst_dir, name):
        self._guard(src_dir)
        self._guard(dst_dir)
        with self.lock:
            src = f"{src_dir}/{name}"
            if src not in self.nodes or self.nodes[src] is None:
                raise RuntimeError(f"mock move source missing {src}")
            if dst_dir not in self.nodes or self.nodes[dst_dir] is not None:
                raise RuntimeError(f"mock move dst dir missing {dst_dir}")
            dst = f"{dst_dir}/{name}"
            if dst in self.nodes:
                raise RuntimeError(f"mock move dst exists {dst}")
            self.nodes[dst] = self.nodes.pop(src)
            self.ops.append(("move", src, dst))
            return {}

    def rename(self, path, new_name):
        self._guard(path)
        with self.lock:
            if path not in self.nodes or self.nodes[path] is None:
                raise RuntimeError(f"mock rename source missing {path}")
            parent = path.rsplit("/", 1)[0]
            dst = f"{parent}/{new_name}"
            if dst in self.nodes:
                raise RuntimeError(f"mock rename dst exists {dst}")
            self.nodes[dst] = self.nodes.pop(path)
            self.ops.append(("rename", path, dst))
            return {}

    def remove(self, dir_path, names):
        self._guard(dir_path)
        with self.lock:
            for name in names:
                if name in self.remove_fail_names:
                    raise RuntimeError(f"mock remove fail {name}")
                target = f"{dir_path}/{name}"
                prefix = target + "/"
                keys = [k for k in self.nodes if k == target or k.startswith(prefix)]
                if not keys:
                    raise RuntimeError(f"mock remove missing {target}")
                for k in keys:
                    self.nodes.pop(k, None)
                self.ops.append(("remove", target))
            return {}


def _make_plan_for_test(client, cfg):
    snap = scan_sources(client, cfg)
    pre_rows = classify_rows(snap, cfg.threshold_bytes, cfg.to_public_dict())
    parent_rels = sorted({r["parent_rel"] for r in pre_rows if r.get("parent_rel")})
    target_before = scan_target_parents(client, cfg, parent_rels)
    return build_plan(snap, target_before, cfg.threshold_bytes, {}, cfg.to_public_dict())
