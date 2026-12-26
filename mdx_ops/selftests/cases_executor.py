"""离线自测：Mock 执行器全流程（归档、替换、字幕、识别失败与历史库）。"""
from __future__ import annotations

import json
import tempfile
import threading
from pathlib import Path

from ..config import Config, ConfigError
from ..executor import PlanExecutor
from ..history import HistoryDB
from ..planner import build_plan, classify_rows
from ..scanner import (
    fetch_folder_files,
    scan_sources,
    scan_target_parents,
)
from .support import _make_plan_for_test, _MockClient


def _run_mock_executor_test(check):
    cfg = Config(
        temp_root="/media", folder_version_rules=[{"folder": "来源A", "version": "LTX"}],
        exclude_names=["排除目录"], threshold_bytes=300,
        request_interval=0.1, workers=2, dir_settle_seconds=0.0,
    )
    files = {
        "/media/新建文件夹-1/AA-001.mp4": 400,
        "/media/新建文件夹-1/BB-002.mp4": 100,
        "/media/新建文件夹-1/www@CC-003.mp4": 500,
        "/media/新建文件夹-1/4k@CC-003.mp4": 400,
        "/media/新建文件夹-1/DD-004-CD1.mp4": 400,
        "/media/新建文件夹-1/DD-004-CD2.mp4": 400,
        "/media/新建文件夹-1/ABP-146-C.mp4": 450,
        "/media/来源A/ABP-146-U.mp4": 600,
        "/media/FC2源/FC2-1234567-C.mp4": 700,
        "/media/有字幕/ABP-147.mp4": 800,
        "/media/有字幕/ABP-147.srt": 10,
        "/media/只有海报/cover.nfo": 50,
        "/media/冲突源/EE-005.mp4": 500,
        "/media/冲突源/II-009.mp4": 300,
        "/media/排除目录/keep.mp4": 999,
        "/media/其他/EE/EE-005/EE-005.mp4": 500,
        "/media/其他/II/II-009": None,
        "/media/LTX/LEGACY-001/LEGACY-001-LTX.mp4": 1234,
    }
    client = _MockClient(cfg, files)
    try:
        snap = scan_sources(client, cfg)
        # 扫描应跳过全部分类根（LTX/FC2/破解/其他）和排除目录
        names = {f["name"] for f in snap["files"]}
        check("keep.mp4" not in names, "排除目录不应扫描")
        check("LEGACY-001-LTX.mp4" not in names, "LTX 分类根不应作为源扫描")
        check("EE-005.mp4" in names and "II-009.mp4" in names, "源目录应包含待整理视频")
        check(snap["excluded_seen"] == ["排除目录"], "应识别排除目录但不进入")

        pre_rows = classify_rows(snap, cfg.threshold_bytes, cfg.to_public_dict())
        parent_rels = sorted({r["parent_rel"] for r in pre_rows if r.get("parent_rel")})
        target_before = scan_target_parents(client, cfg, parent_rels)
        collisions = []
        for r in pre_rows:
            if not r.get("folder_rel") or r.get("action") == "hold":
                continue
            pinfo = (target_before.get("parents") or {}).get(r["parent_rel"]) or {}
            item = (pinfo.get("items") or {}).get(r["folder"])
            if item and item.get("is_dir") and r["folder_rel"] not in collisions:
                collisions.append(r["folder_rel"])
        folder_files_map = {fr: fetch_folder_files(client, cfg, fr) for fr in collisions}
        plan = build_plan(snap, target_before, cfg.threshold_bytes, folder_files_map, cfg.to_public_dict())
        s = plan["summary"]
        check(s["archive_count"] == 8, f"mock archive_count 应为 8，实际 {s['archive_count']}")
        check(s["trash_count"] == 4, f"mock trash_count 应为 4，实际 {s['trash_count']}")
        check(s["hold_count"] == 0 and s["skip_count"] == 2, f"mock hold/skip 异常: {s['hold_count']}/{s['skip_count']}")
        check({x["number"] for x in plan["trash_numbered_videos"]} == {"BB-002", "CC-003", "EE-005", "ABP-146"},
              f"mock 待回收番号清单异常: {plan['trash_numbered_videos']}")
        abp_c = next(r for r in plan["rows"] if r["name"] == "ABP-146-C.mp4")
        check(abp_c["action"] == "trash" and abp_c["reason"] == "same_number_lower_version",
              "mock 同番号 ABP-146-C 应因 LTX 档位更高而入回收站")
        bb_low = next(r for r in plan["rows"] if r["name"] == "BB-002.mp4")
        check(bb_low["action"] == "trash" and bb_low["reason"] == "below_threshold",
              f"mock 低体积 BB-002 应直接按 below_threshold 剔除（不追加同号后缀）: {bb_low.get('reason')}")
        with tempfile.TemporaryDirectory() as td:
            plan_path = Path(td) / "plan.json"
            plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
            ex = PlanExecutor(client, cfg, plan_path, workers=2)
            summary = ex.run()
            ex.actions_fh.close()
            check(not summary["errors"], f"mock 执行复核错误: {summary['errors']}")
            nodes = client.nodes
            check(nodes.get("/media/其他/AA/AA-001/AA-001.mp4") == 400, "AA-001 未归档到正确目录")
            check(nodes.get("/media/其他/CC/CC-003/CC-003.mp4") == 500, "CC-003 最大应归档")
            check(nodes.get("/media/其他/DD/DD-004/DD-004-cd1.mp4") == 400
                  and nodes.get("/media/其他/DD/DD-004/DD-004-cd2.mp4") == 400, "DD-004 分集归档异常")
            check("/media/其他/ABP/ABP-146-C/ABP-146-C.mp4" not in nodes, "同番号较差 ABP-146-C 不应归档")
            check(nodes.get("/media/LTX/ABP-146-LTX/ABP-146-LTX.mp4") == 600, "LTX 来源强制 LTX 归档异常")
            check(nodes.get("/media/FC2/FC2-1234567-C/FC2-1234567-C.mp4") == 700, "FC2 分类归档异常")
            check(nodes.get("/media/其他/ABP/ABP-147/ABP-147.mp4") == 800, "有字幕源视频归档异常")
            check(nodes.get("/media/其他/II/II-009/II-009.mp4") == 300, "既有空目录复用归档异常")
            check(nodes.get("/media/其他/EE/EE-005/EE-005.mp4") == 500, "既有碰撞目录文件不应被改动")
            check(nodes.get("/media/LTX/LEGACY-001/LEGACY-001-LTX.mp4") == 1234, "既有 LTX 备份不应被改动")
            check(nodes.get("/media/排除目录/keep.mp4") == 999, "BT 排除目录不应被触碰")
            check(summary["ltx_dirs_before"] == 1 and summary["ltx_dirs_after"] == 2,
                  f"LTX 目录数变化异常: {summary['ltx_dirs_before']}->{summary['ltx_dirs_after']}")
            # 空文件夹定义：无视频无字幕的文件夹移回收站；命中文件夹版本规则的待整理文件夹本身整理后保留
            check("/media/新建文件夹-1" not in nodes, "移空后的源目录应被清理")
            check("/media/来源A" in nodes and "/media/FC2源" not in nodes,
                  "移空的 LTX 规则来源目录应保留、未命中规则的 FC2 源目录应被清理")
            check(any(x.get("dir") == "/media/来源A" and x.get("status") == "kept_by_folder_rule"
                      for x in summary.get("cleanup") or []),
                  f"folder_version_rules 命中的来源A 应记录 kept_by_folder_rule: {summary.get('cleanup')}")
            check("/media/只有海报" not in nodes, "只有 nfo 无视频无字幕的文件夹应移回收站")
            check(nodes.get("/media/其他/ABP/ABP-147/ABP-147.srt") == 10
                  and "/media/有字幕/ABP-147.srt" not in nodes
                  and "/media/有字幕" not in nodes,
                  "外挂字幕应随视频归档并同步目标名，源目录随空清理")
            removed = {Path(x).name for x in summary.get("cleanup_removed_dirs") or []}
            check({"新建文件夹-1", "只有海报", "FC2源", "冲突源"} <= removed and "来源A" not in removed,
                  f"清理结果异常: {removed}")
            check(summary.get("trash_numbered_videos_count") == 4
                  and {x["number"] for x in summary.get("trash_numbered_videos") or []} == {"BB-002", "CC-003", "EE-005", "ABP-146"},
                  f"完成汇总应列出全部回收站番号视频: {summary.get('trash_numbered_videos')}")
            move_idx = [i for i, op in enumerate(client.ops) if op[0] == "move"]
            mkdir_idx = [i for i, op in enumerate(client.ops) if op[0] == "mkdir"]
            check(mkdir_idx and move_idx and max(mkdir_idx) < min(move_idx),
                  f"目录预创建应在所有移动之前完成: mkdir={mkdir_idx[:5]} move={move_idx[:5]}")
            check(summary.get("precreated_dirs", 0) > 0,
                  f"汇总应记录预创建目录数: {summary.get('precreated_dirs')}")
    except Exception as exc:
        check(False, f"mock 全流程异常: {exc!r}")


