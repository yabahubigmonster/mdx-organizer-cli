"""离线自测：RunDirLock 互斥与 scanner 扫描边界。"""
from __future__ import annotations

import tempfile
import threading
from pathlib import Path

from ..config import CATEGORY_DIRS, Config
from ..locking import RunDirLock
from ..openlist import FatalAbort
from ..scanner import fetch_folder_files, scan_ltx_root, scan_sources, scan_target_parents
from .support import _MockClient


def _fatal(fn):
    try:
        fn()
    except FatalAbort as exc:
        return exc
    return None


def _run_locking_test(check):
    with tempfile.TemporaryDirectory() as td:
        run_dir = Path(td) / "nested" / "run"
        lock_path = run_dir / "apply.lock"
        lk1 = RunDirLock(run_dir, "apply.lock")
        lk2 = RunDirLock(run_dir, "apply.lock")
        check(not lock_path.exists(), "加锁前不应提前创建锁文件")
        lk2.release()  # 未加锁时 release 应为安全空操作
        check(lk1.acquire() is lk1 and lock_path.exists() and run_dir.is_dir(),
              "acquire 应创建目录与锁文件并返回自身")
        check(lk1.acquire() is lk1, "同一对象重复 acquire 应幂等")
        exc = _fatal(lk2.acquire)
        check(exc is not None and "进程锁" in str(exc),
              f"并发第二个句柄应被拒绝: {exc!r}")
        check(lk1._fh is not None, "被拒绝不应影响持有者")

        # 不同锁文件名互不阻塞
        other = RunDirLock(run_dir, "repair.lock").acquire()
        check(other._fh is not None, "不同锁文件名应可同时持有")
        other.release()
        other.release()

        # 线程竞争：阻塞期间其它线程拿不到锁，释放后可获取
        results: list[object] = []

        def worker():
            lk = RunDirLock(run_dir, "apply.lock")
            exc2 = _fatal(lk.acquire)
            results.append(exc2)
            if exc2 is None:
                lk.release()

        t = threading.Thread(target=worker)
        t.start()
        t.join(timeout=5)
        check(len(results) == 1 and isinstance(results[0], FatalAbort),
              f"持锁期间线程应获得 FatalAbort: {results!r}")

        lk1.release()
        lk1.release()
        check(lk1._fh is None and not lock_path.exists(), "release 后应清理句柄并删除锁文件")
        lk2.acquire()
        check(lk2._fh is not None and lock_path.exists(), "释放后第二个句柄应可获取锁")
        lk2.release()
        check(not lock_path.exists(), "第二次 release 后锁文件也应被删除")

        # 上下文管理器：异常退出也释放
        with RunDirLock(run_dir, "ctx.lock") as held:
            check(isinstance(held, RunDirLock) and held._fh is not None, "上下文应返回已加锁对象")
            exc3 = _fatal(RunDirLock(run_dir, "ctx.lock").acquire)
            check(exc3 is not None, "上下文持锁期间其它句柄应被拒绝")
        after = RunDirLock(run_dir, "ctx.lock").acquire()
        after.release()
        check(not (run_dir / "ctx.lock").exists(), "正常退出后 ctx.lock 不应残留")
        check(not list(run_dir.glob("*.lock")), "释放后运行目录不应残留任何锁文件")


class _SizeMock(_MockClient):
    def list_all(self, path, refresh=True, per_page=1000):
        if path == "/盘/源":
            return [
                {"name": "bad.mp4", "is_dir": False, "size": "oops"},
                {"name": "good.mp4", "is_dir": False, "size": 5},
                {"name": "none.mp4", "is_dir": False, "size": None},
                {"name": "strnum.mp4", "is_dir": False, "size": "12"},
            ]
        return super().list_all(path, refresh=refresh, per_page=per_page)


class _UnreadMock(_MockClient):
    def list_all(self, path, refresh=True, per_page=1000):
        if path == "/盘/源/坏目录":
            return None
        if path == "/盘/源":
            return [
                {"name": "坏目录", "is_dir": True, "size": 0},
                {"name": "ok.mp4", "is_dir": False, "size": 3},
            ]
        return []


