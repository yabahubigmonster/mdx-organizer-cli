"""离线自测：history 额外语义（损坏/迁移/回填/迁移目录/重置）与 history CLI 命令。"""
from __future__ import annotations

import json
import sqlite3
import tempfile
from pathlib import Path

from ..history import (
    HistoryDB,
    identity_key,
    prepare_history_dest_change,
    reset_history_db,
)
from .cli_support import IsolatedHome, invoke_cli, write_test_config
from .fake_openlist import FakeOpenListServer

TOKEN = "HIST_SECRET_TOKEN_8x3k"
GIB = 1024 ** 3


def _raises(fn, exc_type):
    try:
        fn()
    except exc_type as exc:
        return exc
    return None


def _db_count(path):
    h = HistoryDB.open_existing(path)
    if h is None:
        return 0
    try:
        return h.count()
    finally:
        h.close()


def _db_record(path, key):
    h = HistoryDB.open_existing(path)
    try:
        return h.get_by_key(key) if h is not None else None
    finally:
        if h is not None:
            h.close()


def _archive_row(number: str, size: int = 100, target: str | None = None) -> dict:
    root = target or f"/盘/已整理/其他/NEW/{number}/{number}.mp4"
    return {
        "number": number, "extra": "", "part": "", "mosaic": "有码", "subtitle": False,
        "size_bytes": size, "resolution_height": 1080, "category": "其他",
        "target_path": root, "folder_rel": f"其他/NEW/{number}", "target_name": f"{number}.mp4",
        "path": f"/盘/待整理/{number}.mp4", "name": f"{number}.mp4", "attributes": {}, "ext": "mp4",
        "kind": "catalog", "resolution": "1080P",
    }


