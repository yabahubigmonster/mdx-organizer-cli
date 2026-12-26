"""离线自测：路径安全、分类、文件夹规则与计划生成。"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

from ..config import CATEGORY_DIRS, PLAN_VERSION, Config, ConfigError
from ..naming import (
    parse_media_name,
    resolve_category,
)
from ..planner import build_plan, classify_rows


def _run_path_category_plan_test(check):
    # 路径安全 & 根目录必须显式指定
    cfg = Config(temp_root="/media", exclude_names=["排除目录"],
                 folder_version_rules=[{"folder": "来源A", "version": "LTX"}])
    check(cfg.assert_under_temp("/media/新建文件夹-1") == "/media/新建文件夹-1", "临时目录内路径应允许")
    for bad in ["/", "/other", "/media2/x", "/media/../other", "/media/排除目录/x"]:
        try:
            cfg.assert_under_temp(bad)
            check(False, f"危险路径未拦截: {bad}")
        except ConfigError:
            check(True, f"危险路径已拦截: {bad}")
    try:
        Config()
        check(False, "未指定 temp_root 应被拒绝")
    except ConfigError:
        check(True, "未指定 temp_root 已拒绝")
    try:
        Config(temp_root="/")
        check(False, "temp_root=/ 应被拒绝")
    except ConfigError:
        check(True, "temp_root=/ 已拒绝")

    # 分类：来源 LTX（文件夹名任意）、FC2、破解、其他前缀（含纯无码）、流出人工复核
    check("无码" not in CATEGORY_DIRS,
          f"顶层分类不应包含无码: {CATEGORY_DIRS}")
    check(resolve_category(parse_media_name("ABC-123-无码.mp4", ltx_suffix=False)) == ("其他", None),
          "纯无码应归入其他人工规则")
    cls_files = [
        ("/media/来源A/ABP-146-U.mp4", "来源A/ABP-146-U.mp4", 100),
        ("/media/张三/ABP-147.mp4", "张三/ABP-147.mp4", 100),
        ("/media/FC2-1234567-C.mp4", "FC2-1234567-C.mp4", 100),
        ("/media/FC2-3175924-C-破解.mp4", "FC2-3175924-C-破解.mp4", 100),
        ("/media/ABC-123-U.mp4", "ABC-123-U.mp4", 100),
        ("/media/ABC-123-UC.mp4", "ABC-123-UC.mp4", 100),
        ("/media/ABC-123-无码.mp4", "ABC-123-无码.mp4", 100),
        ("/media/HEYZO-1199-C-无码.mp4", "HEYZO-1199-C-无码.mp4", 100),
        ("/media/abc123.mp4", "abc123.mp4", 100),
        ("/media/huy123.mp4", "huy123.mp4", 100),
        ("/media/ABC-123-流出.mp4", "ABC-123-流出.mp4", 100),
        ("/media/ABC-123-无码流出.mp4", "ABC-123-无码流出.mp4", 100),
        ("/media/ABC-123-LTX.mp4", "ABC-123-LTX.mp4", 100),
        ("/media/不明文件_无番号.mp4", "不明文件_无番号.mp4", 100),
        ("/media/来源A/不明文件_无番号.mp4", "来源A/不明文件_无番号.mp4", 100),
        ("/media/SONE-664-C.mp4", "SONE-664-C.mp4", 100),
    ]
    cls_snapshot = {
        "files": [
            {"path": p, "parent": p.rsplit("/", 1)[0], "name": p.rsplit("/", 1)[1], "size": sz,
             "rel_path": rel}
            for p, rel, sz in cls_files
        ],
        "source_dirs": [], "excluded_seen": [], "errors": [],
    }
    cls_cfg = Config(temp_root="/media",
                     folder_version_rules=[{"folder": "来源A", "version": "LTX"},
                                           {"folder": "张三", "version": "LTX"}],
                     exclude_names=[], threshold_bytes=0)
    # 同名文件按 parent 区分：分别验证两张同名记录
    rows_all = classify_rows(cls_snapshot, 0, cls_cfg.to_public_dict())
    by_path = {r["path"]: r for r in rows_all}
    p = "/media/来源A/ABP-146-U.mp4"
    check(by_path[p]["category"] == "LTX" and by_path[p]["folder_rel"] == "LTX/ABP-146-LTX"
          and by_path[p]["target_name"] == "ABP-146-LTX.mp4", f"来源A 指定来源应 LTX: {by_path[p]}")
    p = "/media/张三/ABP-147.mp4"
    check(by_path[p]["category"] == "LTX" and by_path[p]["folder_rel"] == "LTX/ABP-147-LTX",
          "任意名称的指定 LTX 来源文件夹应生效（不依赖 PikPak 名称）")
    p = "/media/FC2-1234567-C.mp4"
    check(by_path[p]["category"] == "FC2" and by_path[p]["folder_rel"] == "FC2/FC2-1234567-C"
          and by_path[p]["target_name"] == "FC2-1234567-C.mp4", f"FC2 应单独分类: {by_path[p]}")
    p = "/media/FC2-3175924-C-破解.mp4"
    check(by_path[p]["category"] == "FC2" and by_path[p]["folder_rel"] == "FC2/FC2-3175924-破解-C"
          and by_path[p]["target_name"] == "FC2-3175924-破解-C.mp4",
          "FC2 含破解仍归 FC2 类，目录/命名按 MDx 标准顺序")
    p = "/media/ABC-123-U.mp4"
    check(by_path[p]["category"] == "破解" and by_path[p]["folder_rel"] == "破解/ABC-123-破解"
          and by_path[p]["target_name"] == "ABC-123-破解.mp4", f"U 应归破解: {by_path[p]}")
    p = "/media/ABC-123-UC.mp4"
    check(by_path[p]["category"] == "破解" and by_path[p]["folder_rel"] == "破解/ABC-123-破解-C"
          and by_path[p]["target_name"] == "ABC-123-破解-C.mp4",
          f"UC 应归破解，目录/文件名为 mosaic 在前字幕在后: {by_path[p]}")
    p = "/media/HEYZO-1199-C-无码.mp4"
    check(by_path[p]["category"] == "其他" and by_path[p]["folder_rel"] == "其他/HEYZO/HEYZO-1199-无码-C"
          and by_path[p]["target_name"] == "HEYZO-1199-无码-C.mp4",
          f"无码应归其他并按番号前缀分组，目录/文件名加 -无码（mosaic 在 -C 前）: {by_path[p]}")
    check(by_path["/media/abc123.mp4"]["folder_rel"] == "其他/ABC/ABC-123",
          "abc123 应归 其他/ABC/ABC-123")
    check(by_path["/media/huy123.mp4"]["folder_rel"] == "其他/HUY/HUY-123",
          "huy123 应归 其他/HUY/HUY-123")
    check(by_path["/media/ABC-123-无码.mp4"]["category"] == "其他"
          and by_path["/media/ABC-123-无码.mp4"]["folder_rel"] == "其他/ABC/ABC-123-无码"
          and by_path["/media/ABC-123-无码.mp4"]["target_name"] == "ABC-123-无码.mp4",
          "纯无码应归其他，目录/文件名标记 -无码")
    check(by_path["/media/ABC-123-流出.mp4"]["action"] is None
          and by_path["/media/ABC-123-流出.mp4"]["category"] == "其他"
          and by_path["/media/ABC-123-流出.mp4"]["folder_rel"] == "其他/ABC/ABC-123-流出"
          and by_path["/media/ABC-123-流出.mp4"]["version_tier"] == 3,
          "流出应作为版本档位归其他，不再 hold")
    check(by_path["/media/ABC-123-无码流出.mp4"]["action"] is None
          and by_path["/media/ABC-123-无码流出.mp4"]["mosaic"] == "-流出"
          and by_path["/media/ABC-123-无码流出.mp4"]["target_name"] == "ABC-123-流出.mp4",
          "无码流出应输出 -流出 并归其他")
    p_fc2 = parse_media_name("FC2-PPV-7654321.mp4", ltx_suffix=True)
    check(resolve_category(p_fc2) == ("FC2", None) and p_fc2["mosaic"] == "-LTX",
          "FC2 顶层应优先于 LTX 来源，但仍保留 -LTX 属性")
    check(by_path["/media/ABC-123-LTX.mp4"]["category"] == "LTX",
          "文件名自带 LTX 归 LTX")
    check(by_path["/media/不明文件_无番号.mp4"]["number"] is None,
          "无番号不应强行识别")
    check(by_path["/media/来源A/不明文件_无番号.mp4"]["number"] is None,
          "LTX 来源内无番号也不应再品牌兜底")
    check(by_path["/media/SONE-664-C.mp4"]["folder_rel"] == "其他/SONE/SONE-664-C",
          "其他类内按番号前缀分组，目录带 -C 字段")

    # 计划逻辑（重复保留最大、碰撞、既有空目录复用、流出 hold、待回收番号清单）
    threshold = 0
    snapshot = {
        "files": [
            {"path": "/media/AA-001.mp4", "parent": "/media", "name": "AA-001.mp4", "size": 400, "rel_path": "AA-001.mp4"},
            {"path": "/media/www@CC-003.mp4", "parent": "/media", "name": "www@CC-003.mp4", "size": 500, "rel_path": "www@CC-003.mp4"},
            {"path": "/media/4k@CC-003.mp4", "parent": "/media", "name": "4k@CC-003.mp4", "size": 400, "rel_path": "4k@CC-003.mp4"},
            {"path": "/media/DD-004-CD1.mp4", "parent": "/media", "name": "DD-004-CD1.mp4", "size": 400, "rel_path": "DD-004-CD1.mp4"},
            {"path": "/media/DD-004-CD2.mp4", "parent": "/media", "name": "DD-004-CD2.mp4", "size": 400, "rel_path": "DD-004-CD2.mp4"},
            {"path": "/media/EE-005.mp4", "parent": "/media", "name": "EE-005.mp4", "size": 500, "rel_path": "EE-005.mp4"},
            {"path": "/media/FF-006.mp4", "parent": "/media", "name": "FF-006.mp4", "size": 400, "rel_path": "FF-006.mp4"},
            {"path": "/media/GG-007.mp4", "parent": "/media", "name": "GG-007.mp4", "size": 600, "rel_path": "GG-007.mp4"},
            {"path": "/media/II-009.mp4", "parent": "/media", "name": "II-009.mp4", "size": 400, "rel_path": "II-009.mp4"},
            {"path": "/media/JJ-010.mp4", "parent": "/media", "name": "JJ-010.mp4", "size": 700, "rel_path": "JJ-010.mp4"},
            {"path": "/media/unknown.mp4", "parent": "/media", "name": "unknown.mp4", "size": 400, "rel_path": "unknown.mp4"},
            {"path": "/media/HH-008.txt", "parent": "/media", "name": "HH-008.txt", "size": 10, "rel_path": "HH-008.txt"},
            {"path": "/media/ABC-123-流出.mp4", "parent": "/media", "name": "ABC-123-流出.mp4", "size": 400, "rel_path": "ABC-123-流出.mp4"},
            {"path": "/media/来源A/ABP-146-U.mp4", "parent": "/media/来源A", "name": "ABP-146-U.mp4", "size": 800, "rel_path": "来源A/ABP-146-U.mp4"},
            {"path": "/media/FC2-1234567-C.mp4", "parent": "/media", "name": "FC2-1234567-C.mp4", "size": 800, "rel_path": "FC2-1234567-C.mp4"},
            {"path": "/media/ABC-123-UC.mp4", "parent": "/media", "name": "ABC-123-UC.mp4", "size": 500, "rel_path": "ABC-123-UC.mp4"},
        ],
        "source_dirs": [{"path": "/media/来源A", "depth": 1, "name": "来源A"}],
        "excluded_seen": [], "errors": [],
    }
    target_before = {
        "temp_root": "/media",
        "parents": {
            "其他/EE": {"exists": True, "items": {"EE-005": {"is_dir": True, "size": 500}}},
            "其他/FF": {"exists": True, "items": {"FF-006": {"is_dir": True, "size": 500}}},
            "其他/GG": {"exists": True, "items": {"GG-007": {"is_dir": True, "size": 500}}},
            "其他/JJ": {"exists": True, "items": {"JJ-010": {"is_dir": True, "size": 100}}},
            "其他/II": {"exists": True, "items": {"II-009": {"is_dir": True, "size": 0}}},
            "LTX": {"exists": True, "items": {"ZZZ-999": {"is_dir": True, "size": 400}}},
        },
    }
    folder_files = {
        "其他/EE/EE-005": {"EE-005.mp4": {"size": 500, "is_dir": False}},
        "其他/FF/FF-006": {"FF-006.mp4": {"size": 500, "is_dir": False}},
        "其他/GG/GG-007": {"GG-007.mp4": {"size": 500, "is_dir": False}},
        "其他/JJ/JJ-010": {"other.mp4": {"size": 100, "is_dir": False}},
        "其他/II/II-009": {},
    }
    plan = build_plan(snapshot, target_before, threshold, folder_files, cfg.to_public_dict())
    by_name = {r["name"]: r for r in plan["rows"]}
    check(by_name["AA-001.mp4"]["action"] == "archive"
          and by_name["AA-001.mp4"]["target_path"] == "/media/其他/AA/AA-001/AA-001.mp4", "AA-001 应归档到其他/AA")
    check(by_name["www@CC-003.mp4"]["action"] == "archive", "CC-003 应保留最大")
    check(by_name["4k@CC-003.mp4"]["action"] == "trash" and by_name["4k@CC-003.mp4"]["reason"].startswith("same_number_"),
          "CC-003 较小者应入回收站")
    check(by_name["DD-004-CD1.mp4"]["action"] == "archive" and by_name["DD-004-CD2.mp4"]["action"] == "archive",
          "DD-004 分集两份都应归档")
    check(by_name["DD-004-CD1.mp4"]["folder_rel"] == "其他/DD/DD-004"
          and by_name["DD-004-CD1.mp4"]["target_name"] == "DD-004-cd1.mp4", "分集目录/目标名异常")
    check(by_name["EE-005.mp4"]["action"] == "trash" and by_name["EE-005.mp4"]["reason"] == "existing_same_size", "EE-005 同大小重复应入回收站")
    check(by_name["FF-006.mp4"]["action"] == "trash" and by_name["FF-006.mp4"]["reason"] == "existing_larger_keep_existing", "FF-006 既有更大应保留既有")
    check(by_name["GG-007.mp4"]["action"] == "archive"
          and (by_name["GG-007.mp4"].get("replace_target") or {}).get("path") == "/media/其他/GG/GG-007/GG-007.mp4",
          "GG-007 新档更大应替换旧档并登记旧档入回收站")
    check(by_name["JJ-010.mp4"]["action"] == "archive", "JJ-010 目录仅含无关图片/其他文件时不应冲突，可直接归档")
    check(by_name["II-009.mp4"]["action"] == "archive" and by_name["II-009.mp4"].get("reused_existing_empty_folder"), "II-009 应复用既有空目录")
    check(by_name["ABC-123-流出.mp4"]["action"] == "trash"
          and by_name["ABC-123-流出.mp4"]["reason"] == "same_number_lower_version",
          "ABC-123 流出应低于破解+字幕候选并入回收站")
    check(by_name["ABP-146-U.mp4"]["action"] == "archive"
          and by_name["ABP-146-U.mp4"]["folder_rel"] == "LTX/ABP-146-LTX"
          and by_name["ABP-146-U.mp4"]["target_name"] == "ABP-146-LTX.mp4", "LTX 来源应强制 LTX")
    check(by_name["FC2-1234567-C.mp4"]["action"] == "archive"
          and by_name["FC2-1234567-C.mp4"]["folder_rel"] == "FC2/FC2-1234567-C"
          and by_name["FC2-1234567-C.mp4"]["target_name"] == "FC2-1234567-C.mp4", "FC2 应单独分类")
    check(by_name["ABC-123-UC.mp4"]["action"] == "archive"
          and by_name["ABC-123-UC.mp4"]["folder_rel"] == "破解/ABC-123-破解-C"
          and by_name["ABC-123-UC.mp4"]["target_name"] == "ABC-123-破解-C.mp4", "UC 应归破解")
    check(by_name["unknown.mp4"]["action"] == "failed"
          and by_name["unknown.mp4"]["reason"] == "number_unrecognized"
          and by_name["unknown.mp4"]["failed_mode"] == "in_place"
          and by_name["unknown.mp4"]["failed_target_path"] is None
          and by_name["unknown.mp4"].get("failed_marked_name") == "[失败-番号无法识别] unknown.mp4",
          "无番号视频应进入识别失败原地保留，并规划失败原因前缀，而非静默跳过")
    check(by_name["HH-008.txt"]["action"] == "skip", "非视频附属文件仍应跳过，不进入识别失败")
    s = plan["summary"]
    check(s["archive_count"] == 10, f"archive_count 应为 10，实际 {s['archive_count']}")
    check(s["archive_folder_unique_count"] == 9, f"archive_folder_unique_count 应为 9，实际 {s['archive_folder_unique_count']}")
    check(s["trash_count"] == 4, f"trash_count 应为 4，实际 {s['trash_count']}")
    check(s["hold_count"] == 0 and s["skip_count"] == 1 and s["failed_count"] == 1
          and s["failed_reasons"].get("number_unrecognized") == 1
          and s.get("failed_in_place_count") == 1,
          f"hold/skip/failed 计数异常: {s['hold_count']}/{s['skip_count']}/{s['failed_count']}")
    check(s["duplicate_group_count"] == 2 and s["split_group_count"] == 1, "重复组/分集组计数异常")
    check(s["archive_category_counts"].get("LTX") == 1 and s["archive_category_counts"].get("FC2") == 1
          and s["archive_category_counts"].get("破解") == 1 and s["archive_category_counts"].get("其他") == 7,
          f"分类计数异常: {s['archive_category_counts']}")
    check(s["trash_numbered_video_count"] == 4
          and {x["number"] for x in plan["trash_numbered_videos"]} == {"CC-003", "EE-005", "FF-006", "ABC-123"},
          f"待回收番号清单异常: {plan['trash_numbered_videos']}")
    check(s.get("replacement_count") == 1 and len(plan.get("replaced_numbered_videos") or []) == 1,
          f"旧档替换汇总异常: {s.get('replacement_count')}")
    check(plan.get("naming_model") == "mdx-standard-v1" and plan.get("plan_version") == 16
          and PLAN_VERSION == 16 and "ltx_source_folders" not in plan,
          "计划应标记 plan_version=16 与 naming_model=mdx-standard-v1，且不再含旧字段 ltx_source_folders")
    from ..executor import validate_plan_compatibility
    from ..openlist import FatalAbort
    try:
        validate_plan_compatibility(dict(plan, plan_version=14), cfg)
        check(False, "plan_version=14 的旧计划应被 apply 拒绝")
    except FatalAbort as exc:
        check("plan_version" in str(exc) and "重新生成计划" in str(exc),
              f"旧计划拒绝信息应提示重新生成计划: {exc}")

    # 可选低阈值剔除默认 0（关闭）；显式阈值（如 300 B）才按可选阈值回收（BB-002）
    low_cfg = Config(temp_root="/media", exclude_names=[], threshold_bytes=300)
    low_snap = {
        "files": [
            {"path": "/media/BB-002.mp4", "parent": "/media", "name": "BB-002.mp4", "size": 100, "rel_path": "BB-002.mp4"},
        ], "source_dirs": [], "excluded_seen": [], "errors": [],
    }
    low_plan = build_plan(low_snap, {"parents": {}}, 300, {}, low_cfg.to_public_dict())
    check(low_plan["rows"][0]["action"] == "trash" and low_plan["rows"][0]["reason"] == "below_threshold",
          "使用者显式阈值时低体积应入回收站")
    check(Config(temp_root="/media").threshold_bytes == 0,
          "可选低阈值剔除默认应关闭（threshold_bytes=0；固定广告剔除为常量 50 MiB）")
    split_cfg = Config(temp_root="/media", source_root="/media/待整理",
                       dest_root="/media/已整理",
                       folder_version_rules=[{"folder": "来源A", "version": "LTX"}])
    check(split_cfg.source_root == "/media/待整理"
          and split_cfg.dest_root == "/media/已整理"
          and split_cfg.ltx_root == "/media/已整理/LTX"
          and split_cfg.to_public_dict().get("dest_root") == "/media/已整理",
          "源目录/目标目录分离配置异常")
    for kwargs, label in (
        ({"source_root": "/media/相同", "dest_root": "/media/相同"}, "source_root 与 dest_root 相同"),
        ({"source_root": "/media/根", "dest_root": "/media/根/子"}, "source_root 与 dest_root 嵌套"),
        ({"source_root": "/media/源", "dest_root": "/media/目标", "failed_root": "/media/源/失败"}, "failed_root 与 source_root 嵌套"),
    ):
        try:
            Config(**kwargs)
            check(False, f"{label} 应被拒绝")
        except ConfigError:
            check(True, f"{label} 已拒绝")
    try:
        Config(source_root="/media/待整理")
        check(False, "只给 source_root 缺 dest_root 应被拒绝")
    except ConfigError:
        check(True, "缺少 dest_root 已拒绝")

    # 配置 profile 合并 + 任意文件夹版本规则
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "cfg.json"
        p.write_text(json.dumps({
            "base_url": "http://x", "token": "t", "temp_root": "/测试根",
            "folder_version_rules": [{"folder": "张三", "version": "LTX"}],
            "profiles": {"p2": {"temp_root": "/另一个根", "exclude_names": [], "threshold_bytes": 0,
                                "folder_version_rules": [{"folder": "李四", "version": "LTX"}]}},
        }), encoding="utf-8")
        pc0 = Config.load(str(p))
        check(pc0.temp_root == "/测试根"
              and pc0.folder_version_rules == [{"folder": "张三", "version": "LTX"}],
              "根目录/folder_version_rules 配置加载异常")
        pc = Config.load(str(p), profile="p2")
        check(pc.temp_root == "/另一个根"
              and pc.folder_version_rules == [{"folder": "李四", "version": "LTX"}]
              and pc.threshold_bytes == 0, "profile 配置合并异常")
