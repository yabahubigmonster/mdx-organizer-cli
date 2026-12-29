"""离线自测：番号身份归一（number_key/content_key）、schema 3 迁移、同字节复核与巡检/重建统计。"""
from __future__ import annotations

import json
import sqlite3
import tempfile
from pathlib import Path
from typing import Any

from ..config import Config
from ..history import _CREATE_SQL, HistoryDB
from ..naming import content_key, number_key, number_match_keys, numbers_match
from ..openlist import RateLimiter
from ..planner import build_plan, classify_rows
from ..privacy import build_plan_report
from ..verifier import find_duplicate_size_groups
from .cli_support import IsolatedHome, invoke_cli, write_test_config
from .fake_openlist import FakeOpenListServer

MIB = 1024 ** 2
TOKEN = "NUMBER_NORMALIZE_TOKEN_5531"
DEST = "/盘/已整理"


def _planner_cfg() -> Config:
    return Config(
        source_root="/盘/待整理", dest_root=DEST, exclude_names=[],
        threshold_bytes=0, probe_specs=False, history_db="off", spec_cache="off",
        dir_settle_seconds=0.0,
    )


def _planner_row(cfg: Config, name: str, size: int, *, height: int = 1080, part: int | None = None,
                 extra: str | None = None) -> dict:
    parent_path = "/盘/待整理/LTX"
    snap = {
        "files": [{
            "path": f"{parent_path}/{name}", "parent": parent_path, "name": name,
            "size": size, "rel_path": f"LTX/{name}",
        }],
        "source_dirs": [], "excluded_seen": [], "errors": [],
    }
    row = classify_rows(snap, 0, cfg.to_public_dict())[0]
    row["resolution_height"] = height
    row["resolution"] = "4K" if height == 2160 else "1080P"
    if part is not None:
        row["part"] = part
    if extra is not None:
        row["extra"] = extra
    return row


def _build_one(rows: list[dict], cfg: Config, *, history_db=None,
               folder_files_map: dict | None = None) -> dict:
    return build_plan(
        {"files": [], "source_dirs": [], "excluded_seen": [], "errors": []},
        {"parents": {}}, 0, folder_files_map or {}, cfg.to_public_dict(),
        history_db=history_db, rows=rows, probe_enabled=False,
    )


def _archive_record(number: str, size: int, target_path: str, *, part: int | None = None,
                    extra: str = "", height: int = 1080, version_tier: int = 1) -> dict[str, Any]:
    folder_rel, _, target_name = target_path[len(DEST) + 1:].rpartition("/")
    return {
        "number": number, "extra": extra, "part": part, "mosaic": "", "subtitle": False,
        "size": size, "size_bytes": size, "resolution_height": height,
        "version_tier": version_tier, "category": folder_rel.split("/", 1)[0],
        "target_path": target_path, "folder_rel": folder_rel, "target_name": target_name,
        "path": target_path, "name": target_name, "ext": ".mp4", "kind": "catalog",
        "attributes": {},
    }


def _insert_v2_db(path: Path, rows: list[tuple]) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(_CREATE_SQL)
        conn.execute("PRAGMA user_version = 2")
        cols = (
            "identity_key,number,extra,part,version_tier,mosaic,subtitle,size_bytes,"
            "resolution_height,category,target_path,folder_rel,target_name,first_organized_at,updated_at"
        )
        conn.executemany(f"INSERT INTO organized_videos ({cols}) VALUES ({','.join('?' * 15)})", rows)
        conn.commit()
    finally:
        conn.close()


