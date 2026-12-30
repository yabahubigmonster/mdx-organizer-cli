"""计划执行器：重复/阈值入回收站、外挂字幕同归档、附属文件舍弃、旧档替换、写后回读、断点续跑与最终复核。"""
from __future__ import annotations

import concurrent.futures
import hashlib
import json
import os
import threading
import time
from datetime import datetime
from pathlib import Path

from . import __version__
from .config import NAMING_MODEL, PLAN_VERSION, Config, execution_config_mismatches
from .failed_marker import failed_marked_name
from .naming import SUBTITLE_EXTS, VIDEO_EXTS, split_ext, split_subtitle_ext
from .openlist import ApiError, FatalAbort, OpenListClient
from .planner import FAILED_REASON_LABELS, folder_rule_for_dir
from .privacy import resolve_privacy, safe_error, scrub_secrets
from .scanner import fetch_folder_files

EXISTING_GUARD_REASONS = {"existing_same_size", "existing_larger_keep_existing"}


def now_iso():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def seen_replacement_paths(items) -> set[str]:
    return {str(it.get("path")) for it in (items or []) if it.get("path")}


def validate_plan_compatibility(plan: dict, cfg: Config):
    """校验计划 schema 与执行相关配置，防止旧计划/不同配置被执行。"""
    plan_ver = plan.get("plan_version")
    if plan_ver != PLAN_VERSION:
        raise FatalAbort(
            f"计划版本不兼容：plan_version={plan_ver!r}（当前仅支持 {PLAN_VERSION}）；请重新生成计划"
        )
    naming_model = plan.get("naming_model")
    if naming_model != NAMING_MODEL:
        raise FatalAbort(
            f"计划命名模型不兼容：naming_model={naming_model!r}（当前仅支持 {NAMING_MODEL}）；请重新生成计划"
        )
    mismatched = execution_config_mismatches(plan.get("config") or {}, cfg)
    if mismatched:
        hint = ""
        if "threshold_bytes" in mismatched:
            hint = "（若计划使用了单次 --below-gib 阈值，请在 apply 时传入相同的 --below-gib，或重新 plan）"
        raise FatalAbort(
            "计划生成时的执行配置与当前配置不一致（字段："
            + "、".join(mismatched)
            + "）；请使用与生成计划相同的配置/profile，或重新生成计划" + hint
        )