def _run_split_root_mock_test(check):
    """验证待整理/已整理分离：只扫源根，归档与复核都落在目标根。"""
    cfg = Config(
        temp_root="/media",
        source_root="/media/待整理",
        dest_root="/media/已整理",
        folder_version_rules=[{"folder": "来源A", "version": "LTX"}],
        exclude_names=[], threshold_bytes=0,
        request_interval=0.1, workers=1, dir_settle_seconds=0.0,
    )
    files = {
        "/media/待整理/ABP-146-UC.mp4": 500,
        "/media/待整理/来源A/HEYZO-1199-C.mp4": 600,
        "/media/待整理/空目录/cover.jpg": 10,
        "/media/已整理/LTX/OLD-001_LTX/OLD-001-LTX.mp4": 1234,
    }
    client = _MockClient(cfg, files)
    try:
        snap = scan_sources(client, cfg)
        names = {f["name"] for f in snap["files"]}
        check(names == {"ABP-146-UC.mp4", "HEYZO-1199-C.mp4", "cover.jpg"},
              f"分离根扫描范围异常: {names}")
        pre_rows = classify_rows(snap, cfg.threshold_bytes, cfg.to_public_dict())
        by_name = {r["name"]: r for r in pre_rows}
        check(by_name["ABP-146-UC.mp4"]["target_path"].startswith("/media/已整理/破解/ABP-146-破解-C/")
              and by_name["HEYZO-1199-C.mp4"]["target_path"].startswith("/media/已整理/LTX/HEYZO-1199-LTX-C/")
              and by_name["HEYZO-1199-C.mp4"]["target_name"] == "HEYZO-1199-LTX-C.mp4",
              f"分离根目标路径异常: {[(r['name'], r['target_path']) for r in pre_rows]}")
        parent_rels = sorted({r["parent_rel"] for r in pre_rows if r.get("parent_rel")})
        target_before = scan_target_parents(client, cfg, parent_rels)
        check((target_before.get("parents", {}).get("LTX", {}).get("items") or {}).get("OLD-001_LTX"),
              "目标根既有 LTX 目录应在已整理根下读取")
        plan = build_plan(snap, target_before, 0, {}, cfg.to_public_dict())
        plan_path = None
        with tempfile.TemporaryDirectory() as td:
            plan_path = Path(td) / "plan.json"
            plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
            ex = PlanExecutor(client, cfg, plan_path, workers=1)
            summary = ex.run()
            ex.actions_fh.close()
        check(not summary["errors"], f"分离根执行复核错误: {summary['errors']}")
        nodes = client.nodes
        check(nodes.get("/media/已整理/破解/ABP-146-破解-C/ABP-146-破解-C.mp4") == 500,
              "分离根：破解归档目标异常")
        check(nodes.get("/media/已整理/LTX/HEYZO-1199-LTX-C/HEYZO-1199-LTX-C.mp4") == 600,
              "分离根：LTX 来源归档目标异常")
        check(nodes.get("/media/已整理/LTX/OLD-001_LTX/OLD-001-LTX.mp4") == 1234,
              "分离根：既有已整理 LTX 不应改动")
        check("/media/待整理/ABP-146-UC.mp4" not in nodes
              and "/media/待整理/来源A/HEYZO-1199-C.mp4" not in nodes,
              "分离根：源文件应移出待整理")
        check(summary.get("ltx_dirs_before") == 1 and summary.get("ltx_dirs_after") == 2,
              f"分离根 LTX 目录数异常: {summary.get('ltx_dirs_before')}->{summary.get('ltx_dirs_after')}")
    except Exception as exc:
        check(False, f"分离根 mock 全流程异常: {exc!r}")

def _run_failed_moves_mock_test(check):
    """识别失败目录：探测 unknown/人工复核 → 计划 failed → 迁移/同名保护/复核/幂等续跑。"""
    cfg = Config(
        temp_root="/media",
        source_root="/media/待整理",
        dest_root="/media/已整理",
        failed_root="/media/识别失败",
        exclude_names=[], threshold_bytes=0,
        request_interval=0.1, workers=1, dir_settle_seconds=0.0,
    )
    check(cfg.failed_root == "/media/识别失败", f"显式 failed_root 配置异常: {cfg.failed_root}")
    files = {
        "/media/待整理/ABC-999.mp4": 100,
        "/media/待整理/sub/ABC-999.mp4": 200,
        "/media/待整理/sub/ABC-999.zh.srt": 12,
        "/media/待整理/DEF-111-C.mp4": 300,
        "/media/识别失败/ABC-999.mp4": 999,
        "/media/识别失败/keep.mp4": 5,
        "/media/已整理/LTX/OLD-001/OLD-001-LTX.mp4": 1234,
    }
    client = _MockClient(cfg, files)
    try:
        snap = scan_sources(client, cfg)
        check({f["name"] for f in snap["files"]} == {"ABC-999.mp4", "DEF-111-C.mp4", "ABC-999.zh.srt"},
              f"扫描不应进入识别失败目录: {[f['path'] for f in snap['files']]}")
        rows = classify_rows(snap, 0, cfg.to_public_dict())
        for r in rows:
            r["action"] = "hold"
            if r["name"].startswith("ABC-999"):
                r["reason"] = "resolution_probe_unknown"
            else:
                r["reason"] = "resolution_manual_review"
        target_before = {"parents": {"LTX": {"exists": True, "items": {"OLD-001": {"is_dir": True, "size": 1234}}}}}
        plan = build_plan(snap, target_before, 0, {}, cfg.to_public_dict(), rows=rows)
        s = plan["summary"]
        check(s.get("failed_count") == 3 and s.get("failed_root") == "/media/识别失败"
              and s["hold_count"] == 0 and s["archive_count"] == 0 and s["trash_count"] == 0,
              f"识别失败计划汇总异常: {s}")
        failed_rows_check = [r for r in plan["rows"] if r.get("action") == "failed"]
        check(len(failed_rows_check) == 3
              and all(r.get("failed_target_path", "").startswith("/media/识别失败/")
                      and r.get("failed_target_path") == f"/media/识别失败/{r.get('failed_marked_name')}"
                      and r.get("failed_marked_name", "").startswith("[失败-")
                      for r in failed_rows_check),
              "failed 行应生成带失败原因前缀的最终名并指向识别失败目录")
        with tempfile.TemporaryDirectory() as td:
            plan_path = Path(td) / "plan.json"
            plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
            ex = PlanExecutor(client, cfg, plan_path, workers=1)
            summary = ex.run()
            ex.actions_fh.close()
            check(not summary["errors"], f"识别失败迁移复核错误: {summary['errors']}")
            nodes = client.nodes
            check(nodes.get("/media/识别失败/ABC-999.mp4") == 999, "既有同名文件不应被覆盖")
            check(nodes.get("/media/识别失败/[失败-分辨率未知] ABC-999.mp4") == 100
                  and nodes.get("/media/识别失败/[失败-分辨率未知] ABC-999 (2).mp4") == 200
                  and nodes.get("/media/识别失败/[失败-分辨率未知] ABC-999 (2).zh.srt") == 12
                  and "/media/待整理/sub/ABC-999.zh.srt" not in nodes,
                  "同名失败文件应追加序号迁入，外挂字幕随迁并同步实际迁入视频名")
            check("/media/待整理/sub" not in nodes,
                  "失败视频与字幕一并迁走后空目录应清理")
            check(nodes.get("/media/识别失败/[失败-分辨率无法分档] DEF-111-C.mp4") == 300,
                  "人工复核项应带原因前缀迁入")
            check("/media/待整理/ABC-999.mp4" not in nodes
                  and "/media/待整理/sub/ABC-999.mp4" not in nodes
                  and "/media/待整理/DEF-111-C.mp4" not in nodes,
                  "识别失败文件应从待整理移走")
            check(nodes.get("/media/识别失败/keep.mp4") == 5, "识别失败目录既有文件不应改动")
            check(summary.get("failed_items_count") == 3 and summary.get("failed_items_done") == 3
                  and all(x.get("verified") for x in summary.get("failed_items") or []),
                  f"完成汇总应逐条记录识别失败迁移: {summary.get('failed_items')}")
            check(summary["counts"].get("failed_total") == 3 and summary["counts"].get("failed_done") == 3
                  and summary["counts"].get("failed_subtitle_files_total") == 1
                  and summary["counts"].get("failed_subtitle_files_done") == 1,
                  f"失败迁移计数异常: {summary['counts']}")
            # 同运行目录续跑：进度已记录，不应重复移动或报错
            ops_before = len(client.ops)
            ex2 = PlanExecutor(client, cfg, plan_path, workers=1)
            summary2 = ex2.run()
            ex2.actions_fh.close()
            check(not summary2["errors"], f"识别失败迁移续跑应无错误: {summary2['errors']}")
            check(len(client.ops) == ops_before, "续跑不应产生额外写操作")
            check(client.nodes.get("/media/识别失败/[失败-分辨率未知] ABC-999.mp4") == 100
                  and client.nodes.get("/media/识别失败/[失败-分辨率未知] ABC-999 (2).mp4") == 200
                  and client.nodes.get("/media/识别失败/[失败-分辨率无法分档] DEF-111-C.mp4") == 300,
                  "续跑不应产生重复文件")
            check(all(x.get("done") and x.get("verified") for x in summary2.get("failed_items") or []),
                  "续跑后复核应仍确认全部已迁入")
    except Exception as exc:
        check(False, f"识别失败迁移 mock 异常: {exc!r}")


def _run_mkdir_idempotency_and_concurrency_test(check):
    cfg = Config(
        temp_root="/media",
        source_root="/media/待整理",
        dest_root="/media/已整理",
        exclude_names=[], threshold_bytes=0, request_interval=0.1, workers=2,
        dir_settle_seconds=0.0,
    )
    base_files = {"/media/待整理/ABP-146.mp4": 100}
    with tempfile.TemporaryDirectory() as td:
        # 1) mkdir 返回“已存在”时按成功处理（兼容续跑时未在计划快照中的目录）
        client1 = _MockClient(cfg, {
            **base_files,
            "/media/已整理/其他/OLD/OLD-001/dummy.mp4": 1,
        }, mkdir_existing_raises=True)
        plan1 = _make_plan_for_test(client1, cfg)
        plan1_path = Path(td) / "plan1.json"
        plan1_path.write_text(json.dumps(plan1, ensure_ascii=False), encoding="utf-8")
        ex1 = PlanExecutor(client1, cfg, plan1_path, workers=1)
        try:
            ex1._ensure_dir_path("其他/OLD/OLD-001")
            check(True, "mkdir 已存在应视为成功")
        except Exception as exc:
            check(False, f"mkdir 已存在不应抛错: {exc!r}")
        check("/media/已整理/其他/OLD/OLD-001" in ex1.known_dirs,
              "mkdir 已存在路径应记入 known_dirs")
        ex1.actions_fh.close()

        # 2) 两个 worker 共用新父目录时，每个目录路径只发送一次 mkdir
        client2 = _MockClient(cfg, base_files)
        plan2 = _make_plan_for_test(client2, cfg)
        plan2_path = Path(td) / "plan2.json"
        plan2_path.write_text(json.dumps(plan2, ensure_ascii=False), encoding="utf-8")
        ex2 = PlanExecutor(client2, cfg, plan2_path, workers=2)
        barrier = threading.Barrier(2)
        errors = []

        def worker(rel):
            try:
                barrier.wait(timeout=5)
                ex2._ensure_dir_path(rel)
            except Exception as exc:
                errors.append(repr(exc))

        t1 = threading.Thread(target=worker, args=("其他/AA/AA-001",))
        t2 = threading.Thread(target=worker, args=("其他/BB/BB-002",))
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        ex2.actions_fh.close()
        check(not errors, f"并发创建目录异常: {errors}")
        check(client2.mkdir_calls.count("/media/已整理/其他") == 1,
              f"共享父目录应只 mkdir 一次: {client2.mkdir_calls}")
        check(client2.mkdir_calls.count("/media/已整理/其他/AA") == 1
              and client2.mkdir_calls.count("/media/已整理/其他/AA/AA-001") == 1
              and client2.mkdir_calls.count("/media/已整理/其他/BB") == 1
              and client2.mkdir_calls.count("/media/已整理/其他/BB/BB-002") == 1,
              f"并发目录路径 mkdir 次数异常: {client2.mkdir_calls}")


