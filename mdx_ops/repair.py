"""已整理目录按当前默认命名规则原地归一（只改目录名，不移动/删除视频）。

用于历史遗留归档（例如旧 `_LTX` 目录名、缺少 `-C`/`-破解` 的旧分类目录）的显式整库修复：
- 默认 `plan` / `apply` 行为完全不变，不会自动迁移旧 `_LTX`。
- `repair` 先只读生成计划；确认后 `--yes --run-dir` 执行，逐条改名、回读复核并同步历史库。
- 不改视频文件内容、不改文件名、不移入回收站；仅当目录名不符合默认模板时才改名。
"""
from __future__ import annotations

import json
import os
import shutil
import time
from datetime import datetime
from pathlib import Path

from . import __version__
from .config import CATEGORY_DIRS, REPAIR_VERSION, Config
from .history import HistoryDB, verify_history_backend_path
from .naming import (
    VIDEO_EXTS,
    folder_name_for,
    format_target_name,
    parse_media_name,
    resolve_category,
    series_prefix,
)
from .openlist import FatalAbort, OpenListClient
from .privacy import scrub_secrets


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _is_dir(item: dict) -> bool:
    return bool(item.get("is_dir"))


def _expected_parent_and_folder(parsed: dict):
    number = str(parsed.get("number") or "")
    if not number:
        return None
    category, _ = resolve_category(parsed)
    if category == "其他":
        parent_rel = f"其他/{series_prefix(number)}"
    else:
        parent_rel = str(category)
    folder_name = folder_name_for(
        number,
        mosaic=str(parsed.get("mosaic") or ""),
        subtitle=bool(parsed.get("subtitle")),
    )
    return parent_rel, folder_name


def _row_expected_target_name(row: dict) -> str | None:
    try:
        spec = json.loads(row.get("spec_json") or "{}")
    except Exception:
        spec = {}
    number = str(row.get("number") or "")
    target_name = str(row.get("target_name") or "")
    if not number or not target_name:
        return None
    attrs = spec.get("attributes") or {}
    ext = spec.get("ext") or os.path.splitext(target_name)[1]
    if not ext:
        return None
    return format_target_name(
        number,
        str(ext),
        ltx_suffix=bool(attrs.get("ltx")),
        part=row.get("part"),
        extra=row.get("extra"),
        resolution=spec.get("resolution"),
        subtitle=bool(attrs.get("subtitle") or row.get("subtitle")),
        cracked=bool(attrs.get("cracked")),
        leaked=bool(attrs.get("leaked")),
        uncensored=bool(attrs.get("uncensored")),
    )


def _scan_terminal_folders(client: OpenListClient, cfg: Config) -> dict:
    """只读扫描已整理根，返回终端存档目录与散落文件（不进入各存档目录内部）。"""
    root = cfg.dest_root
    top_items = client.list_all(root, refresh=True)
    if top_items is None:
        raise FatalAbort(f"已整理根目录不存在：{root}")
    folders: list[dict] = []
    loose_files: list[dict] = []
    unexpected_dirs: list[str] = []
    for item in top_items:
        top = str(item.get("name") or "")
        if not _is_dir(item):
            loose_files.append({"parent_rel": "", "name": top})
            continue
        if top not in CATEGORY_DIRS:
            unexpected_dirs.append(top)
            continue
        if top == "其他":
            prefixes = client.list_all(f"{root}/其他", refresh=True)
            if prefixes is None:
                raise FatalAbort("读取目录失败：其他")
            for pit in prefixes:
                pname = str(pit.get("name") or "")
                prefix_rel = f"其他/{pname}"
                if not _is_dir(pit):
                    loose_files.append({"parent_rel": "其他", "name": pname})
                    continue
                children = client.list_all(f"{root}/{prefix_rel}", refresh=True)
                if children is None:
                    raise FatalAbort(f"读取目录失败：{prefix_rel}")
                for cit in children:
                    cname = str(cit.get("name") or "")
                    if _is_dir(cit):
                        folders.append({
                            "folder_rel": f"{prefix_rel}/{cname}",
                            "parent_rel": prefix_rel,
                            "name": cname,
                        })
                    else:
                        loose_files.append({"parent_rel": prefix_rel, "name": cname})
        else:
            children = client.list_all(f"{root}/{top}", refresh=True)
            if children is None:
                raise FatalAbort(f"读取目录失败：{top}")
            for cit in children:
                cname = str(cit.get("name") or "")
                if _is_dir(cit):
                    folders.append({
                        "folder_rel": f"{top}/{cname}",
                        "parent_rel": top,
                        "name": cname,
                    })
                else:
                    loose_files.append({"parent_rel": top, "name": cname})
    return {
        "folders": folders,
        "loose_files": loose_files,
        "unexpected_dirs": unexpected_dirs,
    }