def _run_history_extra_test(check):
    with tempfile.TemporaryDirectory() as td:
        base = Path(td).resolve()

        # ---------------- 损坏库：可写/只读均应明确报错且不改文件 ----------------
        bad = base / "corrupt.sqlite3"
        payload = b"this is definitely not a sqlite database\n" * 5
        bad.write_bytes(payload)
        e = _raises(lambda: HistoryDB(bad), RuntimeError)
        check(e is not None and "历史库无法打开" in str(e) and bad.read_bytes() == payload,
              f"损坏库可写打开应抛 RuntimeError 且不改动文件: {e!r}")
        e = _raises(lambda: HistoryDB.open_existing(bad), RuntimeError)
        check(e is not None and "历史库无法读取" in str(e) and bad.read_bytes() == payload,
              f"损坏库只读打开应抛 RuntimeError 且不改动文件: {e!r}")

        # ---------------- 过新版本：可写/只读都应拒绝，不得降级 user_version ----------------
        fut = base / "future.sqlite3"
        conn = sqlite3.connect(str(fut))
        conn.execute("CREATE TABLE organized_videos (identity_key TEXT PRIMARY KEY, version_tier INTEGER)")
        conn.execute("PRAGMA user_version = 99")
        conn.commit()
        conn.close()
        fut_bytes = fut.read_bytes()
        e = _raises(lambda: HistoryDB(fut), RuntimeError)
        check(e is not None and "版本过新" in str(e) and "99" in str(e),
              f"过新版本可写打开应拒绝: {e!r}")
        e = _raises(lambda: HistoryDB.open_existing(fut), RuntimeError)
        check(e is not None and "版本过新" in str(e), f"过新版本只读打开应拒绝: {e!r}")
        conn = sqlite3.connect(str(fut))
        ver = conn.execute("PRAGMA user_version").fetchone()[0]
        cols = [r[1] for r in conn.execute("PRAGMA table_info(organized_videos)")]
        conn.close()
        check(ver == 99 and cols == ["identity_key", "version_tier"] and fut.read_bytes() == fut_bytes,
              f"过新版本库不得被降级改写: ver={ver} cols={cols}")

        # ---------------- v1 → v2 自动迁移/备份/去重 ----------------
        v1 = base / "v1.sqlite3"
        conn = sqlite3.connect(str(v1))
        conn.executescript(
            "CREATE TABLE organized_videos (number TEXT, extra TEXT, part TEXT, mosaic TEXT, "
            "subtitle INTEGER, size_bytes INTEGER, resolution_height INTEGER, category TEXT, "
            "target_path TEXT, folder_rel TEXT, target_name TEXT, source_path TEXT, source_name TEXT, "
            "spec_json TEXT, first_organized_at TEXT, updated_at TEXT); "
            "PRAGMA user_version = 1;"
        )
        ins = "INSERT INTO organized_videos VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
        conn.execute(ins, ("ABC-123", "", "", "有码", 0, 100, 720, "其他",
                           "/盘/目标/其他/ABC/ABC-123/a.mp4", "其他/ABC/ABC-123", "a.mp4",
                           "/盘/源/a.mp4", "a.mp4", "{}",
                           "2026-01-01T00:00:00", "2026-01-01T00:00:00"))
        conn.execute(ins, ("ABC-123", "", "", "有码", 0, 500, 2160, "其他",
                           "/盘/目标/其他/ABC/ABC-123/a.mp4", "其他/ABC/ABC-123", "a.mp4",
                           "/盘/源/a.mp4", "a.mp4", "{}",
                           "2026-01-02T00:00:00", "2026-01-02T00:00:00"))
        conn.commit()
        conn.close()
        h = HistoryDB.open_existing(v1)
        check(h is not None and h.readonly is True and bool(h.migration_backup)
              and Path(h.migration_backup).exists() and ".bak_schema1_" in h.migration_backup,
              f"v1 打开应自动备份并迁移: {h and getattr(h, 'migration_backup', None)}")
        recs = h.all_records()
        check(len(recs) == 1 and recs[0]["size_bytes"] == 500 and "version_tier" in recs[0]
              and recs[0]["first_organized_at"].startswith("2026-01-01"),
              f"v1 迁移去重/保留最优/首归档时间异常: {recs}")
        e = _raises(lambda: h.record_success({"number": "NEW-999", "size_bytes": 1}), RuntimeError)
        check(e is not None and "只读历史库不可写入" in str(e), f"迁移后只读库仍不得写入: {e!r}")
        h.close()
        conn = sqlite3.connect(str(v1))
        ver = conn.execute("PRAGMA user_version").fetchone()[0]
        cols = {r[1] for r in conn.execute("PRAGMA table_info(organized_videos)")}
        conn.close()
        check(ver == 3 and {"version_tier", "identity_key"} <= cols, f"v1 迁移后 schema 异常: {ver} {cols}")
        h2 = HistoryDB.open_existing(v1)
        check(h2 is not None and h2.readonly is True and h2.migration_backup is None,
              "已迁移的 v2 库再次打开不应重复迁移")
        h2.close()
        check(HistoryDB.open_existing(base / "not_exists.sqlite3") is None,
              "open_existing 文件不存在应返回 None")

        # ---------------- 字段/排序/只读/关闭语义 ----------------
        h = HistoryDB(":memory:")
        check(h.count() == 0 and h.list_records() == [] and h.all_records() == []
              and h.get_by_key(identity_key("ABC-123", "", "")) is None
              and h.lookup_fields("ABC-123", "", "") is None,
              "空历史库查询结果异常")
        row = _archive_row("ABC-123", size=100)
        check(h.record_success(row) == "inserted", "首次写入应返回 inserted")
        stored = h.lookup_fields("ABC-123", None, None)
        check(stored is not None and stored["size_bytes"] == 100
              and stored["target_path"] == row["target_path"]
              and stored["source_path"] == "/盘/待整理/ABC-123.mp4"
              and stored["source_name"] == "ABC-123.mp4"
              and json.loads(stored["spec_json"])["resolution"] == "1080P"
              and json.loads(stored["spec_json"])["attributes"] == {},
              f"record_success 落库字段异常: {stored}")
        check(h.record_success(row) == "updated", "同等级重复记录应返回 updated")
        check(h.record_success(dict(row, size_bytes=1)) == "kept_existing"
              and h.get_by_key(identity_key("ABC-123", "", ""))["size_bytes"] == 100,
              "更差记录不得降级覆盖")
        check(h.record_success(dict(row, size_bytes=999)) == "updated"
              and h.get_by_key(identity_key("ABC-123", "", ""))["size_bytes"] == 999,
              "更优记录应覆盖旧记录")
        h.record_success(_archive_row("ABC-123", size=50))
        check(len(h.list_records("ABC-123", limit=1)) == 1 and len(h.list_records(limit=0)) == 1,
              "list_records number/limit 过滤异常")
        check(len(h.list_records()) == 1 and h.count() == 1, "历史库计数异常")

        # import_archive_rows：跳过非 archive、兼容旧 variant_key、统计 kept_existing
        stats = h.import_archive_rows([
            {"action": "move", "number": "SKIP-1"},
            {"action": None, "number": "OLD-001", "variant_key": "OLD-001|extraX|1|hash",
             "size_bytes": 20, "target_path": "/盘/已整理/其他/OLD/OLD-001/OLD-001.mp4",
             "path": "/盘/待整理/OLD-001.mp4", "name": "OLD-001.mp4"},
            dict(_archive_row("ABC-123", size=10), action="archive"),
            dict(_archive_row("NEW-777", size=30), action="archive"),
            dict(_archive_row("NEW-777", size=31), action="archive"),
        ])
        check(stats == {"inserted": 2, "updated": 1, "kept_existing": 1, "skipped_rows": 1},
              f"import_archive_rows 统计异常: {stats}")
        old_rec = h.get_by_key(identity_key("OLD-001", "extraX", None))
        check(old_rec is not None and old_rec["extra"] == "extraX", f"旧 variant_key 兼容异常: {old_rec}")
        check(h.get_by_key(identity_key("ABC-123", "", ""))["size_bytes"] == 999,
              "回填较差行不得覆盖既有更优记录")
        check(h.get_by_key(identity_key("NEW-777", "", ""))["size_bytes"] == 31,
              "回填更优行应更新")

        # relocate_folders：root 替换与无 root 替换、清理空映射
        relocated = h.relocate_folders({"其他/NEW/NEW-777/": "/其他/NEW/NEW-777-新/",
                                        "其他/NEW/不存在": "其他/NEW/x", "": "y"}, "/盘/已整理/")
        check(relocated == 1, f"relocate_folders 应更新 1 条: {relocated}")
        moved = h.get_by_key(identity_key("NEW-777", "", ""))
        check(moved["folder_rel"] == "其他/NEW/NEW-777-新"
              and moved["target_path"] == "/盘/已整理/其他/NEW/NEW-777-新/NEW-777.mp4",
              f"relocate_folders 带 dest_root 结果异常: {moved}")
        check(h.relocate_folders({}, "/盘/已整理") == 0
              and h.relocate_folders({"其他/NEW/不存在": "其他/NEW/z"}, "/盘/已整理") == 0,
              "空映射/不匹配映射应返回 0")
        relocated = h.relocate_folders({"其他/NEW/NEW-777-新": "其他/NEW/NEW-777-再新"}, "")
        moved = h.get_by_key(identity_key("NEW-777", "", ""))
        check(relocated == 1 and moved["folder_rel"] == "其他/NEW/NEW-777-再新"
              and moved["target_path"] == "/盘/已整理/其他/NEW/NEW-777-再新/NEW-777.mp4",
              f"relocate_folders 无 dest_root 结果异常: {moved}")

        # ---------------- 只读/关闭/文件库 ----------------
        live = base / "live.sqlite3"
        wh = HistoryDB(live)
        wh.record_success(_archive_row("LIVE-001", size=5))
        wh.close()
        ro = HistoryDB.open_existing(live)
        check(ro is not None and ro.readonly is True, "普通 v2 库只读打开应成功")
        e = _raises(lambda: ro.record_success(_archive_row("LIVE-002")), RuntimeError)
        check(e is not None and "只读" in str(e), f"只读库写入应拒绝: {e!r}")
        ro.close()
        e = _raises(lambda: ro.get_by_key(identity_key("LIVE-001", "", "")), RuntimeError)
        check(e is not None and "已关闭" in str(e), f"关闭后读取应报错: {e!r}")
        e = _raises(lambda: ro.list_records(), RuntimeError)
        check(e is not None and "已关闭" in str(e), f"关闭后列举应报错: {e!r}")

        # ---------------- reset_history_db ----------------
        check(reset_history_db("")["skipped"] is True
              and reset_history_db(":memory:")["skipped"] is True, "空/:memory: 重置应 skipped")
        fresh = base / "fresh.sqlite3"
        info = reset_history_db(str(fresh))
        check(info["skipped"] is False and info["backup"] == "" and fresh.exists()
              and _db_count(fresh) == 0,
              f"不存在库重置应新建空库: {info}")
        old_db = base / "old.sqlite3"
        oh = HistoryDB(old_db)
        oh.record_success(_archive_row("OLD-123", size=7))
        oh.close()
        info1 = reset_history_db(str(old_db))
        check(info1["skipped"] is False and info1["backup"] and Path(info1["backup"]).exists(),
              f"重置应备份旧库: {info1}")
        backup_conn = HistoryDB.open_existing(Path(info1["backup"]))
        check(backup_conn is not None and backup_conn.count() == 1
              and backup_conn.get_by_key(identity_key("OLD-123", "", "")) is not None,
              "重置备份应保留旧记录")
        backup_conn.close()
        new_conn = HistoryDB(old_db)
        check(new_conn.count() == 0, "重置后原路径应为空库")
        new_conn.record_success(_archive_row("NEW-456", size=8))
        new_conn.close()
        info2 = reset_history_db(str(old_db))
        check(info2["backup"] and info2["backup"] != info1["backup"]
              and Path(info2["backup"]).exists(), "重复重置应生成不冲突备份名")
        info3 = reset_history_db(str(old_db))  # 空库仍会备份
        check(info3["backup"] and info3["backup"] not in (info1["backup"], info2["backup"]),
              "空库重置也应生成唯一备份")

        # ---------------- prepare_history_dest_change ----------------
        e = _raises(lambda: prepare_history_dest_change(str(old_db), str(old_db), "/a", "/b", mode="bad"),
                    ValueError)
        check(e is not None and "未知的历史库处理方式" in str(e), f"非法 mode 应 ValueError: {e!r}")
        for args in (("", "/盘/新", "/a", "/a"), ("", "/盘/新", "", "/b"), ("", ":memory:", "/a", "/b")):
            res = prepare_history_dest_change(*args)
            check(res["skipped"] is True and res["updated"] == 0, f"跳过条件异常: {args} {res}")

        same = base / "same.sqlite3"
        sh = HistoryDB(same)
        sh.record_success(_archive_row("SAME-001", size=9))
        sh.close()
        res = prepare_history_dest_change(str(same), str(same), "/盘/旧目标", "/盘/新目标", mode="new")
        check(res["skipped"] is False and res["mode"] == "new" and res["backup"]
              and Path(res["backup"]).exists() and res["updated"] == 0,
              f"同路径 mode=new 应备份并新建空库: {res}")
        check(_db_count(same) == 0, "同路径 mode=new 后应为空库")
        res = prepare_history_dest_change(str(same), str(same), "/盘/旧目标", "/盘/新目标", mode="new")
        check(res["skipped"] is False and res["backup"] and Path(res["backup"]).exists()
              and res["backup"] != info3["backup"], "已存在空库同路径 mode=new 也应生成备份")

        old2 = base / "old2.sqlite3"
        h_old2 = HistoryDB(old2)
        h_old2.record_success(_archive_row("SRC-001", size=11))
        h_old2.close()
        new2 = base / "new2.sqlite3"
        res = prepare_history_dest_change(str(old2), str(new2), "/盘/旧目标", "/盘/新目标", mode="new")
        check(res["skipped"] is False and res["history_path"] == str(new2) and res["backup"]
              and Path(res["backup"]).exists() and new2.exists(),
              f"不同路径 mode=new 结果异常: {res}")
        check(_db_count(old2) == 1 and _db_count(new2) == 0,
              "不同路径 mode=new 应保留旧库并新建空新库")
        e = _raises(lambda: prepare_history_dest_change(str(old2), str(new2),
                                                        "/盘/旧目标", "/盘/新目标", mode="new"),
                    RuntimeError)
        check(e is not None and "新历史库路径已存在" in str(e), f"新库已存在应拒绝覆盖: {e!r}")
        # mode=new 旧库不存在、新库不存在 → 新建空库
        gone_old = base / "gone.sqlite3"
        gone_new = base / "gone_new.sqlite3"
        res = prepare_history_dest_change(str(gone_old), str(gone_new),
                                          "/盘/旧目标", "/盘/新目标", mode="new")
        check(res["skipped"] is False and res["backup"] == "" and gone_new.exists(),
              f"旧库不存在 mode=new 应新建空新库: {res}")

        # mode=migrate 旧库不存在 → 新库已存在时不覆盖，不存在时新建
        mig_new = base / "mig_new.sqlite3"
        res = prepare_history_dest_change(str(gone_old), str(mig_new),
                                          "/盘/旧目标", "/盘/新目标", mode="migrate")
        check(res["skipped"] is False and res["updated"] == 0 and res["backup"] == ""
              and mig_new.exists(), f"旧库不存在 mode=migrate 应新建空新库: {res}")
        keep = HistoryDB(mig_new)
        keep.record_success(_archive_row("KEEP-001", size=12))
        keep.close()
        res = prepare_history_dest_change(str(gone_old), str(mig_new),
                                          "/盘/旧目标", "/盘/新目标", mode="migrate")
        check(res["updated"] == 0 and _db_count(mig_new) == 1,
              "旧库不存在 mode=migrate 不得覆盖已存在新库")

        mig = base / "mig.sqlite3"
        hm = HistoryDB(mig)
        hm.record_success(_archive_row(
            "MIG-001", target="/盘/旧目标/其他/ABC/MIG-001/MIG-001.mp4"))
        hm.record_success(_archive_row("MIG-002", target="/盘/旧目标"))
        hm.record_success(_archive_row("MIG-003", target="/盘/其他/MIG-003/MIG-003.mp4"))
        hm.close()
        res = prepare_history_dest_change(str(mig), str(mig), "/盘/旧目标/", "/盘/新目标/", mode="migrate")
        check(res["skipped"] is False and res["updated"] == 2 and res["backup"]
              and Path(res["backup"]).exists(), f"同路径 mode=migrate 结果异常: {res}")
        hm = HistoryDB.open_existing(mig)
        check(hm.get_by_key(identity_key("MIG-001", "", ""))["target_path"]
              == "/盘/新目标/其他/ABC/MIG-001/MIG-001.mp4"
              and hm.get_by_key(identity_key("MIG-002", "", ""))["target_path"] == "/盘/新目标"
              and hm.get_by_key(identity_key("MIG-003", "", ""))["target_path"]
              == "/盘/其他/MIG-003/MIG-003.mp4",
              "mode=migrate target_path 前缀替换异常")
        hm.close()

        mig_src = base / "mig_src.sqlite3"
        ms = HistoryDB(mig_src)
        ms.record_success(_archive_row("MIG-010", target="/盘/旧目标/其他/ABC/MIG-010/MIG-010.mp4"))
        ms.close()
        mig_dst = base / "mig_dst.sqlite3"
        res = prepare_history_dest_change(str(mig_src), str(mig_dst),
                                          "/盘/旧目标", "/盘/新目标", mode="migrate")
        check(res["updated"] == 1 and res["history_path"] == str(mig_dst)
              and Path(res["backup"]).exists()
              and _db_record(mig_dst, identity_key("MIG-010", "", ""))["target_path"]
              == "/盘/新目标/其他/ABC/MIG-010/MIG-010.mp4"
              and _db_record(mig_src, identity_key("MIG-010", "", ""))["target_path"]
              == "/盘/旧目标/其他/ABC/MIG-010/MIG-010.mp4",
              f"不同路径 mode=migrate 应复制迁移且旧库不变: {res}")
        e = _raises(lambda: prepare_history_dest_change(str(mig_src), str(mig_dst),
                                                        "/盘/旧目标", "/盘/新目标", mode="migrate"),
                    RuntimeError)
        check(e is not None and "目标历史库路径已存在" in str(e), f"迁移目标已存在应拒绝: {e!r}")

        # 旧库存在但不是历史表 → migrate 备份并返回 updated=0
        other = base / "other.sqlite3"
        oc = sqlite3.connect(str(other))
        oc.execute("CREATE TABLE foo (x INTEGER)")
        oc.commit()
        oc.close()
        other_new = base / "other_new.sqlite3"
        res = prepare_history_dest_change(str(other), str(other_new),
                                          "/盘/旧目标", "/盘/新目标", mode="migrate")
        check(res["updated"] == 0 and res["backup"] and Path(res["backup"]).exists()
              and other_new.exists(), f"无历史表旧库迁移应安全跳过记录更新: {res}")