def _run_cleanup_failure_report_test(check):
    cfg = Config(
        temp_root="/media",
        source_root="/media/待整理",
        dest_root="/media/已整理",
        exclude_names=[], threshold_bytes=0, request_interval=0.1, workers=1,
        dir_settle_seconds=0.0,
    )
    client = _MockClient(cfg, {
        "/media/待整理/ABP-146.mp4": 100,
        "/media/待整理/坏清理/cover.txt": 5,
    }, remove_fail_names=["坏清理"])
    with tempfile.TemporaryDirectory() as td:
        plan = _make_plan_for_test(client, cfg)
        plan_path = Path(td) / "plan.json"
        plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
        ex = PlanExecutor(client, cfg, plan_path, workers=1)
        summary = ex.run()
        ex.actions_fh.close()
        check(summary.get("cleanup_failed_count") == 1,
              f"清理失败应计数: {summary.get('cleanup_failed_count')}")
        check(any("目录清理" in e and "失败" in e for e in summary.get("errors") or []),
              f"清理失败应进入汇总 errors: {summary.get('errors')}")
        check("/media/待整理/坏清理/cover.txt" in client.nodes,
              "清理失败时源目录应保留现场")
        check(summary.get("move_retries") == 0 and "api_calls" in summary
              and summary.get("duration_seconds") is not None,
              f"执行汇总应包含重试/API/耗时字段: {summary.get('move_retries')}/{summary.get('api_calls')}/{summary.get('duration_seconds')}")


def _run_subtitle_aux_test(check):
    """外挂字幕随片归档并同步目标名；淘汰视频的字幕随回收；图片/nfo 等附属文件舍弃。"""
    from ..naming import subtitle_remainder_for_video, subtitle_target_name

    check(subtitle_remainder_for_video("ABC-123.srt", "ABC-123.mp4") == ""
          and subtitle_remainder_for_video("ABC-123.zh.srt", "ABC-123.mp4") == ".zh"
          and subtitle_remainder_for_video("ABC-123_chs.ass", "ABC-123.mp4") == "_chs"
          and subtitle_remainder_for_video("ABC-123-C.srt", "ABC-123.mp4") is None,
          "字幕匹配应支持同名/受控语言标签且避免误配 -C 字幕")
    check(subtitle_target_name("ABC-123-4K-C.mp4", "ABC-123.zh.srt", ".zh") == "ABC-123-4K-C.zh.srt"
          and subtitle_target_name("ABC-123-4K.mp4", "ABC-123.srt", "") == "ABC-123-4K.srt",
          "字幕目标名应同步视频目标 stem 并保留标签余段")

    cfg = Config(
        temp_root="/media", source_root="/media/待整理",
        dest_root="/media/已整理", exclude_names=[], threshold_bytes=0,
        request_interval=0.1, workers=1, dir_settle_seconds=0.0,
    )
    files = {
        "/media/待整理/单视频/ABC-123.mp4": 1000,
        "/media/待整理/单视频/ABC-123.zh.srt": 30,
        "/media/待整理/单视频/ABC-123.ass": 20,
        "/media/待整理/单视频/cover.jpg": 15,
        "/media/待整理/单视频/info.nfo": 5,
        "/media/待整理/多视频/DEF-123.mp4": 800,
        "/media/待整理/多视频/DEF-123.srt": 11,
        "/media/待整理/多视频/DEF-123-C.mp4": 700,
        "/media/待整理/多视频/DEF-123-C.srt": 12,
        "/media/待整理/多视频/random.mp4": 50,
        "/media/待整理/多视频/cover.jpg": 9,
        "/media/待整理/root_cover.jpg": 7,
    }
    client = _MockClient(cfg, files)
    with tempfile.TemporaryDirectory() as td:
        snap = scan_sources(client, cfg)
        rows0 = classify_rows(snap, cfg.threshold_bytes, cfg.to_public_dict())
        parent_rels = sorted({r["parent_rel"] for r in rows0 if r.get("parent_rel")})
        target_before = scan_target_parents(client, cfg, parent_rels)
        plan = build_plan(snap, target_before, cfg.threshold_bytes, {}, cfg.to_public_dict(), rows=rows0)
        main_abc = next(r for r in plan["rows"] if r["name"] == "ABC-123.mp4")
        main_def = next(r for r in plan["rows"] if r["name"] == "DEF-123-C.mp4")
        lose_def = next(r for r in plan["rows"] if r["name"] == "DEF-123.mp4")
        check(main_abc["action"] == "archive"
              and sorted(m["target_name"] for m in main_abc["subtitle_moves"]) == ["ABC-123.ass", "ABC-123.zh.srt"],
              f"单视频外挂字幕应随片归档: {main_abc.get('subtitle_moves')}")
        check(main_def["action"] == "archive" and lose_def["action"] == "trash"
              and [m["target_name"] for m in main_def["subtitle_moves"]] == ["DEF-123-C.srt"]
              and [x["name"] for x in lose_def["subtitle_sources"]] == ["DEF-123.srt"],
              f"多视频字幕应精确匹配各自视频: {main_def.get('subtitle_moves')}/{lose_def.get('subtitle_sources')}")
        check(plan["summary"].get("subtitle_archive_count") == 3
              and plan["summary"].get("subtitle_trash_count") == 1
              and plan["summary"].get("subtitle_attached_video_count") == 3,
              f"外挂字幕计划汇总异常: {plan['summary'].get('subtitle_archive_count')}/"
              f"{plan['summary'].get('subtitle_trash_count')}/{plan['summary'].get('subtitle_attached_video_count')}")
        plan_path = Path(td) / "plan.json"
        plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
        ex = PlanExecutor(client, cfg, plan_path, workers=1)
        try:
            summary = ex.run()
        finally:
            ex.actions_fh.close()
        check(not summary["errors"], f"字幕归档执行错误: {summary['errors']}")
        check(client.nodes.get("/media/已整理/其他/ABC/ABC-123/ABC-123.mp4") == 1000
              and client.nodes.get("/media/已整理/其他/ABC/ABC-123/ABC-123.zh.srt") == 30
              and client.nodes.get("/media/已整理/其他/ABC/ABC-123/ABC-123.ass") == 20,
              "归档目录应含视频与同步命名的字幕")
        check("/media/待整理/单视频" not in client.nodes
              and "/media/待整理/单视频/cover.jpg" not in client.nodes
              and "/media/待整理/单视频/info.nfo" not in client.nodes,
              "源视频/字幕移走后，图片 nfo 等附属文件应随空目录入回收站")
        check(client.nodes.get("/media/已整理/其他/DEF/DEF-123-C/DEF-123-C.mp4") == 700
              and client.nodes.get("/media/已整理/其他/DEF/DEF-123-C/DEF-123-C.srt") == 12
              and "/media/待整理/多视频/DEF-123.srt" not in client.nodes
              and "/media/待整理/多视频/DEF-123-C.srt" not in client.nodes,
              "胜出视频字幕应同步归档，淘汰视频字幕应随视频移回收站")
        random_row = next(r for r in plan["rows"] if r["name"] == "random.mp4")
        check(random_row["action"] == "failed" and random_row["reason"] == "number_unrecognized"
              and random_row.get("failed_mode") == "in_place",
              f"多视频目录内无番号视频应原地识别失败: {random_row}")
        check(summary.get("discarded_aux_count") == 1
              and [x.get("name") for x in (summary.get("discarded_aux_files") or [])] == ["root_cover.jpg"]
              and "/media/待整理/root_cover.jpg" not in client.nodes
              and client.nodes.get("/media/待整理/多视频/[失败-番号无法识别] random.mp4") == 50
              and client.nodes.get("/media/待整理/多视频/cover.jpg") == 9
              and "/media/待整理/多视频/random.mp4" not in client.nodes,
              f"源根附属文件应舍弃，失败视频应原地加前缀且所在目录整体受保护: {summary.get('discarded_aux_files')}")
        check(summary["counts"].get("subtitle_files_done") == 3
              and summary["counts"].get("subtitle_files_total") == 3,
              f"字幕完成计数异常: {summary['counts'].get('subtitle_files_done')}/{summary['counts'].get('subtitle_files_total')}")
        check(summary.get("trash_numbered_videos_count") == 1
              and summary["counts"].get("trash_extra_done") == 1
              and summary["counts"].get("trash_extra_total") == 1,
              f"淘汰视频字幕应随回收并计数: {summary.get('trash_numbered_videos')}/{summary.get('counts')}")