def build_repair_plan(client: OpenListClient, cfg: Config, history: HistoryDB | None) -> dict:
    """只读生成已整理目录修复计划：只列出与默认目录模板不一致的目录名。"""
    scan = _scan_terminal_folders(client, cfg)
    folders = scan["folders"]

    all_rows: list[dict] = []
    if history is not None:
        rows = getattr(history, "all_records", None)
        all_rows = rows() if callable(rows) else []

    rows_by_folder: dict[str, list[dict]] = {}
    for r in all_rows:
        fr = str(r.get("folder_rel") or "")
        if fr:
            rows_by_folder.setdefault(fr, []).append(r)

    cloud_folder_rels = {f["folder_rel"] for f in folders}
    history_orphan_folders = sorted(fr for fr in rows_by_folder if fr not in cloud_folder_rels)

    file_name_mismatches: list[dict] = []
    file_names_checked = 0
    for r in all_rows:
        exp_target = _row_expected_target_name(r)
        if exp_target is None:
            continue
        file_names_checked += 1
        if exp_target != r.get("target_name"):
            file_name_mismatches.append({
                "folder_rel": r.get("folder_rel"),
                "current": r.get("target_name"),
                "expected": exp_target,
            })

    siblings: dict[str, set[str]] = {}
    for f in folders:
        siblings.setdefault(f["parent_rel"], set()).add(f["name"])

    renames: list[dict] = []
    skipped: list[dict] = []
    holds: list[dict] = []
    seen_targets: dict[tuple[str, str], str] = {}

    for f in folders:
        folder_rel = f["folder_rel"]
        parent_rel = f["parent_rel"]
        old_name = f["name"]
        top = folder_rel.split("/", 1)[0]
        rows = rows_by_folder.get(folder_rel) or []
        expectations: dict[tuple[str, str], int] = {}

        if rows:
            for r in rows:
                parsed = parse_media_name(str(r.get("target_name") or ""), ltx_suffix=(top == "LTX"))
                exp = _expected_parent_and_folder(parsed)
                if exp is None:
                    continue
                expectations[exp] = expectations.get(exp, 0) + 1
        else:
            # 历史库缺失该目录时，只读查看目录内视频名，不能判断则 hold。
            items = client.list_all(f"{cfg.dest_root}/{folder_rel}", refresh=True)
            if items is None:
                holds.append({"folder_rel": folder_rel, "reason": "folder_unreadable"})
                continue
            parsed_videos = []
            for it in items:
                if _is_dir(it):
                    continue
                ext = os.path.splitext(str(it.get("name") or ""))[1].lower()
                if ext not in VIDEO_EXTS:
                    continue
                parsed = parse_media_name(
                    str(it.get("name") or ""),
                    ltx_suffix=(top == "LTX"),
                    parent_name=old_name,
                )
                if parsed.get("number"):
                    parsed_videos.append(parsed)
            if not parsed_videos:
                holds.append({"folder_rel": folder_rel, "reason": "no_parseable_video_without_history"})
                continue
            for parsed in parsed_videos:
                exp = _expected_parent_and_folder(parsed)
                if exp is not None:
                    expectations[exp] = expectations.get(exp, 0) + 1

        if not expectations:
            holds.append({"folder_rel": folder_rel, "reason": "expected_folder_unknown"})
            continue
        if len(expectations) > 1:
            holds.append({
                "folder_rel": folder_rel,
                "reason": "multiple_expected_folders",
                "expected": sorted(f"{p}/{n}" for p, n in expectations),
            })
            continue

        exp_parent, exp_name = next(iter(expectations))
        if exp_parent != parent_rel:
            holds.append({
                "folder_rel": folder_rel,
                "reason": "category_parent_mismatch",
                "expected_folder_rel": f"{exp_parent}/{exp_name}",
            })
            continue
        if exp_name == old_name:
            skipped.append({"folder_rel": folder_rel})
            continue
        if exp_name in siblings.get(parent_rel, set()):
            holds.append({
                "folder_rel": folder_rel,
                "reason": "target_folder_exists",
                "target_folder_rel": f"{parent_rel}/{exp_name}",
            })
            continue
        tkey = (parent_rel, exp_name)
        if tkey in seen_targets:
            holds.append({
                "folder_rel": folder_rel,
                "reason": "target_folder_collision_in_plan",
                "target_folder_rel": f"{parent_rel}/{exp_name}",
                "other": seen_targets[tkey],
            })
            continue
        seen_targets[tkey] = folder_rel
        renames.append({
            "folder_rel": folder_rel,
            "parent_rel": parent_rel,
            "old_name": old_name,
            "new_name": exp_name,
            "old_path": f"{cfg.dest_root}/{folder_rel}",
            "new_path": f"{cfg.dest_root}/{parent_rel}/{exp_name}",
            "history_rows": len(rows),
        })

    for lf in scan["loose_files"]:
        holds.append({"folder_rel": lf["parent_rel"] or "(根)", "reason": "loose_file", "name": lf["name"]})
    for d in scan["unexpected_dirs"]:
        holds.append({"folder_rel": d, "reason": "unexpected_top_dir"})
    for fr in history_orphan_folders:
        holds.append({"folder_rel": fr, "reason": "history_folder_missing_in_archive"})
    for m in file_name_mismatches[:100]:
        holds.append({
            "folder_rel": m.get("folder_rel") or "",
            "reason": "file_name_not_default",
            "current": m.get("current"),
            "expected": m.get("expected"),
        })

    rename_by_top: dict[str, int] = {}
    for it in renames:
        top = it["folder_rel"].split("/", 1)[0]
        rename_by_top[top] = rename_by_top.get(top, 0) + 1

    return {
        "repair_version": REPAIR_VERSION,
        "tool_version": __version__,
        "generated_at": _now_iso(),
        "dest_root": cfg.dest_root,
        "backend": cfg.backend,
        "history_db": cfg.history_db or "",
        "counts": {
            "terminal_folders": len(folders),
            "already_default_folders": len(skipped),
            "rename_folders": len(renames),
            "rename_by_top": rename_by_top,
            "renamed_history_rows_expected": sum(int(x.get("history_rows") or 0) for x in renames),
            "history_records": len(all_rows),
            "history_orphan_folders": len(history_orphan_folders),
            "file_names_checked": file_names_checked,
            "file_name_mismatches": len(file_name_mismatches),
            "loose_files": len(scan["loose_files"]),
            "unexpected_dirs": len(scan["unexpected_dirs"]),
            "hold_count": len(holds),
        },
        "skipped_folders": skipped,
        "renames": renames,
        "holds": holds,
        "file_name_mismatches": file_name_mismatches[:100],
        "history_orphan_folders": history_orphan_folders,
    }