class _MissingMock(_MockClient):
    def list_all(self, path, refresh=True, per_page=1000):
        return None


def _run_scanner_test(check):
    cfg = Config(
        source_root="/盘/源", dest_root="/盘/目标", failed_root="",
        exclude_names=["@eaDir", "私密"], history_db="off", spec_cache="off",
        dir_settle_seconds=0.0,
    )
    files = {
        "/盘/源/ABC-123.mp4": 100,
        "/盘/源/子目录/DEF-456.mp4": 200,
        "/盘/源/子目录/更深/GHI-789.mp4": 300,
        "/盘/源/@eaDir/x.jpg": 10,
        "/盘/源/子目录/@eaDir/y.jpg": 10,
        "/盘/源/子目录/私密/z.mp4": 20,
        "/盘/源/子目录/更深/空文件.mp4": 0,
    }
    snap = scan_sources(_MockClient(cfg, files), cfg)
    rels = sorted(f["rel_path"] for f in snap["files"])
    check(rels == ["ABC-123.mp4", "子目录/@eaDir/y.jpg", "子目录/DEF-456.mp4",
                   "子目录/更深/GHI-789.mp4", "子目录/更深/空文件.mp4", "子目录/私密/z.mp4"]
          and snap["file_count"] == 6 and snap["total_bytes"] == 630 and snap["errors"] == []
          and snap["excluded_seen"] == ["@eaDir"],
          f"scan_sources 基础扫描异常: rels={rels} count={snap['file_count']} "
          f"bytes={snap['total_bytes']} excluded={snap['excluded_seen']}")
    # 排除项仅作用于各根目录的直接子项；嵌套同名目录不排除、也不记入 excluded_seen
    dirs = {(d["path"], d["depth"]) for d in snap["source_dirs"]}
    check(dirs == {("/盘/源/子目录", 1), ("/盘/源/子目录/@eaDir", 2),
                   ("/盘/源/子目录/更深", 2), ("/盘/源/子目录/私密", 2)},
          f"scan_sources 子目录集合异常: {dirs}")
    by_name = {f["name"]: f for f in snap["files"]}
    check(by_name["DEF-456.mp4"]["parent"] == "/盘/源/子目录"
          and by_name["DEF-456.mp4"]["path"] == "/盘/源/子目录/DEF-456.mp4"
          and by_name["DEF-456.mp4"]["size"] == 200,
          f"scan_sources 文件字段异常: {by_name['DEF-456.mp4']}")
    check(snap["source_root"] == "/盘/源" and snap["dest_root"] == "/盘/目标"
          and snap["ltx_root"] == "/盘/目标/LTX" and snap["exclude_names"] == ["@eaDir", "私密"],
          "scan_sources 元信息字段异常")

    # 源目录不存在
    cfg_missing = Config(source_root="/盘/不存在源", dest_root="/盘/目标", history_db="off", spec_cache="off")
    exc = _fatal(lambda: scan_sources(_MissingMock(cfg_missing, {}), cfg_missing))
    check(exc is not None and "源目录不存在" in str(exc), f"源目录不存在应 FatalAbort: {exc!r}")

    # 非法 size 容错为 0
    size_snap = scan_sources(_SizeMock(cfg, {}), cfg)
    sizes = {f["name"]: f["size"] for f in size_snap["files"]}
    check(sizes == {"bad.mp4": 0, "good.mp4": 5, "none.mp4": 0, "strnum.mp4": 12}
          and size_snap["total_bytes"] == 17,
          f"非法 size 应容错为 0: {sizes} total={size_snap['total_bytes']}")

    # 子目录读取失败记入 errors 而不中断
    unread = scan_sources(_UnreadMock(cfg, {}), cfg)
    check(unread["errors"] == ["目录读取失败：/盘/源/坏目录"]
          and [f["name"] for f in unread["files"]] == ["ok.mp4"]
          and {d["name"] for d in unread["source_dirs"]} == {"坏目录"},
          f"子目录读取失败处理异常: {unread}")

    # 旧兼容模式：仅 temp_root 时 source=dest 同根，跳过分类目录
    leg_cfg = Config(temp_root="/盘/根", exclude_names=["@eaDir"], history_db="off", spec_cache="off",
                     dir_settle_seconds=0.0)
    leg_files = {
        "/盘/根/合集A/ABC-123/ABC-123.mp4": 100,
        "/盘/根/其他/LTX/DEF-456/DEF-456.mp4": 200,
        "/盘/根/LTX/DEF-456/DEF-456.mp4": 200,
        "/盘/根/待办.mp4": 50,
        "/盘/根/@eaDir/pic.jpg": 1,
    }
    leg = scan_sources(_MockClient(leg_cfg, leg_files), leg_cfg)
    leg_names = sorted(f["rel_path"] for f in leg["files"])
    check(leg_names == ["合集A/ABC-123/ABC-123.mp4", "待办.mp4"]
          and leg["dest_root"] == "/盘/根" and leg["temp_root"] == "/盘/根"
          and leg["excluded_seen"] == ["@eaDir"] and leg["total_bytes"] == 150,
          f"旧同根模式扫描异常: names={leg_names} excluded={leg['excluded_seen']}")

    # scan_target_parents / fetch_folder_files / scan_ltx_root
    target_files = {
        "/盘/目标/其他/ABC/旧档/ABC-123.mp4": 10,
        "/盘/目标/LTX/ABC-123/ABC-123.mp4": 20,
        "/盘/目标/LTX/root.txt": 5,
        "/盘/目标/LTX/EMPTY": None,
    }
    client = _MockClient(cfg, target_files)
    parents = scan_target_parents(client, cfg, ["LTX", "其他/ABC", "其他/ABC", "/其他/XYZ/", ""])
    check(parents["dest_root"] == "/盘/目标" and parents["category_dirs"] == list(CATEGORY_DIRS)
          and sorted(parents["parents"]) == ["LTX", "其他/ABC", "其他/XYZ"],
          f"scan_target_parents 结构异常: {parents}")
    check(parents["parents"]["LTX"]["exists"] is True
          and parents["parents"]["LTX"]["items"]["ABC-123"] == {
              "is_dir": True, "size": 20, "modified": None}
          and parents["parents"]["其他/ABC"]["items"]["旧档"] == {
              "is_dir": True, "size": 10, "modified": None}
          and parents["parents"]["其他/XYZ"] == {"exists": False, "items": {}},
          f"scan_target_parents 内容异常: {parents['parents']}")

    folder = fetch_folder_files(client, cfg, "其他/ABC/旧档")
    check(folder == {"ABC-123.mp4": {"size": 10, "is_dir": False, "modified": None}},
          f"fetch_folder_files 存在目录映射异常: {folder}")
    check(fetch_folder_files(client, cfg, "其他/ABC/不存在") is None,
          "fetch_folder_files 不存在目录应返回 None")

    ltx = scan_ltx_root(client, cfg)
    check(ltx["exists"] is True and ltx["folder_count"] == 2 and ltx["total_bytes"] == 25
          and ltx["folders"]["ABC-123"]["size"] == 20
          and ltx["folders"]["EMPTY"]["size"] == 0
          and ltx["root_files"] == [{"name": "root.txt", "size": 5, "modified": None}],
          f"scan_ltx_root 存在目录结果异常: {ltx}")
    cfg_no_ltx = Config(source_root="/盘/源", dest_root="/盘/空目标", history_db="off", spec_cache="off")
    empty = scan_ltx_root(_MockClient(cfg_no_ltx, {}), cfg_no_ltx)
    check(empty == {"folders": {}, "root_files": [], "folder_count": 0,
                    "total_bytes": 0, "exists": False},
          f"scan_ltx_root 不存在目录结果异常: {empty}")