def _run_replacement_mock_test(check):
    """旧档替换：新档更优时旧档移回收站、同目录其它文件保留；替换失败则阻止归档且可续跑。"""
    cfg = Config(
        temp_root="/media", source_root="/media/待整理",
        dest_root="/media/已整理", exclude_names=[], threshold_bytes=0,
        request_interval=0.1, workers=1, dir_settle_seconds=0.0,
    )
    base_files = {
        "/media/待整理/GG-007.mp4": 600,
        "/media/待整理/GG-007.srt": 40,
        "/media/已整理/其他/GG/GG-007/GG-007.mp4": 500,
        "/media/已整理/其他/GG/GG-007/GG-007.srt": 20,
        "/media/已整理/其他/GG/GG-007/GG-007-cd2.mp4": 200,
    }
    def plan_with_collisions(mock):
        snap = scan_sources(mock, cfg)
        pre_rows = classify_rows(snap, cfg.threshold_bytes, cfg.to_public_dict())
        parent_rels = sorted({r["parent_rel"] for r in pre_rows if r.get("parent_rel")})
        target_before = scan_target_parents(mock, cfg, parent_rels)
        collisions = []
        for r in pre_rows:
            if not r.get("folder_rel") or r.get("action") == "hold":
                continue
            pinfo = (target_before.get("parents") or {}).get(r["parent_rel"]) or {}
            item = (pinfo.get("items") or {}).get(r["folder"])
            if item and item.get("is_dir") and r["folder_rel"] not in collisions:
                collisions.append(r["folder_rel"])
        ffm = {fr: fetch_folder_files(mock, cfg, fr) for fr in collisions}
        return build_plan(snap, target_before, cfg.threshold_bytes, ffm, cfg.to_public_dict())

    client = _MockClient(cfg, dict(base_files))
    with tempfile.TemporaryDirectory() as td:
        plan = plan_with_collisions(client)
        main_row = next(r for r in plan["rows"] if r["name"] == "GG-007.mp4")
        rep = main_row.get("replace_target") or {}
        check(plan["summary"].get("replacement_count") == 1
              and main_row["action"] == "archive"
              and rep.get("path") == "/media/已整理/其他/GG/GG-007/GG-007.mp4"
              and [x["name"] for x in (rep.get("subtitles") or [])] == ["GG-007.srt"]
              and [m["target_name"] for m in (main_row.get("subtitle_moves") or [])] == ["GG-007.srt"],
              f"替换计划异常: {main_row}/{[k for k in plan['summary']]}")
        plan_path = Path(td) / "plan.json"
        plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
        ex = PlanExecutor(client, cfg, plan_path, workers=1)
        try:
            summary = ex.run()
        finally:
            ex.actions_fh.close()
        check(not summary["errors"], f"替换执行错误: {summary['errors']}")
        check(summary.get("replaced_numbered_videos_count") == 1
              and summary.get("replacement_failures") == {}
              and summary["counts"].get("replace_total") == 1
              and summary["counts"].get("replace_done") == 1,
              f"替换汇总异常: {summary.get('replaced_numbered_videos')}/{summary.get('counts')}")
        check(summary.get("new_folders_expected_bytes") == 840
              and summary.get("new_folders_actual_bytes") == 840,
              f"替换目录聚合字节应含字幕及同目录其它文件: {summary.get('new_folders_expected_bytes')}/{summary.get('new_folders_actual_bytes')}")
        check(client.nodes.get("/media/已整理/其他/GG/GG-007/GG-007.mp4") == 600
              and client.nodes.get("/media/已整理/其他/GG/GG-007/GG-007.srt") == 40
              and client.nodes.get("/media/已整理/其他/GG/GG-007/GG-007-cd2.mp4") == 200
              and "/media/待整理/GG-007.mp4" not in client.nodes
              and "/media/待整理/GG-007.srt" not in client.nodes,
              "替换后新档视频+字幕应到位、旧字幕被替换、同目录其它文件保留、源文件移走")
        check(any(op[0] == "remove" and op[1].endswith("/GG-007/GG-007.mp4") for op in client.ops),
              f"旧档应移入回收站: {client.ops}")
        check(any(x.get("reason") == "replaced_by_better_version" for x in summary.get("replaced_numbered_videos") or []),
              f"替换清单原因异常: {summary.get('replaced_numbered_videos')}")
        check(any(op[0] == "remove" and op[1].endswith("/GG-007/GG-007.srt") for op in client.ops),
              f"旧档字幕应随旧档移入回收站: {client.ops}")

    # 替换失败：旧档保留、源文件不归档
    client_f = _MockClient(cfg, dict(base_files), remove_fail_names=["GG-007.mp4"])
    with tempfile.TemporaryDirectory() as td:
        plan_f = plan_with_collisions(client_f)
        plan_path = Path(td) / "plan_fail.json"
        plan_path.write_text(json.dumps(plan_f, ensure_ascii=False), encoding="utf-8")
        ex_f = PlanExecutor(client_f, cfg, plan_path, workers=1)
        try:
            sum_f = ex_f.run()
        finally:
            ex_f.actions_fh.close()
        check(client_f.nodes.get("/media/已整理/其他/GG/GG-007/GG-007.mp4") == 500
              and client_f.nodes.get("/media/待整理/GG-007.mp4") == 600,
              "替换失败时旧档应保留且源文件不应归档")
        check(bool(sum_f.get("errors")) and sum_f.get("replacement_failures")
              and sum_f["counts"].get("replace_failed_count") == 1,
              f"替换失败应进入汇总错误并计数: {sum_f.get('errors')}/{sum_f.get('replacement_failures')}")

    # 旧档字幕移除失败：旧视频已移除但替换未完成；清除故障后同 run 续跑可补齐并归档
    client_r = _MockClient(cfg, dict(base_files), remove_fail_names=["GG-007.srt"])
    with tempfile.TemporaryDirectory() as td:
        plan_r = plan_with_collisions(client_r)
        plan_path = Path(td) / "plan_retry.json"
        plan_path.write_text(json.dumps(plan_r, ensure_ascii=False), encoding="utf-8")
        ex_r = PlanExecutor(client_r, cfg, plan_path, workers=1)
        try:
            sum_r1 = ex_r.run()
            check(sum_r1["counts"].get("replace_done") == 0
                  and "/media/已整理/其他/GG/GG-007/GG-007.mp4" not in client_r.nodes
                  and client_r.nodes.get("/media/已整理/其他/GG/GG-007/GG-007.srt") == 20
                  and client_r.nodes.get("/media/待整理/GG-007.mp4") == 600,
                  "旧字幕移除失败时应阻止新档归档并保留现场")
            client_r.remove_fail_names.clear()
            sum_r2 = ex_r.run()
        finally:
            ex_r.actions_fh.close()
        check(not sum_r2["errors"] and sum_r2["counts"].get("replace_done") == 1
              and client_r.nodes.get("/media/已整理/其他/GG/GG-007/GG-007.mp4") == 600
              and client_r.nodes.get("/media/已整理/其他/GG/GG-007/GG-007.srt") == 40
              and client_r.nodes.get("/media/已整理/其他/GG/GG-007/GG-007-cd2.mp4") == 200,
              f"同 run 续跑应补齐旧字幕回收并完成替换: {sum_r2.get('errors')}/{client_r.nodes.get('/media/已整理/其他/GG/GG-007/GG-007.srt')}")