def _write_json_atomic(path: Path, obj) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _append_jsonl(path: Path, obj: dict) -> None:
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(obj, ensure_ascii=False) + "\n")


def _log(path: Path, msg: str, console_msg: str | None = None) -> None:
    line = f"[{_now_iso()}] {msg}"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")
    print(f"[{_now_iso()}] {console_msg if console_msg is not None else msg}", flush=True)


def _parent_names(client: OpenListClient, cfg: Config, parent_rel: str) -> set[str]:
    path = f"{cfg.dest_root}/{parent_rel}"
    items = client.list_all(path, refresh=True)
    if items is None:
        raise FatalAbort(f"读取目录失败：{parent_rel}")
    return {str(x.get("name") or "") for x in items if _is_dir(x)}


def _rename_one(client: OpenListClient, cfg: Config, parent_rel: str, old_name: str, new_name: str) -> str:
    old_path = f"{cfg.dest_root}/{parent_rel}/{old_name}"
    last_exc = None
    for attempt in range(1, 4):
        try:
            client.rename(old_path, new_name)
            return "renamed"
        except Exception as exc:  # noqa: BLE001 - 需要区分不确定失败与真实失败
            last_exc = exc
            try:
                names = _parent_names(client, cfg, parent_rel)
                if new_name in names and old_name not in names:
                    return "renamed_reconciled"
            except Exception:
                pass
            if attempt < 3:
                time.sleep(min(10, 2 * attempt))
    raise last_exc if last_exc else RuntimeError(f"rename failed: {parent_rel}/{old_name}")