def _test_number_key_matrix(check: Any) -> None:
    cases = {
        "259LUXU-0254": "LUXU-254",
        "259LUXU-254": "LUXU-254",
        "LUXU-254": "LUXU-254",
        "LUXU-0254": "LUXU-254",
        "ABP-0146": "ABP-146",
        "ABP-146": "ABP-146",
        "abp146": "ABP-146",
        "200GANA-3497": "GANA-3497",
        "91CM-182": "CM-182",
        "HEYZO-0123": "HEYZO-123",
        "FC2-1234567": "FC2-1234567",
        "T28-123": "T28-123",
        "120115_318": "120115_318",
        "MKY-AZ": "MKY-AZ",
        "mkY-az": "MKY-AZ",
        "123-45": "123-45",
        "123456": "123456",
        "非番号文本": "非番号文本",
        "a b c": "ABC",
        "": "",
        "   ": "",
    }
    bad = [(raw, number_key(raw), exp) for raw, exp in cases.items() if number_key(raw) != exp]
    check(not bad, f"number_key 等价矩阵异常: {bad}")

    ck0 = content_key("259LUXU-0254", "", None)
    check(ck0 == content_key("259LUXU-254", "", None) == content_key("LUXU-0254", None, None) == "LUXU-254||"
          and content_key("", "", None) == ""
          and content_key("259LUXU-0254", "", 1) == "LUXU-254||1"
          and content_key("259LUXU-0254", "", 1) != content_key("259LUXU-0254", "", 2)
          and content_key("259LUXU-0254", "FLAB-A", None) != content_key("259LUXU-0254", "FLAB-B", None),
          "content_key 归一或 part/extra 隔离异常")

    keys = number_match_keys(" 259luxu-0254 ")
    check("259LUXU-0254" in keys and "LUXU-254" in keys and "LUXU:254" not in keys
          and all(not k.endswith(":254") for k in keys)
          and number_match_keys("") == set()
          and numbers_match("259LUXU-0254", "LUXU-254")
          and numbers_match("ABP-0146", "abp146")
          and not numbers_match("ABP-146", "XYZ-146")
          and not numbers_match("120115_318", "318")
          and not numbers_match("非番号文本", "另一个说明")
          and not numbers_match("", ""),
          f"number_match_keys/numbers_match 统一归一异常: {keys}")


def _test_planner_identity_and_split(check: Any) -> None:
    cfg = _planner_cfg()
    r1 = _planner_row(cfg, "259LUXU-0254-LTX.mp4", 60 * MIB)
    r2 = _planner_row(cfg, "259LUXU-254-LTX.mp4", 80 * MIB)
    plan = _build_one([r1, r2], cfg)
    by_path = {r["path"]: r for r in plan["rows"]}
    check(r1["content_key"] == r2["content_key"] == "LUXU-254||"
          and by_path[r2["path"]]["action"] == "archive"
          and by_path[r1["path"]]["action"] == "trash"
          and by_path[r1["path"]]["reason"] == "same_number_smaller_size"
          and plan["summary"]["archive_count"] == 1 and plan["summary"]["trash_count"] == 1
          and by_path[r1["path"]]["number"] == "259LUXU-0254",
          f"同批 0254/254 应按同一身份只留 1 份且展示 number 不改: {plan['rows']}")

    p1 = _planner_row(cfg, "259LUXU-0254-LTX.mp4", 70 * MIB, part=1)
    p2 = _planner_row(cfg, "259LUXU-254-LTX.mp4", 70 * MIB, part=2)
    sp = _build_one([p1, p2], cfg)
    check(sp["summary"]["archive_count"] == 2 and sp["summary"]["trash_count"] == 0
          and len(sp["split_groups"]) == 1
          and sp["split_groups"][0]["number"] == p1["number"]
          and {e["content_key"] for e in sp["split_groups"][0]["entries"]} == {"LUXU-254||1", "LUXU-254||2"},
          f"跨写法同号不同分集应同组但不误并: {sp['split_groups']}")