def _run_subtitle_carryover_test(check):
    """v1.7.0：新档非-C且无自带字幕时接续旧档/淘汰同番号字幕；自带或-C舍弃；较差候选字幕可补给既有归档。"""
    cfg = Config(
        temp_root="/media", source_root="/media/待整理",
        dest_root="/media/已整理", exclude_names=[], threshold_bytes=0,
        request_interval=0.1, workers=1, dir_settle_seconds=0.0,
    )

    def plan_with_collisions(mock):
        snap = scan_sources(mock, cfg)
        pre_rows = classify_rows(snap, cfg.threshold_bytes, cfg.to_public_dict())
        parent_rels = sorted({r["parent_rel"] for r in pre_rows if r.get("parent_rel")})
        target_before = scan_target_parents(mock, cfg, parent_rels)
        collisions = []
        for r in pre_rows:
            if not r.get("folder_rel") or r.get("action") == "hold":
                continue
            pinfo = (target_before.get("parents") or {}).get(r["parent_rel"]) or {}
            item = (pinfo.get("items") or {}).get(r["folder"])
            if item and item.get("is_dir") and r["folder_rel"] not in collisions:
                collisions.append(r["folder_rel"])
        ffm = {fr: fetch_folder_files(mock, cfg, fr) for fr in collisions}
        return build_plan(snap, target_before, cfg.threshold_bytes, ffm, cfg.to_public_dict())

    def run_plan(mock, td_name):
        plan = plan_with_collisions(mock)
        plan_path = Path(td_name) / "plan.json"
        plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
        ex = PlanExecutor(mock, cfg, plan_path, workers=1)
        try:
            summary = ex.run()
        finally:
            ex.actions_fh.close()
        return plan, summary

    # 1) 同番号批次淘汰：非-C 冠军无自带字幕，接手较差视频的外挂字幕并改名到同一目标目录
    files = {
        "/media/待整理/A/HH-001.mp4": 900,
        "/media/待整理/B/HH-001.mp4": 300,
        "/media/待整理/B/HH-001.zh.srt": 40,
    }
    client = _MockClient(cfg, dict(files))
    with tempfile.TemporaryDirectory() as td:
        plan, summary = run_plan(client, td)
        row = next(r for r in plan["rows"] if r["path"].endswith("/A/HH-001.mp4"))
        check(row["action"] == "archive"
              and [(m["target_name"], m["origin"]) for m in (row.get("subtitle_moves") or [])]
                  == [("HH-001.zh.srt", "batch_loser")],
              f"批次淘汰字幕应接续给冠军: {row.get('subtitle_moves')}")
        check(not summary["errors"]
              and summary["counts"].get("subtitle_files_done") == 1
              and summary["counts"].get("subtitle_donations_total") == 0,
              f"批次字幕接续执行异常: {summary.get('errors')}/{summary.get('counts')}")
        check(client.nodes.get("/media/已整理/其他/HH/HH-001/HH-001.mp4") == 900
              and client.nodes.get("/media/已整理/其他/HH/HH-001/HH-001.zh.srt") == 40
              and "/media/待整理/B/HH-001.zh.srt" not in client.nodes,
              "淘汰视频的外挂字幕应移入冠军目录并同步命名，而不是随视频回收")
        check(not any(op[0] == "remove" and op[1].endswith("HH-001.zh.srt") for op in client.ops),
              f"接续字幕不应被回收: {client.ops}")

    # 2) 旧档替换：新档非-C 且无自带字幕 → 旧字幕保留并同步为改名后的新视频名
    files = {
        "/media/待整理/KK-008.mp4": 700,
        "/media/已整理/其他/KK/KK-008/KK-008.mp4": 500,
        "/media/已整理/其他/KK/KK-008/KK-008.zh.srt": 20,
    }
    client = _MockClient(cfg, dict(files))
    with tempfile.TemporaryDirectory() as td:
        plan, summary = run_plan(client, td)
        row = next(r for r in plan["rows"] if r["name"] == "KK-008.mp4")
        rep = row.get("replace_target") or {}
        check(row["action"] == "archive"
              and [(m["target_name"], m["origin"]) for m in (row.get("subtitle_moves") or [])]
                  == [("KK-008.zh.srt", "old_archive")]
              and [x.get("reuse") for x in (rep.get("subtitles") or [])] == [True],
              f"旧档字幕应标记复用并改名: {row.get('subtitle_moves')}/{rep.get('subtitles')}")
        check(not summary["errors"]
              and summary["counts"].get("subtitle_files_done") == 1,
              f"旧档字幕复用执行异常: {summary.get('errors')}/{summary.get('counts')}")
        check(client.nodes.get("/media/已整理/其他/KK/KK-008/KK-008.mp4") == 700
              and client.nodes.get("/media/已整理/其他/KK/KK-008/KK-008.zh.srt") == 20,
              "新档应归档且旧字幕同步改名保留")
        check(not any(op[0] == "remove" and op[1].endswith("KK-008.zh.srt") for op in client.ops),
              f"复用旧字幕不应被回收: {client.ops}")

    # 3) 旧档替换：新档为 -C 且无自带字幕 → 舍弃旧字幕
    files = {
        "/media/待整理/LL-009-C.mp4": 600,
        "/media/已整理/其他/LL/LL-009-C/LL-009-C.mp4": 500,
        "/media/已整理/其他/LL/LL-009-C/LL-009-C.srt": 20,
    }
    client = _MockClient(cfg, dict(files))
    with tempfile.TemporaryDirectory() as td:
        plan, summary = run_plan(client, td)
        row = next(r for r in plan["rows"] if r["name"] == "LL-009-C.mp4")
        check(row["action"] == "archive" and not (row.get("subtitle_moves") or []),
              f"新档 -C 不应接续旧字幕: {row.get('subtitle_moves')}")
        check(not summary["errors"]
              and client.nodes.get("/media/已整理/其他/LL/LL-009-C/LL-009-C.mp4") == 600
              and "/media/已整理/其他/LL/LL-009-C/LL-009-C.srt" not in client.nodes,
              f"新档 -C 时旧字幕应回收: {summary.get('errors')}/{client.nodes.keys()}")
        check(any(op[0] == "remove" and op[1].endswith("LL-009-C.srt") for op in client.ops),
              f"新档 -C 时旧字幕应移入回收站: {client.ops}")

    # 4) 较差候选被淘汰：既有归档非-C 且无外挂字幕 → 候选字幕补给既有归档
    files = {
        "/media/待整理/MM-010.mp4": 400,
        "/media/待整理/MM-010.zh.srt": 30,
        "/media/已整理/其他/MM/MM-010/MM-010.mp4": 500,
    }
    client = _MockClient(cfg, dict(files))
    with tempfile.TemporaryDirectory() as td:
        plan, summary = run_plan(client, td)
        row = next(r for r in plan["rows"] if r["name"] == "MM-010.mp4")
        don = plan.get("subtitle_donations") or []
        check(row["action"] == "trash"
              and len(don) == 1
              and don[0]["target_name"] == "MM-010.zh.srt"
              and don[0]["dest_folder_rel"] == "其他/MM/MM-010",
              f"较差候选字幕应补给既有归档: {row.get('action')}/{don}")
        check(not summary["errors"]
              and summary["counts"].get("subtitle_donations_total") == 1
              and summary["counts"].get("subtitle_donations_done") == 1
              and client.nodes.get("/media/已整理/其他/MM/MM-010/MM-010.zh.srt") == 30
              and "/media/待整理/MM-010.mp4" not in client.nodes
              and "/media/待整理/MM-010.zh.srt" not in client.nodes,
              f"字幕补给既有归档执行异常: {summary.get('errors')}/{summary.get('counts')}/{client.nodes.keys()}")
        check(not any(op[0] == "remove" and op[1].endswith("MM-010.zh.srt") for op in client.ops),
              f"补给给既有归档的字幕不应被回收: {client.ops}")

    # 5) 较差候选被淘汰，但既有归档为 -C → 候选字幕不补给，随候选视频回收
    files = {
        "/media/待整理/NN-011.mp4": 400,
        "/media/待整理/NN-011.srt": 30,
        "/media/已整理/其他/NN/NN-011/NN-011-C.mp4": 500,
    }
    client = _MockClient(cfg, dict(files))
    with tempfile.TemporaryDirectory() as td:
        plan, summary = run_plan(client, td)
        check(not (plan.get("subtitle_donations") or [])
              and not summary["errors"]
              and "/media/已整理/其他/NN/NN-011/NN-011.srt" not in client.nodes,
              f"既有归档为 -C 时不应补给字幕: {plan.get('subtitle_donations')}/{summary.get('errors')}")
        check(any(op[0] == "remove" and op[1].endswith("NN-011.srt") for op in client.ops),
              f"既有归档为 -C 时候选字幕应随视频回收: {client.ops}")


def _run_history_executor_test(check):
    """执行器成功归档后写历史库，下一次更低规格计划自动 skip。"""
    with tempfile.TemporaryDirectory() as td:
        cfg = Config(
            temp_root="/media",
            source_root="/media/待整理",
            dest_root="/media/已整理",
            exclude_names=[], threshold_bytes=0, request_interval=0.1, workers=1,
            dir_settle_seconds=0.0,
        )
        db_path = Path(td) / "history.sqlite3"
        client = _MockClient(cfg, {"/media/待整理/ABP-146.mp4": 500})
        db = HistoryDB(db_path)
        try:
            plan = _make_plan_for_test(client, cfg)
            plan_path = Path(td) / "plan.json"
            plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
            ex = PlanExecutor(client, cfg, plan_path, workers=1, history_db=db)
            try:
                summary = ex.run()
            finally:
                ex.actions_fh.close()
            check(not summary["errors"], f"历史库执行复核错误: {summary['errors']}")
            check(summary.get("precreated_dirs", 0) == 1 and summary.get("history_record_failed") == {},
                  f"预创建/历史库记录异常: {summary.get('precreated_dirs')}/{summary.get('history_record_failed')}")
        finally:
            db.close()

        db2 = HistoryDB.open_existing(db_path)
        try:
            rec = db2.lookup_fields("ABP-146", None, None, "", False)
            check(rec is not None and rec["size_bytes"] == 500
                  and rec["target_path"] == "/media/已整理/其他/ABP/ABP-146/ABP-146.mp4",
                  f"成功归档应写入历史库: {rec}")
            snap2 = {
                "files": [{"path": "/media/待整理/ABP-146.mp4", "parent": "/media/待整理",
                           "name": "ABP-146.mp4", "size": 400, "rel_path": "ABP-146.mp4"}],
                "source_dirs": [], "excluded_seen": [], "errors": [],
            }
            plan2 = build_plan(snap2, {"parents": {}}, 0, {}, cfg.to_public_dict(), history_db=db2)
            row = plan2["rows"][0]
            check(row["action"] == "trash" and row["reason"] == "history_lower_spec",
                  f"再次遇到低规格同身份视频应移入回收站: {row.get('action')}/{row.get('reason')}")
        finally:
            db2.close()