def _run_history_cli_test(check):
    with tempfile.TemporaryDirectory() as td, IsolatedHome(Path(td) / "home"):
        base = Path(td).resolve()
        cfg = base / "config.json"
        db = base / "history.sqlite3"

        # ---------------- history 命令：未启用/不存在/损坏/过新 ----------------
        write_test_config(cfg, base, "http://127.0.0.1:9", TOKEN, history_db="off")
        rc, out, err, _ = invoke_cli(["history", "--config", str(cfg)])
        check(rc == 2 and "未启用" in err and "Traceback" not in err,
              f"history 未启用应 rc2: rc={rc} err={err!r}")

        write_test_config(cfg, base, "http://127.0.0.1:9", TOKEN,
                          history_db=str(base / "missing.sqlite3"))
        rc, out, err, _ = invoke_cli(["history", "--config", str(cfg)])
        check(rc == 0 and "内部历史库尚不存在" in out and "Traceback" not in err,
              f"history 库不存在应 rc0 提示: rc={rc} out={out!r} err={err!r}")
        rc, out, err, _ = invoke_cli(["history", "--config", str(cfg), "--privacy"])
        check(rc == 0 and "路径已隐藏" in out and str(base) not in out + err,
              f"history 隐私模式不应显示路径: out={out!r}")

        bad_db = base / "corrupt.sqlite3"
        payload = b"not sqlite at all\n" * 6
        bad_db.write_bytes(payload)
        write_test_config(cfg, base, "http://127.0.0.1:9", TOKEN, history_db=str(bad_db))
        rc, out, err, _ = invoke_cli(["history", "--config", str(cfg)])
        check(rc == 2 and "配置错误" in err and "打开历史库失败" in err and "Traceback" not in err
              and bad_db.read_bytes() == payload,
              f"history 损坏库应 rc2 无 traceback 且不改文件: rc={rc} err={err!r}")
        rc, out, err, _ = invoke_cli(["history", "--config", str(cfg), "--privacy"])
        check(rc == 2 and "配置错误" in err and "Traceback" not in err and str(bad_db) not in err
              and bad_db.read_bytes() == payload,
              f"history 损坏库隐私模式应隐藏路径: rc={rc} err={err!r}")

        fut_db = base / "future.sqlite3"
        fc = sqlite3.connect(str(fut_db))
        fc.execute("CREATE TABLE organized_videos (identity_key TEXT PRIMARY KEY, version_tier INTEGER)")
        fc.execute("PRAGMA user_version = 99")
        fc.commit()
        fc.close()
        write_test_config(cfg, base, "http://127.0.0.1:9", TOKEN, history_db=str(fut_db))
        rc, out, err, _ = invoke_cli(["history", "--config", str(cfg)])
        check(rc == 2 and "版本过新" in err and "Traceback" not in err,
              f"history 未来版本库应 rc2: rc={rc} err={err!r}")

        # ---------------- history 命令：真实记录/隐私/json/过滤/空库 ----------------
        write_test_config(cfg, base, "http://127.0.0.1:9", TOKEN, history_db=str(db))
        h = HistoryDB(db)
        h.record_success({
            "number": "ABC-123", "extra": "", "part": 2, "mosaic": "有码", "subtitle": True,
            "size_bytes": 2 * GIB, "resolution_height": 1080, "category": "其他",
            "resolution": "1080P", "target_path": "/盘/已整理/其他/ABC/ABC-123/ABC-123-cd2-C.mp4",
            "folder_rel": "其他/ABC/ABC-123", "target_name": "ABC-123-cd2-C.mp4",
            "source_path": "/盘/待整理/ABC-123.mp4", "name": "ABC-123.mp4",
            "path": "/盘/待整理/ABC-123.mp4", "attributes": {},
        })
        h.record_success({
            "number": "DEF-456", "extra": "", "part": "", "mosaic": "", "subtitle": False,
            "size_bytes": GIB, "resolution_height": 720, "category": "国产",
            "target_path": "/盘/已整理/国产/DEF-456/DEF-456.mp4",
            "folder_rel": "国产/DEF-456", "target_name": "DEF-456.mp4",
            "source_path": "/盘/待整理/DEF-456.mp4", "name": "DEF-456.mp4",
            "path": "/盘/待整理/DEF-456.mp4", "attributes": {},
        })
        h.close()
        rc, out, err, _ = invoke_cli(["history", "--config", str(cfg)])
        check(rc == 0 and str(db) in out and "记录总数：2（显示 2 条）" in out
              and "ABC-123-cd2-C" in out and "-cd2" in out and "-C" in out
              and "2.000 GiB" in out and "1080P" in out and "720p" in out
              and "/盘/已整理/国产/DEF-456/DEF-456.mp4" in out and TOKEN not in out + err,
              f"history 文本输出异常: rc={rc} out={out!r} err={err!r}")
        rc, out, err, _ = invoke_cli(["history", "--config", str(cfg), "--privacy"])
        check(rc == 0 and "内部历史库：已隐藏" in out and "目标=已隐藏" in out
              and "/盘" not in out + err and str(db) not in out + err,
              f"history 隐私文本泄露路径: out={out!r} err={err!r}")
        rc, out, err, _ = invoke_cli(["history", "--config", str(cfg), "--json"])
        try:
            doc = json.loads(out)
        except Exception:
            doc = {}
        check(rc == 0 and doc.get("history_db") == str(db) and doc.get("total") == 2
              and len(doc.get("records") or []) == 2 and TOKEN not in out,
              f"history --json 输出异常: rc={rc} out={out[:300]!r}")
        rc, out, err, _ = invoke_cli(["history", "--config", str(cfg), "--json", "--privacy"])
        try:
            pdoc = json.loads(out)
        except Exception:
            pdoc = {}
        precs = pdoc.get("records") or []
        check(rc == 0 and pdoc.get("history_db") == "已隐藏" and len(precs) == 2
              and precs[0].get("identity_key") == "已隐藏"
              and precs[0].get("target_path") == "已隐藏" and precs[0].get("folder_rel") == "已隐藏"
              and precs[0].get("target_name") == "已隐藏"
              and "ABC-123-cd2-C" not in out and "/盘" not in out + err
              and str(db) not in out + err and TOKEN not in out + err,
              f"history --json --privacy 脱敏异常: out={out[:400]!r}")
        rc, out, err, _ = invoke_cli(["history", "--config", str(cfg), "--number", "DEF-456", "--limit", "1"])
        check(rc == 0 and "记录总数：2（显示 1 条）" in out and "DEF-456" in out
              and "ABC-123" not in out, f"history 按番号/限制过滤异常: out={out!r}")

        empty_db = base / "empty.sqlite3"
        HistoryDB(empty_db).close()
        write_test_config(cfg, base, "http://127.0.0.1:9", TOKEN, history_db=str(empty_db))
        rc, out, err, _ = invoke_cli(["history", "--config", str(cfg)])
        check(rc == 0 and "记录总数：0" in out and "暂无记录" in out, f"空历史库文本异常: {out!r}")
        rc, out, err, _ = invoke_cli(["history", "--config", str(cfg), "--json"])
        try:
            edoc = json.loads(out)
        except Exception:
            edoc = {}
        check(rc == 0 and edoc.get("total") == 0 and edoc.get("records") == [],
              f"空历史库 JSON 异常: {out!r}")

        # ---------------- plan 遇损坏历史库：rc2 无写入 ----------------
        write_test_config(cfg, base, "http://127.0.0.1:9", TOKEN, history_db=str(bad_db))
        with FakeOpenListServer(dirs=["/盘/待整理", "/盘/已整理"]) as srv:
            write_test_config(cfg, base, srv.url, TOKEN, history_db=str(bad_db))
            rc, out, err, _ = invoke_cli(["plan", "--config", str(cfg), "--no-probe"])
            check(rc == 2 and "配置错误" in err and "打开历史库失败" in err
                  and "Traceback" not in err and bad_db.read_bytes() == payload
                  and not srv.write_requests(),
                  f"plan 遇损坏历史库应 rc2 且零写请求: rc={rc} err={err!r} writes={srv.write_requests()}")

        # ---------------- history-import 命令 ----------------
        write_test_config(cfg, base, "http://127.0.0.1:9", TOKEN, history_db="off")
        rc, out, err, _ = invoke_cli(["history-import", str(base / "plan.json"), "--config", str(cfg)])
        check(rc == 2 and "未启用" in err, f"history-import 未启用应 rc2: {err!r}")
        write_test_config(cfg, base, "http://127.0.0.1:9", TOKEN, history_db=str(db))
        rc, out, err, _ = invoke_cli(["history-import", str(base / "missing_plan.json"),
                                      "--config", str(cfg)])
        check(rc == 2 and "计划文件不存在" in err, f"history-import 计划缺失应 rc2: {err!r}")

        import_dir = base / "run_import"
        import_dir.mkdir()
        (import_dir / "plan.json").write_text(json.dumps({
            "rows": [
                dict(_archive_row("IMP-001", size=40), action="archive"),
                dict(_archive_row("IMP-002", size=41), action="archive"),
                {"action": "skip", "number": "IGNORED-1"},
                {"action": "move", "number": "IGNORED-2"},
            ],
        }, ensure_ascii=False), encoding="utf-8")
        rc, out, err, _ = invoke_cli(["history-import", str(import_dir), "--config", str(cfg)])
        check(rc == 2 and "缺少执行汇总" in err, f"history-import 缺 exec_summary 应 rc2: {err!r}")

        def write_summary(errors, done, total):
            (import_dir / "exec_summary.json").write_text(json.dumps({
                "errors": errors, "counts": {"archive_files_done": done, "archive_files_total": total},
            }, ensure_ascii=False), encoding="utf-8")

        write_summary(["/盘/已整理/其他/BAD/BAD-1/BAD-1.mp4 复核失败"], 2, 2)
        rc, out, err, _ = invoke_cli(["history-import", str(import_dir), "--config", str(cfg)])
        check(rc == 2 and "存在复核错误" in err and "BAD-1.mp4" in err,
              f"history-import 有错误的运行应拒绝: {err!r}")
        rc, out, err, _ = invoke_cli(["history-import", str(import_dir), "--config", str(cfg), "--privacy"])
        check(rc == 2 and "存在复核错误" in err and "详情已隐藏" in err and "BAD-1.mp4" not in err
              and "/盘" not in err, f"history-import 隐私模式应隐藏错误详情: {err!r}")

        write_summary([], 1, 2)
        rc, out, err, _ = invoke_cli(["history-import", str(import_dir), "--config", str(cfg)])
        check(rc == 2 and "未全部完成" in err, f"history-import 未完成归档应拒绝: {err!r}")

        write_summary([], 2, 2)
        before_count = _db_count(db)
        rc, out, err, _ = invoke_cli(["history-import", str(import_dir), "--config", str(cfg)])
        check(rc == 2 and "回填预览" in out and "2 条" in out and str(db) in out
              and "加 --yes 执行" in out and _db_count(db) == before_count,
              f"history-import 预览应 rc2 且不写库: rc={rc} out={out!r} err={err!r}")
        rc, out, err, _ = invoke_cli(["history-import", str(import_dir / "plan.json"),
                                      "--config", str(cfg), "--privacy"])
        check(rc == 2 and "回填预览" in out and "已隐藏" in out and str(db) not in out + err,
              f"history-import 隐私预览应隐藏路径: out={out!r} err={err!r}")
        rc, out, err, _ = invoke_cli(["history-import", str(import_dir / "plan.json"),
                                      "--config", str(cfg), "--yes"])
        check(rc == 0 and "历史库回填完成" in out and str(db) in out
              and "计划归档记录 2 条" in out and "Traceback" not in err,
              f"history-import --yes 执行异常: rc={rc} out={out!r} err={err!r}")
        check(_db_count(db) == before_count + 2
              and _db_record(db, identity_key("IMP-001", "", "")) is not None,
              "history-import --yes 应写入 2 条 archive 记录")

        # 损坏历史库执行回填：rc2 无 traceback
        write_test_config(cfg, base, "http://127.0.0.1:9", TOKEN, history_db=str(bad_db))
        rc, out, err, _ = invoke_cli(["history-import", str(import_dir), "--config", str(cfg), "--yes"])
        check(rc == 2 and "打开历史库失败" in err and "Traceback" not in err
              and bad_db.read_bytes() == payload,
              f"history-import 遇损坏库应 rc2: rc={rc} err={err!r}")

        # ---------------- history-rebuild 命令 ----------------
        rebuild_files = {
            "/盘/已整理/FC2/FC2-PPV-123456/FC2-PPV-123456.mp4": 100,
            "/盘/已整理/其他/ABC/ABC-123/ABC-123-1080P.mp4": 200,
            "/盘/已整理/国产/MD-0123/MD-0123.mp4": 300,
            "/盘/已整理/国产/NO_NUMBER/no_number_video.mp4": 10,
            "/盘/已整理/国产/NO_NUMBER/note.txt": 1,
        }
        with FakeOpenListServer(files=rebuild_files) as srv:
            rdb = base / "rebuild.sqlite3"
            write_test_config(cfg, base, srv.url, TOKEN, history_db=str(rdb))
            rc, out, err, _ = invoke_cli(["history-rebuild", "--config", str(cfg)])
            check(rc == 0 and "历史库只读扫描预览" in out and '"folders_scanned": 4' in out
                  and '"videos_parsed": 3' in out and '"videos_unparsed": 1' in out
                  and '"dest_root": "/盘/已整理"' in out and not rdb.exists()
                  and not srv.write_requests() and "Traceback" not in err,
                  f"history-rebuild 预览异常: rc={rc} out={out[:500]!r} err={err!r}")
            rc, out, err, _ = invoke_cli(["history-rebuild", "--config", str(cfg), "--privacy"])
            check(rc == 0 and "历史库只读扫描预览" in out and '"dest_root": "已隐藏"' in out
                  and "/盘" not in out + err and str(base) not in out + err and not rdb.exists(),
                  f"history-rebuild 隐私预览泄露路径: out={out[:500]!r}")
            # 预置旧库验证 --yes 备份重建
            old = HistoryDB(rdb)
            old.record_success(_archive_row("OLD-777", size=1))
            old.close()
            rc, out, err, _ = invoke_cli(["history-rebuild", "--config", str(cfg), "--yes"])
            check(rc == 0 and "历史库已重建" in out and '"inserted": 3' in out
                  and str(rdb) in out and "旧历史库已备份" in out and "Traceback" not in err,
                  f"history-rebuild --yes 输出异常: rc={rc} out={out[:500]!r} err={err!r}")
            rebuilt = HistoryDB.open_existing(rdb)
            check(rebuilt.count() == 3
                  and rebuilt.get_by_key(identity_key("OLD-777", "", "")) is None
                  and rebuilt.get_by_key(identity_key("ABC-123", "", ""))["target_path"]
                  == "/盘/已整理/其他/ABC/ABC-123/ABC-123-1080P.mp4",
                  "history-rebuild 重建记录内容异常")
            abc = rebuilt.get_by_key(identity_key("ABC-123", "", ""))
            check(abc["resolution_height"] == 1080 and abc["category"] == "其他"
                  and abc["folder_rel"] == "其他/ABC/ABC-123" and abc["size_bytes"] == 200
                  and abc["target_name"] == "ABC-123-1080P.mp4",
                  f"history-rebuild 分辨率/字段推断异常: {abc}")
            fc2 = rebuilt.get_by_key(identity_key("FC2-123456", "", ""))
            check(fc2 is not None and fc2["category"] == "FC2", f"FC2 记录异常: {fc2}")
            rebuilt.close()
            backups = list(base.glob("rebuild.sqlite3.bak_destchange_*"))
            check(len(backups) == 1 and _db_count(backups[0]) == 1,
                  f"重建应保留旧库备份: {backups}")
            rc, out, err, _ = invoke_cli(["history-rebuild", "--config", str(cfg), "--privacy", "--yes"])
            check(rc == 0 and "历史库已重建" in out and "旧历史库已备份" in out
                  and "/盘" not in out + err and str(base) not in out + err,
                  f"history-rebuild 隐私执行泄露路径: out={out[:500]!r}")
            check(_db_count(rdb) == 3, "隐私重建后库内记录数应仍为 3")

            # history_db 未启用
            write_test_config(cfg, base, srv.url, TOKEN, history_db="off")
            rc, out, err, _ = invoke_cli(["history-rebuild", "--config", str(cfg)])
            check(rc == 2 and "未启用" in err, f"history-rebuild 未启用应 rc2: {err!r}")
            # dest_root 不存在
            write_test_config(cfg, base, srv.url, TOKEN, history_db=str(base / "x.sqlite3"),
                              dest_root="/盘/不存在目标")
            rc, out, err, _ = invoke_cli(["history-rebuild", "--config", str(cfg)])
            check(rc == 1 and "已整理目录不存在" in err, f"history-rebuild 目标缺失应 rc1: {err!r}")
            check(not srv.write_requests(), "history-rebuild 全流程不应向 OpenList 发写请求")