def _test_planner_history_and_same_size(check: Any) -> None:
    cfg = _planner_cfg()
    with tempfile.TemporaryDirectory() as td:
        db = HistoryDB(Path(td) / "h.sqlite3")
        try:
            old = _planner_row(cfg, "259LUXU-0254-LTX.mp4", 80 * MIB)
            old_path = f"{DEST}/{old['folder_rel']}/{old['target_name']}"
            db.record_success(old, old_path)
            old_lookup = db.lookup_fields("259LUXU-254", "", None)
            check(db.get_by_key("LUXU-254||") is not None and old_lookup is not None
                  and old_lookup["number"] == "259LUXU-0254",
                  "历史库 lookup 应以归一身份命中旧写法记录")

            eq = _planner_row(cfg, "259LUXU-254-LTX.mp4", 80 * MIB)
            _build_one([eq], cfg, history_db=db,
                       folder_files_map={old["folder_rel"]: {old["target_name"]: {"size": old["size"]}}})
            check(eq["action"] == "trash" and eq["reason"] in ("duplicate_existing_equal", "history_lower_spec")
                  and not eq.get("replace_target"),
                  f"历史库同身份同规格候选应 trash 而非 archive: {eq}")

            better = _planner_row(cfg, "259LUXU-254-LTX.mp4", 80 * MIB, height=2160)
            _build_one([better], cfg, history_db=db,
                       folder_files_map={old["folder_rel"]: {old["target_name"]: {"size": old["size"]}}})
            check(better["action"] == "archive"
                  and (better.get("replace_target") or {}).get("folder_rel") == old["folder_rel"],
                  f"历史库同身份更优候选应替换旧目录而非新开 254 目录: {better}")

            # 同字节跨番号兜底：ABC-001（>50 MiB）与 XYZ-002 同字节 → hold + possible_duplicates
            big = 100 * MIB
            abc_path = f"{DEST}/其他/ABC/ABC-001/ABC-001.mp4"
            db.record_success(_archive_record("ABC-001", big, abc_path), abc_path)
            cand = _planner_row(cfg, "XYZ-002.mp4", big)
            plan = _build_one([cand], cfg, history_db=db)
            dup = (cand.get("possible_duplicates") or [{}])[0]
            check(cand["action"] == "hold" and cand["reason"] == "possible_duplicate_same_size"
                  and not cand.get("replace_target") and dup.get("number") == "ABC-001"
                  and dup.get("target_path") == abc_path and dup.get("size_bytes") == big
                  and plan["summary"]["hold_reasons"].get("possible_duplicate_same_size") == 1
                  and "同字节跨番号疑似重复" in build_plan_report(plan),
                  f"同字节跨番号应 hold 且附 possible_duplicates 与报告说明: {cand}")
            check(len(db.find_by_size(big)) == 1 and db.find_by_size(big)[0]["number"] == "ABC-001",
                  "find_by_size 应精确返回全部同字节记录")

            # 陈旧主记录忽略后仍进入同字节兜底
            stale_tp = f"{DEST}/其他/XYZ/XYZ-002/gone.mp4"
            stale_row = _archive_record("XYZ-002", 90 * MIB, stale_tp)
            db.record_success(stale_row, stale_tp)
            cand_stale = _planner_row(cfg, "XYZ-002-LTX.mp4", big)
            _build_one([cand_stale], cfg, history_db=db, folder_files_map={stale_row["folder_rel"]: {}})
            check(cand_stale["action"] == "hold"
                  and cand_stale["reason"] == "possible_duplicate_same_size",
                  f"陈旧历史记录忽略后应继续触发同字节兜底: {cand_stale}")

            # 同 number_key 不同 part/extra 同 size 不触发；>50 MiB 但无番号历史行也不参与
            s_part = 120 * MIB
            p_old = f"{DEST}/其他/DEF/DEF-001/DEF-001-cd1.mp4"
            db.record_success(_archive_record("DEF-001", s_part, p_old, part=1), p_old)
            part_cand = _planner_row(cfg, "DEF-001-LTX.mp4", s_part, part=2)
            _build_one([part_cand], cfg, history_db=db)
            check(part_cand["action"] == "archive" and part_cand["reason"] is None,
                  f"同 number_key 不同分集同 size 不应触发同字节 hold: {part_cand}")

            # 严格大于阈值边界：恰好 50 MiB 不触发 hold（且不小于广告阈值）
            edge = 50 * MIB
            e_path = f"{DEST}/其他/ABC/ABC-002/ABC-002.mp4"
            db.record_success(_archive_record("ABC-002", edge, e_path), e_path)
            edge_cand = _planner_row(cfg, "XYZ-003.mp4", edge)
            _build_one([edge_cand], cfg, history_db=db)
            check(edge_cand["action"] == "archive" and edge_cand["reason"] != "possible_duplicate_same_size",
                  f"恰好 50 MiB 同字节不应触发 hold: {edge_cand}")
        finally:
            db.close()