def _run_folder_rule_keep_test(check):
    """文件夹版本规则：仅被指定的文件夹本身整理后保留，子目录文件仍强制版本但空子目录按普通清理；
    附属文件照常清理；嵌套规则父目录因含保留子目录继续保留；移除规则后恢复普通空目录清理；旧字段报错。"""
    base_cfg = dict(
        temp_root="/media", source_root="/media/待整理", dest_root="/media/已整理",
        exclude_names=[], threshold_bytes=0, request_interval=0.1, workers=1,
        dir_settle_seconds=0.0,
    )

    def run_in(td_name, run_name, mock, cfg):
        run_dir = Path(td_name) / run_name
        run_dir.mkdir(parents=True, exist_ok=True)
        # 与 CLI plan 一致：目标父目录始终包含 LTX 分类目录，便于最终复核 LTX 目录数
        snap = scan_sources(mock, cfg)
        pre_rows = classify_rows(snap, cfg.threshold_bytes, cfg.to_public_dict())
        parent_rels = sorted({r["parent_rel"] for r in pre_rows if r.get("parent_rel")} | {cfg.ltx_dir_name})
        target_before = scan_target_parents(mock, cfg, parent_rels)
        plan = build_plan(snap, target_before, cfg.threshold_bytes, {}, cfg.to_public_dict())
        plan_path = run_dir / "plan.json"
        plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
        ex = PlanExecutor(mock, cfg, plan_path, workers=1)
        try:
            summary = ex.run()
        finally:
            ex.actions_fh.close()
        return plan, summary

    # 1) 指定文件夹 A 保留：视频按 LTX 归档、附属文件入回收站清空；未指定的 B 仍整夹移入回收站
    cfg = Config(folder_version_rules=[{"folder": "A", "version": "LTX"}], **base_cfg)
    client = _MockClient(cfg, {
        "/media/待整理/A/ABC-001.mp4": 500,
        "/media/待整理/A/cover.jpg": 10,
        "/media/待整理/A/info.nfo": 5,
        "/media/待整理/B/DEF-002.mp4": 600,
    })
    with tempfile.TemporaryDirectory() as td:
        plan, summary = run_in(td, "run_keep", client, cfg)
        row = next(r for r in plan["rows"] if r["name"] == "ABC-001.mp4")
        check(row["action"] == "archive" and row["version_source"] == "folder_rule"
              and row["target_name"] == "ABC-001-LTX.mp4" and row["folder_rel"] == "LTX/ABC-001-LTX",
              f"规则文件夹内视频应按 LTX 归档: {row.get('action')}/{row.get('version_source')}/{row.get('target_name')}")
        check(not summary["errors"], f"规则文件夹保留执行错误: {summary['errors']}")
        check(client.nodes.get("/media/已整理/LTX/ABC-001-LTX/ABC-001-LTX.mp4") == 500,
              "规则文件夹内视频应归档到 LTX 目标目录")
        check("/media/待整理/A" in client.nodes
              and "/media/待整理/A/cover.jpg" not in client.nodes
              and "/media/待整理/A/info.nfo" not in client.nodes,
              "命中规则的 A 目录应保留，附属文件应移入回收站清空")
        check("/media/待整理/B" not in client.nodes, "未命中规则的 B 目录应按原逻辑整夹移入回收站")
        cleanup = summary.get("cleanup") or []
        a_res = [x for x in cleanup if x.get("dir") == "/media/待整理/A" and x.get("status") == "kept_by_folder_rule"]
        b_res = [x for x in cleanup if x.get("dir") == "/media/待整理/B"]
        check(a_res == [{"dir": "/media/待整理/A", "status": "kept_by_folder_rule", "remaining": 0}],
              f"A 清理结果应为 kept_by_folder_rule 且剩余 0: {a_res}")
        removed = summary.get("cleanup_removed_dirs") or []
        check("/media/待整理/A" not in removed and "/media/待整理/B" in removed
              and len(b_res) == 1 and b_res[0].get("status") == "removed_no_video_or_subtitle_to_recycle",
              f"仅未命中规则的 B 应进入整夹移除清单: {removed}/{b_res}")
        check(summary.get("cleanup_failed_count") == 0 and summary.get("discarded_aux_count") == 2,
              f"A 附属文件清理/失败计数异常: {summary.get('discarded_aux_count')}/{summary.get('cleanup_failed_count')}")

        # 3) 移除规则后：A 已为空目录，重新 plan + apply 应按普通空目录整夹移入回收站
        plain_cfg = Config(**base_cfg)
        plan2, summary2 = run_in(td, "run_no_rule", client, plain_cfg)
        check(plan2.get("folder_version_rules") == [] and not summary2["errors"],
              f"移除规则后计划/执行异常: {plan2.get('folder_version_rules')}/{summary2.get('errors')}")
        a_res2 = [x for x in (summary2.get("cleanup") or [])
                  if x.get("dir") == "/media/待整理/A" and x.get("status") != "discarded_aux_file"]
        check("/media/待整理/A" not in client.nodes
              and "/media/待整理/A" in (summary2.get("cleanup_removed_dirs") or [])
              and a_res2 == [{
                  "dir": "/media/待整理/A", "status": "removed_no_video_or_subtitle_to_recycle",
                  "carried_files": {"count": 0, "bytes": 0, "files": []},
              }],
              f"移除规则后空目录 A 应按普通清理移入回收站: {summary2.get('cleanup_removed_dirs')}/{a_res2}")

    # 2) 保留范围仅限指定文件夹本身：A/sub 内视频仍强制 LTX 并归档；A/sub 空后按普通空目录清理；
    #    A 本身保留且 remaining=0（已清空的子目录不计入最终剩余）；A/sub 不得出现 kept_by_folder_rule
    with tempfile.TemporaryDirectory() as td:
        cfg_sub = Config(folder_version_rules=[{"folder": "A", "version": "LTX"}], **base_cfg)
        client_sub = _MockClient(cfg_sub, {
            "/media/待整理/A/sub/ABC-003.mp4": 500,
            "/media/待整理/A/sub/poster.jpg": 8,
            "/media/待整理/A/cover.jpg": 6,
        })
        plan_sub, summary_sub = run_in(td, "run_sub", client_sub, cfg_sub)
        row_sub = next(r for r in plan_sub["rows"] if r["name"] == "ABC-003.mp4")
        check(row_sub["version_source"] == "folder_rule" and row_sub["target_name"] == "ABC-003-LTX.mp4"
              and client_sub.nodes.get("/media/已整理/LTX/ABC-003-LTX/ABC-003-LTX.mp4") == 500,
              f"规则子目录内视频仍应强制 LTX 并归档: {row_sub.get('version_source')}/{row_sub.get('target_name')}")
        check(not summary_sub["errors"], f"规则子目录保留执行错误: {summary_sub['errors']}")
        check("/media/待整理/A/sub" not in client_sub.nodes and "/media/待整理/A" in client_sub.nodes
              and "/media/待整理/A/sub/poster.jpg" not in client_sub.nodes
              and "/media/待整理/A/cover.jpg" not in client_sub.nodes,
              "A/sub 空后应按普通空目录清理，仅 A 本身保留，附属文件应移入回收站")
        cleanup_sub = summary_sub.get("cleanup") or []
        kept_sub = [x for x in cleanup_sub if x.get("status") == "kept_by_folder_rule"]
        removed_sub = summary_sub.get("cleanup_removed_dirs") or []
        check({"dir": "/media/待整理/A/sub", "status": "removed_no_video_or_subtitle_to_recycle",
               "carried_files": {"count": 1, "bytes": 8, "files": [{
                   "name": "poster.jpg", "size": 8, "path": "/media/待整理/A/sub/poster.jpg"}]}} in cleanup_sub
              and {"dir": "/media/待整理/A", "status": "kept_by_folder_rule", "remaining": 0} in cleanup_sub
              and kept_sub == [{"dir": "/media/待整理/A", "status": "kept_by_folder_rule", "remaining": 0}]
              and "/media/待整理/A/sub" in removed_sub and "/media/待整理/A" not in removed_sub,
              f"仅 A 应为 kept_by_folder_rule(remaining=0)，A/sub 应普通清理且不出现 kept_by_folder_rule: "
              f"{cleanup_sub}/{removed_sub}")

    # 2.1) 嵌套规则 A/B：B 保留；父目录 A 因仍含保留子目录 B，按 has_subdir_left 继续保留
    with tempfile.TemporaryDirectory() as td:
        cfg_nest = Config(folder_version_rules=[{"folder": "A/B", "version": "LTX"}], **base_cfg)
        client_nest = _MockClient(cfg_nest, {
            "/media/待整理/A/B/XYZ-021.mp4": 500,
        })
        plan_nest, summary_nest = run_in(td, "run_nested", client_nest, cfg_nest)
        row_nest = next(r for r in plan_nest["rows"] if r["name"] == "XYZ-021.mp4")
        check(row_nest["version_source"] == "folder_rule" and row_nest["target_name"] == "XYZ-021-LTX.mp4"
              and client_nest.nodes.get("/media/已整理/LTX/XYZ-021-LTX/XYZ-021-LTX.mp4") == 500,
              f"嵌套规则 A/B 内视频应按 LTX 归档: {row_nest.get('target_name')}/{summary_nest.get('errors')}")
        check(not summary_nest["errors"], f"嵌套规则执行错误: {summary_nest['errors']}")
        cleanup_nest = summary_nest.get("cleanup") or []
        removed_nest = summary_nest.get("cleanup_removed_dirs") or []
        check({"dir": "/media/待整理/A/B", "status": "kept_by_folder_rule", "remaining": 0} in cleanup_nest
              and {"dir": "/media/待整理/A", "status": "has_subdir_left", "remaining": 1} in cleanup_nest
              and "/media/待整理/A" in client_nest.nodes and "/media/待整理/A/B" in client_nest.nodes
              and "/media/待整理/A" not in removed_nest and "/media/待整理/A/B" not in removed_nest,
              f"嵌套规则 A/B 应保留 B，父目录 A 按 has_subdir_left 继续保留: {cleanup_nest}/{removed_nest}")

    # 4) 旧字段 ltx_source_folders 已移除：旧配置非空时加载报错并提示迁移，不得静默失效
    with tempfile.TemporaryDirectory() as td:
        old_cfg_path = Path(td) / "legacy_config.json"
        old_cfg_path.write_text(json.dumps({
            "source_root": "/media/待整理", "dest_root": "/media/已整理",
            "history_db": "off", "spec_cache": "off",
            "ltx_source_folders": ["A"],
        }, ensure_ascii=False), encoding="utf-8")
        try:
            Config.load(str(old_cfg_path), use_env=False)
            check(False, "旧字段 ltx_source_folders 非空时应拒绝加载")
        except ConfigError as exc:
            check("ltx_source_folders" in str(exc) and "已移除" in str(exc)
                  and "folder-rule add" in str(exc) and "--version LTX" in str(exc),
                  f"旧字段报错应含旧字段名/已移除/迁移指引: {exc}")


