"""离线自测：首次配置/目录锁定、failed_root 可选原地保留、一条龙 organize、历史库重建。"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import time
from argparse import Namespace
from pathlib import Path

from .. import cli
from ..config import Config, ConfigError, save_config_document
from ..executor import PlanExecutor
from ..history import HistoryDB, prepare_history_dest_change
from ..planner import build_plan, classify_rows
from ..probe import probe_rows
from ..scanner import scan_sources, scan_target_parents
from .support import _MockClient


class _FakeTTYStdin(io.StringIO):
    """模拟真实交互式终端的 stdin，用于回归覆盖自测对 TTY 状态的隐式依赖。"""

    def isatty(self) -> bool:
        return True


@contextlib.contextmanager
def _non_tty_stdin():
    """离线自测期间强制非 TTY stdin，避免用例意外进入 input() 读取终端或 EOF。"""
    original = sys.stdin
    sys.stdin = io.StringIO("")
    try:
        yield
    finally:
        sys.stdin = original


@contextlib.contextmanager
def _isolated_home(home: Path):
    """临时 HOME/USERPROFILE + 重定向 config 默认路径常量并清空配置相关环境变量，结束后完整恢复。"""
    from .isolation import isolated_home_scope

    with isolated_home_scope(home):
        yield


def _run_config_lock_and_history_change_test(check):
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        cfg_path = base / "config.json"
        hist_db = base / "history.sqlite3"
        init_args = Namespace(
            output=str(cfg_path), base_url="http://127.0.0.1:5244", token="t",
            source_root="/盘/待整理", dest_root="/盘/旧已整理", failed_root="",
            history_db=str(hist_db), spec_cache=str(base / "spec_cache.json"),
            ffprobe_path="auto", report_retention=0, force=False,
            confirm_change=None, history_mode=None,
        )
        with contextlib.redirect_stdout(io.StringIO()):
            rc = cli.cmd_config_init(init_args)
        check(rc == 0 and cfg_path.exists(), "config-init 首次配置应生成配置文件")
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        check("temp_root" not in raw, "新配置不应写入/要求 temp_root")
        check(raw.get("source_root") == "/盘/待整理" and raw.get("dest_root") == "/盘/旧已整理"
              and raw.get("failed_root") == "", "新配置应持久保存 source/dest 与可空 failed_root")
        cfg0 = Config.load(str(cfg_path), use_env=False)
        check(cfg0.failed_root == "" and cfg0.report_retention == 0,
              "未指定 failed_root 时应为空（原地保留），测试期 report_retention 默认 0")

        # 写入一条旧历史库记录，验证 dest_root 修改需精确输入“确认修改目录”并备份/迁移历史库
        db = HistoryDB(str(hist_db))
        row = {
            "number": "ABC-123", "extra": None, "part": None, "kind": "standard",
            "mosaic": "-LTX", "subtitle": False, "version_tier": 5, "version_label": "LTX",
            "version_source": "filename", "attributes": {"ltx": True}, "domestic": False,
            "domestic_reasons": [], "category": "LTX", "folder_rel": "LTX/ABC-123-LTX",
            "target_name": "ABC-123-LTX.mp4", "size": 100, "resolution_height": 1080,
            "resolution": "1080P", "ext": ".mp4",
        }
        db.record_success(row, "/盘/旧已整理/LTX/ABC-123-LTX/ABC-123-LTX.mp4")
        db.close()
        base_args = dict(
            config=str(cfg_path), profile=None, source_root="/盘/待整理",
            dest_root="/盘/新已整理", failed_root=None, history_mode="migrate",
        )
        original_stdin = sys.stdin
        fake_tty = _FakeTTYStdin("")
        sys.stdin = fake_tty
        try:
            with _non_tty_stdin():
                for phrase, label in ((None, "缺少确认"), ("确认修改", "确认文本不完整"), ("确认修改目录吧", "确认文本有多余字")):
                    try:
                        cli.cmd_config_set_dirs(Namespace(**base_args, confirm_change=phrase))
                        check(False, f"{label} 时不应修改目录")
                    except ConfigError:
                        check(True, f"{label} 已被拒绝")
        finally:
            sys.stdin = original_stdin
        check(fake_tty.tell() == 0, "缺少确认时自测不得从终端 stdin 读取输入")
        still = Config.load(str(cfg_path), use_env=False)
        check(still.dest_root == "/盘/旧已整理", "未完成二次确认时配置文件必须保持不变")

        with contextlib.redirect_stdout(io.StringIO()):
            cli.cmd_config_set_dirs(Namespace(**base_args, confirm_change="确认修改目录"))
        changed = Config.load(str(cfg_path), use_env=False)
        check(changed.dest_root == "/盘/新已整理", "输入精确六字确认后应更新 dest_root")
        backups = list(base.glob("config.json.bak_*"))
        check(bool(backups), "修改目录前应自动备份旧配置")
        hist_backups = list(base.glob("history.sqlite3.bak_destchange_*.sqlite3"))
        check(bool(hist_backups), "修改 dest_root 前应自动备份旧历史库")
        db2 = HistoryDB(str(hist_db), readonly=True)
        rows = db2.list_records(limit=5)
        db2.close()
        check(len(rows) == 1 and rows[0]["target_path"] == "/盘/新已整理/LTX/ABC-123-LTX/ABC-123-LTX.mp4",
              f"migrate 模式应批量替换 target_path 前缀: {rows}")
        # new 模式：再次改 dest_root，旧库应移到备份并新建空库
        new_db = base / "history_new.sqlite3"
        h = HistoryDB(str(new_db))
        h.record_success(row, "/盘/新已整理/LTX/ABC-123-LTX/ABC-123-LTX.mp4")
        h.close()
        info = prepare_history_dest_change(str(new_db), str(new_db), "/盘/新已整理", "/盘/最终整理", "new")
        hcheck = HistoryDB(str(new_db), readonly=True)
        cnt = hcheck.count()
        hcheck.close()
        check(not info.get("skipped") and Path(info["backup"]).exists() and cnt == 0,
              f"new 模式应备份旧库并新建空库: {info}")


def _run_failed_in_place_test(check):
    with tempfile.TemporaryDirectory() as td:
        cfg = Config(
            source_root="/media/待整理", dest_root="/media/已整理", failed_root="",
            exclude_names=[], threshold_bytes=0, request_interval=0.1, workers=1,
            dir_settle_seconds=0.0, history_db="off", spec_cache="off",
        )
        files = {
            "/media/待整理/ABC-999.mp4": 100,
            "/media/待整理/ABC-999.zh.srt": 10,
            "/media/待整理/sub/DEF-111-C.mp4": 300,
            "/media/待整理/sub/cover.jpg": 5,
            "/media/待整理/OK-001.mp4": 400,
        }
        client = _MockClient(cfg, files)
        snap = scan_sources(client, cfg)
        rows = classify_rows(snap, 0, cfg.to_public_dict())
        for r in rows:
            if r["name"].startswith("ABC-999"):
                r["action"] = "hold"
                r["reason"] = "resolution_probe_unknown"
            elif r["name"] == "DEF-111-C.mp4":
                r["action"] = "hold"
                r["reason"] = "resolution_manual_review"
        target_before = scan_target_parents(client, cfg, sorted({r["parent_rel"] for r in rows if r.get("parent_rel")}))
        plan = build_plan(snap, target_before, 0, {}, cfg.to_public_dict(), rows=rows)
        s = plan["summary"]
        check(s.get("failed_count") == 2 and s.get("failed_root") == ""
              and s.get("failed_root_configured") is False and s.get("failed_in_place_count") == 2,
              f"未配置 failed_root 时计划应标记原地保留: {s}")
        failed_rows = [r for r in plan["rows"] if r.get("action") == "failed"]
        check(len(failed_rows) == 2
              and all(r.get("failed_target_path") is None and r.get("failed_mode") == "in_place"
                      and r.get("failed_marked_name", "").startswith("[失败-") for r in failed_rows),
              f"failed 行应无目标路径并标记 in_place 与失败前缀: {failed_rows}")
        plan_path = Path(td) / "plan.json"
        plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
        ex = PlanExecutor(client, cfg, plan_path, workers=1)
        summary = ex.run()
        ex.actions_fh.close()
        check(not summary["errors"], f"原地保留执行复核错误: {summary['errors']}")
        check(summary.get("failed_in_place_count") == 2
              and all(x.get("mode") == "in_place" and x.get("done") and x.get("verified")
                      for x in summary.get("failed_items") or []),
              f"汇总应逐条确认原地保留: {summary.get('failed_items')}")
        check(any("failed_root" in w for w in summary.get("warnings") or []),
              f"未配置 failed_root 且有失败项应生成警告: {summary.get('warnings')}")
        nodes = client.nodes
        check(nodes.get("/media/待整理/[失败-分辨率未知] ABC-999.mp4") == 100
              and nodes.get("/media/待整理/[失败-分辨率未知] ABC-999.zh.srt") == 10
              and nodes.get("/media/待整理/sub/[失败-分辨率无法分档] DEF-111-C.mp4") == 300
              and nodes.get("/media/待整理/sub/cover.jpg") == 5
              and "/media/待整理/ABC-999.mp4" not in nodes
              and "/media/待整理/DEF-111-C.mp4" not in nodes,
              "识别失败文件与字幕应原地加前缀保留，所在目录附属文件不应删除")
        check("/media/已整理/其他/OK/OK-001/OK-001.mp4" in nodes,
              "同批次可正常归档的文件应继续归档")
        ops_before = len(client.ops)
        ex2 = PlanExecutor(client, cfg, plan_path, workers=1)
        summary2 = ex2.run()
        ex2.actions_fh.close()
        check(not summary2["errors"] and len(client.ops) == ops_before,
              "原地保留失败项续跑不应产生额外写操作或错误")

        # 下一次全新整理扫描：凭失败前缀直接跳过重复解析/探测，不再改名
        snap_fresh = scan_sources(client, cfg)
        rows_fresh = classify_rows(snap_fresh, 0, cfg.to_public_dict())
        plan_fresh = build_plan(snap_fresh, {"parents": {}}, 0, {}, cfg.to_public_dict(), rows=rows_fresh)
        failed_fresh = [r for r in plan_fresh["rows"] if r.get("action") == "failed"]
        check({r["name"] for r in failed_fresh} == {
            "[失败-分辨率未知] ABC-999.mp4", "[失败-分辨率无法分档] DEF-111-C.mp4"}
              and all(r.get("failed_already_marked") and r.get("number") is None for r in failed_fresh),
              f"下一次整理应凭前缀识别已标记失败视频并跳过解析: {failed_fresh}")
        check({r.get("reason") for r in failed_fresh} == {
            "resolution_probe_unknown", "resolution_manual_review"},
              "已标记失败视频应按前缀恢复失败原因")
        sub_fresh = [
            (r["name"], Path(x["path"]).name)
            for r in failed_fresh for x in (r.get("subtitle_sources") or [])
        ]
        check(("[失败-分辨率未知] ABC-999.mp4", "[失败-分辨率未知] ABC-999.zh.srt") in sub_fresh,
              f"已标记视频与已标记字幕应重新匹配附着: {sub_fresh}")
        fresh_dir = Path(td) / "fresh"
        fresh_dir.mkdir()
        fresh_plan_path = fresh_dir / "plan.json"
        fresh_plan_path.write_text(json.dumps(plan_fresh, ensure_ascii=False), encoding="utf-8")
        ops_fresh_before = len(client.ops)
        ex_fresh = PlanExecutor(client, cfg, fresh_plan_path, workers=1)
        summary_fresh = ex_fresh.run()
        ex_fresh.actions_fh.close()
        check(not summary_fresh["errors"] and len(client.ops) == ops_fresh_before
              and summary_fresh.get("failed_in_place_count") == 2
              and all(x.get("already_marked") and x.get("done") and x.get("verified")
                      for x in summary_fresh.get("failed_items") or [])
              and any("failed_root" in w for w in summary_fresh.get("warnings") or []),
              f"下一次整理应跳过重复改名并继续报告失败项与警告: {summary_fresh}")

        # 已标记失败视频必须在探测候选之外，不能触发 ffprobe / spec_cache 查询
        probe_calls = []
        probe_summary = probe_rows(
            rows_fresh, client, cfg, cache=None,
            probe_fn=lambda row: (probe_calls.append(row["name"]) or {"status": "unknown"}),
        )
        check(probe_summary["candidates"] == 0 and probe_summary["probed"] == 0 and not probe_calls,
              f"已标记失败视频不应进入规格探测候选: {probe_summary} / {probe_calls}")

        # 兼容“扩展名后附带 LTX”与 VIDEO_EXTS 中的非 VALID 扩展名（如 .ISO）的已标记视频
        edge_snap = {
            "files": [
                {"path": "/media/待整理/[失败-格式不支持] ABC-123.mp4 LTX",
                 "parent": "/media/待整理", "name": "[失败-格式不支持] ABC-123.mp4 LTX",
                 "size": 100, "rel_path": "[失败-格式不支持] ABC-123.mp4 LTX"},
                {"path": "/media/待整理/[失败-格式不支持] 神秘.iso",
                 "parent": "/media/待整理", "name": "[失败-格式不支持] 神秘.iso",
                 "size": 100, "rel_path": "[失败-格式不支持] 神秘.iso"},
            ],
            "source_dirs": [], "excluded_seen": [], "errors": [],
        }
        edge_rows = classify_rows(edge_snap, 0, cfg.to_public_dict())
        edge_plan = build_plan(edge_snap, {"parents": {}}, 0, {}, cfg.to_public_dict(), rows=edge_rows)
        check(len(edge_plan["rows"]) == 2
              and all(r.get("action") == "failed" and r.get("number") is None
                      and r.get("failed_already_marked")
                      and r.get("failed_marked_name") == r.get("name")
                      for r in edge_plan["rows"]),
              f"带 LTX 后缀或 .iso 的已标记视频应恢复为失败项，不能被误解析归档: {edge_plan['rows']}")

        # 缺少 dest_root 时应中止且不得自动创建根目录
        cfg2 = Config(source_root="/r/待整理", dest_root="/r/已整理", failed_root="",
                      exclude_names=[], threshold_bytes=0, history_db="off", spec_cache="off")
        files2 = {"/r/待整理/AA-001.mp4": 100}
        client2 = _MockClient(cfg2, files2)
        client2.nodes.pop("/r/已整理", None)
        snap2 = scan_sources(client2, cfg2)
        rows2 = classify_rows(snap2, 0, cfg2.to_public_dict())
        plan2 = build_plan(snap2, {"parents": {}}, 0, {}, cfg2.to_public_dict(), rows=rows2)
        p2_dir = Path(td) / "plan2"
        p2_dir.mkdir()
        p2 = p2_dir / "plan.json"
        p2.write_text(json.dumps(plan2, ensure_ascii=False), encoding="utf-8")
        ex3 = PlanExecutor(client2, cfg2, p2, workers=1)
        raised = False
        try:
            ex3.run()
        except Exception as exc:
            raised = "已整理目录" in str(exc) or "不存在" in str(exc)
        finally:
            ex3.actions_fh.close()
        check(raised and not client2.mkdir_calls and "/r/已整理" not in client2.nodes,
              "dest_root 不存在应中止，工具不得自动创建根目录")


def _run_organize_and_retention_test(check):
    with tempfile.TemporaryDirectory() as td, _isolated_home(Path(td) / "home"):
        base = Path(td)
        cfg_path = base / "config.json"
        runs_dir = base / "runs"
        cfg = Config(
            source_root="/media/待整理", dest_root="/media/已整理", failed_root="",
            exclude_names=[], threshold_bytes=0, request_interval=0.05, workers=1,
            dir_settle_seconds=0.0, history_db="off", spec_cache="off", probe_specs=False,
            runs_dir=str(runs_dir), report_retention=2,
        )
        data = cfg.to_public_dict()
        data.update({"base_url": "http://x", "token": "t", "runs_dir": str(runs_dir)})
        save_config_document(cfg_path, data)
        # 造 3 个历史运行目录，验证只保留最近 2 次（含本次）
        for i in range(3):
            rd = runs_dir / f"old_{i}"
            rd.mkdir(parents=True)
            (rd / "plan.json").write_text("{}", encoding="utf-8")
            ts = time.time() - 100 + i
            os.utime(rd, (ts, ts))
        files = {
            "/media/待整理/ABP-146.mp4": 100,
            "/media/待整理/无法识别视频.mp4": 66,
            "/media/待整理/无法识别视频.zh.srt": 6,
        }
        mock = _MockClient(cfg, files)
        orig_client = cli.OpenListClient
        cli.OpenListClient = lambda _cfg: mock
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                rc = cli.cmd_organize(Namespace(
                    config=str(cfg_path), profile=None, privacy=False,
                    no_probe=False, workers=1,
                ))
        finally:
            cli.OpenListClient = orig_client
        text = out.getvalue()
        check(rc == 0 and "整理完成" in text and "复核存在错误" not in text,
              f"organize 应成功并输出最终报告: {text[:300]}")
        check("[1/5]" not in text and "归档进度" not in text and "SUMMARY" not in text,
              "organize 终端只输出最终报告，不含计划/执行中间进度")
        check("识别失败文件（原地加失败前缀保留，未配置 failed_root）" in text
              and "番号无法识别（number_unrecognized）" in text
              and "[失败-番号无法识别] 无法识别视频.mp4" in text,
              f"organize 最终报告应明确列出番号识别失败视频: {text}")
        check(mock.nodes.get("/media/待整理/[失败-番号无法识别] 无法识别视频.mp4") == 66
              and mock.nodes.get("/media/待整理/[失败-番号无法识别] 无法识别视频.zh.srt") == 6
              and "/media/待整理/无法识别视频.mp4" not in mock.nodes,
              "未配置 failed_root 时番号识别失败视频与字幕应原地加前缀保留")
        run_dirs = sorted([p for p in runs_dir.iterdir() if p.is_dir() and p.name != "_recycle"])
        check(len(run_dirs) == 2, f"report_retention=2 应只保留最近 2 次运行目录: {[p.name for p in run_dirs]}")
        recycle = runs_dir / "_recycle"
        check(recycle.exists() and len([p for p in recycle.iterdir() if p.is_dir()]) == 2,
              "更早运行目录应移入 runs/_recycle 而非永久删除")
        cur = [p for p in run_dirs if (p / "organize.log").exists()]
        check(len(cur) == 1 and (cur[0] / "plan.json").exists() and (cur[0] / "exec_summary.json").exists()
              and (cur[0] / "report.md").exists() and "[1/5]" in (cur[0] / "organize.log").read_text(encoding="utf-8"),
              "organize 应生成本地日志、plan、exec_summary 与 report.md")
        check(mock.nodes.get("/media/已整理/其他/ABP/ABP-146/ABP-146.mp4") == 100,
              "organize 应自动执行归档")


def _run_unparsed_video_failed_move_test(check):
    """番号识别失败/视频格式暂不支持解析的视频：按 failed_root 规则迁入，字幕随迁，非视频不误入。"""
    with tempfile.TemporaryDirectory() as td:
        cfg = Config(
            source_root="/盘/待整理", dest_root="/盘/已整理", failed_root="/盘/识别失败",
            exclude_names=[], threshold_bytes=0, request_interval=0.1, workers=1,
            dir_settle_seconds=0.0, history_db="off", spec_cache="off",
        )
        files = {
            "/盘/待整理/无法识别视频.mp4": 111,
            "/盘/待整理/无法识别视频.zh.srt": 7,
            "/盘/待整理/神秘格式.ISO": 222,
            "/盘/待整理/封面.jpg": 1,
            "/盘/待整理/说明.txt": 2,
        }
        client = _MockClient(cfg, files)
        snap = scan_sources(client, cfg)
        rows = classify_rows(snap, 0, cfg.to_public_dict())
        target_before = scan_target_parents(
            client, cfg, sorted({r["parent_rel"] for r in rows if r.get("parent_rel")})
        )
        plan = build_plan(snap, target_before, 0, {}, cfg.to_public_dict(), rows=rows)
        failed = {r["name"]: r for r in plan["rows"] if r.get("action") == "failed"}
        check(set(failed) == {"无法识别视频.mp4", "神秘格式.ISO"},
              f"番号识别失败/视频格式不支持的视频应全部转入 failed: {set(failed)}")
        check(failed["无法识别视频.mp4"]["reason"] == "number_unrecognized"
              and failed["神秘格式.ISO"]["reason"] == "number_unsupported_ext"
              and failed["无法识别视频.mp4"].get("failed_marked_name") == "[失败-番号无法识别] 无法识别视频.mp4"
              and failed["神秘格式.ISO"].get("failed_marked_name") == "[失败-格式不支持] 神秘格式.ISO"
              and all(r.get("failed_mode") == "move"
                      and r.get("failed_target_path") == f"/盘/识别失败/{r['failed_marked_name']}"
                      for r in failed.values()),
              "番号识别失败/格式不支持视频应带原因前缀指向 failed_root")
        check(plan["summary"].get("failed_reasons", {}).get("number_unrecognized") == 1
              and plan["summary"].get("failed_reasons", {}).get("number_unsupported_ext") == 1,
              f"计划汇总应记录番号失败原因: {plan['summary'].get('failed_reasons')}")
        skip_names = {r["name"] for r in plan["rows"] if r.get("action") == "skip"}
        check("封面.jpg" in skip_names and "说明.txt" in skip_names
              and "无法识别视频.zh.srt" not in failed,
              "非视频附属文件与字幕不应进入识别失败行")
        plan_path = Path(td) / "plan.json"
        plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
        ex = PlanExecutor(client, cfg, plan_path, workers=1)
        summary = ex.run()
        ex.actions_fh.close()
        check(not summary["errors"], f"番号识别失败迁入执行复核错误: {summary['errors']}")
        nodes = client.nodes
        check(nodes.get("/盘/识别失败/[失败-番号无法识别] 无法识别视频.mp4") == 111
              and nodes.get("/盘/识别失败/[失败-番号无法识别] 无法识别视频.zh.srt") == 7
              and nodes.get("/盘/识别失败/[失败-格式不支持] 神秘格式.ISO") == 222,
              "番号识别失败视频及字幕应加原因前缀迁入识别失败目录")
        check(nodes.get("/盘/识别失败/封面.jpg") is None and nodes.get("/盘/识别失败/说明.txt") is None,
              "非视频附属文件不应迁入识别失败目录")
        items = summary.get("failed_items") or []
        check({x["name"] for x in items} == {
            "[失败-番号无法识别] 无法识别视频.mp4", "[失败-格式不支持] 神秘格式.ISO"}
              and {x.get("original_name") for x in items} == {"无法识别视频.mp4", "神秘格式.ISO"}
              and all(x.get("mode") == "move" and x.get("done") and x.get("verified")
                      and x.get("renamed") for x in items),
              f"汇总应逐条确认番号失败带标记迁入: {items}")
        check(summary["counts"].get("failed_subtitle_files_total") == 1
              and summary["counts"].get("failed_subtitle_files_done") == 1,
              f"番号失败随迁字幕计数异常: {summary['counts']}")


def _run_history_rebuild_test(check):
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        cfg_path = base / "config.json"
        hist_db = base / "history.sqlite3"
        cfg = Config(
            source_root="/盘/待整理", dest_root="/盘/已整理", failed_root="",
            exclude_names=[], threshold_bytes=0, history_db=str(hist_db), spec_cache="off",
            probe_specs=False, runs_dir=str(base / "runs"),
        )
        data = cfg.to_public_dict()
        data.update({"base_url": "http://x", "token": "t", "runs_dir": str(base / "runs")})
        save_config_document(cfg_path, data)
        files = {
            "/盘/已整理/其他/ABP/ABP-146/ABP-146-1080P-C.mp4": 1000,
            "/盘/已整理/其他/ABP/ABP-146/ABP-146-1080P-C.srt": 10,
            "/盘/已整理/LTX/ABP-147/ABP-147-LTX.mp4": 900,
        }
        mock = _MockClient(cfg, files)
        orig_client = cli.OpenListClient
        cli.OpenListClient = lambda _cfg: mock
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                rc_prev = cli.cmd_history_rebuild(Namespace(
                    config=str(cfg_path), profile=None, privacy=False, yes=False,
                ))
            check(rc_prev == 0 and not hist_db.exists(), "history-rebuild 默认只读预览不写历史库")
            with contextlib.redirect_stdout(io.StringIO()):
                rc_yes = cli.cmd_history_rebuild(Namespace(
                    config=str(cfg_path), profile=None, privacy=False, yes=True,
                ))
        finally:
            cli.OpenListClient = orig_client
        check(rc_yes == 0, "history-rebuild --yes 应成功")
        db = HistoryDB(str(hist_db), readonly=True)
        rows = db.list_records(limit=10)
        db.close()
        by_num = {r["number"]: r for r in rows}
        check(len(rows) == 2 and "ABP-146" in by_num and "ABP-147" in by_num,
              f"history-rebuild 应重建两条归档记录: {rows}")
        r146 = by_num.get("ABP-146", {})
        check(r146.get("category") == "其他" and r146.get("resolution_height") == 1080
              and r146.get("subtitle") == 1 and r146.get("target_path", "").endswith("ABP-146-1080P-C.mp4"),
              f"rebuild 记录应解析分类/分辨率/字幕: {r146}")

def _run_marked_failed_protocol_test(check):
    """失败前缀协议：已标记视频重扫不重复加前缀、不探测；配置 failed_root 时仍按原规则迁入。"""
    with tempfile.TemporaryDirectory() as td:
        cfg = Config(
            source_root="/盘/待整理", dest_root="/盘/已整理", failed_root="/盘/识别失败",
            exclude_names=[], threshold_bytes=0, request_interval=0.1, workers=1,
            dir_settle_seconds=0.0, history_db="off", spec_cache="off",
        )
        files = {
            "/盘/待整理/[失败-分辨率未知] ABC-123.mp4": 100,
            "/盘/待整理/ABC-123.zh.srt": 5,
            "/盘/识别失败/keep.mp4": 9,
        }
        client = _MockClient(cfg, files)
        snap = scan_sources(client, cfg)
        rows = classify_rows(snap, 0, cfg.to_public_dict())
        marked = [r for r in rows if r["name"] == "[失败-分辨率未知] ABC-123.mp4"]
        check(len(marked) == 1 and marked[0].get("number") is None
              and marked[0].get("failed_marker_reason") == "resolution_probe_unknown"
              and marked[0].get("failed_already_marked") is True,
              f"带失败前缀视频应直接按标记归因，不解析番号: {marked}")
        plan = build_plan(snap, {"parents": {}}, 0, {}, cfg.to_public_dict(), rows=rows)
        failed = [r for r in plan["rows"] if r.get("action") == "failed"]
        check(len(failed) == 1 and failed[0].get("failed_already_marked")
              and failed[0].get("failed_marked_name") == "[失败-分辨率未知] ABC-123.mp4"
              and failed[0].get("failed_target_path") == "/盘/识别失败/[失败-分辨率未知] ABC-123.mp4",
              f"已标记失败视频再次计划不应改变前缀，目标仍指向 failed_root: {failed}")
        plan_path = Path(td) / "plan.json"
        plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
        ex = PlanExecutor(client, cfg, plan_path, workers=1)
        summary = ex.run()
        ex.actions_fh.close()
        nodes = client.nodes
        check(not summary["errors"]
              and nodes.get("/盘/识别失败/[失败-分辨率未知] ABC-123.mp4") == 100
              and nodes.get("/盘/识别失败/[失败-分辨率未知] ABC-123.zh.srt") == 5
              and "/盘/待整理/[失败-分辨率未知] ABC-123.mp4" not in nodes
              and "/盘/待整理/ABC-123.mp4" not in nodes,
              f"已标记视频迁入 failed_root 不应重复加前缀，字幕应同步: {summary['errors']}")
        items = summary.get("failed_items") or []
        check(len(items) == 1 and items[0].get("already_marked") is True
              and items[0].get("renamed") is False
              and items[0].get("original_name") == "[失败-分辨率未知] ABC-123.mp4",
              f"已标记项汇总应保留原名并标记 already_marked: {items}")
        # 已标记字幕与新视频重扫，不重复加前缀
        # 反向：已标记字幕残留在源目录（例如上次迁入失败）时不识别成新的失败视频
        files2 = {
            "/盘/待整理/[失败-番号无法识别] ABC-777.mp4": 50,
            "/盘/待整理/[失败-番号无法识别] ABC-777.zh.srt": 4,
            "/盘/识别失败/keep.mp4": 9,
        }
        client2 = _MockClient(cfg, files2)
        snap2 = scan_sources(client2, cfg)
        rows2 = classify_rows(snap2, 0, cfg.to_public_dict())
        check(any(r["name"] == "[失败-番号无法识别] ABC-777.mp4"
                  and r.get("failed_marker_reason") == "number_unrecognized" for r in rows2),
              "已标记带番号视频应按失败标记归因，不能被误归档")
        plan2 = build_plan(snap2, {"parents": {}}, 0, {}, cfg.to_public_dict(), rows=rows2)
        check(not [r for r in plan2["rows"] if r.get("action") in ("move", "copy")],
              f"已标记失败视频不应进入归档动作: {plan2['rows']}")


def _run_marked_failed_move_resume_test(check):
    """源目录改名成功后迁入失败：同计划续跑应继续迁入，不重复改名或产生副本。"""
    with tempfile.TemporaryDirectory() as td:
        cfg = Config(
            source_root="/盘/待整理", dest_root="/盘/已整理", failed_root="/盘/识别失败",
            exclude_names=[], threshold_bytes=0, request_interval=0.1, workers=1,
            dir_settle_seconds=0.0, history_db="off", spec_cache="off",
        )
        class _FlakyMoveClient(_MockClient):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.move_fail_left = 1
            def move(self, src_dir, dst_dir, name):
                if self.move_fail_left > 0:
                    self.move_fail_left -= 1
                    raise RuntimeError("injected move failure for resume test")
                return super().move(src_dir, dst_dir, name)
        files = {
            "/盘/待整理/无法识别视频.mp4": 111,
            "/盘/待整理/无法识别视频.zh.srt": 7,
            "/盘/识别失败/keep.mp4": 9,
        }
        client = _FlakyMoveClient(cfg, files)
        snap = scan_sources(client, cfg)
        rows = classify_rows(snap, 0, cfg.to_public_dict())
        plan = build_plan(snap, {"parents": {}}, 0, {}, cfg.to_public_dict(), rows=rows)
        plan_path = Path(td) / "plan.json"
        plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
        ex = PlanExecutor(client, cfg, plan_path, workers=1)
        summary = ex.run()
        ex.actions_fh.close()
        renamed_src = "/盘/待整理/[失败-番号无法识别] 无法识别视频.mp4"
        check(bool(summary.get("errors"))
              and client.nodes.get(renamed_src) == 111
              and "/盘/待整理/无法识别视频.mp4" not in client.nodes,
              f"改名成功但迁入失败时应保留带前缀源文件并记录错误: {summary.get('errors')}")
        ops_before_resume = len(client.ops)
        ex2 = PlanExecutor(client, cfg, plan_path, workers=1)
        summary2 = ex2.run()
        ex2.actions_fh.close()
        check(not summary2["errors"]
              and client.nodes.get("/盘/识别失败/[失败-番号无法识别] 无法识别视频.mp4") == 111
              and client.nodes.get("/盘/识别失败/[失败-番号无法识别] 无法识别视频.zh.srt") == 7
              and renamed_src not in client.nodes
              and len([k for k in client.nodes if "无法识别视频" in k and not k.endswith(".srt")]) == 1,
              f"续跑应完成迁入且不重复加前缀/不产生副本: {summary2.get('errors')} {client.nodes}")
        resumed_ops = client.ops[ops_before_resume:]
        check(len(resumed_ops) == 3
              and resumed_ops[0] == ("move", renamed_src,
                                     "/盘/识别失败/[失败-番号无法识别] 无法识别视频.mp4")
              and resumed_ops[1] == ("move", "/盘/待整理/无法识别视频.zh.srt",
                                     "/盘/识别失败/无法识别视频.zh.srt")
              and resumed_ops[2] == ("rename", "/盘/识别失败/无法识别视频.zh.srt",
                                     "/盘/识别失败/[失败-番号无法识别] 无法识别视频.zh.srt"),
              f"续跑应只完成视频迁入与字幕迁入改名: {resumed_ops}")