class PlanExecutor:
    def __init__(self, client: OpenListClient, cfg: Config, plan_path: Path, workers: int | None = None,
                 history_db=None, privacy: bool | None = None):
        self.client = client
        self.cfg = cfg
        self.history_db = history_db
        self.plan_path = plan_path.resolve()
        self.run_dir = self.plan_path.parent
        self.plan_bytes = self.plan_path.read_bytes()
        self.plan = json.loads(self.plan_bytes.decode("utf-8"))
        self.privacy = (resolve_privacy(cfg=cfg, run_privacy=self.plan.get("privacy"))
                        if privacy is None else bool(privacy))
        self.fingerprint = hashlib.sha256(self.plan_bytes).hexdigest()[:16]
        self.workers = max(1, min(4, int(workers or cfg.workers)))
        self.progress_path = self.run_dir / "progress.json"
        self.actions_path = self.run_dir / "actions.jsonl"
        self.summary_path = self.run_dir / "exec_summary.json"

        validate_plan_compatibility(self.plan, cfg)

        self.rows = self.plan["rows"]
        self.trash_rows = [r for r in self.rows if r.get("action") == "trash"]
        self.archive_rows = [r for r in self.rows if r.get("action") == "archive"]
        self.replacement_items: list[dict] = list(self.plan.get("replacement_items") or [])
        if not self.replacement_items:
            for r in self.archive_rows:
                rt = r.get("replace_target")
                if rt:
                    self.replacement_items.append(rt)
        self.replacement_by_archive_path = {
            r["path"]: r["replace_target"]["path"]
            for r in self.archive_rows if r.get("replace_target") and r["replace_target"].get("path")
        }
        self.failed_rows = [r for r in self.rows if r.get("action") == "failed"]
        self.hold_rows = [r for r in self.rows if r.get("action") == "hold"]
        self.skip_rows = [r for r in self.rows if r.get("action") == "skip"]
        self.archive_by_folder: dict[str, list[dict]] = {}
        for r in self.archive_rows:
            self.archive_by_folder.setdefault(r["folder_rel"], []).append(r)
        self.trash_subtitle_items: list[dict] = []
        for r in self.trash_rows:
            for src in r.get("subtitle_sources") or []:
                self.trash_subtitle_items.append({
                    "path": src["path"], "parent": src.get("parent") or r["parent"],
                    "name": src["name"], "size": int(src.get("size") or 0),
                    "number": r.get("number"),
                })
        self.folder_locks = {f: threading.Lock() for f in self.archive_by_folder}
        self.dir_guard = threading.Lock()
        self.dir_locks: dict[str, threading.Lock] = {}
        self.lock = threading.Lock()
        self.abort_event = threading.Event()
        self.actions_fh = open(self.actions_path, "a", encoding="utf-8")
        self.progress = self._load_progress()
        if self.progress.get("plan_fingerprint") not in (None, self.fingerprint):
            raise FatalAbort("该运行目录下的进度文件属于另一份计划，请使用新的运行目录")
        if not self.progress.get("plan_fingerprint"):
            self.progress["plan_fingerprint"] = self.fingerprint
            self.progress["started_at"] = now_iso()
        self.trash_done: set[str] = set(self.progress.get("trash_done") or [])
        self.trash_extra_done: set[str] = set(self.progress.get("trash_extra_done") or [])
        self.subtitle_done: set[str] = set(self.progress.get("subtitle_done") or [])
        self.replace_done: set[str] = set(self.progress.get("replace_done") or [])
        self.replace_failures: dict[str, str] = dict(self.progress.get("replace_failed") or {})
        self.move_done: set[str] = set(self.progress.get("move_done") or [])
        self.failed_done: set[str] = set(self.progress.get("failed_done") or [])
        self.failed_targets: dict[str, str] = dict(self.progress.get("failed_targets") or {})
        # 识别失败视频在源目录内改名后的临时映射（迁入失败后可按改名继续续跑）
        self.failed_source_renames: dict[str, str] = dict(self.progress.get("failed_source_renames") or {})
        self.subtitle_donations: list[dict] = list(self.plan.get("subtitle_donations") or [])
        self.move_retries = int(self.progress.get("move_retries") or 0)
        self.precreated_dirs_count = 0
        self.failures: dict[str, str] = dict(self.progress.get("move_failed") or {})
        self.failures.update(self.progress.get("trash_failed") or {})
        self.failures.update(self.progress.get("trash_extra_failed") or {})
        self.failures.update(self.progress.get("replace_failed") or {})
        self.failures.update(self.progress.get("failed_failed") or {})
        self.history_failures: dict[str, str] = dict(self.progress.get("history_failed") or {})
        self.source_cache: dict[str, set[str]] = {}
        self.actual_files: dict[str, int] = {}

        # 目标父目录现状（来自计划阶段只读快照）
        self.target_parents: dict = (self.plan.get("target_before") or {}).get("parents") or {}
        self.existing_folder_rels: set[str] = set()
        self.present_folder_rels: set[str] = set()
        self.known_dirs: set[str] = {cfg.dest_root}
        for parent_rel, pinfo in self.target_parents.items():
            if pinfo.get("exists"):
                parts = parent_rel.strip("/").split("/")
                cur = cfg.dest_root
                for part in parts:
                    cur = f"{cur}/{part}"
                    self.known_dirs.add(cur)
            for name, item in (pinfo.get("items") or {}).items():
                if item.get("is_dir"):
                    fr = f"{parent_rel}/{name}"
                    self.existing_folder_rels.add(fr)
                    self.present_folder_rels.add(fr)
                    self.known_dirs.add(f"{cfg.dest_root}/{fr}")

    def _load_progress(self):
        if self.progress_path.exists():
            try:
                return json.loads(self.progress_path.read_text(encoding="utf-8"))
            except Exception as exc:
                raise FatalAbort(f"读取进度文件失败：{exc}") from exc
        return {
            "plan_fingerprint": self.fingerprint,
            "started_at": now_iso(),
            "trash_done": [],
            "trash_extra_done": [],
            "trash_failed": {},
            "trash_extra_failed": {},
            "move_done": [],
            "move_failed": {},
            "failed_done": [],
            "failed_failed": {},
        }

    def _save_progress(self):
        with self.lock:
            self.progress["updated_at"] = now_iso()
            self.progress["privacy"] = self.privacy
            self.progress["trash_done"] = sorted(self.trash_done)
            self.progress["trash_extra_done"] = sorted(self.trash_extra_done)
            self.progress["subtitle_done"] = sorted(self.subtitle_done)
            self.progress["replace_done"] = sorted(self.replace_done)
            self.progress["replace_failed"] = dict(self.replace_failures)
            self.progress["move_done"] = sorted(self.move_done)
            self.progress["failed_done"] = sorted(self.failed_done)
            self.progress["failed_targets"] = dict(self.failed_targets)
            self.progress["failed_source_renames"] = dict(self.failed_source_renames)
            self.progress["move_retries"] = self.move_retries
            self.progress["trash_failed"] = {
                k: v for k, v in self.failures.items() if k in {r["path"] for r in self.trash_rows}
            }
            trash_extra_paths = {it["path"] for it in self.trash_subtitle_items}
            self.progress["trash_extra_failed"] = {
                k: v for k, v in self.failures.items() if k in trash_extra_paths
            }
            self.progress["move_failed"] = {
                k: v for k, v in self.failures.items() if k in {r["path"] for r in self.archive_rows}
            }
            self.progress["failed_failed"] = {
                k: v for k, v in self.failures.items() if k in {r["path"] for r in self.failed_rows}
            }
            self.progress["history_failed"] = dict(self.history_failures)
            self.progress["counts"] = {
                "trash_done": len(self.trash_done),
                "trash_total": len(self.trash_rows),
                "trash_extra_done": len(self.trash_extra_done),
                "trash_extra_total": len(self.trash_subtitle_items),
                "replace_done": len(self.replace_done),
                "replace_total": len(self.replacement_items),
                "move_done": len(self.move_done),
                "move_total": len(self.archive_rows),
                "failed_done": len(self.failed_done),
                "failed_total": len(self.failed_rows),
                "archive_folders_total": len(self.archive_by_folder),
                "move_retries": self.move_retries,
            }
            tmp = self.progress_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(self.progress, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.progress_path)

    def _action(self, kind, status, path, extra=None):
        rec = {"ts": now_iso(), "kind": kind, "status": status, "path": path}
        if extra:
            rec.update(extra)
        with self.lock:
            self.actions_fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            self.actions_fh.flush()

    def _file_map(self, items):
        return {x["name"]: int(x.get("size") or 0) for x in (items or []) if not x.get("is_dir")}

    # ---------------- 预检 ----------------
    def preflight(self):
        # 三个用户根目录必须事先由使用者创建；工具不自动创建根目录，只自动创建 dest_root 下的归档子目录
        for label, root in (("待整理目录 source_root", self.cfg.source_root),
                            ("已整理目录 dest_root", self.cfg.dest_root)):
            if self.client.list_all(root, refresh=True) is None:
                raise FatalAbort(f"{label} 不存在：{root}；请先在云盘创建该目录，工具不会自动创建根目录")
        if self.cfg.failed_root:
            if self.client.list_all(self.cfg.failed_root, refresh=True) is None:
                raise FatalAbort(
                    f"识别失败目录 failed_root 不存在：{self.cfg.failed_root}；"
                    "请先在云盘创建该目录，或在配置中留空 failed_root 让失败文件原地加前缀保留"
                )
        # 缓存顶层已有目录，减少后续逐级 mkdir 的重复请求
        top_items = self.client.list_all(self.cfg.dest_root, refresh=True) or []
        for it in top_items:
            if it.get("is_dir"):
                self.known_dirs.add(f"{self.cfg.dest_root}/{it['name']}")

        # 1) 既有重复守卫（同大小/既有更大）：既有文件必须仍存在且大小一致
        guard_folders = sorted({
            r["folder_rel"] for r in self.trash_rows
            if r.get("reason") in EXISTING_GUARD_REASONS and r.get("folder_rel")
        })
        guard_file_cache = {}
        for folder_rel in guard_folders:
            fm = fetch_folder_files(self.client, self.cfg, folder_rel)
            if fm is None:
                raise FatalAbort(f"既有重复守卫目录不存在：{folder_rel}")
            guard_file_cache[folder_rel] = fm
        for r in self.trash_rows:
            if r.get("reason") not in EXISTING_GUARD_REASONS:
                continue
            fm = guard_file_cache.get(r.get("folder_rel")) or {}
            ex = fm.get(r["target_name"])
            expected_size = int(r.get("existing_target_size") or 0)
            if not ex or ex.get("is_dir") or int(ex.get("size") or 0) != expected_size:
                raise FatalAbort(f"既有重复文件状态变化，拒绝执行：{r.get('folder_rel')}/{r['target_name']}")

        # 2) 只读核对全部源文件
        parent_dirs = {self.cfg.source_root}
        for r in self.rows:
            parent_dirs.add(r["parent"])
        for d in sorted(parent_dirs):
            items = self.client.list_all(d, refresh=True)
            if items is None:
                self.source_cache[d] = set()
                continue
            self.source_cache[d] = set()
            for x in items:
                if x.get("is_dir"):
                    continue
                p = f"{d}/{x['name']}"
                self.actual_files[p] = int(x.get("size") or 0)
                self.source_cache[d].add(x["name"])
        mismatches = []
        missing_trash = []
        missing_archive = []
        for r in self.rows:
            if r.get("action") not in ("trash", "archive"):
                continue
            p = r["path"]
            if p not in self.actual_files:
                if r["action"] == "trash":
                    if p in self.trash_done:
                        continue
                    missing_trash.append(r)
                else:
                    if p in self.move_done:
                        continue
                    missing_archive.append(r)
                continue
            actual_size = self.actual_files[p]
            if actual_size != int(r["size"]):
                mismatches.append((p, r["size"], actual_size))
        for r in self.archive_rows:
            for m in r.get("subtitle_moves") or []:
                sp = m["path"]
                if sp in self.actual_files and self.actual_files[sp] != int(m["size"]):
                    mismatches.append((sp, m["size"], self.actual_files[sp]))
        for don in self.subtitle_donations:
            sp = don["path"]
            if sp in self.actual_files and self.actual_files[sp] != int(don["size"]):
                mismatches.append((sp, don["size"], self.actual_files[sp]))
        if mismatches:
            raise FatalAbort(f"源文件大小与计划不一致 {len(mismatches)} 条：{mismatches[:3]}")
        for r in missing_trash:
            self.trash_done.add(r["path"])
            self._action("remove_to_recycle", "ok_already_absent", r["path"], {"reason": r.get("reason")})
        if missing_trash:
            self._save_progress()
        if missing_archive:
            self._log(f"预检发现 {len(missing_archive)} 条归档源文件缺失，将在执行时对账目标目录")
        self._log(
            f"预检通过：待归档={len(self.archive_rows)}（{len(self.archive_by_folder)} 个目录），"
            f"待入回收站={len(self.trash_rows)}，待迁入识别失败={len(self.failed_rows)}，"
            f"人工复核={len(self.hold_rows)}，跳过={len(self.skip_rows)}"
        )

    # ---------------- 回收站阶段 ----------------
    def do_trash(self):
        pending = [r for r in self.trash_rows if r["path"] not in self.trash_done]
        if not pending:
            self._log("回收站阶段：无待处理")
            return
        self._log(f"回收站阶段：开始 {len(pending)} 条")
        for idx, r in enumerate(pending, 1):
            if self.abort_event.is_set():
                raise FatalAbort("任务已中止")
            p = r["path"]
            parent, name, size = r["parent"], r["name"], int(r["size"])
            try:
                fm = self._file_map(self.client.list_all(parent, refresh=True))
                if name not in fm:
                    raise RuntimeError(f"移除前回读未找到 {p}")
                if fm[name] != size:
                    raise RuntimeError(f"移除前大小不一致 {p}: expected={size} actual={fm[name]}")
                if not self._remove_and_verify(parent, name):
                    raise RuntimeError(f"移除后回读仍存在 {p}")
                with self.lock:
                    self.trash_done.add(p)
                    self.failures.pop(p, None)
                    self.source_cache.get(parent, set()).discard(name)
                self._action("remove_to_recycle", "ok", p, {
                    "reason": r.get("reason"), "size": size, "number": r.get("number"),
                })
                self._save_progress()
                if idx % 10 == 0 or idx == len(pending):
                    self._log(f"回收站进度 {idx}/{len(pending)}")
            except Exception as exc:
                err_text = self._err_text(exc)
                with self.lock:
                    self.failures[p] = err_text
                self._action("remove_to_recycle", "fail", p, {"error": err_text})
                self._save_progress()
                if isinstance(exc, FatalAbort):
                    self.abort_event.set()
                    raise
                self._log_fail("回收站失败", p, exc)
        self._do_trash_extra_subtitles()

    def _do_trash_extra_subtitles(self):
        """被淘汰视频的外挂字幕随视频一起移入回收站。"""
        pending = [it for it in self.trash_subtitle_items if it["path"] not in self.trash_extra_done]
        if not pending:
            return
        for it in pending:
            p, parent, name, size = it["path"], it["parent"], it["name"], int(it["size"])
            try:
                fm = self._file_map(self.client.list_all(parent, refresh=True))
                if name not in fm:
                    with self.lock:
                        self.trash_extra_done.add(p)
                        self.failures.pop(p, None)
                    self._action("remove_subtitle_to_recycle", "ok_already_absent", p,
                                 {"number": it.get("number"), "size": size})
                    self._save_progress()
                    continue
                if fm[name] != size:
                    raise RuntimeError(f"字幕移除前大小不一致 {p}: expected={size} actual={fm[name]}")
                if not self._remove_and_verify(parent, name):
                    raise RuntimeError(f"字幕移除后回读仍存在 {p}")
                with self.lock:
                    self.trash_extra_done.add(p)
                    self.failures.pop(p, None)
                    self.source_cache.get(parent, set()).discard(name)
                self._action("remove_subtitle_to_recycle", "ok", p, {
                    "number": it.get("number"), "size": size, "reason": "owner_video_trashed",
                })
                self._save_progress()
            except Exception as exc:
                err_text = self._err_text(exc)
                with self.lock:
                    self.failures[p] = err_text
                self._action("remove_subtitle_to_recycle", "fail", p, {"error": err_text})
                self._save_progress()
                self._log_fail("随片字幕回收失败", p, exc)

    # ---------------- 新优档替换旧归档（旧档视频入回收站） ----------------
    def do_replacements(self):
        """把被新优版本替换的旧归档视频移入回收站；失败时阻止对应新档归档，避免同号两份并存。"""
        seen = set()
        pending = []
        for rt in self.replacement_items:
            p = rt.get("path")
            if not p or p in seen:
                continue
            seen.add(p)
            if p not in self.replace_done:
                pending.append(rt)
        if not pending:
            self._log("旧档替换阶段：无待处理")
            return
        self._log(f"旧档替换阶段：开始 {len(pending)} 条旧归档视频 -> 123 回收站")
        for idx, rt in enumerate(pending, 1):
            if self.abort_event.is_set():
                raise FatalAbort("任务已中止")
            old_path = rt["path"]
            folder_rel = str(rt.get("folder_rel") or "").strip("/")
            name = rt.get("name") or old_path.rsplit("/", 1)[-1]
            size = int(rt.get("size") or 0)
            parent = f"{self.cfg.dest_root}/{folder_rel}" if folder_rel else old_path.rsplit("/", 1)[0]
            try:
                fm = self._file_map(self.client.list_all(parent, refresh=True))
                video_present = name in fm
                if video_present:
                    if fm[name] != size:
                        raise RuntimeError(f"旧档替换前大小不一致 {old_path}: expected={size} actual={fm[name]}")
                    if not self._remove_and_verify(parent, name):
                        raise RuntimeError(f"旧档移入回收站后回读仍存在 {old_path}")
                for sub in rt.get("subtitles") or []:
                    if sub.get("reuse"):
                        continue  # 旧字幕留给新档接续，不随旧视频回收
                    sub_parent = f"{self.cfg.dest_root}/{sub.get('folder_rel') or folder_rel}".replace("//", "/")
                    sub_name = sub.get("name") or ""
                    sub_path = sub.get("path") or f"{sub_parent}/{sub_name}"
                    if not sub_name:
                        continue
                    sfm = self._file_map(self.client.list_all(sub_parent, refresh=True))
                    if sub_name not in sfm:
                        self._action("replace_subtitle_to_recycle", "ok_already_absent", sub_path, {
                            "number": rt.get("number"), "size": int(sub.get("size") or 0),
                            "reason": rt.get("reason"), "owner": old_path,
                        })
                        continue
                    if sfm[sub_name] != int(sub.get("size") or 0):
                        raise RuntimeError(
                            f"旧档字幕替换前大小不一致 {sub_path}: expected={sub.get('size')} actual={sfm[sub_name]}"
                        )
                    if not self._remove_and_verify(sub_parent, sub_name):
                        raise RuntimeError(f"旧档字幕移入回收站后回读仍存在 {sub_path}")
                    self._action("replace_subtitle_to_recycle", "ok", sub_path, {
                        "number": rt.get("number"), "size": int(sub.get("size") or 0),
                        "reason": rt.get("reason"), "owner": old_path,
                    })
                with self.lock:
                    self.replace_done.add(old_path)
                    self.replace_failures.pop(old_path, None)
                    self.failures.pop(old_path, None)
                self._action("replace_to_recycle", "ok" if video_present else "ok_already_absent", old_path, {
                    "number": rt.get("number"), "size": size,
                    "reason": rt.get("reason"), "new_target": rt.get("new_target_name"),
                })
                self._save_progress()
                if idx % 10 == 0 or idx == len(pending):
                    self._log(f"旧档替换进度 {idx}/{len(pending)}")
            except Exception as exc:
                err_text = self._err_text(exc)
                with self.lock:
                    self.replace_failures[old_path] = err_text
                    self.failures[old_path] = err_text
                self._action("replace_to_recycle", "fail", old_path, {
                    "error": err_text, "number": rt.get("number"), "size": size,
                })
                self._save_progress()
                self._log_fail("旧档替换失败", old_path, exc)

    # ---------------- 候选字幕补给既有归档 ----------------
    def do_subtitle_donations(self):
        """较差候选被淘汰时，把其可用外挂字幕补给既有非 -C 且无字幕的归档视频。"""
        pending = [d for d in self.subtitle_donations if d["path"] not in self.subtitle_done]
        if not pending:
            self._log("字幕补给阶段：无待处理")
            return
        self._log(f"字幕补给阶段：开始 {len(pending)} 条 -> 既有归档")
        for idx, d in enumerate(pending, 1):
            if self.abort_event.is_set():
                raise FatalAbort("任务已中止")
            src_path = d["path"]
            src_name = d["name"]
            size = int(d.get("size") or 0)
            src_parent = d.get("parent") or src_path.rsplit("/", 1)[0]
            dest_folder_rel = str(d.get("dest_folder_rel") or "").strip("/")
            dest_dir = f"{self.cfg.dest_root}/{dest_folder_rel}"
            target = d["target_name"]
            try:
                already = src_path in self.subtitle_done
                dfm = self._file_map(self.client.list_all(dest_dir, refresh=True))
                sfm = self._file_map(self.client.list_all(src_parent, refresh=True))
                if target in dfm:
                    if dfm[target] != size:
                        raise RuntimeError(f"既有归档已有同名字幕且大小不符：{dest_dir}/{target}")
                    if src_name in sfm:
                        raise RuntimeError(f"字幕源与既有归档目标同时存在，拒绝覆盖：{src_parent}/{src_name}")
                    reconciled = True
                else:
                    if src_name not in sfm:
                        raise RuntimeError(f"字幕源缺失且既有归档目标未找到：{src_path} -> {dest_dir}/{target}")
                    if sfm[src_name] != size:
                        raise RuntimeError(f"字幕源大小不一致 {src_path}: expected={size} actual={sfm[src_name]}")
                    self._move_with_retry(src_parent, dest_dir, src_name, target, size)
                    if src_name != target:
                        self.client.rename(f"{dest_dir}/{src_name}", target)
                    dfm2 = self._file_map(self.client.list_all(dest_dir, refresh=True))
                    sfm2 = self._file_map(self.client.list_all(src_parent, refresh=True))
                    if dfm2.get(target) != size or src_name in sfm2:
                        raise RuntimeError(
                            f"字幕补给移动/改名后回读失败 {dest_dir}/{target}: "
                            f"dest={dfm2.get(target)} src_left={src_name in sfm2}"
                        )
                    reconciled = False
                with self.lock:
                    self.source_cache.get(src_parent, set()).discard(src_name)
                    self.subtitle_done.add(src_path)
                    self.failures.pop(src_path, None)
                if not already:
                    self._action("donate_subtitle", "ok_reconciled" if reconciled else "ok", src_path, {
                        "target": f"{dest_folder_rel}/{target}", "size": size,
                        "receiver": d.get("receiver_path"), "origin": d.get("origin"),
                    })
                self._save_progress()
                if idx % 10 == 0 or idx == len(pending):
                    self._log(f"字幕补给进度 {idx}/{len(pending)}")
            except Exception as exc:
                err_text = self._err_text(exc)
                with self.lock:
                    self.failures[src_path] = err_text
                self._action("donate_subtitle", "fail", src_path, {"error": err_text})
                self._save_progress()
                self._log_fail("字幕补给失败", src_path, exc)

    # ---------------- 识别失败目录迁入 ----------------
    def _ensure_failed_root(self):
        """校验识别失败目录已存在；根目录由使用者预先创建，工具不自动创建。"""
        root = self.cfg.failed_root
        if not root:
            raise RuntimeError("未配置识别失败目录 failed_root")
        if self.client.list_all(root, refresh=True) is None:
            raise FatalAbort(
                f"识别失败目录 failed_root 不存在：{root}；请先在云盘创建该目录，"
                "或在配置中留空 failed_root 让失败文件原地加前缀保留"
            )

    @staticmethod
    def _unique_failed_name(name: str, used: set[str]) -> str:
        """识别失败目录内同名冲突时自动追加 (2)/(3)...，绝不覆盖既有文件。"""
        if name.casefold() not in used:
            return name
        stem, ext = split_ext(name)
        if not stem:
            stem, ext = os.path.splitext(name)
        for i in range(2, 1000):
            cand = f"{stem} ({i}){ext}"
            if cand.casefold() not in used:
                return cand
        raise RuntimeError(f"识别失败目录同名过多无法分配新名：{name}")

    def _move_failed_subtitles(self, row: dict, parent: str, failed_video_name: str):
        """识别失败迁入时，外挂字幕随视频进识别失败目录，同步为实际迁入视频名 + 原标签余段。"""
        sources = row.get("subtitle_sources") or []
        if not sources:
            return
        video_stem = os.path.splitext(failed_video_name)[0]
        for src in sources:
            src_path = src["path"]
            src_name = src["name"]
            size = int(src.get("size") or 0)
            _, sub_ext = split_subtitle_ext(src_name)
            if not sub_ext:
                continue
            target = f"{video_stem}{src.get('remainder') or ''}{sub_ext}"
            already = src_path in self.subtitle_done
            dfm = self._file_map(self.client.list_all(self.cfg.failed_root, refresh=True))
            sfm = self._file_map(self.client.list_all(parent, refresh=True))
            if target in dfm:
                if dfm[target] != size:
                    raise RuntimeError(f"识别失败目录已有同名字幕且大小不符：{self.cfg.failed_root}/{target}")
                if src_name in sfm:
                    raise RuntimeError(f"字幕源与识别失败目录目标同时存在，拒绝覆盖：{parent}/{src_name}")
                reconciled = True
            elif src_name in dfm and src_name not in sfm:
                # 续跑对账：上次已把字幕移动到识别失败目录，但改名为带标记名未完成。
                if dfm[src_name] != size:
                    raise RuntimeError(f"识别失败目录暂存字幕大小不符：{self.cfg.failed_root}/{src_name}")
                if src_name != target:
                    self.client.rename(f"{self.cfg.failed_root}/{src_name}", target)
                dfm2 = self._file_map(self.client.list_all(self.cfg.failed_root, refresh=True))
                if dfm2.get(target) != size or src_name in dfm2:
                    raise RuntimeError(
                        f"识别失败字幕改名后回读失败 {self.cfg.failed_root}/{target}: "
                        f"dest={dfm2.get(target)} old_left={src_name in dfm2}"
                    )
                reconciled = True
            else:
                if src_name not in sfm:
                    raise RuntimeError(f"字幕源缺失且识别失败目录目标未找到：{src_path} -> {self.cfg.failed_root}/{target}")
                if sfm[src_name] != size:
                    raise RuntimeError(f"字幕源大小不一致 {src_path}: expected={size} actual={sfm[src_name]}")
                self._move_with_retry(parent, self.cfg.failed_root, src_name, target, size)
                if src_name != target:
                    self.client.rename(f"{self.cfg.failed_root}/{src_name}", target)
                dfm2 = self._file_map(self.client.list_all(self.cfg.failed_root, refresh=True))
                sfm2 = self._file_map(self.client.list_all(parent, refresh=True))
                if dfm2.get(target) != size or src_name in sfm2:
                    raise RuntimeError(
                        f"识别失败字幕移动/改名后回读失败 {self.cfg.failed_root}/{target}: "
                        f"dest={dfm2.get(target)} src_left={src_name in sfm2}"
                    )
                reconciled = False
            with self.lock:
                self.source_cache.get(parent, set()).discard(src_name)
                self.subtitle_done.add(src_path)
                self.failures.pop(src_path, None)
            if not already:
                self._action("move_failed_subtitle", "ok_reconciled" if reconciled else "ok", src_path, {
                    "target": f"{self.cfg.failed_root}/{target}", "size": size,
                })
            self._save_progress()

    def _rename_failed_subtitles_in_place(self, row: dict, parent: str, failed_video_name: str):
        """未配置 failed_root 时，外挂字幕随视频在源目录内同步改名加失败前缀。"""
        sources = row.get("subtitle_sources") or []
        if not sources:
            return
        video_stem = os.path.splitext(failed_video_name)[0]
        for src in sources:
            src_path = src["path"]
            src_name = src["name"]
            size = int(src.get("size") or 0)
            _, sub_ext = split_subtitle_ext(src_name)
            if not sub_ext:
                continue
            target = f"{video_stem}{src.get('remainder') or ''}{sub_ext}"
            already = src_path in self.subtitle_done
            fm = self._file_map(self.client.list_all(parent, refresh=True))
            if target == src_name:
                if fm.get(target) != size:
                    raise RuntimeError(f"识别失败字幕原地标记回读失败：{parent}/{target}")
                reconciled = True
            elif target in fm:
                if fm[target] != size:
                    raise RuntimeError(f"源目录已有同名字幕且大小不符：{parent}/{target}")
                if src_name in fm:
                    raise RuntimeError(f"字幕源与标记目标同时存在，拒绝覆盖：{parent}/{src_name}")
                reconciled = True
            else:
                if src_name not in fm:
                    raise RuntimeError(f"字幕源缺失且标记目标未找到：{src_path} -> {parent}/{target}")
                if fm[src_name] != size:
                    raise RuntimeError(f"字幕源大小不一致 {src_path}: expected={size} actual={fm[src_name]}")
                self.client.rename(f"{parent}/{src_name}", target)
                fm2 = self._file_map(self.client.list_all(parent, refresh=True))
                if fm2.get(target) != size or src_name in fm2:
                    raise RuntimeError(
                        f"字幕原地改名后回读失败 {parent}/{target}: "
                        f"dest={fm2.get(target)} old_left={src_name in fm2}"
                    )
                reconciled = False
            with self.lock:
                self.source_cache.get(parent, set()).discard(src_name)
                self.source_cache.get(parent, set()).discard(target)
                self.subtitle_done.add(src_path)
                self.failures.pop(src_path, None)
            if not already and target != src_name:
                self._action("rename_failed_subtitle", "ok_reconciled" if reconciled else "ok", src_path, {
                    "target": f"{parent}/{target}", "size": size,
                })
            self._save_progress()

    def _handle_failed_in_place(self, pending: list[dict]):
        """未配置 failed_root：视频与匹配字幕原地改名加失败前缀，不移动、不删除。"""
        self._log(f"识别失败处理：未配置 failed_root，{len(pending)} 条在原目录加失败前缀保留")
        for r in pending:
            if self.abort_event.is_set():
                raise FatalAbort("任务已中止")
            p, parent, name, size = r["path"], r["parent"], r["name"], int(r["size"])
            reason = str(r.get("reason") or "")
            try:
                fm = self._file_map(self.client.list_all(parent, refresh=True))
                target_name = (
                    self.failed_targets.get(p)
                    or str(r.get("failed_marked_name") or "")
                    or failed_marked_name(name, reason)
                )
                renamed = False
                if name in fm:
                    if fm[name] != size:
                        raise RuntimeError(f"原地标记前大小不一致 {p}: expected={size} actual={fm[name]}")
                    if target_name != name:
                        if target_name in fm:
                            target_name = self._unique_failed_name(target_name, set(fm.keys()))
                        self.client.rename(f"{parent}/{name}", target_name)
                        fm2 = self._file_map(self.client.list_all(parent, refresh=True))
                        if fm2.get(target_name) != size or name in fm2:
                            raise RuntimeError(f"原地失败标记后回读失败 {parent}/{target_name}")
                        renamed = True
                elif target_name in fm and fm[target_name] == size:
                    # 续跑对账：上次已原地改名成功但进度/字幕尚未完成
                    renamed = True
                else:
                    raise RuntimeError(f"原地保留回读未找到源文件 {p}（期望：{parent}/{target_name}）")
                with self.lock:
                    self.failed_targets[p] = target_name
                    self.source_cache.get(parent, set()).discard(name)
                    self.source_cache.get(parent, set()).discard(target_name)
                self._save_progress()
                self._rename_failed_subtitles_in_place(r, parent, target_name)
                marked = bool(r.get("failed_already_marked")) or target_name != name
                with self.lock:
                    self.failed_done.add(p)
                    self.failures.pop(p, None)
                self._action("failed_in_place", "ok", p, {
                    "reason": reason, "size": size, "target": f"{parent}/{target_name}",
                    "marked": marked, "renamed": renamed,
                    "already_marked": bool(r.get("failed_already_marked")),
                })
                self._save_progress()
            except Exception as exc:
                err_text = self._err_text(exc)
                with self.lock:
                    self.failures[p] = err_text
                self._action("failed_in_place", "fail", p, {"error": err_text})
                self._save_progress()
                if isinstance(exc, FatalAbort):
                    self.abort_event.set()
                    raise
                self._log_fail("识别失败原地标记失败", p, exc)

    def do_failed_moves(self):
        pending = [r for r in self.failed_rows if r["path"] not in self.failed_done]
        if not pending:
            self._log("识别失败处理：无待处理")
            return
        if not self.cfg.failed_root:
            self._handle_failed_in_place(pending)
            return
        self._ensure_failed_root()
        if self.privacy:
            self._log(f"识别失败迁入：开始 {len(pending)} 条（目标路径已隐藏）")
        else:
            self._log(f"识别失败迁入：开始 {len(pending)} 条 -> {self.cfg.failed_root}")
        existing_items = self.client.list_all(self.cfg.failed_root, refresh=True) or []
        used = {str(x.get("name") or "").casefold() for x in existing_items}
        for idx, r in enumerate(pending, 1):
            if self.abort_event.is_set():
                raise FatalAbort("任务已中止")
            p, parent, name, size = r["path"], r["parent"], r["name"], int(r["size"])
            reason = str(r.get("reason") or "")
            base_name = str(r.get("failed_marked_name") or "") or failed_marked_name(name, reason)
            try:
                fm = self._file_map(self.client.list_all(parent, refresh=True))
                source_name = name
                if source_name not in fm:
                    # 断点续跑：上次可能已在源目录改名为带标记名，但尚未迁入。
                    alt = self.failed_source_renames.get(p) or base_name
                    if alt and alt != source_name and fm.get(alt) == size:
                        source_name = alt
                    else:
                        # 或上次已完成迁入但进度未落盘，先核对目标；也对账本次计划给出的最终名。
                        # 若进度里已记录源目录改名后的目标名（含同名序号），只按该目标对账，
                        # 避免同名旧文件同大小时误认领。
                        froot = self._file_map(self.client.list_all(self.cfg.failed_root, refresh=True))
                        recorded = self.failed_source_renames.get(p)
                        candidate_names: list[str] = []
                        if recorded:
                            candidate_names.append(recorded)
                        else:
                            hint_paths = [
                                self.failed_targets.get(p) or "",
                                r.get("failed_target_path") or "",
                                f"{self.cfg.failed_root}/{base_name}",
                            ]
                            for hp in hint_paths:
                                nm = hp.rsplit("/", 1)[-1]
                                if nm and nm not in candidate_names:
                                    candidate_names.append(nm)
                        hint_name = next(
                            (nm for nm in candidate_names if froot.get(nm) == size), ""
                        )
                        if hint_name:
                            with self.lock:
                                self.failed_targets[p] = hint_name
                                self.failed_source_renames.pop(p, None)
                            self._move_failed_subtitles(r, parent, hint_name)
                            with self.lock:
                                self.failed_done.add(p)
                                self.failures.pop(p, None)
                                self.source_cache.get(parent, set()).discard(name)
                            self._action("move_to_failed", "ok_reconciled", p, {
                                "target": f"{self.cfg.failed_root}/{hint_name}",
                                "reason": reason, "size": size,
                            })
                            self._save_progress()
                            continue
                        raise RuntimeError(f"迁入前回读未找到源文件 {p}")
                if source_name in fm and fm[source_name] != size:
                    raise RuntimeError(f"迁入前大小不一致 {p}: expected={size} actual={fm[source_name]}")
                target_name = self._unique_failed_name(base_name, used)
                if target_name != source_name and target_name in fm:
                    # 源目录里可能已有同名候选（含已带标记文件），改名时一并避开
                    target_name = self._unique_failed_name(
                        base_name, set(used) | set(fm.keys()) | {source_name}
                    )
                if source_name != target_name:
                    # 先源目录改名加失败标记/避让同名，再迁入；迁入失败时保留带标记源名供下次续跑。
                    self.client.rename(f"{parent}/{source_name}", target_name)
                    fm2 = self._file_map(self.client.list_all(parent, refresh=True))
                    if fm2.get(target_name) != size or source_name in fm2:
                        raise RuntimeError(f"源目录加失败标记后回读失败 {parent}/{target_name}")
                    with self.lock:
                        self.failed_source_renames[p] = target_name
                        self.source_cache.get(parent, set()).discard(source_name)
                    self._save_progress()
                    source_name = target_name
                attempts = self._move_with_retry(
                    parent, self.cfg.failed_root, source_name, target_name, size
                )
                froot_after = self._file_map(self.client.list_all(self.cfg.failed_root, refresh=True))
                if froot_after.get(target_name) != size:
                    raise RuntimeError(
                        f"迁入后回读失败 {self.cfg.failed_root}/{target_name} "
                        f"expected={size} actual={froot_after.get(target_name)}"
                    )
                fm_src_after = self._file_map(self.client.list_all(parent, refresh=True))
                if target_name in fm_src_after or name in fm_src_after:
                    raise RuntimeError(f"迁入后源文件仍存在 {p}")
                used.add(target_name.casefold())
                with self.lock:
                    self.failed_targets[p] = target_name
                    self.failed_source_renames.pop(p, None)
                self._move_failed_subtitles(r, parent, target_name)
                with self.lock:
                    self.failed_done.add(p)
                    self.failures.pop(p, None)
                    self.source_cache.get(parent, set()).discard(name)
                    self.source_cache.get(parent, set()).discard(target_name)
                self._action("move_to_failed", "ok", p, {
                    "target": f"{self.cfg.failed_root}/{target_name}",
                    "renamed": target_name != name,
                    "already_marked": bool(r.get("failed_already_marked")),
                    "reason": reason, "size": size, "attempts": attempts,
                })
                self._save_progress()
                if idx % 10 == 0 or idx == len(pending):
                    self._log(f"识别失败迁入进度 {idx}/{len(pending)}")
            except Exception as exc:
                err_text = self._err_text(exc)
                with self.lock:
                    self.failures[p] = err_text
                self._action("move_to_failed", "fail", p, {"error": err_text})
                self._save_progress()
                if isinstance(exc, FatalAbort):
                    self.abort_event.set()
                    raise
                self._log_fail("识别失败迁入失败", p, exc)

    def precreate_dirs(self):
        """归档前统一预创建本次缺失的目标目录，并等待短暂沉降。

        123/OpenList 的 mkdir 返回成功后，新目录可能短时不可见（move 报 failed to get dst dir）。
        在回收站阶段之后、归档之前一次性建好所有新目录，给云盘索引传播留出时间；保留重试兜底。
        """
        pending_folders = []
        for folder_rel, rs in sorted(self.archive_by_folder.items()):
            if folder_rel in self.existing_folder_rels:
                continue
            if all(r["path"] in self.move_done for r in rs):
                continue
            pending_folders.append(folder_rel)
        if not pending_folders:
            self._log("目录预创建：无待创建（全部为既有目录或已完成）")
            return

        self._log(f"目录预创建：开始 {len(pending_folders)} 个目标目录，workers={self.workers}")
        errors = []

        def create(folder_rel: str):
            if self.abort_event.is_set():
                return
            self._ensure_dir_path(folder_rel)

        with concurrent.futures.ThreadPoolExecutor(max_workers=self.workers) as ex:
            fut_map = {ex.submit(create, fr): fr for fr in pending_folders}
            for fut in concurrent.futures.as_completed(fut_map):
                fr = fut_map[fut]
                try:
                    fut.result()
                except Exception as exc:
                    errors.append((fr, self._err_text(exc)))
                    self._log_fail("目录预创建失败", fr, exc)
        if errors:
            self.abort_event.set()
            raise FatalAbort(f"目录预创建失败 {len(errors)} 个：{errors[:3]}")
        self.precreated_dirs_count = len(pending_folders)
        settle = float(getattr(self.cfg, "dir_settle_seconds", 0.0) or 0.0)
        self._log(f"目录预创建完成：{len(pending_folders)} 个，等待 {settle}s 沉降")
        if settle > 0:
            time.sleep(settle)
        self._log("目录沉降等待结束")

    def _record_history_success(self, row: dict, target_path: str):
        if self.history_db is None:
            return
        try:
            self.history_db.record_success(row, target_path)
            with self.lock:
                self.history_failures.pop(row["path"], None)
        except Exception as exc:
            with self.lock:
                self.history_failures[row["path"]] = self._err_text(exc)
            self._log_fail("历史库记录失败", row['path'], exc)

    # ---------------- 归档阶段 ----------------
    def _dir_lock_for(self, path: str) -> threading.Lock:
        with self.dir_guard:
            lock = self.dir_locks.get(path)
            if lock is None:
                lock = threading.Lock()
                self.dir_locks[path] = lock
            return lock

    def _ensure_dir_path(self, rel_dir: str):
        """逐级创建目标相对目录（例如 LTX/ABC-LTX 或 其他/ABC/ABC-123）。

        同一路径用独立锁串行化：多个 worker 共用父目录（如 其他、其他/AA）时只发一次 mkdir，
        避免并发重复创建；对“已存在”响应按成功处理，兼容中断续跑时目录已落盘但不在计划快照中的情况。
        """
        cur = self.cfg.dest_root
        for part in [p for p in rel_dir.strip("/").split("/") if p]:
            cur = f"{cur}/{part}"
            with self._dir_lock_for(cur):
                with self.dir_guard:
                    if cur in self.known_dirs:
                        continue
                last = None
                for attempt in range(1, 5):
                    try:
                        self.client.mkdir(cur)
                        last = None
                        break
                    except ApiError as exc:
                        low = str(exc).lower()
                        if "exist" in low or "已存在" in low:
                            # 目录已经存在（典型场景：断点续跑未在计划快照中的中间目录）
                            last = None
                            break
                        last = exc
                        time.sleep(min(6, 1.5 * attempt))
                if last is not None:
                    raise RuntimeError(f"创建目标目录失败 {cur}: {last}")
                with self.dir_guard:
                    self.known_dirs.add(cur)

    def _move_with_retry(self, parent: str, dest_dir: str, name: str, target: str, size: int):
        """123/OpenList 新建目录后偶发短时不可见（failed to get dst dir），带重试。

        - 明确报错 failed to get dst dir：移动未发生，下一次只退避等待后重试，不做 list_all 对账；
        - 超时/网络不确定等错误：重试前先 list_all 对账，若目标已就位则不重复移动；
        - 通用 object not found / not found 无法可靠区分“目标目录/目标侧尚未就绪”与“源对象不存在”
          （OpenList/123 对前者同样可能返回该通用文案），故仍保留在瞬时可重试集合中，避免破坏既有重试；
        - 不再逐次写 move_retry 动作日志，只在归档动作里记 attempts，汇总里记总 move_retries。
        返回实际使用到的移动尝试序号。
        """
        last = None
        explicit_dst_missing = False
        for attempt in range(1, 7):
            if attempt > 1:
                time.sleep(min(8.0, 1.5 * attempt))
                if not explicit_dst_missing:
                    fm = self._file_map(self.client.list_all(dest_dir, refresh=True))
                    if fm.get(target) == size or fm.get(name) == size:
                        return attempt - 1
                    try:
                        if self.cfg.failed_root and dest_dir == self.cfg.failed_root:
                            self._ensure_failed_root()
                        elif dest_dir.startswith(self.cfg.dest_root + "/"):
                            self._ensure_dir_path(dest_dir[len(self.cfg.dest_root):].strip("/"))
                    except Exception:
                        pass
            try:
                self.client.move(parent, dest_dir, name)
                return attempt
            except ApiError as exc:
                last = exc
                low = str(exc).lower()
                transient = (
                    str(exc.code) == "500"
                    or "dst dir" in low
                    or "object not found" in low
                    or "not found" in low
                    or "timeout" in low
                    or "try again" in low
                )
                if not transient:
                    raise
                explicit_dst_missing = "failed to get dst dir" in low
                with self.lock:
                    self.move_retries += 1
                self._save_progress()
        raise RuntimeError(f"移动重试耗尽 {parent}/{name} -> {dest_dir}: {last}")

    def _remove_and_verify(self, parent: str, name: str, verify_attempts: int = 4) -> bool:
        """移入回收站后回读父目录确认条目消失；容忍云盘列表短暂延迟。"""
        self.client.remove(parent, [name])
        for attempt in range(verify_attempts):
            if attempt:
                time.sleep(0.5)
            check = self.client.list_all(parent, refresh=True) or []
            if name not in {x["name"] for x in check}:
                return True
        return False

    def _verify_target(self, dest_dir: str, target: str, size: int, old_name: str | None):
        fm = None
        for attempt in range(3):
            if attempt:
                time.sleep(0.7)
            fm = self._file_map(self.client.list_all(dest_dir, refresh=True))
            if target in fm and fm[target] == size and (old_name is None or old_name == target or old_name not in fm):
                return True, fm
        return False, fm

    def _move_attached_subtitles(self, row: dict, parent: str, dest_dir: str, folder_rel: str):
        """把外挂字幕移入目标目录并同步目标视频名；兼容新档自带/旧档复用/淘汰补给、同目录改名与原位复用。"""
        for m in row.get("subtitle_moves") or []:
            src_path = m["path"]
            src_name = m["name"]
            target = m["target_name"]
            size = int(m["size"])
            src_parent = m.get("parent") or src_path.rsplit("/", 1)[0] or parent
            already = src_path in self.subtitle_done
            target_path = f"{dest_dir}/{target}"
            dfm = self._file_map(self.client.list_all(dest_dir, refresh=True))
            sfm = self._file_map(self.client.list_all(src_parent, refresh=True))
            if src_path == target_path or (src_parent == dest_dir and src_name == target):
                if dfm.get(target) != size:
                    raise RuntimeError(f"字幕原位复用校验失败 {target_path}: expected={size} actual={dfm.get(target)}")
                reconciled = True
            elif src_parent == dest_dir:
                if src_name not in sfm:
                    if dfm.get(target) == size and target not in sfm:
                        reconciled = True
                    else:
                        raise RuntimeError(f"字幕源缺失且目标未找到：{src_path} -> {target_path}")
                else:
                    if sfm[src_name] != size:
                        raise RuntimeError(f"字幕源大小不一致 {src_path}: expected={size} actual={sfm[src_name]}")
                    if target in dfm:
                        raise RuntimeError(f"目标目录已有同名字幕，拒绝覆盖：{target_path}")
                    self.client.rename(f"{dest_dir}/{src_name}", target)
                    dfm2 = self._file_map(self.client.list_all(dest_dir, refresh=True))
                    if dfm2.get(target) != size or src_name in dfm2:
                        raise RuntimeError(f"字幕同目录改名后回读失败 {target_path}: dest={dfm2.get(target)} src_left={src_name in dfm2}")
                    reconciled = False
            else:
                if target in dfm:
                    if dfm[target] != size:
                        raise RuntimeError(f"目标目录已有同名字幕且大小不符：{dest_dir}/{target}")
                    if src_name in sfm:
                        raise RuntimeError(f"字幕源与目标同时存在，拒绝覆盖：{src_parent}/{src_name} -> {dest_dir}/{target}")
                    reconciled = True
                else:
                    if src_name not in sfm:
                        raise RuntimeError(f"字幕源缺失且目标未找到：{src_path} -> {dest_dir}/{target}")
                    if sfm[src_name] != size:
                        raise RuntimeError(f"字幕源大小不一致 {src_path}: expected={size} actual={sfm[src_name]}")
                    self._move_with_retry(src_parent, dest_dir, src_name, target, size)
                    if src_name != target:
                        self.client.rename(f"{dest_dir}/{src_name}", target)
                    dfm2 = self._file_map(self.client.list_all(dest_dir, refresh=True))
                    sfm2 = self._file_map(self.client.list_all(src_parent, refresh=True))
                    if dfm2.get(target) != size or src_name in sfm2:
                        raise RuntimeError(f"字幕移动/改名后回读失败 {dest_dir}/{target}: dest={dfm2.get(target)} src_left={src_name in sfm2}")
                    reconciled = False
            with self.lock:
                self.source_cache.get(src_parent, set()).discard(src_name)
                self.subtitle_done.add(src_path)
                self.failures.pop(src_path, None)
            if not already:
                self._action("archive_subtitle", "ok_reconciled" if reconciled else "ok", src_path, {
                    "target": f"{folder_rel}/{target}", "size": size,
                    "origin": m.get("origin") or "winner",
                })
            self._save_progress()

    def process_archive(self, row: dict):
        p = row["path"]
        if p in self.move_done:
            return
        if self.abort_event.is_set():
            raise FatalAbort("任务已中止")
        folder_rel = row["folder_rel"]
        with self.folder_locks[folder_rel]:
            if p in self.move_done:
                return
            self._process_archive_locked(row)

    def _process_archive_locked(self, row: dict):
        p = row["path"]
        parent, name, size = row["parent"], row["name"], int(row["size"])
        folder_rel, target = row["folder_rel"], row["target_name"]
        dest_dir = f"{self.cfg.dest_root}/{folder_rel}"

        with self.lock:
            src_present = name in self.source_cache.get(parent, set())
            folder_exists = folder_rel in self.present_folder_rels

        if not src_present:
            fm = self._file_map(self.client.list_all(dest_dir, refresh=True))
            if target in fm and fm[target] == size:
                self._move_attached_subtitles(row, parent, dest_dir, folder_rel)
                with self.lock:
                    self.move_done.add(p)
                    self.failures.pop(p, None)
                    self.present_folder_rels.add(folder_rel)
                self._action("archive", "ok_reconciled", p, {"target": f"{folder_rel}/{target}"})
                self._record_history_success(row, f"{dest_dir}/{target}")
                self._save_progress()
                return
            if name in fm and fm[name] == size and name != target:
                self.client.rename(f"{dest_dir}/{name}", target)
                ok, fm2 = self._verify_target(dest_dir, target, size, name)
                if not ok:
                    raise RuntimeError(f"对账改名后回读失败 {dest_dir}/{target}: {fm2}")
                self._move_attached_subtitles(row, parent, dest_dir, folder_rel)
                with self.lock:
                    self.move_done.add(p)
                    self.failures.pop(p, None)
                    self.present_folder_rels.add(folder_rel)
                self._action("archive", "ok_reconciled_renamed", p, {"target": f"{folder_rel}/{target}"})
                self._record_history_success(row, f"{dest_dir}/{target}")
                self._save_progress()
                return
            raise RuntimeError(f"源文件不在且目标未复核通过：{p}")

        if folder_exists:
            fm = self._file_map(self.client.list_all(dest_dir, refresh=True))
            if target in fm and fm[target] == size:
                raise RuntimeError(f"源文件与目标文件同时存在：{p} -> {dest_dir}/{target}")
            if target in fm:
                raise RuntimeError(f"目标目录已有同名文件，拒绝覆盖：{dest_dir}/{target}")
            if name in fm and fm[name] == size and name != target:
                raise RuntimeError(f"目标目录已有待改名文件且源仍存在，需人工核对：{dest_dir}/{name}")
            if name in fm and name != target:
                raise RuntimeError(f"目标目录存在同名旧文件，拒绝继续：{dest_dir}/{name}")
            source_names = self.source_cache.get(parent, set())
            for m in row.get("subtitle_moves") or []:
                starget = m["target_name"]
                if starget not in fm:
                    continue
                if m["name"] in source_names:
                    raise RuntimeError(f"目标目录已有同名字幕，拒绝覆盖：{dest_dir}/{starget}")
                if fm[starget] != int(m["size"]):
                    raise RuntimeError(f"目标目录同名字幕大小不符：{dest_dir}/{starget}")
        else:
            self._ensure_dir_path(folder_rel)
            with self.lock:
                self.present_folder_rels.add(folder_rel)

        attempts = self._move_with_retry(parent, dest_dir, name, target, size)
        with self.lock:
            self.source_cache.get(parent, set()).discard(name)
        if name != target:
            self.client.rename(f"{dest_dir}/{name}", target)
        ok, fm_last = self._verify_target(dest_dir, target, size, name)
        if not ok:
            raise RuntimeError(f"回读复核失败 {dest_dir}: target={target} expected={size} actual={fm_last}")
        self._move_attached_subtitles(row, parent, dest_dir, folder_rel)
        with self.lock:
            self.move_done.add(p)
            self.failures.pop(p, None)
            n_done = len(self.move_done)
        self._action("archive", "ok", p, {
            "target": f"{folder_rel}/{target}", "size": size, "attempts": attempts,
        })
        self._record_history_success(row, f"{dest_dir}/{target}")
        self._save_progress()
        if n_done % 20 == 0 or n_done == len(self.archive_rows):
            self._log(f"归档进度 {n_done}/{len(self.archive_rows)}")

    def do_moves(self):
        pending = [r for r in self.archive_rows if r["path"] not in self.move_done]
        blocked = []
        kept_pending = []
        for r in pending:
            old_path = self.replacement_by_archive_path.get(r["path"])
            if old_path and old_path not in self.replace_done:
                blocked.append((r, old_path))
            else:
                kept_pending.append(r)
        for r, old_path in blocked:
            msg = f"旧档替换未完成，阻止新档归档：{old_path}"
            with self.lock:
                self.failures[r["path"]] = msg
            self._action("archive", "fail", r["path"], {"error": msg})
            self._save_progress()
        pending = kept_pending
        if not pending:
            self._log("归档阶段：无待处理")
            return
        self._log(f"归档阶段：开始 {len(pending)} 条，workers={self.workers} interval={self.cfg.request_interval}s")

        def task(row):
            if self.abort_event.is_set():
                return
            try:
                self.process_archive(row)
            except FatalAbort as exc:
                self.abort_event.set()
                err_text = self._err_text(exc)
                with self.lock:
                    self.failures[row["path"]] = err_text
                self._action("archive", "fail", row["path"], {"error": err_text})
                self._save_progress()
                self._log_fail("归档致命失败", row['path'], exc)
            except Exception as exc:
                err_text = self._err_text(exc)
                with self.lock:
                    self.failures[row["path"]] = err_text
                self._action("archive", "fail", row["path"], {"error": err_text})
                self._save_progress()
                self._log_fail("归档失败", row['path'], exc)

        with concurrent.futures.ThreadPoolExecutor(max_workers=self.workers) as ex:
            futs = [ex.submit(task, r) for r in pending]
            for fut in concurrent.futures.as_completed(futs):
                fut.result()
        self._log(f"归档阶段结束：done={len(self.move_done)}/{len(self.archive_rows)} failed={len(self.failures)}")

    # ---------------- 待整理目录清理与最终复核 ----------------
    def _name_ext(self, name: str) -> str:
        _, ext = split_ext(name)
        if ext:
            return ext.lower()
        _, fallback = os.path.splitext(name)
        return (fallback or "").lower()

    def cleanup_empty_dirs(self):
        """清理源目录：无视频无字幕且无子目录的整夹入回收站；仍保留媒体/子目录时，其余图片/nfo等附属文件直接入回收站。

        文件夹版本规则（plan.folder_version_rules）的保留范围仅限「被规则指定的文件夹本身」（精确匹配）：
        被指定的目录整理后不整夹移除（即使已无视频/字幕/子目录），只照常把图片/nfo等附属文件移入回收站，
        状态记为 kept_by_folder_rule；它内部的子目录不因位于指定文件夹内而保留——子目录内文件仍受规则强制版本，
        但子目录整理后若已空，按普通空目录清理（removed_no_video_or_subtitle_to_recycle）。
        清理按深度优先执行：先处理子目录再判断父目录，因此 kept_by_folder_rule 的 remaining 反映最终剩余
        （已清空的子目录不计入）。嵌套规则 A/B 时 B 保留，父目录 A 因仍含子目录 B 走 has_subdir_left 继续保留。
        通配符规则 * / . 会把所有子目录都视为被指定文件夹而全部保留（仅显式通配时）。
        移除规则后下次整理才按普通空目录清理。
        若未配置 failed_root，则识别失败文件及其所在目录已原地保留，不在此阶段删除该目录内任何内容。
        """
        rules = list(self.plan.get("folder_version_rules") or [])
        source_root = self.cfg.source_root
        temp_root = self.cfg.temp_root or ""
        protected_failed_dirs = set()
        if not self.cfg.failed_root:
            for r in self.failed_rows:
                protected_failed_dirs.add(r.get("parent") or "")
        dirs = sorted(self.plan.get("source_dirs") or [], key=lambda d: (-int(d.get("depth") or 0), d["path"]))
        results = []
        for d in dirs:
            path = d["path"]
            if self.cfg.is_excluded(path):
                continue
            items = self.client.list_all(path, refresh=True)
            if items is None:
                continue
            if path in protected_failed_dirs:
                results.append({"dir": path, "status": "has_failed_in_place_left", "remaining": len(items)})
                continue
            keep_by_rule = bool(rules) and folder_rule_for_dir(path, rules, source_root, temp_root) is not None
            has_media = False
            has_subdir = False
            aux_files = []
            for x in items:
                if x.get("is_dir"):
                    has_subdir = True
                    continue
                ext = self._name_ext(x["name"])
                if ext in VIDEO_EXTS or ext in SUBTITLE_EXTS:
                    has_media = True
                else:
                    aux_files.append(x)
            if not keep_by_rule and not has_media and not has_subdir:
                parent = path.rsplit("/", 1)[0]
                folder_name = path.rsplit("/", 1)[1]
                try:
                    if not self._remove_and_verify(parent, folder_name):
                        results.append({"dir": path, "status": "remove_verify_failed"})
                        self._log_fail("无视频无字幕目录移除后回读仍存在", path)
                        continue
                    carried = [
                        {
                            "name": x["name"],
                            "size": int(x.get("size") or 0),
                            "path": f"{path}/{x['name']}",
                        }
                        for x in aux_files
                    ]
                    carried_bytes = sum(int(x["size"]) for x in carried)
                    results.append({
                        "dir": path, "status": "removed_no_video_or_subtitle_to_recycle",
                        "carried_files": {
                            "count": len(carried),
                            "bytes": carried_bytes,
                            "files": carried,
                        },
                    })
                    self._action("remove_empty_dir", "ok", path, {
                        "reason": "no_video_or_subtitle",
                        "carried_aux_count": len(carried),
                        "carried_aux_bytes": carried_bytes,
                    })
                except Exception as exc:
                    results.append({"dir": path, "status": "remove_failed", "error": self._err_text(exc)})
                    self._log_fail("无视频无字幕目录移除失败", path, exc)
                continue

            # 文件夹仍保留媒体/子目录（或命中文件夹版本规则须保留目录本身）：图片、nfo、说明等附属文件直接舍弃（移入回收站）
            removed_aux = 0
            for x in aux_files:
                name = x["name"]
                fp = f"{path}/{name}"
                try:
                    if not self._remove_and_verify(path, name):
                        raise RuntimeError("回读仍存在")
                    with self.lock:
                        self.source_cache.get(path, set()).discard(name)
                    removed_aux += 1
                    results.append({
                        "dir": path, "status": "discarded_aux_file", "name": name,
                        "size": int(x.get("size") or 0),
                    })
                    self._action("discard_aux_file", "ok", fp, {"size": int(x.get("size") or 0)})
                except Exception as exc:
                    results.append({
                        "dir": path, "status": "aux_remove_failed", "name": name,
                        "error": self._err_text(exc),
                    })
                    self._log_fail("附属文件舍弃失败", fp, exc)
            if keep_by_rule:
                results.append({
                    "dir": path, "status": "kept_by_folder_rule",
                    "remaining": len(items) - removed_aux,
                })
                continue
            if has_media:
                results.append({"dir": path, "status": "has_video_or_subtitle_left", "remaining": len(items)})
                continue
            if has_subdir:
                # 子目录若仍存在，说明其中还有视频/字幕（或读取失败），保留父目录更安全
                results.append({"dir": path, "status": "has_subdir_left", "remaining": len(items)})
        # 源根目录本身不整夹回收，但散落在根下的图片/nfo 等附属文件同样舍弃
        root = self.cfg.source_root
        if not self.cfg.is_excluded(root) and root not in protected_failed_dirs:
            root_items = self.client.list_all(root, refresh=True)
            if root_items is not None:
                for x in root_items:
                    if x.get("is_dir"):
                        continue
                    ext = self._name_ext(x["name"])
                    if ext in VIDEO_EXTS or ext in SUBTITLE_EXTS:
                        continue
                    name = x["name"]
                    fp = f"{root}/{name}"
                    try:
                        if not self._remove_and_verify(root, name):
                            raise RuntimeError("回读仍存在")
                        with self.lock:
                            self.source_cache.get(root, set()).discard(name)
                        results.append({
                            "dir": root, "status": "discarded_aux_file", "name": name,
                            "size": int(x.get("size") or 0),
                        })
                        self._action("discard_aux_file", "ok", fp, {"size": int(x.get("size") or 0)})
                    except Exception as exc:
                        results.append({
                            "dir": root, "status": "aux_remove_failed", "name": name,
                            "error": self._err_text(exc),
                        })
                        self._log_fail("附属文件舍弃失败", fp, exc)
        return results

    FOLDER_SIZE_LAG_RETRIES = 3
    FOLDER_SIZE_LAG_RETRY_INTERVAL = 1.5

    def _folder_children_bytes(self, folder_path: str) -> int:
        children = self.client.list_all(folder_path, refresh=True) or []
        return sum(int(x.get("size") or 0) for x in children if not x.get("is_dir"))

    def _verify_folder_size_by_children(self, folder_path: str, exp_size: int) -> int:
        """父目录列表聚合 size 滞后时用直接子项明细复核；仅真正不匹配时等待并最多重试。"""
        total = self._folder_children_bytes(folder_path)
        for _ in range(self.FOLDER_SIZE_LAG_RETRIES):
            if total == exp_size:
                break
            time.sleep(self.FOLDER_SIZE_LAG_RETRY_INTERVAL)
            total = self._folder_children_bytes(folder_path)
        return total

    def final_verify(self, cleanup_results):
        cleanup_removed = [
            x["dir"] for x in cleanup_results if x.get("status") == "removed_no_video_or_subtitle_to_recycle"
        ]
        cleanup_failed = [
            x for x in cleanup_results
            if x.get("status") in ("remove_failed", "remove_verify_failed", "aux_remove_failed")
        ]
        discarded_aux = [x for x in cleanup_results if x.get("status") == "discarded_aux_file"]
        carried_aux_files: list[dict] = []
        for x in cleanup_results:
            if x.get("status") == "removed_no_video_or_subtitle_to_recycle":
                carried_aux_files.extend((x.get("carried_files") or {}).get("files") or [])
        carried_aux_bytes: int = sum(int(f.get("size") or 0) for f in carried_aux_files)
        below_trash_rows = [r for r in self.trash_rows if r.get("reason") == "below_threshold"]
        below_trash_bytes = sum(int(r.get("size") or 0) for r in below_trash_rows)
        below_trash_done = sum(1 for r in below_trash_rows if r["path"] in self.trash_done)
        ad_trash_rows = [r for r in self.trash_rows if r.get("reason") == "below_ad_threshold"]
        ad_trash_bytes = sum(int(r.get("size") or 0) for r in ad_trash_rows)
        ad_trash_done = sum(1 for r in ad_trash_rows if r["path"] in self.trash_done)
        finished_at = now_iso()
        started_at = self.progress.get("started_at")
        try:
            duration_seconds = round(
                (datetime.fromisoformat(finished_at) - datetime.fromisoformat(started_at)).total_seconds(), 1
            )
        except Exception:
            duration_seconds = None
        summary = {
            "tool_version": __version__,
            "finished_at": finished_at,
            "started_at": started_at,
            "duration_seconds": duration_seconds,
            "move_retries": self.move_retries,
            "precreated_dirs": self.precreated_dirs_count,
            "api_calls": getattr(self.client, "call_count", 0),
            "plan_path": str(self.plan_path),
            "errors": [],
            "warnings": [],
            "history_record_failed": dict(self.history_failures),
            "cleanup": cleanup_results,
            "cleanup_removed_dirs": cleanup_removed,
            "cleanup_removed_count": len(cleanup_removed),
            "cleanup_failed": cleanup_failed,
            "cleanup_failed_count": len(cleanup_failed),
            "discarded_aux_files": discarded_aux,
            "discarded_aux_count": len(discarded_aux),
            "skip_files_carried_to_recycle": {
                "count": len(carried_aux_files),
                "bytes": carried_aux_bytes,
                "GiB": round(carried_aux_bytes / 1024 ** 3, 3),
                "files": carried_aux_files,
            },
            "skip_files_carried_count": len(carried_aux_files),
            "skip_files_carried_bytes": carried_aux_bytes,
            "discard_aux_failed": [x for x in cleanup_results if x.get("status") == "aux_remove_failed"],
            "below_threshold_trash_count": len(below_trash_rows),
            "below_threshold_trash_bytes": below_trash_bytes,
            "below_threshold_trash_GiB": round(below_trash_bytes / 1024 ** 3, 3),
            "below_threshold_trash_done": below_trash_done,
            "ad_excluded_trash_count": len(ad_trash_rows),
            "ad_excluded_trash_bytes": ad_trash_bytes,
            "ad_excluded_trash_GiB": round(ad_trash_bytes / 1024 ** 3, 3),
            "ad_excluded_trash_done": ad_trash_done,
        }
        archive_subtitle_paths = {
            m["path"] for r in self.archive_rows for m in (r.get("subtitle_moves") or [])
        }
        failed_subtitle_paths = {
            src["path"] for r in self.failed_rows for src in (r.get("subtitle_sources") or [])
        }
        donation_paths = {d["path"] for d in self.subtitle_donations}
        counts = {
            "total_rows": len(self.rows),
            "trash_total": len(self.trash_rows),
            "trash_done": len(self.trash_done),
            "replace_total": len(seen_replacement_paths(self.replacement_items)),
            "replace_done": len(self.replace_done),
            "replace_failed_count": len(self.replace_failures),
            "archive_files_total": len(self.archive_rows),
            "archive_files_done": len(self.move_done),
            "subtitle_files_total": len(archive_subtitle_paths),
            "subtitle_files_done": len(self.subtitle_done & archive_subtitle_paths),
            "failed_subtitle_files_total": len(failed_subtitle_paths),
            "failed_subtitle_files_done": len(self.subtitle_done & failed_subtitle_paths),
            "subtitle_donations_total": len(donation_paths),
            "subtitle_donations_done": len(self.subtitle_done & donation_paths),
            "failed_total": len(self.failed_rows),
            "failed_done": len(self.failed_done),
            "failed_root": self.cfg.failed_root,
            "failed_root_configured": bool(self.cfg.failed_root),
            "failed_in_place_count": len(self.failed_rows) if not self.cfg.failed_root else 0,
            "archive_folders_new": len(self.archive_by_folder),
            "hold_count": len(self.hold_rows),
            "skip_count": len(self.skip_rows),
            "history_skip_count": sum(1 for r in self.skip_rows if r.get("reason") == "history_lower_spec"),
            "precreated_dirs": self.precreated_dirs_count,
            "history_record_failed_count": len(self.history_failures),
            "cleanup_removed_count": len(cleanup_removed),
            "cleanup_failed_count": len(cleanup_failed),
            "discarded_aux_count": len(discarded_aux),
            "trash_extra_done": len(self.trash_extra_done),
            "trash_extra_total": len(self.trash_subtitle_items),
            "below_threshold_trash_total": len(below_trash_rows),
            "below_threshold_trash_done": below_trash_done,
            "below_threshold_trash_bytes": below_trash_bytes,
            "below_threshold_trash_GiB": round(below_trash_bytes / 1024 ** 3, 3),
            "ad_excluded_trash_total": len(ad_trash_rows),
            "ad_excluded_trash_done": ad_trash_done,
            "ad_excluded_trash_bytes": ad_trash_bytes,
            "ad_excluded_trash_GiB": round(ad_trash_bytes / 1024 ** 3, 3),
            "move_retries": self.move_retries,
        }
        summary["counts"] = counts
        if len(self.trash_done) != len(self.trash_rows):
            summary["errors"].append("回收站阶段未全部完成")
        expected_replace_total = len(seen_replacement_paths(self.replacement_items))
        if len(self.replace_done) != expected_replace_total:
            summary["errors"].append(f"旧档替换入回收站未全部完成（{len(self.replace_done)}/{expected_replace_total}）")
        if self.move_done != {r["path"] for r in self.archive_rows}:
            summary["errors"].append("归档阶段未全部完成")
        if len(self.failed_done) != len(self.failed_rows):
            summary["errors"].append("识别失败迁入未全部完成")
        if len(self.subtitle_done & donation_paths) != len(donation_paths):
            summary["errors"].append(
                f"字幕补给既有归档未全部完成（{len(self.subtitle_done & donation_paths)}/{len(donation_paths)}）"
            )
        if self.replace_failures:
            summary["errors"].append(f"旧档替换失败 {len(self.replace_failures)} 条")
        if self.failures:
            summary["errors"].append(f"存在失败项 {len(self.failures)} 条")
        if self.history_failures:
            summary["errors"].append(f"历史库记录失败 {len(self.history_failures)} 条")
        if cleanup_failed:
            summary["errors"].append(f"目录清理/附属文件舍弃存在失败 {len(cleanup_failed)} 条")

        in_place_failed = not self.cfg.failed_root
        in_place_failed_paths: set[str] = set()
        in_place_failed_subtitle_paths: set[str] = set()
        if in_place_failed:
            for r in self.failed_rows:
                final_name = self.failed_targets.get(r["path"]) or str(
                    r.get("failed_marked_name") or r["name"]
                )
                in_place_failed_paths.add(f"{r['parent']}/{final_name}")
                video_stem = os.path.splitext(final_name)[0]
                for src in r.get("subtitle_sources") or []:
                    _, sub_ext = split_subtitle_ext(src["name"])
                    if not sub_ext:
                        continue
                    in_place_failed_subtitle_paths.add(
                        f"{r['parent']}/{video_stem}{src.get('remainder') or ''}{sub_ext}"
                    )

        # 顶层核对
        top_items = self.client.list_all(self.cfg.source_root, refresh=True) or []
        top_names = {x["name"] for x in top_items}
        summary["top_after"] = sorted(top_names)
        for r in self.rows:
            if r["parent"] == self.cfg.source_root and r["action"] in ("trash", "archive", "failed") and r["name"] in top_names:
                if in_place_failed and r["action"] == "failed":
                    continue
                summary["errors"].append(f"源目录仍存在已处理文件：{r['name']}")

        # 源目录残留核对
        processed_paths = {r["path"] for r in self.trash_rows + self.archive_rows}
        if not in_place_failed:
            processed_paths |= {r["path"] for r in self.failed_rows}
        processed_paths |= set(self.trash_extra_done)
        processed_paths |= set(self.subtitle_done)
        skip_paths = {r["path"] for r in self.skip_rows}
        # 已被清理阶段处理掉的 skip 文件（作附属文件舍弃，或随空目录整夹回收）不再算“留在源目录”
        cleanup_handled_paths: set[str] = set()
        for x in cleanup_results:
            if x.get("status") == "discarded_aux_file":
                cleanup_handled_paths.add(f"{x.get('dir')}/{x.get('name')}")
            for f in ((x.get("carried_files") or {}).get("files") or []):
                cleanup_handled_paths.add(str(f.get("path") or f"{x.get('dir')}/{f.get('name')}"))
        remaining_files = []
        failed_in_place_files = []
        skipped_left = 0
        for d in sorted({r["parent"] for r in self.rows}):
            items = self.client.list_all(d, refresh=True) or []
            for x in items:
                if not x.get("is_dir"):
                    p = f"{d}/{x['name']}"
                    if p in in_place_failed_paths:
                        failed_in_place_files.append(p)
                    elif p in in_place_failed_subtitle_paths:
                        continue
                    elif p in processed_paths:
                        summary["errors"].append(f"源文件仍残留：{p}")
                    elif p in skip_paths:
                        if p not in cleanup_handled_paths:
                            skipped_left += 1
                    else:
                        remaining_files.append(p)
        summary["remaining_unprocessed_files"] = remaining_files
        summary["failed_in_place_files"] = failed_in_place_files
        summary["failed_in_place_count"] = len(failed_in_place_files)
        # 语义：仅统计仍留在源目录、未被任何动作处理的 skip 文件；随空目录回收的计入 skip_files_carried_to_recycle，不计入此值
        summary["skipped_files_left"] = skipped_left

        # 目标父目录/分类目录逐项复核（考虑既有同目录其它分集、旧档替换扣减、字幕补给既有归档）
        donation_by_folder: dict[str, int] = {}
        for d in self.subtitle_donations:
            fr = str(d.get("dest_folder_rel") or "").strip("/")
            if fr:
                donation_by_folder[fr] = donation_by_folder.get(fr, 0) + int(d.get("size") or 0)
        touched_parent_set = {r["parent_rel"] for r in self.archive_rows if r.get("parent_rel")}
        for fr in donation_by_folder:
            if "/" in fr:
                touched_parent_set.add(fr.rsplit("/", 1)[0])
        touched_parents = sorted(touched_parent_set)
        after_parent_items: dict[str, dict] = {}
        target_checks = []
        folder_files_before = self.plan.get("folder_files_before") or {}
        replaced_by_folder: dict[str, int] = {}
        for rt in self.replacement_items:
            fr = str(rt.get("folder_rel") or "").strip("/")
            if fr:
                old_bytes = int(rt.get("size") or 0) + sum(
                    int(x.get("size") or 0) for x in (rt.get("subtitles") or [])
                )
                replaced_by_folder[fr] = replaced_by_folder.get(fr, 0) + old_bytes
        # 本任务 replace_to_recycle 从各既有文件夹移走的字节（按路径去重；含随旧档移走的字幕）。
        # 旧档所在文件夹未必是本次归档目标目录（例如新档归档到同级另一个子目录），
        # 这些既有条目在校验时应按“before - 已替换字节”作为预期基线，而不是误报外部变化。
        replacement_removed_by_folder: dict[str, int] = {}
        seen_removed_paths: set[str] = set()
        for rt in self.replacement_items:
            fr = str(rt.get("folder_rel") or "").strip("/")
            old_path = str(rt.get("path") or "")
            old_key = old_path or f"{fr}/{rt.get('name') or ''}"
            if old_key not in seen_removed_paths:
                seen_removed_paths.add(old_key)
                if fr:
                    replacement_removed_by_folder[fr] = (
                        replacement_removed_by_folder.get(fr, 0) + int(rt.get("size") or 0)
                    )
            for sub in rt.get("subtitles") or []:
                sfr = str(sub.get("folder_rel") or fr).strip("/")
                sub_path = str(sub.get("path") or "")
                sub_key = sub_path or f"{sfr}/{sub.get('name') or ''}"
                if sub_key in seen_removed_paths:
                    continue
                seen_removed_paths.add(sub_key)
                if sfr:
                    replacement_removed_by_folder[sfr] = (
                        replacement_removed_by_folder.get(sfr, 0) + int(sub.get("size") or 0)
                    )
        vanished_empty_replaced: set[str] = set()
        for parent_rel in touched_parents:
            items = self.client.list_all(f"{self.cfg.dest_root}/{parent_rel}", refresh=True) or []
            actual = {
                x["name"]: {"is_dir": bool(x.get("is_dir")), "size": int(x.get("size") or 0)}
                for x in items
            }
            after_parent_items[parent_rel] = actual
            before_items = ((self.target_parents.get(parent_rel) or {}).get("items") or {})
            folder_expected_archive: dict[str, int] = {}
            for fr, rs in self.archive_by_folder.items():
                p_rel, f_stem = fr.rsplit("/", 1)
                if p_rel == parent_rel:
                    folder_expected_archive[f_stem] = sum(
                        int(r["size"]) + sum(int(m["size"]) for m in (r.get("subtitle_moves") or []))
                        for r in rs
                    )
            for fr, dsz in donation_by_folder.items():
                if "/" not in fr:
                    continue
                p_rel, f_stem = fr.rsplit("/", 1)
                if p_rel == parent_rel:
                    folder_expected_archive[f_stem] = folder_expected_archive.get(f_stem, 0) + dsz
            for f_stem, add_size in folder_expected_archive.items():
                fr = f"{parent_rel}/{f_stem}"
                before_files = folder_files_before.get(fr)
                if before_files is None:
                    before_total = 0
                else:
                    before_total = sum(
                        int(v.get("size") or 0) for v in before_files.values() if not v.get("is_dir")
                    )
                exp_size = before_total - replaced_by_folder.get(fr, 0) + add_size
                item = actual.get(f_stem)
                if not item or not item.get("is_dir"):
                    summary["errors"].append(f"目标目录缺失：{parent_rel}/{f_stem}")
                elif int(item.get("size") or 0) != exp_size:
                    # 123 父目录列表里的目录聚合 size 可能滞后（移动后数秒才更新）；
                    # 以目标目录直接子项明细复核，匹配则回填 actual 供 bytes 汇总使用。
                    child_total = self._verify_folder_size_by_children(
                        f"{self.cfg.dest_root}/{parent_rel}/{f_stem}", exp_size
                    )
                    if child_total == exp_size:
                        item["size"] = child_total
                    else:
                        summary["errors"].append(
                            f"目标目录聚合大小不符：{parent_rel}/{f_stem} expected={exp_size} actual={item.get('size')}"
                        )
            for name, b_item in before_items.items():
                if name in folder_expected_archive:
                    continue  # 既有空目录/既有归档目录被复用或替换，大小按计划变化
                frag = f"{parent_rel}/{name}"
                a_item = actual.get(name)
                removed_bytes = (
                    replacement_removed_by_folder.get(frag, 0)
                    if b_item.get("is_dir") else 0
                )
                before_size = int(b_item.get("size") or 0)
                if b_item.get("is_dir") and getattr(self.client, "is_local", False):
                    # 本地目录 size 固定为 0：用移动前抓取的直接文件大小合计作适配基线
                    bf = folder_files_before.get(frag) or {}
                    before_size = sum(int(v.get("size") or 0) for v in bf.values() if not v.get("is_dir"))
                if a_item is None:
                    # 本任务替换旧档后旧文件夹变空并被清理/回收：按预期接受
                    if removed_bytes and removed_bytes == before_size:
                        vanished_empty_replaced.add(frag)
                        continue
                    summary["errors"].append(f"既有目标条目丢失：{frag}")
                    continue
                if bool(a_item.get("is_dir")) != bool(b_item.get("is_dir")):
                    summary["errors"].append(f"既有目标条目发生变化：{frag}")
                    continue
                exp_size = before_size - removed_bytes
                if int(a_item.get("size") or 0) != exp_size:
                    replaced_child_total: int | None = None
                    if removed_bytes and a_item.get("is_dir"):
                        # 替换后父目录聚合 size 可能滞后：按该目录直接子项明细复核；仍不符则视为外部变化
                        replaced_child_total = self._verify_folder_size_by_children(
                            f"{self.cfg.dest_root}/{frag}", exp_size
                        )
                    if replaced_child_total == exp_size:
                        a_item["size"] = replaced_child_total
                    else:
                        summary["errors"].append(f"既有目标条目发生变化：{frag}")
            for name in actual:
                if name not in before_items and name not in folder_expected_archive:
                    summary["errors"].append(f"目标父目录出现计划外条目：{parent_rel}/{name}")
            target_checks.append({
                "parent_rel": parent_rel,
                "folders_expected": len(folder_expected_archive),
                "existing_entries_checked": len(before_items),
            })
        summary["target_checks"] = target_checks

        # LTX 状态（兼容旧汇报字段）
        ltx_before = int(self.plan.get("ltx_before", {}).get("folder_count") or 0)
        ltx_after_items = after_parent_items.get("LTX")
        if ltx_after_items is None:
            ltx_after_items = {
                x["name"]: {"is_dir": bool(x.get("is_dir")), "size": int(x.get("size") or 0)}
                for x in (self.client.list_all(f"{self.cfg.dest_root}/LTX", refresh=True) or [])
            }
        ltx_after_dirs = {k: v for k, v in ltx_after_items.items() if v.get("is_dir")}
        new_ltx = [
            fr for fr in self.archive_by_folder
            if fr.startswith("LTX/") and fr not in self.existing_folder_rels
        ]
        expected_ltx_dirs = ltx_before + len(new_ltx) - sum(
            1 for fr in vanished_empty_replaced if fr.startswith("LTX/")
        )
        summary["ltx_dirs_before"] = ltx_before
        summary["ltx_dirs_after"] = len(ltx_after_dirs)
        summary["expected_ltx_dirs_after"] = expected_ltx_dirs
        if len(ltx_after_dirs) != expected_ltx_dirs:
            summary["errors"].append(
                f"LTX 目录数不符：actual={len(ltx_after_dirs)} expected={expected_ltx_dirs}"
            )
        if self.plan.get("ltx_before") and int(self.plan["ltx_before"].get("folder_count") or 0) != ltx_before:
            summary["errors"].append("LTX 计划前目录数记录异常")

        # 归档目标目录总字节复核（新目录=本次新档；既有/替换目录=计划前大小-被替换旧档+新档）
        folder_expected_all: dict[str, int] = {}
        for fr, rs in self.archive_by_folder.items():
            before_files = folder_files_before.get(fr)
            before_total = sum(
                int(v.get("size") or 0) for v in (before_files or {}).values() if not v.get("is_dir")
            )
            folder_expected_all[fr] = (
                before_total - replaced_by_folder.get(fr, 0)
                + sum(
                    int(r["size"]) + sum(int(m["size"]) for m in (r.get("subtitle_moves") or []))
                    for r in rs
                )
            )
        for fr, dsz in donation_by_folder.items():
            if fr in folder_expected_all:
                folder_expected_all[fr] += dsz
            else:
                before_files = folder_files_before.get(fr)
                before_total = sum(
                    int(v.get("size") or 0) for v in (before_files or {}).values() if not v.get("is_dir")
                )
                folder_expected_all[fr] = before_total - replaced_by_folder.get(fr, 0) + dsz
        actual_new_bytes = 0
        for fr, exp in folder_expected_all.items():
            p_rel, f_stem = fr.rsplit("/", 1)
            item = (after_parent_items.get(p_rel) or {}).get(f_stem)
            if item and item.get("is_dir"):
                actual_new_bytes += int(item.get("size") or 0)
        summary["new_folders_expected_bytes"] = sum(folder_expected_all.values())
        summary["new_folders_actual_bytes"] = actual_new_bytes
        summary["new_folders_expected_GiB"] = round(sum(folder_expected_all.values()) / 1024 ** 3, 3)
        summary["new_folders_actual_GiB"] = round(actual_new_bytes / 1024 ** 3, 3)

        # 移入回收站的番号视频清单（完成通知必须逐条说明，防止误判）
        trash_num = []
        for item in self.plan.get("trash_numbered_videos") or []:
            rec = dict(item)
            rec["done"] = item.get("path") in self.trash_done
            trash_num.append(rec)
        if not trash_num:
            trash_num = [
                {
                    "path": r["path"], "number": r.get("number"), "size": int(r["size"]),
                    "size_GiB": round(int(r["size"]) / 1024 ** 3, 3),
                    "reason": r.get("reason"), "category": r.get("category"),
                    "done": r["path"] in self.trash_done,
                }
                for r in self.trash_rows if r.get("number")
            ]
        summary["trash_numbered_videos"] = trash_num
        summary["trash_numbered_videos_count"] = len(trash_num)
        repl_num = []
        for item in self.plan.get("replaced_numbered_videos") or []:
            rec = dict(item)
            rec["done"] = item.get("path") in self.replace_done
            repl_num.append(rec)
        if not repl_num:
            repl_num = [
                {
                    "path": rt.get("path"), "number": rt.get("number"),
                    "size": int(rt.get("size") or 0),
                    "size_GiB": round(int(rt.get("size") or 0) / 1024 ** 3, 3),
                    "reason": rt.get("reason"), "new_target": rt.get("new_target_name"),
                    "done": rt.get("path") in self.replace_done,
                }
                for rt in self.replacement_items
            ]
        summary["replaced_numbered_videos"] = repl_num
        summary["replaced_numbered_videos_count"] = len(repl_num)
        summary["replacement_failures"] = dict(self.replace_failures)
        # 识别失败复核
        failed_targets = []
        if self.failed_rows:
            if not self.cfg.failed_root:
                remaining_set = set(failed_in_place_files)
                top_set = {f"{self.cfg.source_root}/{name}" for name in top_names}
                for r in self.failed_rows:
                    final_name = self.failed_targets.get(r["path"]) or str(
                        r.get("failed_marked_name") or r["name"]
                    )
                    actual_path = f"{r['parent']}/{final_name}"
                    ok = actual_path in remaining_set or actual_path in top_set
                    if r["path"] in self.failed_done and not ok:
                        summary["errors"].append(f"识别失败文件原地保留复核不一致：{final_name}")
                    failed_targets.append({
                        "path": r["path"], "name": final_name, "original_name": r["name"],
                        "size": int(r["size"]), "reason": r.get("reason"),
                        "target": actual_path, "mode": "in_place",
                        "renamed": final_name != r["name"],
                        "already_marked": bool(r.get("failed_already_marked")),
                        "done": r["path"] in self.failed_done, "verified": ok,
                    })
                reason_counts: dict[str, int] = {}
                for r in self.failed_rows:
                    key = str(r.get("reason") or "unknown")
                    reason_counts[key] = reason_counts.get(key, 0) + 1
                reason_detail = "、".join(
                    f"{FAILED_REASON_LABELS.get(k, k)} {v} 条"
                    for k, v in sorted(reason_counts.items())
                )
                else_detail = f"（{reason_detail}）" if reason_detail else ""
                summary["warnings"].append(
                    f"未配置识别失败目录 failed_root：{len(self.failed_rows)} 个识别失败文件已在原目录加失败前缀保留"
                    f"{else_detail}，下次整理将按文件名标记跳过重复解析/探测，最终报告仍会提示；"
                    "建议在云盘创建专门的识别失败目录并在配置中指定 failed_root。"
                )
            else:
                froot_now = self._file_map(self.client.list_all(self.cfg.failed_root, refresh=True))
                for r in self.failed_rows:
                    target_name = self.failed_targets.get(r["path"])
                    if target_name is None:
                        target_name = str(r.get("failed_marked_name") or r["name"])
                    ok = froot_now.get(target_name) == int(r["size"])
                    if r["path"] in self.failed_done and not ok:
                        summary["errors"].append(f"识别失败目录复核不一致：{target_name}")
                    failed_targets.append({
                        "path": r["path"], "name": target_name, "original_name": r["name"],
                        "size": int(r["size"]), "reason": r.get("reason"),
                        "target": f"{self.cfg.failed_root}/{target_name}",
                        "mode": "move", "renamed": target_name != r["name"],
                        "already_marked": bool(r.get("failed_already_marked")),
                        "done": r["path"] in self.failed_done, "verified": ok,
                    })
        summary["failed_items"] = failed_targets
        summary["failed_root"] = self.cfg.failed_root
        summary["failed_items_count"] = len(failed_targets)
        summary["failed_items_done"] = sum(1 for x in failed_targets if x["done"])
        summary["failed_in_place_count"] = sum(1 for x in failed_targets if x.get("mode") == "in_place")
        summary["failures"] = dict(self.failures)
        summary["progress_file"] = str(self.progress_path)
        summary["actions_file"] = str(self.actions_path)
        summary["privacy"] = self.privacy
        self.summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        return summary

    def _err_text(self, exc) -> str:
        """失败原因落盘/输出前脱敏，确保不写入 token、Authorization 或带凭据 URL。"""
        return scrub_secrets(str(exc), secrets=[self.cfg.token])

    def _log(self, msg):
        print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)

    def _log_fail(self, prefix, target, exc=None):
        if self.privacy:
            detail = safe_error(exc) if exc is not None else "详情已隐藏"
            self._log(f"{prefix}：{detail}")
        elif exc is not None:
            self._log(f"{prefix} {target}: {self._err_text(exc)}")
        else:
            self._log(f"{prefix} {target}")

    def run(self):
        self.preflight()
        self.do_trash()
        if self.abort_event.is_set():
            raise FatalAbort("回收站阶段中止")
        self.do_replacements()
        if self.abort_event.is_set():
            raise FatalAbort("旧档替换阶段中止")
        self.do_subtitle_donations()
        if self.abort_event.is_set():
            raise FatalAbort("字幕补给阶段中止")
        self.precreate_dirs()
        if self.abort_event.is_set():
            raise FatalAbort("目录预创建阶段中止")
        self.do_moves()
        if self.abort_event.is_set():
            raise FatalAbort("归档阶段中止")
        self.do_failed_moves()
        if self.abort_event.is_set():
            raise FatalAbort("识别失败迁入阶段中止")
        failed = (
            len(self.trash_done) != len(self.trash_rows)
            or len(self.replace_done) != len(seen_replacement_paths(self.replacement_items))
            or len(self.move_done) != len(self.archive_rows)
            or len(self.failed_done) != len(self.failed_rows)
        )
        if failed:
            self._log("存在失败项，跳过无视频无字幕目录清理并保留现场")
            cleanup_results = [{"status": "skipped_due_to_failures"}]
        else:
            cleanup_results = self.cleanup_empty_dirs()
        summary = self.final_verify(cleanup_results)
        if self.privacy:
            self._log(f"SUMMARY 完成：errors={len(summary.get('errors') or [])}；完整明细见本机 report.md")
        else:
            self._log("SUMMARY " + json.dumps(summary, ensure_ascii=False))
        return summary