def _run_folder_rule_isolation_test(check):
    """隔离：规则 A 只强制 待整理/A 及其子目录内文件的版本；目录保留仅限 A 本身，
    B、B/A、A (1)、根目录散文件都按普通规则处理，不被强制版本也不被保留。"""
    cfg = Config(
        temp_root="/media", source_root="/media/待整理", dest_root="/media/已整理",
        exclude_names=[], threshold_bytes=0, request_interval=0.1, workers=1,
        dir_settle_seconds=0.0,
        folder_version_rules=[{"folder": "A", "version": "LTX"}],
    )
    client = _MockClient(cfg, {
        "/media/待整理/A/ABC-101.mp4": 500,
        "/media/待整理/B/DEF-102.mp4": 600,
        "/media/待整理/B/A/GHI-103-破解.mp4": 700,
        "/media/待整理/A (1)/JKL-104.mp4": 800,
        "/media/待整理/MNO-105.mp4": 900,
    })
    with tempfile.TemporaryDirectory() as td:
        run_dir = Path(td) / "run_isolation"
        run_dir.mkdir(parents=True, exist_ok=True)
        snap = scan_sources(client, cfg)
        pre_rows = classify_rows(snap, cfg.threshold_bytes, cfg.to_public_dict())
        parent_rels = sorted({r["parent_rel"] for r in pre_rows if r.get("parent_rel")} | {cfg.ltx_dir_name})
        target_before = scan_target_parents(client, cfg, parent_rels)
        plan = build_plan(snap, target_before, cfg.threshold_bytes, {}, cfg.to_public_dict())
        plan_path = run_dir / "plan.json"
        plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
        ex = PlanExecutor(client, cfg, plan_path, workers=1)
        try:
            summary = ex.run()
        finally:
            ex.actions_fh.close()

        rows = {r["name"]: r for r in plan["rows"]}
        a_row = rows.get("ABC-101.mp4") or {}
        check(a_row.get("action") == "archive" and a_row.get("version_source") == "folder_rule"
              and a_row.get("target_name") == "ABC-101-LTX.mp4" and a_row.get("folder_rel") == "LTX/ABC-101-LTX",
              f"指定文件夹 A 内视频应强制 LTX 并归档: {a_row.get('action')}/{a_row.get('version_source')}/"
              f"{a_row.get('target_name')}")

        expected_plain = {
            "DEF-102.mp4": ("DEF-102.mp4", "其他/DEF/DEF-102", "default"),
            "GHI-103-破解.mp4": ("GHI-103-破解.mp4", "破解/GHI-103-破解", "filename"),
            "JKL-104.mp4": ("JKL-104.mp4", "其他/JKL/JKL-104", "default"),
            "MNO-105.mp4": ("MNO-105.mp4", "其他/MNO/MNO-105", "default"),
        }
        for name, (target_name, folder_rel, version_source) in expected_plain.items():
            row = rows.get(name) or {}
            check(row.get("action") == "archive" and row.get("version_source") == version_source
                  and row.get("version_source") != "folder_rule"
                  and row.get("target_name") == target_name and "-LTX" not in (row.get("target_name") or "")
                  and row.get("folder_rel") == folder_rel,
                  f"规则外的 {name} 不应被强制版本，应按普通规则归档: {row.get('action')}/"
                  f"{row.get('version_source')}/{row.get('target_name')}")
        check(rows.get("GHI-103-破解.mp4", {}).get("mosaic") == "-破解",
              f"B/A 内文件名标注的破解版本应保留: {rows.get('GHI-103-破解.mp4', {}).get('mosaic')}")

        check(not summary["errors"], f"隔离用例执行错误: {summary['errors']}")
        check(client.nodes.get("/media/已整理/LTX/ABC-101-LTX/ABC-101-LTX.mp4") == 500
              and client.nodes.get("/media/已整理/其他/DEF/DEF-102/DEF-102.mp4") == 600
              and client.nodes.get("/media/已整理/破解/GHI-103-破解/GHI-103-破解.mp4") == 700
              and client.nodes.get("/media/已整理/其他/JKL/JKL-104/JKL-104.mp4") == 800
              and client.nodes.get("/media/已整理/其他/MNO/MNO-105/MNO-105.mp4") == 900,
              "隔离用例各视频应归档到各自按普通规则判定的目标位置")

        check("/media/待整理/A" in client.nodes
              and "/media/待整理/B" not in client.nodes
              and "/media/待整理/B/A" not in client.nodes
              and "/media/待整理/A (1)" not in client.nodes
              and "/media/待整理/MNO-105.mp4" not in client.nodes,
              "仅 A 目录应保留；B、B/A、A (1) 应被整夹清理，根目录散文件应归档移走")

        cleanup = summary.get("cleanup") or []
        removed = summary.get("cleanup_removed_dirs") or []
        kept = [x for x in cleanup if x.get("status") == "kept_by_folder_rule"]
        check(kept == [{"dir": "/media/待整理/A", "status": "kept_by_folder_rule", "remaining": 0}],
              f"仅 A 应记为 kept_by_folder_rule: {kept}")
        plain_dirs = ["/media/待整理/B", "/media/待整理/B/A", "/media/待整理/A (1)"]
        status_by_dir = {x["dir"]: x.get("status") for x in cleanup}
        check(all(d in removed and status_by_dir.get(d) == "removed_no_video_or_subtitle_to_recycle"
                  for d in plain_dirs)
              and "/media/待整理/A" not in removed
              and all(d not in {x["dir"] for x in kept} for d in plain_dirs),
              f"B、B/A、A (1) 应按普通空目录清理且不得出现 kept_by_folder_rule: {removed}/{status_by_dir}")


class _LaggingParentSizeClient(_MockClient):
    """模拟 123 父目录列表中目标目录聚合 size 滞后为 0；可选隐藏子项明细以模拟真实缺失。"""

    def __init__(self, cfg, files, *, parent_path, folder_name, hide_child=False):
        super().__init__(cfg, files)
        self.lag_parent_path = parent_path
        self.lag_folder_name = folder_name
        self.hide_child = hide_child
        self.list_calls = []

    def list_all(self, path, refresh=True, per_page=1000):
        self.list_calls.append(path)
        items = super().list_all(path, refresh=refresh, per_page=per_page)
        if not items:
            return items
        if path == self.lag_parent_path:
            patched = []
            for x in items:
                if x.get("is_dir") and x["name"] == self.lag_folder_name:
                    x = dict(x)
                    x["size"] = 0
                patched.append(x)
            return patched
        if path == f"{self.lag_parent_path}/{self.lag_folder_name}" and self.hide_child:
            return [x for x in items if x.get("is_dir")]
        return items


def _run_final_verify_size_lag_test(check):
    """final_verify：父目录聚合 size 滞后时用子项明细复核；真正不符仍报错。"""
    cfg = Config(
        temp_root="/media", source_root="/media/待整理",
        dest_root="/media/已整理", exclude_names=[], threshold_bytes=0,
        request_interval=0.1, workers=1, dir_settle_seconds=0.0,
    )
    files = {"/media/待整理/AA-001.mp4": 500}
    parent_path = "/media/已整理/其他/AA"
    folder_path = f"{parent_path}/AA-001"

    class _CountingExecutor(PlanExecutor):
        def final_verify(self, cleanup_results):
            self.client.list_calls.clear()
            return super().final_verify(cleanup_results)

    # 正向：父目录列表显示新目录 size=0（滞后），但该目录子项明细之和等于期望值
    with tempfile.TemporaryDirectory() as td:
        client = _LaggingParentSizeClient(cfg, dict(files), parent_path=parent_path, folder_name="AA-001")
        plan = _make_plan_for_test(client, cfg)
        plan_path = Path(td) / "plan_lag_ok.json"
        plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
        ex = _CountingExecutor(client, cfg, plan_path, workers=1)
        try:
            summary = ex.run()
        finally:
            ex.actions_fh.close()
        lag_errors = [e for e in summary.get("errors") or [] if "目标目录聚合大小不符" in e]
        check(not lag_errors, f"子项明细匹配时不应报聚合大小不符: {lag_errors}")
        check(not summary.get("errors"), f"聚合 size 滞后应按通过处理: {summary.get('errors')}")
        check(summary.get("new_folders_expected_bytes") == 500
              and summary.get("new_folders_actual_bytes") == 500,
              f"子项复核通过后应回填实际字节: {summary.get('new_folders_expected_bytes')}/"
              f"{summary.get('new_folders_actual_bytes')}")
        check(client.nodes.get(f"{folder_path}/AA-001.mp4") == 500, "正向用例文件应归档到位")
        check(client.list_calls.count(folder_path) == 1,
              f"子项首次匹配即应通过且不重试等待: {client.list_calls.count(folder_path)}")

    # 反向：父目录滞后且子项明细确实对不上时仍报聚合大小不符（缩短重试间隔避免拖慢自测）
    with tempfile.TemporaryDirectory() as td:
        client_bad = _LaggingParentSizeClient(
            cfg, dict(files), parent_path=parent_path, folder_name="AA-001", hide_child=True,
        )
        plan_bad = _make_plan_for_test(client_bad, cfg)
        plan_bad_path = Path(td) / "plan_lag_bad.json"
        plan_bad_path.write_text(json.dumps(plan_bad, ensure_ascii=False), encoding="utf-8")
        ex_bad = _CountingExecutor(client_bad, cfg, plan_bad_path, workers=1)
        ex_bad.FOLDER_SIZE_LAG_RETRY_INTERVAL = 0.0
        try:
            summary_bad = ex_bad.run()
        finally:
            ex_bad.actions_fh.close()
        check(any(e.startswith("目标目录聚合大小不符：其他/AA/AA-001 expected=500 actual=0")
                  for e in summary_bad.get("errors") or []),
              f"子项明细不符时仍应报聚合大小不符: {summary_bad.get('errors')}")
        check(client_bad.list_calls.count(folder_path) == 1 + ex_bad.FOLDER_SIZE_LAG_RETRIES,
              f"不匹配应重试 {ex_bad.FOLDER_SIZE_LAG_RETRIES} 次: {client_bad.list_calls.count(folder_path)}")