def _test_schema3_migration_and_number_cli(check: Any) -> None:
    ts1, ts3 = "2026-01-01T08:00:00+08:00", "2026-01-03T08:00:00+08:00"
    rows = [
        ("259LUXU-0254||", "259LUXU-0254", "", None, 1, "", 0, 1000, 1080, "其他",
         f"{DEST}/其他/259LUXU/259LUXU-0254/old-a.mp4", "其他/259LUXU/259LUXU-0254", "old-a.mp4", ts1, ts1),
        ("259LUXU-254||", "259LUXU-254", "", None, 5, "-LTX", 0, 1000, 1080, "LTX",
         f"{DEST}/LTX/259LUXU-254-LTX/best-b.mp4", "LTX/259LUXU-254-LTX", "best-b.mp4", ts3, ts3),
        ("ABC-123||", "ABC-123", "", None, 3, "-流出", 0, 500, 720, "其他",
         f"{DEST}/其他/ABC/ABC-123/c.mp4", "其他/ABC/ABC-123", "c.mp4", ts3, ts3),
    ]
    with tempfile.TemporaryDirectory() as td, IsolatedHome(Path(td) / "home"):
        base = Path(td).resolve()
        for name, use_open_existing in (("direct.sqlite3", False), ("open_existing.sqlite3", True)):
            p = base / name
            _insert_v2_db(p, rows)
            h = HistoryDB.open_existing(p) if use_open_existing else HistoryDB(p)
            assert h is not None
            try:
                ver = int(h.conn.execute("PRAGMA user_version").fetchone()[0]) if h.conn is not None else -1
                backups = list(base.glob(f"{name}.bak_schema2_*.sqlite3"))
                conflicts_files = list(base.glob(f"{name}.migration_conflicts_*.json"))
                check(ver == 3 and h.count() == 2 and len(backups) == 1
                      and h.migration_backup == str(backups[0]),
                      f"{name} 迁移版本/计数/备份异常: ver={ver} count={h.count()} backups={backups}")
                bconn = sqlite3.connect(str(backups[0]))
                try:
                    bver = bconn.execute("PRAGMA user_version").fetchone()[0]
                    bcount = bconn.execute("SELECT COUNT(*) FROM organized_videos").fetchone()[0]
                finally:
                    bconn.close()
                check(bver == 2 and bcount == 3, f"迁移前备份应保留 v2 全量 3 行: {bver}/{bcount}")

                merged = h.get_by_key("LUXU-254||")
                check(merged is not None and merged["number"] == "259LUXU-254"
                      and merged["version_tier"] == 5 and merged["target_path"].endswith("best-b.mp4")
                      and merged["first_organized_at"] == ts1
                      and h.get_by_key("259LUXU-0254||") is None,
                      f"迁移应保留 rank 更高行与最早 first_organized_at: {merged}")
                check(h.migration_conflicts_file and Path(h.migration_conflicts_file).is_file()
                      and len(h.migration_conflicts) == 1 and len(conflicts_files) == 1
                      and (h.readonly if use_open_existing else not h.readonly),
                      f"迁移冲突属性/文件异常: {h.migration_conflicts_file}")
                cf_path = Path(h.migration_conflicts_file or "")
                raw_conf = cf_path.read_text(encoding="utf-8")
                cdata = json.loads(raw_conf)
                item = cdata[0] if isinstance(cdata, list) and cdata else {}
                check(TOKEN not in raw_conf and item.get("old_identity_key") == "259LUXU-0254||"
                      and item.get("number") == "259LUXU-0254"
                      and item.get("target_path", "").endswith("old-a.mp4")
                      and item.get("target_size") == 1000
                      and item.get("new_identity_key") == "LUXU-254||",
                      f"冲突 JSON 字段不完整: {cdata}")
            finally:
                h.close()

            # 再次打开幂等：不再备份、不重复写冲突文件或实例列表
            before_backs = set(base.glob(f"{name}.bak_schema2_*.sqlite3"))
            before_confs = set(base.glob(f"{name}.migration_conflicts_*.json"))
            again = HistoryDB.open_existing(p)
            assert again is not None
            try:
                check(again.migration_backup is None and again.migration_conflicts == []
                      and again.migration_conflicts_file is None
                      and set(base.glob(f"{name}.bak_schema2_*.sqlite3")) == before_backs
                      and set(base.glob(f"{name}.migration_conflicts_*.json")) == before_confs
                      and again.count() == 2 and again.lookup_fields("LUXU-254", None, None) is not None,
                      "迁移幂等性异常：重复打开再次迁移或重复报冲突")
            finally:
                again.close()

        # 无冲突 v2 库迁移时不生成冲突报告文件
        clean_p = base / "no_conflict.sqlite3"
        _insert_v2_db(clean_p, [rows[2]])
        clean_h = HistoryDB(clean_p)
        try:
            check(clean_h.migration_conflicts == [] and clean_h.migration_conflicts_file is None
                  and not list(base.glob(f"{clean_p.name}.migration_conflicts_*.json")),
                  "无合并冲突的旧库不应生成冲突报告文件")
        finally:
            clean_h.close()

        # history --number 归一化查询
        qdb = base / "query.sqlite3"
        qh = HistoryDB(qdb)
        qh.record_success(_archive_record("259LUXU-0254", 70 * MIB,
                                          f"{DEST}/LTX/259LUXU-0254-LTX/259LUXU-0254-LTX.mp4"))
        qh.record_success(_archive_record("ABC-999", 71 * MIB, f"{DEST}/其他/ABC/ABC-999/ABC-999.mp4"))
        qh.close()
        with FakeOpenListServer(files={f"{DEST}/LTX/note.txt": 10}) as srv:
            cfg = base / "config.json"
            write_test_config(cfg, base, srv.url, TOKEN, history_db=str(qdb), spec_cache="off")
            rc, out, err, _ = invoke_cli(["history", "--config", str(cfg), "--number", "LUXU-254", "--json"])
            doc = json.loads(out) if rc == 0 else {}
            recs = doc.get("records") or []
            check(rc == 0 and doc.get("total") == 2 and len(recs) == 1
                  and recs[0]["number"] == "259LUXU-0254",
                  f"history --number LUXU-254 应查到 259LUXU-0254: rc={rc} doc={doc} err={err[:200]}")
            rc2, out2, _, _ = invoke_cli(["history", "--config", str(cfg), "--number", "LUXU-254"])
            check(rc2 == 0 and "记录总数：2（显示 1 条）" in out2 and "259LUXU-0254" in out2,
                  f"history --number 文本展示应保持原记录字段: {out2[:300]}")