def execute_repair(client: OpenListClient, cfg: Config, plan: dict, run_dir: Path,
                   privacy: bool = False) -> dict:
    """按已确认 repair_plan.json 执行目录改名、回读复核并同步历史库。"""
    if plan.get("repair_version") != REPAIR_VERSION:
        raise FatalAbort(
            f"修复计划版本不兼容：repair_version={plan.get('repair_version')!r}"
            f"（当前仅支持 {REPAIR_VERSION}）；请重新生成修复预览计划"
        )
    if "backend" in plan and str(plan.get("backend")) != cfg.backend:
        raise FatalAbort("配置后端与修复计划不一致：请使用与预览相同的 backend，或重新生成修复预览计划")
    if cfg.dest_root != plan.get("dest_root"):
        if privacy:
            raise FatalAbort("配置目标根与计划不一致（详情已隐藏）")
        raise FatalAbort(f"配置目标根与计划不一致：{cfg.dest_root} != {plan.get('dest_root')}")
    plan_history_db = str(plan.get("history_db") or "")
    if plan_history_db != str(cfg.history_db or ""):
        raise FatalAbort("配置历史库路径与修复计划不一致；请使用生成预览计划时的同一配置/profile，或重新生成预览计划")
    holds = plan.get("holds") or []
    if holds:
        raise FatalAbort(f"修复计划包含 {len(holds)} 个人工复核项，拒绝执行")
    items = plan.get("renames") or []
    if not items:
        run_dir.mkdir(parents=True, exist_ok=True)
        summary: dict = {
            "completed_at": _now_iso(),
            "tool_version": __version__,
            "dest_root": cfg.dest_root,
            "status": "nothing_to_do",
            "counts": plan.get("counts") or {},
            "errors": [],
        }
        _write_json_atomic(run_dir / "repair_summary.json", summary)
        return summary

    run_dir.mkdir(parents=True, exist_ok=True)
    log_path = run_dir / "repair.log"
    actions_path = run_dir / "repair_actions.jsonl"
    state_path = run_dir / "repair_state.json"
    progress_path = run_dir / "repair_progress.json"

    state = {}
    if state_path.exists():
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except Exception:
            state = {}
    state.setdefault("started_at", _now_iso())
    state.setdefault("items", {})
    state.setdefault("history_done", False)
    state.setdefault("phase", "preflight")
    state.setdefault("errors", [])

    backup_path = ""
    if cfg.history_db and Path(cfg.history_db).exists():
        verify_history_backend_path(cfg.history_db, cfg.backend)
        backup_path = str(state.get("backup_path") or "")
        if not backup_path or not Path(backup_path).exists():
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            bp = run_dir / f"mdx_history.sqlite3.bak_pre_repair_{stamp}"
            shutil.copy2(cfg.history_db, bp)
            backup_path = str(bp)
            state["backup_path"] = backup_path
            _log(log_path, f"HISTORY backup {backup_path}",
                 "HISTORY backup（路径已隐藏）" if privacy else None)

    _log(log_path, f"START repair tool_version={__version__} dest={cfg.dest_root} items={len(items)}",
         f"START repair tool_version={__version__} items={len(items)}" if privacy else None)
    total = len(items)
    parent_cache: dict[str, set[str]] = {}
    errors: list[dict] = []

    def names_for(parent_rel: str) -> set[str]:
        if parent_rel not in parent_cache:
            parent_cache[parent_rel] = _parent_names(client, cfg, parent_rel)
        return parent_cache[parent_rel]

    state["phase"] = "renaming"
    _write_json_atomic(state_path, state)

    done_count = 0
    renamed_now = 0
    already_done = 0
    last_save = time.monotonic()

    for idx, it in enumerate(items, 1):
        folder_rel = it["folder_rel"]
        parent_rel = it["parent_rel"]
        old_name = it["old_name"]
        new_name = it["new_name"]
        prev = state["items"].get(folder_rel)
        if prev in ("renamed", "renamed_reconciled", "already_done"):
            done_count += 1
            if prev == "already_done":
                already_done += 1
            else:
                renamed_now += 1
            continue

        names = names_for(parent_rel)
        if new_name in names and old_name not in names:
            state["items"][folder_rel] = "already_done"
            already_done += 1
            done_count += 1
            _append_jsonl(actions_path, {
                "at": _now_iso(), "action": "rename_folder", "status": "already_done",
                "folder_rel": folder_rel, "old_name": old_name, "new_name": new_name,
            })
            continue
        if old_name not in names:
            reason = "both_missing" if new_name not in names else "already_done"
            if reason == "already_done":
                state["items"][folder_rel] = "already_done"
                already_done += 1
                done_count += 1
                continue
            errors.append({"folder_rel": folder_rel, "reason": reason})
            _append_jsonl(actions_path, {
                "at": _now_iso(), "action": "rename_folder", "status": "error",
                "folder_rel": folder_rel, "reason": reason,
            })
            break
        if new_name in names:
            errors.append({"folder_rel": folder_rel, "reason": "target_exists"})
            _append_jsonl(actions_path, {
                "at": _now_iso(), "action": "rename_folder", "status": "error",
                "folder_rel": folder_rel, "reason": "target_exists", "new_name": new_name,
            })
            break

        try:
            result = _rename_one(client, cfg, parent_rel, old_name, new_name)
        except Exception as exc:  # noqa: BLE001
            err_text = scrub_secrets(repr(exc), secrets=[cfg.token])
            errors.append({"folder_rel": folder_rel, "reason": "rename_failed", "error": err_text})
            _append_jsonl(actions_path, {
                "at": _now_iso(), "action": "rename_folder", "status": "error",
                "folder_rel": folder_rel, "old_name": old_name, "new_name": new_name,
                "error": err_text,
            })
            break
        names.discard(old_name)
        names.add(new_name)
        state["items"][folder_rel] = result
        done_count += 1
        renamed_now += 1
        _append_jsonl(actions_path, {
            "at": _now_iso(), "action": "rename_folder", "status": result,
            "folder_rel": folder_rel, "old_name": old_name, "new_name": new_name,
        })
        if idx == 1 or idx % 25 == 0 or idx == total or time.monotonic() - last_save >= 2.0:
            prog = {
                "phase": "renaming",
                "at": _now_iso(),
                "total": total,
                "done": done_count,
                "renamed_now": renamed_now,
                "already_done": already_done,
                "errors": len(errors),
                "current_index": idx,
            }
            _write_json_atomic(progress_path, prog)
            if idx == 1 or idx % 100 == 0 or idx == total:
                _log(log_path, f"RENAME progress {done_count}/{total} renamed={renamed_now} already={already_done} errors={len(errors)}")
            elif idx % 25 == 0:
                print(f"      repair rename {done_count}/{total} (errors={len(errors)})", flush=True)
            last_save = time.monotonic()
            _write_json_atomic(state_path, state)

    _write_json_atomic(state_path, state)
    if errors:
        state["phase"] = "error"
        state["errors"] = errors
        _write_json_atomic(state_path, state)
        _write_json_atomic(progress_path, {
            "phase": "error", "at": _now_iso(), "total": total,
            "done": done_count, "renamed_now": renamed_now, "already_done": already_done,
            "errors": errors,
        })
        summary = {
            "completed_at": _now_iso(), "tool_version": __version__, "dest_root": cfg.dest_root,
            "status": "error", "counts": plan.get("counts") or {},
            "renamed_now": renamed_now, "already_done": already_done,
            "errors": errors, "backup_path": backup_path,
        }
        _write_json_atomic(run_dir / "repair_summary.json", summary)
        return summary

    # 全部改名完成后重新列举涉及父目录，逐条回读复核（不进入各存档目录内部）。
    state["phase"] = "verifying"
    _write_json_atomic(state_path, state)
    _log(log_path, "VERIFY listing parents")
    verify_cache: dict[str, set[str]] = {}
    verify_mismatches: list[dict] = []
    for it in items:
        parent_rel = it["parent_rel"]
        if parent_rel not in verify_cache:
            verify_cache[parent_rel] = _parent_names(client, cfg, parent_rel)
        names = verify_cache[parent_rel]
        if it["new_name"] not in names or it["old_name"] in names:
            verify_mismatches.append({
                "folder_rel": it["folder_rel"],
                "new_name": it["new_name"],
                "old_name": it["old_name"],
                "new_present": it["new_name"] in names,
                "old_present": it["old_name"] in names,
            })
    if verify_mismatches:
        state["phase"] = "verify_error"
        state["errors"] = verify_mismatches[:100]
        _write_json_atomic(state_path, state)
        summary = {
            "completed_at": _now_iso(), "tool_version": __version__, "dest_root": cfg.dest_root,
            "status": "verify_error", "counts": plan.get("counts") or {},
            "renamed_now": renamed_now, "already_done": already_done,
            "verify_errors": verify_mismatches[:100], "backup_path": backup_path,
        }
        _write_json_atomic(run_dir / "repair_summary.json", summary)
        return summary

    # 历史库路径同步（幂等；成功后记录 history_done，续跑不重复更新）。
    history_updated = 0
    history_total_after = None
    if not state.get("history_done"):
        if cfg.history_db and Path(cfg.history_db).exists():
            folder_map = {
                it["folder_rel"]: f"{it['parent_rel']}/{it['new_name']}" for it in items
            }
            hist = HistoryDB(cfg.history_db, backend=cfg.backend)
            try:
                history_updated = hist.relocate_folders(folder_map, cfg.dest_root)
                history_total_after = hist.count()
            finally:
                hist.close()
            state["history_done"] = True
            state["history_updated"] = history_updated
            state["history_total_after"] = history_total_after
            _log(log_path, f"HISTORY updated={history_updated} total_after={history_total_after}")
    else:
        history_updated = int(state.get("history_updated") or 0)
        history_total_after = state.get("history_total_after")
        if cfg.history_db and Path(cfg.history_db).exists():
            hist = HistoryDB.open_existing(cfg.history_db, backend=cfg.backend)
            try:
                if hist is not None:
                    history_total_after = hist.count()
            finally:
                if hist is not None:
                    hist.close()

    state["phase"] = "done"
    _write_json_atomic(state_path, state)
    _write_json_atomic(progress_path, {
        "phase": "done", "at": _now_iso(), "total": total, "done": done_count,
        "renamed_now": renamed_now, "already_done": already_done, "errors": 0,
    })
    summary = {
        "completed_at": _now_iso(),
        "tool_version": __version__,
        "dest_root": cfg.dest_root,
        "status": "done",
        "counts": plan.get("counts") or {},
        "renamed_now": renamed_now,
        "already_done": already_done,
        "verified": True,
        "history_updated": history_updated,
        "history_total_after": history_total_after,
        "backup_path": backup_path,
        "errors": [],
    }
    _write_json_atomic(run_dir / "repair_summary.json", summary)
    _log(log_path, f"ALL DONE renamed_now={renamed_now} already_done={already_done} history_updated={history_updated}")
    return summary