def _run_cleanup_carried_aux_test(check):
    """随无视频无字幕空目录整夹回收的附属文件必须记录/披露，且不计入 skipped_files_left。"""
    from ..privacy import append_exec_report

    cfg = Config(
        temp_root="/media", source_root="/media/待整理", dest_root="/media/已整理",
        exclude_names=[], threshold_bytes=0, request_interval=0.1, workers=1, dir_settle_seconds=0.0,
    )
    client = _MockClient(cfg, {
        "/media/待整理/空夹/a.nfo": 10,
        "/media/待整理/空夹/b.jpg": 20,
    })
    snap = scan_sources(client, cfg)
    pre_rows = classify_rows(snap, cfg.threshold_bytes, cfg.to_public_dict())
    check(len(pre_rows) == 2, f"空目录内附属文件应进入待处理行: {pre_rows}")
    parent_rels = sorted({r["parent_rel"] for r in pre_rows if r.get("parent_rel")})
    target_before = scan_target_parents(client, cfg, parent_rels)
    plan = build_plan(snap, target_before, cfg.threshold_bytes, {}, cfg.to_public_dict())
    plan_rows = plan.get("rows") or []
    check(len(plan_rows) == 2 and all(r.get("action") == "skip" and r.get("reason") == "unparsed:unsupported_ext"
                                      for r in plan_rows),
          f"空目录内附属文件应进入 skip 行: {[(r.get('name'), r.get('action'), r.get('reason')) for r in plan_rows]}")
    with tempfile.TemporaryDirectory() as td:
        run_dir = Path(td)
        plan_path = run_dir / "plan.json"
        plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
        ex = PlanExecutor(client, cfg, plan_path, workers=1)
        try:
            summary = ex.run()
        finally:
            ex.actions_fh.close()
        check(not summary["errors"], f"空目录回收执行错误: {summary['errors']}")
        check("/media/待整理/空夹" not in client.nodes
              and "/media/待整理/空夹/a.nfo" not in client.nodes
              and "/media/待整理/空夹/b.jpg" not in client.nodes,
              "无视频无字幕且无子目录的目录应整夹移入回收站")
        cleanup = [x for x in summary.get("cleanup") or [] if x.get("dir") == "/media/待整理/空夹"]
        carried = (cleanup[0].get("carried_files") if cleanup else None) or {}
        check(len(cleanup) == 1 and cleanup[0].get("status") == "removed_no_video_or_subtitle_to_recycle"
              and carried.get("count") == 2 and carried.get("bytes") == 30
              and sorted(f.get("name") for f in (carried.get("files") or [])) == ["a.nfo", "b.jpg"]
              and sorted(int(f.get("size") or 0) for f in (carried.get("files") or [])) == [10, 20]
              and all(f.get("path") == f"/media/待整理/空夹/{f.get('name')}"
                      for f in (carried.get("files") or [])),
              f"整夹回收结果应记录 carried_files 数量/字节/明细: {cleanup}")
        cf = summary.get("skip_files_carried_to_recycle") or {}
        check(cf.get("count") == 2 and cf.get("bytes") == 30
              and summary.get("skip_files_carried_count") == 2
              and summary.get("skip_files_carried_bytes") == 30
              and len(cf.get("files") or []) == 2,
              f"summary 应披露随空目录回收的附属文件: {cf}")
        check(summary.get("skipped_files_left") == 0,
              f"随空目录回收的附属文件不应计入 skipped_files_left: {summary.get('skipped_files_left')}")
        check(summary.get("discarded_aux_count") == 0 and summary.get("discarded_aux_files") == [],
              "整夹回收不应误记为 discarded_aux_file")
        report = append_exec_report(run_dir, plan, summary)
        rtext = report.read_text(encoding="utf-8")
        check("随空目录回收的附属文件：2 个 /" in rtext and "GiB" in rtext
              and "随空目录回收的附属文件：0 个 /" not in rtext,
              f"report.md 应明确输出随空目录回收的附属文件: {rtext[-600:]}")
        actions = [json.loads(line) for line in
                   (run_dir / "actions.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
        rm_actions = [a for a in actions if a.get("kind") == "remove_empty_dir"]
        check(len(rm_actions) == 1 and rm_actions[0].get("carried_aux_count") == 2
              and rm_actions[0].get("carried_aux_bytes") == 30,
              f"remove_empty_dir 动作应记录带走的附属文件计数/字节: {rm_actions}")


def _run_final_verify_replacement_guard_test(check):
    """P1：最终复核不得把本任务 replace_to_recycle 造成的旧档目录变化误判为外部篡改；外部变化仍须报错。"""
    cfg = Config(
        temp_root="/media", source_root="/media/待整理", dest_root="/media/已整理",
        exclude_names=[], threshold_bytes=0, request_interval=0.1, workers=1, dir_settle_seconds=0.0,
    )
    old_video = "/media/已整理/LTX/KAWD-659-LTX/KAWD-659-LTX.mp4"
    new_video = "/media/已整理/LTX/KAWD-659-LTX-C/KAWD-659-LTX-C.mp4"
    base_files = {
        "/media/待整理/KAWD-659-LTX-C.mp4": 600,
        old_video: 500,
    }

    class _AutoPruneEmptyDestDirClient(_MockClient):
        """模拟云盘在旧档移走后把已清空的旧目标文件夹本身也回收（父级 LTX 保留）。"""

        def remove(self, dir_path, names):
            res = super().remove(dir_path, names)
            if dir_path.startswith(self.cfg.dest_root + "/"):
                with self.lock:
                    prefix = dir_path.rstrip("/") + "/"
                    if not any(p.startswith(prefix) for p in self.nodes):
                        self.nodes.pop(dir_path, None)
            return res

    def run_case(files, *, mutate=None, client_cls=_MockClient):
        client = client_cls(cfg, dict(files))
        with tempfile.TemporaryDirectory() as td:
            db = HistoryDB(str(Path(td) / "history.sqlite3"))
            db.record_success({
                "number": "KAWD-659", "extra": "", "part": None,
                "version_tier": 5, "mosaic": "-LTX", "subtitle": False, "size": 500,
                "target_path": old_video, "folder_rel": "LTX/KAWD-659-LTX",
                "target_name": "KAWD-659-LTX.mp4", "category": "LTX",
                "path": "/media/待整理/OLD.mp4", "name": "OLD.mp4",
            })
            snap = scan_sources(client, cfg)
            pre_rows = classify_rows(snap, cfg.threshold_bytes, cfg.to_public_dict())
            parent_rels = sorted({r["parent_rel"] for r in pre_rows if r.get("parent_rel")}
                                 | {cfg.ltx_dir_name})
            target_before = scan_target_parents(client, cfg, parent_rels)
            collisions = []
            for r in pre_rows:
                if not r.get("folder_rel") or r.get("action") == "hold":
                    continue
                pinfo = (target_before.get("parents") or {}).get(r["parent_rel"]) or {}
                item = (pinfo.get("items") or {}).get(r["folder"])
                if item and item.get("is_dir") and r["folder_rel"] not in collisions:
                    collisions.append(r["folder_rel"])
            folder_files_map = {fr: fetch_folder_files(client, cfg, fr) for fr in collisions}
            plan = build_plan(snap, target_before, cfg.threshold_bytes, folder_files_map,
                              cfg.to_public_dict(), history_db=db)
            db.close()
            if mutate is not None:
                mutate(client)
            run_dir = Path(td) / "run"
            run_dir.mkdir()
            plan_path = run_dir / "plan.json"
            plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
            ex = PlanExecutor(client, cfg, plan_path, workers=1)
            ex.FOLDER_SIZE_LAG_RETRY_INTERVAL = 0.0
            try:
                summary = ex.run()
            finally:
                ex.actions_fh.close()
            return plan, summary, client

    # 正向：既有目标文件夹含旧档，本次替换旧档并把新档归档到同级另一个文件夹 → 不应误报
    plan, summary, client = run_case(base_files)
    repl = plan.get("replacement_items") or []
    check(any(rt.get("folder_rel") == "LTX/KAWD-659-LTX" for rt in repl),
          f"计划应包含旧档替换: {repl}")
    check(summary["errors"] == [] and summary["counts"].get("replace_done") == 1
          and summary["counts"].get("archive_files_done") == 1,
          f"替换旧档并归档新档应复核通过: {summary['errors']}/{summary['counts']}")
    check(client.nodes.get(old_video) is None and client.nodes.get(new_video) == 600
          and not any("既有目标条目发生变化" in e for e in (summary.get("errors") or [])),
          "旧档文件夹 size 按预期扣减后不应报既有目标条目发生变化")

    # 正向：旧文件夹被旧档移走后整夹清空/回收（不再存在）→ 仍按预期接受
    _plan2, summary2, client2 = run_case(base_files, client_cls=_AutoPruneEmptyDestDirClient)
    check(summary2["errors"] == [] and "/media/已整理/LTX/KAWD-659-LTX" not in client2.nodes
          and client2.nodes.get(new_video) == 600,
          f"旧文件夹清空并被回收时应按预期通过: {summary2['errors']}/{sorted(client2.nodes)}")

    # 反向 1：与替换无关的既有目标条目被外部改动 → 仍报既有目标条目发生变化
    files_other = dict(base_files)
    files_other["/media/已整理/LTX/OTHER-001/OTHER-001.mp4"] = 300
    _plan3, summary3, _client3 = run_case(
        files_other,
        mutate=lambda c: c.nodes.__setitem__(
            "/media/已整理/LTX/OTHER-001/OTHER-001.mp4", 250),
    )
    check(any(e == "既有目标条目发生变化：LTX/OTHER-001" for e in (summary3.get("errors") or [])),
          f"无关既有条目外部变化仍应报错: {summary3.get('errors')}")

    # 反向 2：替换相关旧文件夹内其它文件也被外部改动（与预期扣减不符）→ 仍报错
    files_extra = dict(base_files)
    files_extra["/media/已整理/LTX/KAWD-659-LTX/extra.bin"] = 100
    _plan4, summary4, _client4 = run_case(
        files_extra,
        mutate=lambda c: c.nodes.__setitem__("/media/已整理/LTX/KAWD-659-LTX/extra.bin", 40),
    )
    check(any(e == "既有目标条目发生变化：LTX/KAWD-659-LTX" for e in (summary4.get("errors") or [])),
          f"替换目录内与预期不符的外部变化仍应报错: {summary4.get('errors')}")

    # 反向 3：替换后本应还剩其它文件的旧文件夹被外部删空/回收 → 仍报丢失（不能只按空目录放行）
    _plan5, summary5, _client5 = run_case(
        files_extra,
        mutate=lambda c: c.nodes.pop("/media/已整理/LTX/KAWD-659-LTX/extra.bin", None),
        client_cls=_AutoPruneEmptyDestDirClient,
    )
    check(any(e == "既有目标条目丢失：LTX/KAWD-659-LTX" for e in (summary5.get("errors") or [])),
          f"旧文件夹非预期丢失仍应报错: {summary5.get('errors')}")
