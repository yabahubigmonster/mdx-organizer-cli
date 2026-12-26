"""离线自测：repair 修复计划/执行/续跑/错误路径 + CLI repair 端到端。"""
from __future__ import annotations

import contextlib
import io
import json
import tempfile
from pathlib import Path

from .. import repair as repair_mod
from ..config import REPAIR_VERSION, Config
from ..history import HistoryDB
from ..openlist import ApiError, FatalAbort, OpenListClient, RateLimiter
from ..repair import build_repair_plan, execute_repair
from .cli_support import IsolatedHome, invoke_cli, write_test_config
from .fake_openlist import FakeOpenListServer

TOKEN = "REPAIR_SECRET_TOKEN_771"


@contextlib.contextmanager
def _no_sleep():
    original = repair_mod.time

    class Proxy:
        sleeps: list[float] = []

        def sleep(self, sec):
            Proxy.sleeps.append(float(sec))

        def __getattr__(self, name):
            return getattr(original, name)

    Proxy.sleeps = []
    repair_mod.time = Proxy()
    try:
        yield Proxy.sleeps
    finally:
        repair_mod.time = original


def _cfg(url: str, history_db: str = "") -> Config:
    return Config(
        base_url=url, token=TOKEN, source_root="/盘/待整理", dest_root="/盘/已整理",
        failed_root="", exclude_names=[], history_db=history_db, spec_cache="",
        request_interval=0.1, dir_settle_seconds=0.0,
    )


def _fast_client(cfg: Config) -> OpenListClient:
    client = OpenListClient(cfg)
    client.limiter = RateLimiter(0.0)
    return client


def _row(number: str, target_name: str, folder_rel: str, *, ltx: bool = True,
         resolution: str | None = None) -> dict:
    row = {
        "number": number, "extra": "", "part": None, "size_bytes": 1000,
        "category": "LTX" if ltx else "其他", "folder_rel": folder_rel,
        "target_path": f"/盘/已整理/{folder_rel}/{target_name}",
        "target_name": target_name, "path": f"/盘/待整理/{target_name}",
        "name": target_name, "attributes": {"ltx": ltx} if ltx else {},
        "ext": Path(target_name).suffix, "resolution": resolution,
        "resolution_height": 1080 if resolution else None,
    }
    return row


def _rename_item(old_name: str, new_name: str, *, parent_rel: str = "LTX",
                 history_rows: int = 0) -> dict:
    return {
        "folder_rel": f"{parent_rel}/{old_name}", "parent_rel": parent_rel,
        "old_name": old_name, "new_name": new_name,
        "old_path": f"/盘/已整理/{parent_rel}/{old_name}",
        "new_path": f"/盘/已整理/{parent_rel}/{new_name}",
        "history_rows": history_rows,
    }


def _plan(dest_root: str = "/盘/已整理", history_db: str = "", *,
          renames: list[dict] | None = None, holds: list[dict] | None = None) -> dict:
    renames = renames or []
    return {
        "repair_version": REPAIR_VERSION, "tool_version": "test",
        "generated_at": "2026-01-01T00:00:00+08:00",
        "dest_root": dest_root, "history_db": history_db,
        "counts": {
            "terminal_folders": len(renames), "already_default_folders": 0,
            "rename_folders": len(renames), "rename_by_top": {"LTX": len(renames)},
            "renamed_history_rows_expected": sum(int(x.get("history_rows") or 0) for x in renames),
            "history_records": 0, "history_orphan_folders": 0,
            "file_names_checked": 0, "file_name_mismatches": 0,
            "loose_files": 0, "unexpected_dirs": 0, "hold_count": len(holds or []),
        },
        "skipped_folders": [], "renames": renames, "holds": holds or [],
        "file_name_mismatches": [], "history_orphan_folders": [],
    }


def _fatal(fn):
    try:
        fn()
    except FatalAbort as exc:
        return exc
    return None


def _tail_json(text: str):
    idx = text.find("\n{")
    if idx >= 0:
        return json.loads(text[idx + 1:])
    if text.lstrip().startswith("{"):
        return json.loads(text)
    return {}


class _WrapperClient:
    def __init__(self, inner):
        self.inner = inner

    def __getattr__(self, name):
        return getattr(self.inner, name)


