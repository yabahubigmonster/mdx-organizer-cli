"""离线自测：history-rebuild 扫描快照（预览落盘、--from-rows 复用、校验与隐私脱敏）。"""
from __future__ import annotations

import contextlib
import json
import os
import stat
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .. import cli
from ..config import Config
from ..history import HistoryDB
from ..rebuild_scan import (
    MAX_SNAPSHOT_AGE_HOURS,
    SNAPSHOT_SCHEMA,
    default_snapshot_path,
    load_scan_snapshot,
    write_scan_snapshot,
)
from .cli_support import IsolatedHome, invoke_cli, write_test_config
from .fake_openlist import FakeOpenListServer

TOKEN = "REBUILD_SNAP_SECRET_7q2m"
REBUILD_FILES = {
    "/盘/已整理/FC2/FC2-PPV-123456/FC2-PPV-123456.mp4": 100,
    "/盘/已整理/其他/ABC/ABC-123/ABC-123-1080P.mp4": 200,
    "/盘/已整理/国产/MD-0123/MD-0123.mp4": 300,
    "/盘/已整理/国产/NO_NUMBER/no_number_video.mp4": 10,
    "/盘/已整理/国产/NO_NUMBER/note.txt": 1,
}


@contextlib.contextmanager
def _forbid_openlist():
    """让 cli.OpenListClient 一旦被实例化就抛异常，证明 --from-rows 零客户端调用。"""
    orig = cli.OpenListClient
    calls: list[int] = []

    def _boom(_cfg):
        calls.append(1)
        raise RuntimeError("--from-rows 不应创建 OpenListClient")

    cli.OpenListClient = _boom
    try:
        yield calls
    finally:
        cli.OpenListClient = orig


def _records(db_path: Path) -> list[dict]:
    h = HistoryDB.open_existing(db_path)
    if h is None:
        return []
    try:
        return h.all_records()
    finally:
        h.close()


def _comparable(records: list[dict]) -> list[dict]:
    keys = (
        "identity_key", "number", "extra", "part", "version_tier", "mosaic", "subtitle",
        "size_bytes", "resolution_height", "category", "target_path", "folder_rel",
        "target_name", "source_path", "source_name", "spec_json",
    )
    return sorted(
        [{k: r.get(k) for k in keys} for r in records],
        key=lambda r: str(r.get("identity_key")),
    )


def _preset_old_record(db_path: Path, number: str = "OLD-777") -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    h = HistoryDB(str(db_path))
    try:
        h.record_success({
            "number": number, "size_bytes": 1, "resolution_height": 720,
            "category": "其他", "target_path": f"/盘/已整理/其他/OLD/{number}/{number}.mp4",
            "folder_rel": f"其他/OLD/{number}", "target_name": f"{number}.mp4",
            "path": f"/盘/待整理/{number}.mp4", "name": f"{number}.mp4", "mosaic": "有码",
            "extra": "", "part": "", "attributes": {}, "ext": "mp4", "kind": "catalog",
        })
    finally:
        h.close()