def _test_audit_dup_size_cli(check: Any) -> None:
    with tempfile.TemporaryDirectory() as td, IsolatedHome(Path(td) / "home"):
        base = Path(td).resolve()
        hist = base / "history.sqlite3"
        h = HistoryDB(hist)
        s_cross = 200 * MIB
        h.record_success(_archive_record(
            "ABC-001", s_cross, f"{DEST}/其他/ABC/ABC-001/ABC-001-私有片段.mp4"))
        h.record_success(_archive_record("XYZ-002", s_cross, f"{DEST}/其他/XYZ/XYZ-002/XYZ-002.mp4"))
        s_part = 300 * MIB
        h.record_success(_archive_record("DEF-001", s_part, f"{DEST}/其他/DEF/DEF-001/d1.mp4", part=1))
        h.record_success(_archive_record("DEF-001", s_part, f"{DEST}/其他/DEF/DEF-001/d2.mp4", part=2))
        s_small = 20 * MIB
        h.record_success(_archive_record("GHI-001", s_small, f"{DEST}/其他/GHI/GHI-001/g.mp4"))
        h.record_success(_archive_record("JKL-002", s_small, f"{DEST}/其他/JKL/JKL-002/j.mp4"))
        h.close()

        old_wait = RateLimiter.wait
        setattr(RateLimiter, "wait", lambda self: None)
        try:
            with FakeOpenListServer(files={f"{DEST}/LTX/note.txt": 10}, dirs=[f"{DEST}/LTX"]) as srv:
                cfg = base / "config.json"
                write_test_config(cfg, base, srv.url, TOKEN, history_db=str(hist), spec_cache="off",
                                  threshold_bytes=0)
                rc, out, err, _ = invoke_cli(["audit", "--config", str(cfg), "--dup-size", "--json"])
                doc = json.loads(out) if rc == 0 else {}
                ds = doc.get("dup_size") or {}
                groups = ds.get("groups") or []
                g0 = groups[0] if groups else {}
                check(rc == 0 and ds.get("enabled") is True and ds.get("group_count") == 1
                      and g0.get("size_bytes") == s_cross
                      and set(g0.get("numbers") or []) == {"ABC-001", "XYZ-002"}
                      and all({"number", "target_path", "target_name", "size_bytes"} <= set(r)
                              for r in g0.get("rows") or [])
                      and not srv.write_requests(),
                      f"audit --dup-size --json 分组异常: rc={rc} ds={ds} err={err[:200]}")

                rc, out, _, _ = invoke_cli(["audit", "--config", str(cfg), "--dup-size", "--json", "--privacy"])
                pdoc = json.loads(out) if rc == 0 else {}
                pds = pdoc.get("dup_size") or {}
                pg = (pds.get("groups") or [{}])[0]
                prows = pg.get("rows") or []
                check(rc == 0 and pds.get("enabled") is True and pds.get("group_count") == 1
                      and pg.get("size_bytes") == s_cross and set(pg.get("numbers") or []) == {"ABC-001", "XYZ-002"}
                      and len(prows) == 2
                      and all("number" in r and "size_bytes" in r and "target_path" not in r and "target_name" not in r
                              for r in prows)
                      and "私有片段" not in out and "target_path" not in out and "target_name" not in out
                      and f"{DEST}/" not in out,
                      f"audit --dup-size --privacy 泄露路径/文件名或缺计数: {out[:600]!r}")

                rc, out, _, _ = invoke_cli(["audit", "--config", str(cfg), "--dup-size"])
                check(rc == 0 and "同字节跨番号检查" in out and "ABC-001" in out and "XYZ-002" in out
                      and f"{DEST}/其他/ABC/ABC-001/ABC-001-私有片段.mp4" in out,
                      f"audit --dup-size 文本节异常: rc={rc} out={out[:500]!r}")

                # 任务总结开启时新增“同字节跨番号组数”一行
                sums = sorted((base / "runs" / "_summaries").glob("*_audit*.json"),
                              key=lambda p: p.stat().st_mtime_ns, reverse=True)
                found_metric = False
                for sp in sums[:5]:
                    try:
                        sd = json.loads(sp.read_text(encoding="utf-8"))
                    except Exception:
                        continue
                    labels = {m.get("label"): m.get("value") for m in (sd.get("metrics") or [])}
                    if "同字节跨番号组数" in labels:
                        found_metric = labels["同字节跨番号组数"] in (1, "1")
                        break
                check(found_metric, "任务总结未找到开启 --dup-size 时的同字节跨番号组数指标")

                # 空历史库文本提示“未发现同字节跨番号记录”
                empty_hist = base / "empty.sqlite3"
                HistoryDB(empty_hist).close()
                write_test_config(cfg, base, srv.url, TOKEN, history_db=str(empty_hist), spec_cache="off")
                rc, out, _, _ = invoke_cli(["audit", "--config", str(cfg), "--dup-size"])
                check(rc == 0 and "未发现同字节跨番号记录" in out, f"空库 audit 文本节异常: {out[:300]!r}")

                # 历史库关闭与文件不存在均 enabled=false 且退出 0、不创建文件
                write_test_config(cfg, base, srv.url, TOKEN, history_db="off", spec_cache="off")
                rc, out, _, _ = invoke_cli(["audit", "--config", str(cfg), "--dup-size", "--json"])
                d_off = json.loads(out) if rc == 0 else {}
                check(rc == 0 and d_off.get("dup_size", {}).get("enabled") is False
                      and bool(d_off.get("dup_size", {}).get("reason")),
                      f"history_db=off 时 --dup-size 应 enabled=false 且退出 0: {out[:300]!r}")

                missing_hist = base / "not_created.sqlite3"
                write_test_config(cfg, base, srv.url, TOKEN, history_db=str(missing_hist), spec_cache="off")
                rc, out, _, _ = invoke_cli(["audit", "--config", str(cfg), "--dup-size", "--json"])
                d_miss = json.loads(out) if rc == 0 else {}
                check(rc == 0 and d_miss.get("dup_size", {}).get("enabled") is False
                      and not missing_hist.exists(),
                      f"历史库不存在时 --dup-size 应 enabled=false 且不创建库: {out[:300]!r}")
        finally:
            setattr(RateLimiter, "wait", old_wait)