def _run_repair_test(check):
    with tempfile.TemporaryDirectory() as td:
        base = Path(td).resolve()

        # ---------------- build_repair_plan：无历史库的各类 hold/rename 场景 ----------------
        files = {
            "/盘/已整理/LTX/ABC-123_LTX/ABC-123-LTX.mp4": 1000,
            "/盘/已整理/LTX/DEF-456-LTX/DEF-456-LTX.mp4": 1000,
            "/盘/已整理/其他/ABC/ABC-789/ABC-789.mp4": 1000,
            "/盘/已整理/其他/ABC/XYZ-001/XYZ-001.mp4": 1000,
            "/盘/已整理/LTX/UNPARSE/readme.txt": 10,
            "/盘/已整理/LTX/MIXED-001/ABC-444.mp4": 500,
            "/盘/已整理/LTX/MIXED-001/DEF-555.mp4": 500,
            "/盘/已整理/LTX/ABC-777-LTX/ABC-777-LTX.mp4": 1000,
            "/盘/已整理/LTX/ABC-777_LTX/ABC-777-LTX.mp4": 1000,
            "/盘/已整理/LTX/ABC-555_old/ABC-555-LTX.mp4": 1000,
            "/盘/已整理/LTX/ABC-555legacy/ABC-555-LTX.mp4": 1000,
            "/盘/已整理/loose.txt": 5,
            "/盘/已整理/其他/loose2.txt": 5,
            "/盘/已整理/未知目录/x.txt": 5,
            "/盘/已整理/LTX/loose3.txt": 5,
        }
        with FakeOpenListServer(files=files) as srv:
            cfg = _cfg(srv.url)
            with contextlib.redirect_stdout(io.StringIO()):
                plan = build_repair_plan(_fast_client(cfg), cfg, None)
            counts = plan["counts"]
            renames = {r["old_name"]: r for r in plan["renames"]}
            holds = plan["holds"]
            reason_counts: dict[str, int] = {}
            for h in holds:
                reason_counts[h["reason"]] = reason_counts.get(h["reason"], 0) + 1
            check(plan["repair_version"] == REPAIR_VERSION and plan["dest_root"] == "/盘/已整理"
                  and counts["terminal_folders"] == 10 and counts["already_default_folders"] == 3
                  and counts["rename_folders"] == 2 and counts["rename_by_top"] == {"LTX": 2}
                  and counts["history_records"] == 0 and counts["loose_files"] == 3
                  and counts["unexpected_dirs"] == 1 and counts["hold_count"] == len(holds),
                  f"repair 无历史库计数异常: {counts}")
            check(set(renames) == {"ABC-123_LTX", "ABC-555_old"}
                  and renames["ABC-123_LTX"]["new_name"] == "ABC-123-LTX"
                  and renames["ABC-123_LTX"]["new_path"] == "/盘/已整理/LTX/ABC-123-LTX"
                  and renames["ABC-555_old"]["new_name"] == "ABC-555-LTX",
                  f"repair 待改名目录异常: {list(renames)}")
            check(reason_counts == {
                "category_parent_mismatch": 1, "multiple_expected_folders": 1,
                "no_parseable_video_without_history": 1, "target_folder_exists": 1,
                "target_folder_collision_in_plan": 1, "loose_file": 3, "unexpected_top_dir": 1,
            }, f"repair hold 分类异常: {reason_counts}")
            collision = [h for h in holds if h["reason"] == "target_folder_collision_in_plan"][0]
            check(collision["folder_rel"] == "LTX/ABC-555legacy"
                  and collision["target_folder_rel"] == "LTX/ABC-555-LTX"
                  and collision["other"] == "LTX/ABC-555_old",
                  f"目标目录计划内冲突记录异常: {collision}")
            mismatch = [h for h in holds if h["reason"] == "category_parent_mismatch"][0]
            check(mismatch["folder_rel"] == "其他/ABC/XYZ-001"
                  and mismatch["expected_folder_rel"] == "其他/XYZ/XYZ-001",
                  f"父目录分类不匹配记录异常: {mismatch}")

        # ---------------- build_repair_plan：带历史库 + 不可读目录 + 缺失目录 ----------------
        db_path = base / "hist_plan.sqlite3"
        hist = HistoryDB(str(db_path))
        hist.record_success(_row("ABC-123", "ABC-123-LTX.mp4", "LTX/ABC-123_LTX"))
        hist.record_success(_row("OLD-001", "OLD-001-LTX.mp4", "LTX/OLD-001", resolution="1080P"))
        hist.record_success(_row("GONE-001", "GONE-001-LTX.mp4", "LTX/GONE-001"))
        hist.record_success(_row("BROKEN", "nonsense.mp4", "LTX/BROKEN", ltx=False))
        hist.close()
        files_h = {
            "/盘/已整理/LTX/ABC-123_LTX/ABC-123-LTX.mp4": 1000,
            "/盘/已整理/LTX/OLD-001/OLD-001-LTX.mp4": 1000,
            "/盘/已整理/LTX/BROKEN/nonsense.mp4": 500,
        }

        def _unread_hook(path, body):
            if path == "/api/fs/list" and body.get("path") == "/盘/已整理/LTX/UNREAD":
                return 200, {"code": 500, "message": "object not found", "data": None}
            return None

        with FakeOpenListServer(files=files_h, dirs=["/盘/已整理/LTX/UNREAD"]) as srv:
            srv.fail_hook = _unread_hook
            cfg = _cfg(srv.url, str(db_path))
            hist_ro = HistoryDB.open_existing(db_path)
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    plan_h = build_repair_plan(_fast_client(cfg), cfg, hist_ro)
            finally:
                hist_ro.close()
            counts = plan_h["counts"]
            renames = {r["old_name"]: r for r in plan_h["renames"]}
            reasons: dict[str, int] = {}
            for h in plan_h["holds"]:
                reasons[h["reason"]] = reasons.get(h["reason"], 0) + 1
            check(counts["terminal_folders"] == 4 and counts["rename_folders"] == 2
                  and counts["history_records"] == 4 and counts["history_orphan_folders"] == 1
                  and counts["file_names_checked"] == 4 and counts["file_name_mismatches"] == 2
                  and plan_h["history_orphan_folders"] == ["LTX/GONE-001"],
                  f"repair 历史库模式计数异常: {counts}")
            check(set(renames) == {"ABC-123_LTX", "OLD-001"}
                  and renames["ABC-123_LTX"]["history_rows"] == 1
                  and renames["OLD-001"]["history_rows"] == 1
                  and counts["renamed_history_rows_expected"] == 2,
                  f"repair 历史库模式待改名异常: {renames}")
            check(reasons == {
                "folder_unreadable": 1, "expected_folder_unknown": 1,
                "history_folder_missing_in_archive": 1, "file_name_not_default": 2,
            }, f"repair 历史库模式 hold 分类异常: {reasons}")
            mism = {(m["current"], m["expected"]) for m in plan_h["file_name_mismatches"]}
            check(("OLD-001-LTX.mp4", "OLD-001-LTX-1080P.mp4") in mism
                  and ("nonsense.mp4", "BROKEN.mp4") in mism,
                  f"文件名校验异常: {plan_h['file_name_mismatches']}")

        # 目录读取失败/已整理根不存在
        with FakeOpenListServer(dirs=["/盘/已整理/其他/ABC", "/盘/已整理/其他/空前缀"]) as srv:
            cfg = _cfg(srv.url)

            def _hook(path, body):
                if path != "/api/fs/list":
                    return None
                target = body.get("path")
                if target == "/盘/已整理/其他/ABC":
                    return 200, {"code": 500, "message": "object not found", "data": None}
                if target == "/盘/已整理/其他/空前缀":
                    return 200, {"code": 500, "message": "object not found", "data": None}
                return None

            srv.fail_hook = _hook
            exc = _fatal(lambda: build_repair_plan(_fast_client(cfg), cfg, None))
            check(exc is not None and "读取目录失败：其他/ABC" in str(exc),
                  f"其他/<前缀> 读取失败应 FatalAbort: {exc!r}")

            # 其他根下直接是文件 → loose_file；缺失“其他”目录读取失败单独场景
        with FakeOpenListServer(dirs=["/盘/已整理/其他"]) as srv:
            cfg = _cfg(srv.url)
            srv.fail_hook = lambda p, b: (
                200, {"code": 500, "message": "object not found", "data": None}
            ) if p == "/api/fs/list" and b.get("path") == "/盘/已整理/其他" else None
            exc = _fatal(lambda: build_repair_plan(_fast_client(cfg), cfg, None))
            check(exc is not None and "读取目录失败：其他" in str(exc),
                  f"其他 目录读取失败应 FatalAbort: {exc!r}")

        with FakeOpenListServer(dirs=["/盘/已整理/LTX"]) as srv:
            cfg = _cfg(srv.url)
            srv.fail_hook = lambda p, b: (
                200, {"code": 500, "message": "object not found", "data": None}
            ) if p == "/api/fs/list" and b.get("path") == "/盘/已整理/LTX" else None
            exc = _fatal(lambda: build_repair_plan(_fast_client(cfg), cfg, None))
            check(exc is not None and "读取目录失败：LTX" in str(exc),
                  f"分类目录读取失败应 FatalAbort: {exc!r}")

        with FakeOpenListServer(dirs=["/盘/已整理"]) as srv:
            cfg = _cfg(srv.url)
            srv.fail_hook = lambda p, b: (
                200, {"code": 500, "message": "object not found", "data": None}
            ) if p == "/api/fs/list" and b.get("path") == "/盘/已整理" else None
            exc = _fatal(lambda: build_repair_plan(_fast_client(cfg), cfg, None))
            check(exc is not None and "已整理根目录不存在" in str(exc),
                  f"已整理根不存在应 FatalAbort: {exc!r}")

        # ---------------- execute_repair：成功 + 续跑 + 已提前完成 + 校验失败 ----------------
        db_path2 = base / "hist_exec.sqlite3"
        files_exec = {"/盘/已整理/LTX/ABC-123_LTX/ABC-123-LTX.mp4": 1000}
        with FakeOpenListServer(files=files_exec) as srv:
            cfg = _cfg(srv.url, str(db_path2))
            client = _fast_client(cfg)
            hist = HistoryDB(str(db_path2))
            hist.record_success(_row("ABC-123", "ABC-123-LTX.mp4", "LTX/ABC-123_LTX"))
            hist.close()
            hist_ro = HistoryDB.open_existing(db_path2)
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    plan = build_repair_plan(client, cfg, hist_ro)
            finally:
                hist_ro.close()
            run_dir = base / "run_ok"
            with contextlib.redirect_stdout(io.StringIO()):
                summary = execute_repair(client, cfg, plan, run_dir)
            nodes = srv.snapshot_nodes()
            check(summary["status"] == "done" and summary["renamed_now"] == 1
                  and summary["already_done"] == 0 and summary["verified"] is True
                  and summary["history_updated"] == 1 and summary["history_total_after"] == 1
                  and summary["errors"] == []
                  and "/盘/已整理/LTX/ABC-123-LTX/ABC-123-LTX.mp4" in nodes
                  and "/盘/已整理/LTX/ABC-123_LTX" not in nodes,
                  f"execute_repair 成功路径异常: {summary} nodes={sorted(nodes)}")
            bp = Path(summary["backup_path"])
            check(bp.exists() and "bak_pre_repair" in bp.name
                  and (run_dir / "repair_summary.json").exists()
                  and (run_dir / "repair_state.json").exists()
                  and (run_dir / "repair_progress.json").exists()
                  and (run_dir / "repair.log").exists()
                  and (run_dir / "repair_actions.jsonl").exists(),
                  "execute_repair 应生成备份与运行目录文件")
            actions = [json.loads(x) for x in
                       (run_dir / "repair_actions.jsonl").read_text(encoding="utf-8").splitlines() if x]
            check(actions and actions[0]["status"] == "renamed"
                  and actions[0]["old_name"] == "ABC-123_LTX"
                  and actions[0]["new_name"] == "ABC-123-LTX",
                  f"repair_actions.jsonl 内容异常: {actions}")
            state = json.loads((run_dir / "repair_state.json").read_text(encoding="utf-8"))
            check(state.get("phase") == "done" and state.get("history_done") is True
                  and state["items"].get("LTX/ABC-123_LTX") == "renamed"
                  and state.get("backup_path") == str(bp),
                  f"repair_state 异常: {state}")
            hist_chk = HistoryDB.open_existing(db_path2)
            try:
                recs = hist_chk.all_records()
            finally:
                hist_chk.close()
            check(len(recs) == 1 and recs[0]["folder_rel"] == "LTX/ABC-123-LTX"
                  and recs[0]["target_path"] == "/盘/已整理/LTX/ABC-123-LTX/ABC-123-LTX.mp4",
                  f"执行后历史库应同步目录与目标路径: {recs}")

            # 续跑：已改名记录不再重复 rename，备份沿用首次
            srv.reset_requests()
            with contextlib.redirect_stdout(io.StringIO()):
                again = execute_repair(client, cfg, plan, run_dir)
            check(again["status"] == "done" and again["renamed_now"] == 1
                  and again["history_updated"] == 1 and again["verified"] is True
                  and again["backup_path"] == str(bp)
                  and "/api/fs/rename" not in srv.request_paths(),
                  f"execute_repair 续跑异常: {again} reqs={srv.request_paths()}")

        # 已提前完成：云端已是新目录名
        with FakeOpenListServer(files={"/盘/已整理/LTX/ABC-123-LTX/ABC-123-LTX.mp4": 1000}) as srv:
            cfg = _cfg(srv.url)
            client = _fast_client(cfg)
            plan = _plan(renames=[_rename_item("ABC-123_LTX", "ABC-123-LTX")])
            run_dir = base / "run_already"
            with contextlib.redirect_stdout(io.StringIO()):
                summary = execute_repair(client, cfg, plan, run_dir)
            state = json.loads((run_dir / "repair_state.json").read_text(encoding="utf-8"))
            check(summary["status"] == "done" and summary["already_done"] == 1
                  and summary["renamed_now"] == 0 and summary["verified"] is True
                  and state["items"].get("LTX/ABC-123_LTX") == "already_done",
                  f"execute_repair 已提前完成路径异常: {summary} state={state}")
            actions = [json.loads(x) for x in
                       (run_dir / "repair_actions.jsonl").read_text(encoding="utf-8").splitlines() if x]
            check(actions and actions[0]["status"] == "already_done", f"已提前完成动作记录异常: {actions}")

        # nothing_to_do
        with FakeOpenListServer(dirs=["/盘/已整理/LTX"]) as srv:
            cfg = _cfg(srv.url)
            plan = _plan(renames=[])
            run_dir = base / "run_nothing"
            summary = execute_repair(_fast_client(cfg), cfg, plan, run_dir)
            check(summary["status"] == "nothing_to_do" and summary["errors"] == []
                  and (run_dir / "repair_summary.json").exists(),
                  f"nothing_to_do 路径异常: {summary}")

        # 计划校验拒绝
        with FakeOpenListServer(dirs=["/盘/已整理/LTX"]) as srv:
            cfg = _cfg(srv.url)
            client = _fast_client(cfg)
            bad_ver = _plan(renames=[])
            bad_ver["repair_version"] = 999
            exc = _fatal(lambda: execute_repair(client, cfg, bad_ver, base / "r_v"))
            check(exc is not None and "版本不兼容" in str(exc),
                  f"repair_version 不兼容应拒绝: {exc!r}")

            priv_ver = _plan(renames=[])
            priv_ver["repair_version"] = 999
            exc = _fatal(lambda: execute_repair(client, cfg, priv_ver, base / "r_vp", privacy=True))
            check(exc is not None and "版本不兼容" in str(exc),
                  f"隐私模式版本不兼容仍应拒绝执行: {exc!r}")

            other_cfg = Config(
                base_url=srv.url, token=TOKEN, source_root="/盘/待整理", dest_root="/盘/别的根",
                failed_root="", exclude_names=[], history_db="", spec_cache="",
                request_interval=0.1, dir_settle_seconds=0.0,
            )
            plan = _plan(dest_root="/盘/已整理", renames=[])
            exc = _fatal(lambda: execute_repair(client, other_cfg, plan, base / "r_d"))
            check(exc is not None and "目标根" in str(exc) and "不一致" in str(exc),
                  f"dest_root 不一致应拒绝: {exc!r}")
            exc = _fatal(lambda: execute_repair(client, other_cfg, plan, base / "r_dp", privacy=True))
            check(exc is not None and "详情已隐藏" in str(exc),
                  f"隐私模式目标根不一致应隐藏细节: {exc!r}")

            plan_hdiff = _plan(history_db=str(base / "a.sqlite3"), renames=[])
            cfg_h = _cfg(srv.url, str(base / "b.sqlite3"))
            exc = _fatal(lambda: execute_repair(client, cfg_h, plan_hdiff, base / "r_h"))
            check(exc is not None and "历史库" in str(exc),
                  f"历史库路径不一致应拒绝: {exc!r}")

            plan_holds = _plan(renames=[], holds=[{"folder_rel": "LTX/X", "reason": "loose_file"}])
            exc = _fatal(lambda: execute_repair(client, cfg, plan_holds, base / "r_holds"))
            check(exc is not None and "人工复核" in str(exc),
                  f"含 hold 的计划应拒绝执行: {exc!r}")

        # 错误路径：both_missing / target_exists / rename_failed / renamed_reconciled / verify_error
        with FakeOpenListServer(dirs=["/盘/已整理/LTX"]) as srv:
            cfg = _cfg(srv.url)
            client = _fast_client(cfg)
            plan = _plan(renames=[_rename_item("ABC-123_LTX", "ABC-123-LTX")])
            run_dir = base / "r_missing"
            with contextlib.redirect_stdout(io.StringIO()):
                summary = execute_repair(client, cfg, plan, run_dir)
            check(summary["status"] == "error"
                  and summary["errors"] == [{"folder_rel": "LTX/ABC-123_LTX", "reason": "both_missing"}],
                  f"both_missing 异常: {summary}")
            actions = [json.loads(x) for x in
                       (run_dir / "repair_actions.jsonl").read_text(encoding="utf-8").splitlines() if x]
            check(actions and actions[0]["status"] == "error" and actions[0]["reason"] == "both_missing",
                  "both_missing 应记录错误动作")
            state = json.loads((run_dir / "repair_state.json").read_text(encoding="utf-8"))
            check(state.get("phase") == "error" and state.get("errors"), f"both_missing 状态异常: {state}")

        with FakeOpenListServer(dirs=["/盘/已整理/LTX/ABC-123_LTX", "/盘/已整理/LTX/ABC-123-LTX"]) as srv:
            cfg = _cfg(srv.url)
            plan = _plan(renames=[_rename_item("ABC-123_LTX", "ABC-123-LTX")])
            with contextlib.redirect_stdout(io.StringIO()):
                summary = execute_repair(_fast_client(cfg), cfg, plan, base / "r_exists")
            check(summary["status"] == "error"
                  and summary["errors"][0]["reason"] == "target_exists",
                  f"target_exists 异常: {summary}")

        with FakeOpenListServer(dirs=["/盘/已整理/LTX/ABC-123_LTX"]) as srv:
            cfg = _cfg(srv.url)
            inner = _fast_client(cfg)

            class _FailRename(_WrapperClient):
                def rename(self, path, new_name):
                    raise ApiError("500", f"rename denied token={TOKEN}")

            plan = _plan(renames=[_rename_item("ABC-123_LTX", "ABC-123-LTX")])
            run_dir = base / "r_fail"
            with _no_sleep() as sleeps:
                with contextlib.redirect_stdout(io.StringIO()):
                    summary = execute_repair(_FailRename(inner), cfg, plan, run_dir)
            check(summary["status"] == "error"
                  and summary["errors"][0]["reason"] == "rename_failed"
                  and TOKEN not in json.dumps(summary, ensure_ascii=False)
                  and "***" in json.dumps(summary, ensure_ascii=False)
                  and sleeps == [2, 4],
                  f"rename_failed 异常/脱敏/退避异常: {summary} sleeps={sleeps}")

        with FakeOpenListServer(dirs=["/盘/已整理/LTX/ABC-123_LTX"]) as srv:
            cfg = _cfg(srv.url)
            inner = _fast_client(cfg)

            class _Reconcile(_WrapperClient):
                def rename(self, path, new_name):
                    self.inner.rename(path, new_name)
                    raise RuntimeError(f"timeout token={TOKEN}")

            plan = _plan(renames=[_rename_item("ABC-123_LTX", "ABC-123-LTX")])
            run_dir = base / "r_recon"
            with _no_sleep() as sleeps:
                with contextlib.redirect_stdout(io.StringIO()):
                    summary = execute_repair(_Reconcile(inner), cfg, plan, run_dir)
            state = json.loads((run_dir / "repair_state.json").read_text(encoding="utf-8"))
            check(summary["status"] == "done" and summary["renamed_now"] == 1
                  and summary["verified"] is True and summary["errors"] == []
                  and state["items"].get("LTX/ABC-123_LTX") == "renamed_reconciled"
                  and sleeps == [],
                  f"renamed_reconciled 路径异常: {summary} state={state} sleeps={sleeps}")

        with FakeOpenListServer(dirs=["/盘/已整理/LTX/ABC-123_LTX"]) as srv:
            cfg = _cfg(srv.url)
            inner = _fast_client(cfg)

            class _NoopRename(_WrapperClient):
                def rename(self, path, new_name):
                    return {}

            plan = _plan(renames=[_rename_item("ABC-123_LTX", "ABC-123-LTX")])
            run_dir = base / "r_verify"
            with contextlib.redirect_stdout(io.StringIO()):
                summary = execute_repair(_NoopRename(inner), cfg, plan, run_dir)
            verrs = summary.get("verify_errors") or []
            state = json.loads((run_dir / "repair_state.json").read_text(encoding="utf-8"))
            check(summary["status"] == "verify_error" and summary["renamed_now"] == 1
                  and len(verrs) == 1 and verrs[0]["new_present"] is False
                  and verrs[0]["old_present"] is True
                  and state.get("phase") == "verify_error",
                  f"verify_error 路径异常: {summary} state={state}")

        # 历史库文件不存在：正常完成但 backup 为空
        with FakeOpenListServer(dirs=["/盘/已整理/LTX/ABC-123_LTX"]) as srv:
            no_hist = str((base / "no_such_hist.sqlite3").resolve())
            cfg = _cfg(srv.url, no_hist)
            plan = _plan(history_db=no_hist,
                         renames=[_rename_item("ABC-123_LTX", "ABC-123-LTX")])
            with contextlib.redirect_stdout(io.StringIO()):
                summary = execute_repair(_fast_client(cfg), cfg, plan, base / "r_nohist")
            check(summary["status"] == "done" and summary["backup_path"] == ""
                  and summary["history_updated"] == 0,
                  f"无历史库文件路径异常: {summary}")