def _read_doc(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_doc(path: Path, doc: dict) -> None:
    path.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")


def _run_rebuild_snapshot_test(check):
    with tempfile.TemporaryDirectory() as td, IsolatedHome(Path(td) / "home"):
        base = Path(td).resolve()
        cfg = base / "config.json"
        with FakeOpenListServer(files=REBUILD_FILES) as srv:
            # ---------------- 1. 预览扫描生成默认快照 ----------------
            d1 = base / "s1"
            db1 = d1 / "history.sqlite3"
            write_test_config(cfg, base, srv.url, TOKEN, history_db=str(db1))
            rc, out, err, _ = invoke_cli(["history-rebuild", "--config", str(cfg)])
            snap1 = d1 / "history_rebuild_scan.json"
            check(rc == 0 and "历史库只读扫描预览" in out and "Traceback" not in err,
                  f"快照预览扫描异常: rc={rc} out={out[:400]!r} err={err!r}")
            check(snap1.exists() and not db1.exists() and not srv.write_requests(),
                  f"预览应生成默认快照且不写历史库/云盘: snap={snap1.exists()} db={db1.exists()}")
            doc1 = _read_doc(snap1) if snap1.exists() else {}
            check(doc1.get("schema") == SNAPSHOT_SCHEMA and doc1.get("dest_root") == "/盘/已整理"
                  and isinstance(doc1.get("created_at"), str) and len(doc1.get("rows") or []) == 3,
                  f"默认快照内容异常: {doc1.get('schema')} {doc1.get('dest_root')} {len(doc1.get('rows') or [])}")
            summ1 = doc1.get("summary") or {}
            check(summ1.get("folders_scanned") == 4 and summ1.get("videos_parsed") == 3
                  and summ1.get("videos_unparsed") == 1 and int(summ1.get("api_calls") or 0) > 0,
                  f"默认快照 summary 异常: {summ1}")
            check('"videos_parsed": 3' in out and str(snap1) in out and "--from-rows" in out
                  and "扫描快照已保存" in out,
                  f"预览应提示快照已保存与推荐命令: out={out[:600]!r}")
            tmp_left = [p.name for p in d1.iterdir() if p.name.endswith(".tmp")]
            check(not tmp_left, f"快照写入后不应残留临时文件: {tmp_left}")
            if os.name == "posix":
                mode = stat.S_IMODE(snap1.stat().st_mode)
                check(mode == 0o600, f"POSIX 快照权限应为 0600: {oct(mode)}")
            else:
                check(True, "Windows 跳过 POSIX 0600 权限断言")
            fake_cfg = Config(
                source_root="/盘/待整理", dest_root="/盘/已整理", history_db=str(db1), spec_cache="off",
            )
            check(default_snapshot_path(fake_cfg) == snap1.resolve(),
                  "default_snapshot_path 应位于历史库同目录")

            # ---------------- 2. --from-rows 预览：零客户端、不改历史库 ----------------
            d2 = base / "s2"
            db2 = d2 / "history.sqlite3"
            _preset_old_record(db2)
            db2_before = db2.read_bytes()
            write_test_config(cfg, base, srv.url, TOKEN, history_db=str(db2))
            srv.reset_requests()
            with _forbid_openlist() as calls:
                rc, out, err, _ = invoke_cli([
                    "history-rebuild", "--config", str(cfg), "--from-rows", str(snap1),
                ])
            check(rc == 0 and calls == [] and not srv.requests,
                  f"--from-rows 预览不应实例化 OpenListClient: rc={rc} calls={calls} reqs={len(srv.requests)}")
            check("历史库只读扫描预览" in out and '"from_snapshot": true' in out
                  and '"api_calls": 0' in out and str(snap1) in out
                  and "使用扫描快照" in out and "--yes --from-rows" in out and "不重扫" in out,
                  f"--from-rows 预览输出异常: {out[:700]!r}")
            check(db2.read_bytes() == db2_before, "--from-rows 预览不得修改历史库字节")
            check("Traceback" not in err, f"--from-rows 预览不应有 traceback: {err!r}")

            # ---------------- 3. --from-rows --yes 与直接 --yes 写库一致 ----------------
            d3 = base / "s3"
            db3 = d3 / "history.sqlite3"
            _preset_old_record(db3)
            write_test_config(cfg, base, srv.url, TOKEN, history_db=str(db3))
            rc, out, err, _ = invoke_cli(["history-rebuild", "--config", str(cfg), "--yes"])
            check(rc == 0 and "历史库已重建" in out and "旧历史库已备份" in out
                  and "Traceback" not in err,
                  f"直接 --yes 重建失败: rc={rc} out={out[:500]!r} err={err!r}")
            direct_records = _comparable(_records(db3))
            check(len(direct_records) == 3, f"直接 --yes 应写入 3 条记录: {len(direct_records)}")
            check((d3 / "history_rebuild_scan.json").exists(),
                  "直接 --yes 也应在写库前落盘默认快照")
            check(len(list(d3.glob("history.sqlite3.bak_destchange_*"))) == 1,
                  "直接 --yes 应生成旧历史库备份")

            d4 = base / "s4"
            db4 = d4 / "history.sqlite3"
            _preset_old_record(db4)
            write_test_config(cfg, base, srv.url, TOKEN, history_db=str(db4))
            with _forbid_openlist() as calls:
                rc, out, err, _ = invoke_cli([
                    "history-rebuild", "--config", str(cfg), "--from-rows", str(snap1), "--yes",
                ])
            check(rc == 0 and calls == [] and "Traceback" not in err,
                  f"--from-rows --yes 不应访问云盘: rc={rc} calls={calls} err={err!r}")
            check("历史库已重建" in out and "复用扫描快照" in out and '"inserted": 3' in out
                  and "OpenList 调用 0 次" in out and "旧历史库已备份" in out,
                  f"--from-rows --yes 输出异常: {out[:700]!r}")
            snap_records = _comparable(_records(db4))
            check(snap_records == direct_records,
                  f"--from-rows --yes 写入内容应与直接重建一致: {snap_records} != {direct_records}")
            by_num = {r["number"]: r for r in snap_records}
            abc = by_num.get("ABC-123", {})
            check(abc.get("resolution_height") == 1080 and abc.get("category") == "其他"
                  and abc.get("target_path") == "/盘/已整理/其他/ABC/ABC-123/ABC-123-1080P.mp4"
                  and abc.get("size_bytes") == 200,
                  f"--from-rows 重建关键字段异常: {abc}")
            backups = list(d4.glob("history.sqlite3.bak_destchange_*"))
            check(len(backups) == 1 and len(_records(backups[0])) == 1,
                  f"--from-rows --yes 应保留旧历史库备份: {backups}")

            # ---------------- 4. 校验失败分支：rc2、清晰中文、历史库不变 ----------------
            d5 = base / "s5"
            db5 = d5 / "history.sqlite3"
            _preset_old_record(db5)
            db5_before = db5.read_bytes()
            write_test_config(cfg, base, srv.url, TOKEN, history_db=str(db5))
            bad_dir = base / "bad_snaps"
            bad_dir.mkdir(parents=True, exist_ok=True)
            valid_doc = _read_doc(snap1)

            def run_bad(path: Path):
                return invoke_cli([
                    "history-rebuild", "--config", str(cfg), "--from-rows", str(path), "--yes",
                ])

            rc, out, err, _ = run_bad(bad_dir / "missing.json")
            check(rc == 2 and "快照不存在" in err and "Traceback" not in err,
                  f"快照缺失应 rc2: rc={rc} err={err!r}")

            corrupt = bad_dir / "corrupt.json"
            corrupt.write_text("{not valid json", encoding="utf-8")
            rc, out, err, _ = run_bad(corrupt)
            check(rc == 2 and "JSON" in err and "Traceback" not in err,
                  f"快照损坏应 rc2: rc={rc} err={err!r}")

            bad_schema = bad_dir / "schema.json"
            _write_doc(bad_schema, {**valid_doc, "schema": "mdx-history-rebuild-scan/0"})
            rc, out, err, _ = run_bad(bad_schema)
            check(rc == 2 and "版本不兼容" in err and "重新" in err,
                  f"schema 不符应 rc2: rc={rc} err={err!r}")

            other_dest = bad_dir / "dest.json"
            _write_doc(other_dest, {**valid_doc, "dest_root": "/盘/其他已整理"})
            rc, out, err, _ = run_bad(other_dest)
            check(rc == 2 and "别的已整理目录" in err and "不一致" in err,
                  f"dest_root 不匹配应 rc2: rc={rc} err={err!r}")

            tampered = bad_dir / "tampered.json"
            tdoc = json.loads(json.dumps(valid_doc))
            tdoc["rows"][0]["path"] = "/盘/别处/evil.mp4"
            tdoc["rows"][0]["target_path"] = "/盘/别处/evil.mp4"
            _write_doc(tampered, tdoc)
            rc, out, err, _ = run_bad(tampered)
            check(rc == 2 and "第 1 行" in err and "不在当前已整理目录内" in err,
                  f"越界 target_path 应 rc2: rc={rc} err={err!r}")

            missing_field = bad_dir / "missing_field.json"
            mdoc = json.loads(json.dumps(valid_doc))
            mdoc["rows"][0].pop("number", None)
            _write_doc(missing_field, mdoc)
            rc, out, err, _ = run_bad(missing_field)
            check(rc == 2 and "第 1 行" in err and "number" in err,
                  f"缺必需字段应 rc2: rc={rc} err={err!r}")

            rows_not_list = bad_dir / "rows_not_list.json"
            rdoc = json.loads(json.dumps(valid_doc))
            rdoc["rows"] = {"oops": 1}
            _write_doc(rows_not_list, rdoc)
            rc, out, err, _ = run_bad(rows_not_list)
            check(rc == 2 and "rows" in err and "列表" in err,
                  f"rows 非 list 应 rc2: rc={rc} err={err!r}")

            count_mismatch = bad_dir / "count_mismatch.json"
            cdoc = json.loads(json.dumps(valid_doc))
            cdoc["summary"]["videos_parsed"] = len(cdoc["rows"]) + 1
            _write_doc(count_mismatch, cdoc)
            rc, out, err, _ = run_bad(count_mismatch)
            check(rc == 2 and "videos_parsed" in err and "不一致" in err,
                  f"summary 条数不一致应 rc2: rc={rc} err={err!r}")

            naive_time = bad_dir / "naive_time.json"
            ndoc = json.loads(json.dumps(valid_doc))
            ndoc["created_at"] = "2026-01-01T00:00:00"
            _write_doc(naive_time, ndoc)
            rc, out, err, _ = run_bad(naive_time)
            check(rc == 2 and "created_at" in err and "时区" in err,
                  f"created_at 无时区应 rc2: rc={rc} err={err!r}")

            check(db5.read_bytes() == db5_before and not list(d5.glob("*.bak_destchange_*")),
                  "快照校验失败不得改动/备份历史库")

            # ---------------- 5. 过期快照与 --allow-stale ----------------
            d6 = base / "s6"
            db6 = d6 / "history.sqlite3"
            write_test_config(cfg, base, srv.url, TOKEN, history_db=str(db6))
            stale_doc = json.loads(json.dumps(valid_doc))
            stale_time = datetime.now(timezone.utc) - timedelta(hours=MAX_SNAPSHOT_AGE_HOURS + 1)
            stale_doc["created_at"] = stale_time.isoformat()
            stale_snap = bad_dir / "stale.json"
            _write_doc(stale_snap, stale_doc)
            with _forbid_openlist() as calls:
                rc, out, err, _ = invoke_cli([
                    "history-rebuild", "--config", str(cfg), "--from-rows", str(stale_snap), "--yes",
                ])
            check(rc == 2 and "过期" in err and "--allow-stale" in err and calls == []
                  and not db6.exists(),
                  f"过期快照应 rc2 且不写库: rc={rc} err={err!r} calls={calls}")
            with _forbid_openlist() as calls:
                rc, out, err, _ = invoke_cli([
                    "history-rebuild", "--config", str(cfg), "--from-rows", str(stale_snap),
                    "--yes", "--allow-stale",
                ])
            check(rc == 0 and calls == [] and "历史库已重建" in out and len(_records(db6)) == 3,
                  f"--allow-stale 应可复用过期快照: rc={rc} calls={calls} out={out[:400]!r} err={err!r}")
            future_doc = json.loads(json.dumps(valid_doc))
            future_doc["created_at"] = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
            future_snap = bad_dir / "future.json"
            _write_doc(future_snap, future_doc)
            loaded_future = load_scan_snapshot(future_snap, "/盘/已整理")
            check(loaded_future.get("schema") == SNAPSHOT_SCHEMA,
                  "小幅未来时钟偏差的快照应允许加载")

            # ---------------- 6. --from-rows 与 --dump-rows 互斥 ----------------
            d7 = base / "s7"
            db7 = d7 / "history.sqlite3"
            write_test_config(cfg, base, srv.url, TOKEN, history_db=str(db7))
            other_dump = base / "should_not_write.json"
            rc, out, err, _ = invoke_cli([
                "history-rebuild", "--config", str(cfg), "--from-rows", str(snap1),
                "--dump-rows", str(other_dump),
            ])
            check(rc == 2 and "互斥" in err and "--from-rows" in err and "--dump-rows" in err
                  and not other_dump.exists() and not db7.exists(),
                  f"--from-rows 与 --dump-rows 互斥应 rc2: rc={rc} err={err!r}")

            # ---------------- 7. --dump-rows 自定义路径 ----------------
            d8 = base / "s8"
            db8 = d8 / "history.sqlite3"
            write_test_config(cfg, base, srv.url, TOKEN, history_db=str(db8))
            custom_snap = base / "nested" / "custom_scan.json"
            rc, out, err, _ = invoke_cli([
                "history-rebuild", "--config", str(cfg), "--dump-rows", str(custom_snap),
            ])
            check(rc == 0 and custom_snap.exists() and "扫描快照已保存" in out
                  and str(custom_snap) in out and "--from-rows" in out
                  and not (d8 / "history_rebuild_scan.json").exists() and not db8.exists(),
                  f"--dump-rows 应写到指定路径: rc={rc} out={out[:500]!r} err={err!r}")
            with _forbid_openlist() as calls:
                rc, out, err, _ = invoke_cli([
                    "history-rebuild", "--config", str(cfg), "--from-rows", str(custom_snap), "--yes",
                ])
            check(rc == 0 and calls == [] and len(_records(db8)) == 3,
                  f"自定义快照应可用于 --from-rows --yes: rc={rc} calls={calls} err={err!r}")
            check(load_scan_snapshot(custom_snap, "/盘/已整理").get("rows") == valid_doc.get("rows"),
                  "自定义快照 rows 应与默认快照一致")

            # ---------------- 8. 隐私模式：从行快照预览/写库不泄露路径 ----------------
            d9 = base / "s9"
            db9 = d9 / "history.sqlite3"
            _preset_old_record(db9)
            write_test_config(cfg, base, srv.url, TOKEN, history_db=str(db9))
            with _forbid_openlist() as calls:
                rc, out, err, _ = invoke_cli([
                    "history-rebuild", "--config", str(cfg), "--from-rows", str(snap1), "--privacy",
                ])
            check(rc == 0 and calls == [] and "历史库只读扫描预览" in out
                  and '"dest_root": "已隐藏"' in out and '"from_snapshot": true' in out
                  and "/盘" not in out + err and str(base) not in out + err
                  and str(snap1) not in out + err,
                  f"隐私模式 --from-rows 预览泄露路径: out={out[:500]!r} err={err!r}")
            with _forbid_openlist() as calls:
                rc, out, err, _ = invoke_cli([
                    "history-rebuild", "--config", str(cfg), "--from-rows", str(snap1),
                    "--privacy", "--yes",
                ])
            check(rc == 0 and calls == [] and "历史库已重建" in out and "旧历史库已备份" in out
                  and "/盘" not in out + err and str(base) not in out + err
                  and str(snap1) not in out + err and len(_records(db9)) == 3,
                  f"隐私模式 --from-rows --yes 泄露路径: out={out[:500]!r} err={err!r}")

            # ---------------- 9. 直接 --yes 写库前已落盘快照 ----------------
            d10 = base / "s10"
            db10 = d10 / "history.sqlite3"
            write_test_config(cfg, base, srv.url, TOKEN, history_db=str(db10))
            orig_reset = cli.reset_history_db

            def _fail_reset(_path):
                raise RuntimeError("模拟写库中断")

            cli.reset_history_db = _fail_reset
            try:
                rc, out, err, _ = invoke_cli(["history-rebuild", "--config", str(cfg), "--yes"])
            finally:
                cli.reset_history_db = orig_reset
            snap10 = d10 / "history_rebuild_scan.json"
            check(rc == 1 and snap10.exists() and len(_read_doc(snap10).get("rows") or []) == 3
                  and not db10.exists(),
                  f"直接 --yes 即使写库中断也应已落盘快照: rc={rc} snap={snap10.exists()} db={db10.exists()}")
            with _forbid_openlist():
                rc, out, err, _ = invoke_cli([
                    "history-rebuild", "--config", str(cfg), "--from-rows", str(snap10), "--yes",
                ])
            check(rc == 0 and len(_records(db10)) == 3,
                  f"写库中断留下的快照应可用于恢复: rc={rc} err={err!r}")

            # 快照写入异常不留半截目标文件
            d11 = base / "s11"
            d11.mkdir(parents=True, exist_ok=True)
            target_fail = d11 / "bad_scan.json"
            target_fail.mkdir()  # 目标是目录，os.replace 必然失败

            def _try_write():
                write_scan_snapshot(target_fail, "/盘/已整理", [], {"folders_scanned": 0})

            try:
                _try_write()
                write_failed = False
            except Exception:
                write_failed = True
            check(write_failed and target_fail.is_dir()
                  and not list(d11.glob(".*.tmp")) and not list(d11.glob("*.tmp")),
                  "快照写失败应清理临时文件且不留下半截目标")
            check(not srv.write_requests(), "快照测试全程不应向 OpenList 发写请求")