def _test_history_rebuild_dup_size(check: Any) -> None:
    s1, s_part, s_small = 70 * MIB, 90 * MIB, 20 * MIB
    unit_rows = [
        {"number": "ABC-001", "size": s1, "target_path": "/a/1.mp4", "target_name": "1.mp4"},
        {"number": "XYZ-002", "size_bytes": s1, "target_path": "/a/2.mp4"},
        {"number": "DEF-001", "size": s_part}, {"number": "DEF-001", "size": s_part, "part": 2},
        {"number": "GHI-001", "size": s_small}, {"number": "JKL-002", "size": s_small},
    ]
    ug = find_duplicate_size_groups(unit_rows, include_paths=False)
    check(len(ug) == 1 and ug[0]["size_bytes"] == s1 and ug[0]["numbers"] == ["ABC-001", "XYZ-002"]
          and ug[0]["row_count"] == 2 and "rows" not in ug[0],
          f"find_duplicate_size_groups 最小夹具统计异常: {ug}")

    files = {
        f"{DEST}/其他/ABC/ABC-001/ABC-001.mp4": s1,
        f"{DEST}/其他/XYZ/XYZ-002/XYZ-002.mp4": s1,
        f"{DEST}/其他/DEF/DEF-001/DEF-001-cd1.mp4": s_part,
        f"{DEST}/其他/DEF/DEF-001/DEF-001-cd2.mp4": s_part,
        f"{DEST}/其他/GHI/GHI-001/GHI-001.mp4": s_small,
        f"{DEST}/其他/JKL/JKL-002/JKL-002.mp4": s_small,
    }
    old_wait = RateLimiter.wait
    setattr(RateLimiter, "wait", lambda self: None)
    try:
        with tempfile.TemporaryDirectory() as td, IsolatedHome(Path(td) / "home"):
            base = Path(td).resolve()
            hist = base / "history.sqlite3"
            snap = base / "scan.json"
            with FakeOpenListServer(files=files) as srv:
                cfg = base / "config.json"
                write_test_config(cfg, base, srv.url, TOKEN, history_db=str(hist), spec_cache="off")

                rc, out, err, _ = invoke_cli(["history-rebuild", "--config", str(cfg), "--dump-rows", str(snap)])
                preview_doc: dict[str, Any] = {}
                if "{" in out:
                    try:
                        preview_doc, _ = json.JSONDecoder().raw_decode(out[out.index("{"):])
                    except Exception:
                        preview_doc = {}
                check(rc == 0 and snap.exists() and not hist.exists()
                      and preview_doc.get("duplicate_size_group_count") == 1
                      and len(preview_doc.get("duplicate_size_groups") or []) == 1
                      and "同字节跨番号检查" in out and not srv.write_requests(),
                      f"history-rebuild 预览同字节统计缺失或阻断: rc={rc} doc={preview_doc} err={err[:200]}")

                rc, out, _, _ = invoke_cli([
                    "history-rebuild", "--config", str(cfg), "--from-rows", str(snap), "--yes",
                ])
                result_json: dict[str, Any] = {}
                marker = "写入结果："
                if marker in out:
                    tail = out.split(marker, 1)[1].split("；OpenList", 1)[0]
                    try:
                        result_json = json.loads(tail)
                    except Exception:
                        result_json = {}
                check(rc == 0 and result_json.get("duplicate_size_group_count") == 1
                      and len(result_json.get("duplicate_size_groups") or []) == 1
                      and "同字节跨番号检查" in out and "ABC-001" in out,
                      f"history-rebuild --yes 同字节统计或文本提示异常: rc={rc} out={out[-800:]!r}")

                rc, out, _, _ = invoke_cli([
                    "history-rebuild", "--config", str(cfg), "--from-rows", str(snap), "--yes", "--privacy",
                ])
                check(rc == 0 and "ABC-001.mp4" not in out and "XYZ-002.mp4" not in out
                      and "duplicate_size_group_count" in out,
                      f"history-rebuild --privacy --yes 不得泄露文件名且保留统计: {out[-800:]!r}")

            # 写库后库内查询仍可用，且重建未把跨番号记录误合并为一条身份
            h = HistoryDB.open_existing(hist)
            assert h is not None
            try:
                nums = {r["number"] for r in h.all_records()}
                check("ABC-001" in nums and "XYZ-002" in nums,
                      f"history-rebuild 写库后跨番号记录应各自保留: {nums}")
            finally:
                h.close()
    finally:
        setattr(RateLimiter, "wait", old_wait)


def _run_number_normalize_test(check: Any) -> None:
    _test_number_key_matrix(check)
    _test_planner_identity_and_split(check)
    _test_planner_history_and_same_size(check)
    _test_schema3_migration_and_number_cli(check)
    _test_audit_dup_size_cli(check)
    _test_history_rebuild_dup_size(check)