def _run_repair_cli_test(check):
    token = "REPAIR_CLI_TOKEN_582"
    with tempfile.TemporaryDirectory() as td, IsolatedHome(Path(td) / "home"):
        base = Path(td).resolve()
        # 场景 A：隐私模式预览 + 执行文本输出（含历史库备份提示）
        hist_a = base / "hist_a.sqlite3"
        h = HistoryDB(str(hist_a))
        h.record_success(_row("ABC-123", "ABC-123-LTX.mp4", "LTX/ABC-123_LTX"))
        h.close()
        with FakeOpenListServer(files={"/盘/已整理/LTX/ABC-123_LTX/ABC-123-LTX.mp4": 1000}) as srv:
            cfg = base / "cfg_a.json"
            write_test_config(cfg, base, srv.url, token, history_db=str(hist_a),
                              probe_specs=False, request_interval=0.1, dir_settle_seconds=0.0)
            rdir = base / "run_a"
            rc, out, err, _ = invoke_cli(["repair", "--config", str(cfg), "--run-dir", str(rdir), "--privacy"])
            plan = json.loads((rdir / "repair_plan.json").read_text(encoding="utf-8"))
            check(rc == 0 and "修复计划已生成" in out and "已整理根：已隐藏" in out
                  and "待改名：1 个" in out and "人工复核项：0 个" in out
                  and "ABC-123" not in out and "/盘" not in out and token not in out
                  and plan.get("privacy") is True and plan["dest_root"] == "/盘/已整理"
                  and (rdir / "report.md").exists()
                  and not srv.write_requests(),
                  f"repair 隐私预览异常: rc={rc} out={out[:400]!r} err={err[:200]!r}")
            rc, out, err, _ = invoke_cli(["repair", "--yes", "--run-dir", str(rdir), "--config", str(cfg)])
            check(rc == 0 and "修复运行目录：" in out and "状态：done" in out
                  and "本次改名：1 个" in out and "历史库更新：1 条" in out
                  and "复核：所有新目录名已回读确认" in out
                  and "历史库备份：路径已隐藏" in out and "完整明细报告：" in out
                  and "ABC-123" not in out and "/盘" not in out and token not in out,
                  f"repair 隐私执行文本异常: rc={rc} out={out[:500]!r} err={err[:300]!r}")
            check("/盘/已整理/LTX/ABC-123-LTX/ABC-123-LTX.mp4" in srv.snapshot_nodes(),
                  "repair 执行应实际改名目录")

        # 场景 B：非隐私预览（文本 + JSON）+ 执行文本 + 续跑 JSON
        with FakeOpenListServer(files={"/盘/已整理/LTX/DEF-456_LTX/DEF-456-LTX.mp4": 1000}) as srv:
            cfg = base / "cfg_b.json"
            write_test_config(cfg, base, srv.url, token, history_db="off",
                              probe_specs=False, request_interval=0.1, dir_settle_seconds=0.0)
            rdir = base / "run_b"
            rc, out, err, _ = invoke_cli(["repair", "--config", str(cfg), "--run-dir", str(rdir)])
            check(rc == 0 and "修复计划已生成" in out and "已整理根：/盘/已整理" in out
                  and "待改名：1 个" in out
                  and "本命令只读预览" in out and not srv.write_requests(),
                  f"repair 非隐私预览文本异常: rc={rc} out={out[:400]!r} err={err[:200]!r}")
            rc, out, err, _ = invoke_cli(["repair", "--config", str(cfg), "--run-dir", str(rdir), "--json"])
            doc = json.loads(out) if rc == 0 else {}
            check(rc == 0 and doc.get("privacy") is False and doc.get("counts", {}).get("rename_folders") == 1
                  and doc.get("holds") == [] and str(rdir) in str(doc.get("run_dir")),
                  f"repair 非隐私预览 JSON 异常: rc={rc} out={out[:300]!r}")
            rc, out, err, _ = invoke_cli(["repair", "--yes", "--run-dir", str(rdir), "--config", str(cfg)])
            check(rc == 0 and "修复运行目录：" in out and "状态：done" in out
                  and "复核：所有新目录名已回读确认" in out
                  and "/盘/已整理/LTX/DEF-456-LTX/DEF-456-LTX.mp4" in srv.snapshot_nodes(),
                  f"repair 非隐私执行文本异常: rc={rc} out={out[:500]!r} err={err[:300]!r}")
            rc, out, err, _ = invoke_cli(["repair", "--yes", "--run-dir", str(rdir),
                                          "--config", str(cfg), "--json"])
            again = _tail_json(out) if rc == 0 else {}
            check(rc == 0 and again.get("status") == "done" and again.get("renamed_now") == 1
                  and again.get("dest_root") == "/盘/已整理" and again.get("errors") == [],
                  f"repair 续跑 JSON 异常: rc={rc} out={out[:300]!r} err={err[:200]!r}")

            # 计划校验与异常分支（经由 cli.main）
            rc, out, err, _ = invoke_cli(["repair", "--yes", "--config", str(cfg)])
            check(rc == 2 and "--run-dir" in err, f"repair --yes 缺 run-dir 应返回 2: rc={rc} err={err!r}")
            rc, out, err, _ = invoke_cli(["repair", "--yes", "--run-dir", str(base / "nope"), "--config", str(cfg)])
            check(rc == 2 and "修复计划不存在" in err, f"repair 计划不存在应返回 2: rc={rc} err={err!r}")

            plan_path = rdir / "repair_plan.json"
            orig = json.loads(plan_path.read_text(encoding="utf-8"))
            for mutate, needle, priv in [
                ({"repair_version": 123}, "版本不兼容", False),
                ({"dest_root": "/盘/别的"}, "目标根与计划不一致", False),
                ({"history_db": str(base / "x.sqlite3")}, "历史库与修复计划不一致", False),
            ]:
                bad = dict(orig)
                bad.update(mutate)
                plan_path.write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")
                rc, out, err, _ = invoke_cli(["repair", "--yes", "--run-dir", str(rdir), "--config", str(cfg)])
                check(rc == 2 and needle in err, f"repair 篡改计划({mutate}) 应拒绝: rc={rc} err={err!r}")
            bad = dict(orig)
            bad["repair_version"] = 123
            bad["privacy"] = True
            plan_path.write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")
            rc, out, err, _ = invoke_cli(["repair", "--yes", "--run-dir", str(rdir), "--config", str(cfg)])
            check(rc == 2 and "详情已隐藏" in err and "123" not in err,
                  f"repair 隐私模式版本错误应隐藏细节: rc={rc} err={err!r}")

            bad = dict(orig)
            bad["holds"] = [{"folder_rel": "LTX/X", "reason": "loose_file"}]
            plan_path.write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")
            rc, out, err, _ = invoke_cli(["repair", "--yes", "--run-dir", str(rdir), "--config", str(cfg)])
            check(rc == 1 and "中止" in err and "人工复核" in err,
                  f"repair 含 hold 执行应中止返回 1: rc={rc} err={err!r}")