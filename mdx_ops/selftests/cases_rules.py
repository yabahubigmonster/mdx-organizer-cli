"""离线自测：版本优先级、文件夹规则、历史库与重试日志。"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

from ..config import Config, ConfigError
from ..executor import PlanExecutor
from ..history import HistoryDB, compare_specs, identity_key, is_lower_spec
from ..naming import (
    parse_media_name,
    resolve_category,
)
from ..openlist import ApiError
from ..planner import build_plan, classify_rows
from .support import _make_plan_for_test, _MockClient


def _run_folder_version_rules_test(check):
    """通用文件夹→版本规则：解析/冲突、最具体匹配、强制覆盖版本但保留字幕与分类。"""
    from ..config import normalize_folder_pattern, parse_folder_version_rules
    from ..planner import _match_folder_version_rule

    check(normalize_folder_pattern("/media/待整理/合集/") == "/media/待整理/合集"
          and normalize_folder_pattern("合集/子目录/") == "合集/子目录"
          and normalize_folder_pattern("*") == "*", "文件夹规则路径规范化异常")
    rules_map = parse_folder_version_rules({"合集A": "破解", "清流出": "leaked", "某处": "youma"})
    check(rules_map == [
        {"folder": "合集A", "version": "破解"},
        {"folder": "清流出", "version": "流出"},
        {"folder": "某处", "version": "有码"},
    ], f"文件夹规则映射解析异常: {rules_map}")
    try:
        parse_folder_version_rules([
            {"folder": "合集A", "version": "LTX"},
            {"folder": "合集A", "version": "破解"},
        ])
        check(False, "同一路径冲突规则应报错")
    except ConfigError:
        check(True, "同一路径冲突规则已报错")
    try:
        Config(temp_root="/media", source_root="/media/待整理", dest_root="/media/已整理",
               folder_version_rules=[
                   {"folder": "来源X", "version": "破解"},
                   {"folder": "/media/待整理/来源X", "version": "LTX"},
               ])
        check(False, "显式规则等价路径（相对/绝对）冲突应报错")
    except ConfigError:
        check(True, "显式规则等价路径冲突已报错")

    p_stream = parse_media_name("ABC-123-U-C.mp4", forced_version="流出")
    check(p_stream["mosaic"] == "-流出" and p_stream["subtitle"] is True
          and p_stream["version_tier"] == 3 and p_stream["version_source"] == "folder_rule"
          and p_stream["target_name"] == "ABC-123-流出-C.mp4",
          f"强制流出应覆盖破解但保留字幕: {p_stream.get('target_name')}/{p_stream.get('attributes')}")
    p_cens = parse_media_name("ABC-124-LTX-C.mp4", forced_version="有码")
    check(p_cens["mosaic"] == "" and p_cens["subtitle"] is True
          and p_cens["version_tier"] == 1 and p_cens["target_name"] == "ABC-124-C.mp4",
          f"强制有码应清空版本标记但保留字幕: {p_cens.get('target_name')}")
    p_dom = parse_media_name("MD-0165-LTX.mp4", forced_version="破解")
    check(p_dom["domestic"] and resolve_category(p_dom) == ("国产", None)
          and p_dom["mosaic"] == "-破解", "文件夹版本规则不应改变国产分类")
    p_fc2 = parse_media_name("FC2-PPV-7654321.mp4", forced_version="破解")
    check(resolve_category(p_fc2) == ("FC2", None) and p_fc2["mosaic"] == "-破解",
          "文件夹版本规则不应改变 FC2 优先级")

    cfg = Config(
        temp_root="/media", source_root="/media/待整理", dest_root="/media/已整理",
        exclude_names=[],
        folder_version_rules=[
            {"folder": "合集A", "version": "破解"},
            {"folder": "合集A/专项", "version": "流出"},
            {"folder": "/media/待整理/绝对B", "version": "无码"},
        ],
    )
    pub = cfg.to_public_dict()
    eff = {r["folder"]: r["version"] for r in pub.get("folder_version_rules") or []}
    check(eff.get("合集A") == "破解"
          and eff.get("合集A/专项") == "流出" and eff.get("/media/待整理/绝对B") == "无码"
          and len(eff) == 3,
          f"显式文件夹规则应统一生效: {eff}")
    check("ltx_source_folders" not in pub, f"to_public_dict 不应再含旧字段: {list(pub)}")
    snap = {
        "files": [
            {"path": "/media/待整理/合集A/普通/ZZ-001-LTX.mp4", "parent": "/media/待整理/合集A/普通",
             "name": "ZZ-001-LTX.mp4", "size": 100, "rel_path": "合集A/普通/ZZ-001-LTX.mp4"},
            {"path": "/media/待整理/合集A/专项/ZZ-002-LTX-C.mp4", "parent": "/media/待整理/合集A/专项",
             "name": "ZZ-002-LTX-C.mp4", "size": 100, "rel_path": "合集A/专项/ZZ-002-LTX-C.mp4"},
            {"path": "/media/待整理/绝对B/ZZ-003.mp4", "parent": "/media/待整理/绝对B",
             "name": "ZZ-003.mp4", "size": 100, "rel_path": "绝对B/ZZ-003.mp4"},
        ],
        "source_dirs": [], "excluded_seen": [], "errors": [],
    }
    rows = {r["name"]: r for r in classify_rows(snap, 0, pub)}
    r1 = rows["ZZ-001-LTX.mp4"]
    check(r1["mosaic"] == "-破解" and r1["version_tier"] == 4
          and r1["version_source"] == "folder_rule"
          and r1["folder_rel"] == "破解/ZZ-001-破解" and r1["target_name"] == "ZZ-001-破解.mp4",
          f"父文件夹规则应覆盖 LTX 文件名标记: {r1.get('folder_rel')}/{r1.get('version_source')}")
    r2 = rows["ZZ-002-LTX-C.mp4"]
    check(r2["mosaic"] == "-流出" and r2["version_tier"] == 3 and r2["subtitle"] is True
          and r2["target_name"] == "ZZ-002-流出-C.mp4" and r2["folder_rel"] == "其他/ZZ/ZZ-002-流出-C",
          f"更具体子文件夹规则应优先于父规则: {r2.get('target_name')}")
    r3 = rows["ZZ-003.mp4"]
    check(r3["mosaic"] == "-无码" and r3["version_tier"] == 2 and r3["target_name"] == "ZZ-003-无码.mp4",
          f"绝对路径规则应命中: {r3.get('target_name')}")
    m = _match_folder_version_rule("/media/待整理/合集A/专项/a.mp4", "合集A/专项/a.mp4",
                                   pub["folder_version_rules"], "/media/待整理", "/media")
    check(m and m["version"] == "流出", f"规则匹配应取最具体路径: {m}")

    # CLI 持久化管理：add/list/remove 与 privacy on/off
    import contextlib
    import io as _io

    from ..cli import build_parser, cmd_folder_rule, cmd_privacy
    with tempfile.TemporaryDirectory() as td:
        cp = Path(td) / "config.json"
        cp.write_text(json.dumps({
            "base_url": "http://x", "token": "t", "temp_root": "/media",
            "source_root": "/media/待整理", "dest_root": "/media/已整理",
            "exclude_names": [], "threshold_bytes": 0, "ltx_source_folders": [],
            "profiles": {"p1": {"ltx_source_folders": [], "folder_version_rules": []}},
        }, ensure_ascii=False), encoding="utf-8")
        ap = build_parser()
        with contextlib.redirect_stdout(_io.StringIO()):
            args = ap.parse_args(["folder-rule", "add", "某合集/子目录", "--version", "破解",
                                  "--config", str(cp), "--privacy"])
            check(cmd_folder_rule(args) == 0, "folder-rule add 应成功")
        saved = json.loads(cp.read_text(encoding="utf-8"))
        check(saved.get("folder_version_rules") == [{"folder": "某合集/子目录", "version": "破解"}],
              f"folder-rule add 未持久化: {saved.get('folder_version_rules')}")
        check("ltx_source_folders" not in saved
              and "ltx_source_folders" not in (saved.get("profiles") or {}).get("p1", {}),
              f"folder-rule 保存后不应残留空的旧字段: {saved}")
        check(any(p.name.startswith("config.json.bak_") for p in Path(td).iterdir()),
              "配置修改前应生成备份文件")
        with contextlib.redirect_stdout(_io.StringIO()) as buf:
            args = ap.parse_args(["folder-rule", "list", "--config", str(cp), "--json", "--privacy"])
            cmd_folder_rule(args)
        listed = json.loads(buf.getvalue())
        check(isinstance(listed, list) and len(listed) == 1
              and listed[0] == {"folder": "已隐藏", "version": "破解"}
              and "某合集" not in buf.getvalue(),
              f"folder-rule list --json 应可脱敏且保持 list 结构: {listed}")
        with contextlib.redirect_stdout(_io.StringIO()):
            args = ap.parse_args(["privacy", "on", "--config", str(cp)])
            cmd_privacy(args)
        check(Config.load(str(cp)).privacy is True, "privacy on 应持久化开启")
        # 再次注入空旧字段残留，验证 folder-rule remove 保存时同样清理
        saved = json.loads(cp.read_text(encoding="utf-8"))
        saved["ltx_source_folders"] = []
        cp.write_text(json.dumps(saved, ensure_ascii=False), encoding="utf-8")
        with contextlib.redirect_stdout(_io.StringIO()):
            args = ap.parse_args(["folder-rule", "remove", "某合集/子目录", "--config", str(cp)])
            cmd_folder_rule(args)
        saved = json.loads(cp.read_text(encoding="utf-8"))
        check(saved.get("folder_version_rules") == [], "folder-rule remove 应移除规则")
        check("ltx_source_folders" not in saved,
              f"folder-rule remove 保存后不应残留空的旧字段: {saved}")


def _run_folder_rule_for_dir_test(check):
    """folder_rule_for_dir：仅精确命中规则指定的文件夹本身；子目录文件仍强制版本但不保留；
    支持相对/绝对路径、嵌套规则 A/B 与通配符 * / .，空规则返回 None。"""
    from ..planner import _match_folder_version_rule, folder_rule_for_dir

    src, temp = "/media/待整理", "/media"
    rules = [{"folder": "A", "version": "LTX"}]
    hit = folder_rule_for_dir("/media/待整理/A", rules, src, temp)
    check(hit == {"folder": "A", "version": "LTX"}, f"规则 A 应精确命中目录 A 本身: {hit}")
    check(folder_rule_for_dir("/media/待整理/A/", rules, src, temp) is not None,
          "目录路径带尾斜杠也应精确命中规则 A")
    check(folder_rule_for_dir("/media/待整理/A\\", rules, src, temp) is not None,
          "目录路径反斜杠/尾斜杠归一后也应命中规则 A")
    check(folder_rule_for_dir("/media/待整理/A/sub", rules, src, temp) is None
          and folder_rule_for_dir("/media/待整理/A/sub/deep", rules, src, temp) is None,
          "规则 A 不再前缀命中子目录 A/sub 与 A/sub/deep（保留仅限指定文件夹本身）")
    check(folder_rule_for_dir("/media/待整理/AB", rules, src, temp) is None
          and folder_rule_for_dir("/media/待整理/B", rules, src, temp) is None,
          "规则 A 不应命中 AB / B")
    # 隔离：同名文件夹藏在其他文件夹里（B/A）或云盘自动改名（A (1) / A_2）都不命中规则 A
    check(folder_rule_for_dir("/media/待整理/B/A", rules, src, temp) is None
          and folder_rule_for_dir("/media/待整理/B/A/sub", rules, src, temp) is None
          and folder_rule_for_dir("/media/待整理/B/A", rules, src, "") is None,
          "规则 A 不应命中嵌套的 B/A 及其子目录")
    check(folder_rule_for_dir("/media/待整理/A (1)", rules, src, temp) is None
          and folder_rule_for_dir("/media/待整理/A_2", rules, src, temp) is None,
          "规则 A 不应命中重名自动改名的 A (1) / A_2")
    check(_match_folder_version_rule("/media/待整理/B/A/XYZ-009.mp4", "B/A/XYZ-009.mp4", rules, src, temp) is None,
          "规则 A 不应命中 B/A 内文件的版本判定")
    check(folder_rule_for_dir(src, rules, src, temp) is None, "规则 A 不应命中待整理根目录自身")
    check(folder_rule_for_dir("/media/待整理/A", [], src, temp) is None
          and folder_rule_for_dir("/media/待整理/A", [], src) is None,
          "空规则应返回 None")
    check(folder_rule_for_dir("/media/待整理/X", ["X"], src, temp) == {"folder": "X", "version": "LTX"},
          f"字符串规则应按 LTX 精确命中目录 X: {folder_rule_for_dir('/media/待整理/X', ['X'], src, temp)}")
    check(folder_rule_for_dir("/media/待整理/X/sub", ["X"], src, temp) is None,
          "字符串规则 X 不应前缀命中子目录 X/sub")

    rel_rules = [{"folder": "A", "version": "破解"}, {"folder": "A/sub", "version": "流出"}]
    check(folder_rule_for_dir("/media/待整理/A", rel_rules, src, temp) == {"folder": "A", "version": "破解"}
          and folder_rule_for_dir("/media/待整理/A/sub", rel_rules, src, temp) == {"folder": "A/sub", "version": "流出"}
          and folder_rule_for_dir("/media/待整理/A/other", rel_rules, src, temp) is None
          and folder_rule_for_dir("/media/待整理/A/sub/deep", rel_rules, src, temp) is None,
          "相对 source_root 路径规则应精确命中各自目录，不再前缀覆盖子目录")

    abs_rules = [{"folder": "/media/待整理/A", "version": "无码"}]
    abs_hit = folder_rule_for_dir("/media/待整理/A", abs_rules, src, temp)
    check(abs_hit is not None and abs_hit.get("version") == "无码"
          and folder_rule_for_dir("/media/待整理/A/", abs_rules, src, temp) is not None
          and folder_rule_for_dir("/media/待整理/A/sub", abs_rules, src, temp) is None
          and folder_rule_for_dir("/media/待整理/AB", abs_rules, src, temp) is None,
          f"绝对路径规则应仅精确命中 A，不命中 A/sub、AB: {abs_hit}")
    check(folder_rule_for_dir("/media/待整理/B/A", abs_rules, src, temp) is None
          and folder_rule_for_dir("/media/待整理/B/A/sub", abs_rules, src, temp) is None,
          "绝对路径规则 /media/待整理/A 不应命中 B/A 及其子目录")

    nested_rules = [{"folder": "A/B", "version": "LTX"}]
    check(folder_rule_for_dir("/media/待整理/A/B", nested_rules, src, temp) == {"folder": "A/B", "version": "LTX"}
          and folder_rule_for_dir("/media/待整理/A", nested_rules, src, temp) is None
          and folder_rule_for_dir("/media/待整理/A/B/sub", nested_rules, src, temp) is None,
          "相对规则 A/B 应仅精确命中 待整理/A/B（面向上级 A 与下级 A/B/sub 都不命中）")
    check(folder_rule_for_dir("/media/待整理/B/A", nested_rules, src, temp) is None
          and folder_rule_for_dir("/media/待整理/B", nested_rules, src, temp) is None,
          "规则 A/B 不应命中单独的 B/A 或 B")
    nested_file_hit = _match_folder_version_rule(
        "/media/待整理/A/B/XYZ-011.mp4", "A/B/XYZ-011.mp4", nested_rules, src, temp)
    nested_sub_file_hit = _match_folder_version_rule(
        "/media/待整理/A/B/sub/XYZ-014.mp4", "A/B/sub/XYZ-014.mp4", nested_rules, src, temp)
    check(nested_file_hit == {"folder": "A/B", "version": "LTX"}
          and nested_sub_file_hit == {"folder": "A/B", "version": "LTX"}
          and _match_folder_version_rule(
              "/media/待整理/B/A/XYZ-012.mp4", "B/A/XYZ-012.mp4", nested_rules, src, temp) is None
          and _match_folder_version_rule(
              "/media/待整理/A/XYZ-013.mp4", "A/XYZ-013.mp4", nested_rules, src, temp) is None,
          f"规则 A/B 的文件命中仍覆盖其全部子目录，仅 A/B 内文件命中: {nested_file_hit}/{nested_sub_file_hit}")

    star_rules = [{"folder": "*", "version": "流出"}]
    check(folder_rule_for_dir("/media/待整理/A", star_rules, src, temp) == {"folder": "*", "version": "流出"}
          and folder_rule_for_dir("/media/待整理/A/sub", star_rules, src, temp) is not None
          and folder_rule_for_dir("/media/待整理/任意/深层", star_rules, src, temp) is not None
          and folder_rule_for_dir("/media/待整理/B/A", star_rules, src, temp) == {"folder": "*", "version": "流出"}
          and folder_rule_for_dir("/media/待整理/任意目录", [{"folder": ".", "version": "LTX"}], src, temp) is not None
          and folder_rule_for_dir("/media/待整理/任意/深层", [{"folder": ".", "version": "LTX"}], src, temp)
          == {"folder": ".", "version": "LTX"},
          "通配符 * / . 应命中任意目录本身（所有子目录都算被指定文件夹），这是显式通配的后果")

    # 通配符与精确规则同时存在时，精确规则更具体优先
    mixed_rules = [{"folder": "*", "version": "破解"}, {"folder": "A", "version": "流出"}]
    check(folder_rule_for_dir("/media/待整理/A", mixed_rules, src, temp) == {"folder": "A", "version": "流出"}
          and folder_rule_for_dir("/media/待整理/A/sub", mixed_rules, src, temp) == {"folder": "*", "version": "破解"},
          "精确规则应优先于通配符规则，但通配符仍命中其他目录本身")

    check(folder_rule_for_dir("/media/其他根/A", rules, src, temp) is None,
          "不在 source_root 下的目录不应被顶层名规则命中")
    # 文件版本强制仍覆盖指定文件夹全部子目录，与目录保留（精确）分开
    file_hit = _match_folder_version_rule("/media/待整理/A/sub/ABC-001.mp4", "A/sub/ABC-001.mp4", rules, src, temp)
    deep_file_hit = _match_folder_version_rule(
        "/media/待整理/A/sub/deep/ABC-002.mp4", "A/sub/deep/ABC-002.mp4", rules, src, temp)
    check(file_hit == {"folder": "A", "version": "LTX"} and deep_file_hit == {"folder": "A", "version": "LTX"}
          and folder_rule_for_dir("/media/待整理/A/sub", rules, src, temp) is None
          and folder_rule_for_dir("/media/待整理/A/sub/deep", rules, src, temp) is None,
          f"子目录内文件仍应强制版本，但子目录本身不再被保留: {file_hit}/{deep_file_hit}")


def _run_priority_rules_test(check):
    """v1.5.0 分类/版本规则：父目录回退、文件名优先、FC2+LTX、五档排序。"""
    from ..history import content_key, rank_tuple
    from ..naming import has_version_marker, version_tier_from_attrs

    p_parent = parse_media_name("ABC-123-4K.mp4", parent_name="合集-破解")
    check(p_parent["version_tier"] == 4 and p_parent["version_source"] == "parent"
          and p_parent["version_label"] == "cracked",
          f"文件名无版本时应回退父目录版本: {p_parent.get('version_tier')}/{p_parent.get('version_source')}")
    check(resolve_category(p_parent) == ("破解", None), "父目录破解应归破解类别")
    p_name = parse_media_name("ABC-124-无码.mp4", parent_name="合集-破解")
    check(p_name["version_tier"] == 2 and p_name["version_source"] == "filename",
          "文件名显式版本应优先于父目录")
    p_ltx = parse_media_name("ABC-125.mp4", parent_name="ABC-125-LTX")
    check(p_ltx["version_tier"] == 5 and p_ltx["mosaic"] == "-LTX"
          and resolve_category(p_ltx)[0] == "LTX",
          "父目录 LTX 应使无标注文件按 LTX 档位归类")
    p_default = parse_media_name("ABC-126.mp4")
    check(p_default["version_tier"] == 1 and p_default["version_source"] == "default"
          and has_version_marker(p_default["attributes"]) is False,
          "文件名和父目录均无版本时应为有码默认档")
    check(version_tier_from_attrs({"leaked": True}) == 3
          and version_tier_from_attrs({"uncensored": True}) == 2
          and version_tier_from_attrs({"cracked": True}) == 4
          and version_tier_from_attrs({"ltx": True}) == 5,
          "五档版本优先级映射异常")
    check(content_key("ABC-123", None, None) == content_key("ABC-123", "", None)
          and content_key("ABC-123", None, None) != content_key("ABC-123", None, 2),
          "内容身份键只包含番号+extra+part")
    check(rank_tuple({"version_tier": 5, "resolution_height": 720, "subtitle": False, "size": 1})
          > rank_tuple({"version_tier": 4, "resolution_height": 2160, "subtitle": True, "size": 10**9}),
          "版本档位应高于分辨率/字幕/大小")


def _run_history_db_test(check):
    """历史库 v2：内容身份、五档/分辨率/字幕/大小比较、替换、字幕保护、v1 迁移备份。"""
    import gc
    import sqlite3

    from ..probe import apply_probe_entry

    cfg = Config(
        temp_root="/media", source_root="/media/待整理",
        dest_root="/media/已整理", exclude_names=[], threshold_bytes=0,
        dir_settle_seconds=0.0,
    )

    def mk_snap(items):
        return {
            "files": [
                {"path": p, "parent": p.rsplit("/", 1)[0], "name": p.rsplit("/", 1)[1],
                 "size": size, "rel_path": p.split("/media/", 1)[-1]}
                for p, size in items
            ],
            "source_dirs": [], "excluded_seen": [], "errors": [],
        }

    def probe_ok(res, height, width, height_px, subtitle=False):
        return {"schema": 2, "status": "ok", "resolution": res, "resolution_height": height,
                "resolution_manual": False, "resolution_reason": "",
                "width": width, "height": height_px, "subtitle_chinese": subtitle,
                "subtitle_evidence": ["language=chi"] if subtitle else [],
                "summary": {"fps": 30.0}, "error": None}

    with tempfile.TemporaryDirectory() as td:
        db_path = Path(td) / "history.sqlite3"
        check(HistoryDB.open_existing(db_path) is None, "不存在的历史库只读打开应返回 None")

        db = HistoryDB(db_path)
        try:
            base = classify_rows(mk_snap([("/media/源/ABC-123.mp4", 2000)]), 0, cfg.to_public_dict())[0]
            check(base.get("extra") is None and base["mosaic"] == "" and base["part"] is None,
                  f"计划行应包含规范化 extra 字段: {base.get('extra')!r}")
            check(db.record_success(base, "/media/已整理/其他/ABC/ABC-123/ABC-123.mp4") == "inserted",
                  "首次成功记录应插入")
            rec = db.lookup_fields("ABC-123", None, None, "", False)
            check(rec is not None and rec["size_bytes"] == 2000 and rec["version_tier"] == 1
                  and rec["target_path"].endswith("ABC-123.mp4"),
                  f"历史库记录查询异常: {rec}")
            check(db.record_success(dict(base, size=1500)) == "kept_existing",
                  "低规格记录不应覆盖库内最佳")
            check(db.lookup_fields("ABC-123", None, None, "", False)["size_bytes"] == 2000,
                  "低规格写入后库内最佳应保持 2000")
            check(db.record_success(dict(base, size=2600), "/media/新目标.mp4") == "updated",
                  "更高规格记录应更新库内最佳")
            rec = db.lookup_fields("ABC-123", None, None, "", False)
            check(rec["size_bytes"] == 2600 and rec["target_path"] == "/media/新目标.mp4",
                  f"更高规格更新异常: {rec}")

            check(identity_key("ABC-123", "", None, "", False) == identity_key("ABC-123", None, None, "-LTX", True),
                  "版本/字幕不再拆分内容身份键")

            # 五档 + 分辨率 + 字幕 + 大小优先级
            check(compare_specs({"version_tier": 5, "resolution_height": 720, "subtitle": False, "size_bytes": 10},
                                {"version_tier": 4, "resolution_height": 2160, "subtitle": True, "size_bytes": 999999}) == 1,
                  "版本优先：720P LTX 应高于 4K 破解")
            check(compare_specs({"version_tier": 2, "resolution_height": 1080, "subtitle": False, "size_bytes": 9000},
                                {"version_tier": 2, "resolution_height": 2160, "subtitle": False, "size_bytes": 1000}) == -1,
                  "同版本分辨率优先：1080P 低于 2160P 即使字节更大")
            check(compare_specs({"version_tier": 1, "resolution_height": 1080, "subtitle": True, "size_bytes": 10},
                                {"version_tier": 1, "resolution_height": 1080, "subtitle": False, "size_bytes": 9999}) == 1,
                  "同版本同分辨率字幕优先于文件大小")
            check(is_lower_spec({"version_tier": 1, "size_bytes": 1999}, {"version_tier": 1, "size_bytes": 2000})
                  and not is_lower_spec({"version_tier": 1, "size_bytes": 2000}, {"version_tier": 1, "size_bytes": 2000}),
                  "大小比较只在严格更低时返回低于")

            # 历史记录回填兼容旧计划 variant_key
            check(base["folder_rel"] and base["target_name"] == "ABC-123.mp4", "分类行应含目标目录与名")
            old_row = dict(base)
            old_row.pop("extra", None)
            old_row.update({
                "number": "ABC-789", "mosaic": "", "subtitle": False, "part": None, "size": 1234,
                "variant_key": "ABC-789|||", "action": "archive", "category": "其他",
                "target_path": "/media/已整理/其他/ABC/ABC-789/ABC-789.mp4",
                "folder_rel": "其他/ABC/ABC-789", "target_name": "ABC-789.mp4",
            })
            stats = db.import_archive_rows([old_row, {"action": "trash"}])
            rec789 = db.lookup_fields("ABC-789", None, None, "", False)
            check(stats.get("inserted") == 1 and stats.get("skipped_rows") == 1
                  and rec789 is not None and rec789["size_bytes"] == 1234,
                  f"旧计划归档行回填应从 variant_key 还原 extra: {stats}/{rec789}")
        finally:
            db.close()

        # 计划器：版本优先、替换旧档、较差入回收站、字幕保护
        dbp = HistoryDB(Path(td) / "plan_history.sqlite3")
        try:
            old_folder_rel = "其他/ABC/ABC-123"
            old_name = "ABC-123-1080P.mp4"
            old_path = f"/media/已整理/{old_folder_rel}/{old_name}"
            old_rec = {
                "number": "ABC-123", "extra": None, "part": None, "mosaic": "",
                "version_tier": 1, "resolution_height": 1080, "subtitle": False, "size": 2600,
                "folder_rel": old_folder_rel, "target_name": old_name, "target_path": old_path,
                "category": "其他",
            }
            check(dbp.record_success(old_rec, old_path) == "inserted", "历史基线旧档入库失败")
            ffm = {old_folder_rel: {old_name: {"size": 2600, "is_dir": False}}}
            snap_low = mk_snap([("/media/待整理/ABC-123.mp4", 2500)])
            rows_low = classify_rows(snap_low, 0, cfg.to_public_dict())
            apply_probe_entry(rows_low[0], probe_ok("1080P", 1080, 1920, 1080), "/media/已整理")
            plan_low = build_plan(snap_low, {"parents": {}}, 0, ffm, cfg.to_public_dict(), history_db=dbp, rows=rows_low)
            lr = plan_low["rows"][0]
            check(lr["action"] == "trash" and lr["reason"] == "history_lower_spec"
                  and lr["history_guard"]["best_size"] == 2600
                  and plan_low["summary"].get("history_trash_count") == 1,
                  f"低于历史库同档候选应入回收站: {lr.get('action')}/{lr.get('reason')}")

            snap_c = mk_snap([
                ("/media/待整理/ABC-123-4K.mp4", 3000),
                ("/media/待整理/ABC-123-破解.mp4", 1500),
            ])
            rows_c = classify_rows(snap_c, 0, cfg.to_public_dict())
            by_n = {r["name"]: r for r in rows_c}
            apply_probe_entry(by_n["ABC-123-4K.mp4"], probe_ok("4K", 2160, 3840, 2160), "/media/已整理")
            apply_probe_entry(by_n["ABC-123-破解.mp4"], probe_ok("720P", 720, 1280, 720), "/media/已整理")
            plan_c = build_plan(snap_c, {"parents": {}}, 0, ffm, cfg.to_public_dict(), history_db=dbp, rows=rows_c)
            pr = {r["name"]: r for r in plan_c["rows"]}
            check(pr["ABC-123-破解.mp4"]["action"] == "archive"
                  and pr["ABC-123-破解.mp4"]["version_tier"] == 4
                  and (pr["ABC-123-破解.mp4"].get("replace_target") or {}).get("path") == old_path,
                  f"破解 720P 应凭版本优先胜出并替换旧档: {pr['ABC-123-破解.mp4']}")
            check(pr["ABC-123-4K.mp4"]["action"] == "trash"
                  and pr["ABC-123-4K.mp4"]["reason"] == "same_number_lower_version",
                  "同批次 4K 有码应低于 720P 破解入回收站")
            check(plan_c["summary"].get("replacement_count") == 1
                  and len(plan_c["replacement_items"]) == 1
                  and plan_c["summary"].get("history_trash_count") == 0,
                  f"替换清单/历史回收计数异常: {plan_c['summary']}")

            # 更优但旧目录含外挂字幕 -> hold
            sub_folder_rel = "其他/ABC/ABC-333"
            sub_name = "ABC-333-1080P.mp4"
            sub_path = f"/media/已整理/{sub_folder_rel}/{sub_name}"
            dbp.record_success({
                "number": "ABC-333", "extra": None, "part": None, "mosaic": "",
                "version_tier": 1, "resolution_height": 1080, "subtitle": False, "size": 5000,
                "folder_rel": sub_folder_rel, "target_name": sub_name, "target_path": sub_path,
                "category": "其他",
            }, sub_path)
            snap_s = mk_snap([("/media/待整理/ABC-333-4K.mp4", 900)])
            rows_s = classify_rows(snap_s, 0, cfg.to_public_dict())
            apply_probe_entry(rows_s[0], probe_ok("4K", 2160, 3840, 2160), "/media/已整理")
            ffm_s = {sub_folder_rel: {sub_name: {"size": 5000, "is_dir": False},
                                      "ABC-333.srt": {"size": 10, "is_dir": False}}}
            plan_s = build_plan(snap_s, {"parents": {}}, 0, ffm_s, cfg.to_public_dict(), history_db=dbp, rows=rows_s)
            row_s = plan_s["rows"][0]
            rep_s = row_s.get("replace_target") or {}
            check(row_s["action"] == "archive"
                  and rep_s.get("path") == sub_path
                  and [x["name"] for x in (rep_s.get("subtitles") or [])] == ["ABC-333.srt"],
                  f"旧目录外挂字幕应随旧档一起替换入回收站: {row_s.get('action')}/{rep_s}")
        finally:
            dbp.close()

        # v1 -> v2 自动备份 + 压缩为每内容身份最佳一条
        v1_path = Path(td) / "v1.sqlite3"
        conn = sqlite3.connect(str(v1_path))
        conn.executescript("""
        CREATE TABLE organized_videos (
            identity_key TEXT PRIMARY KEY, number TEXT NOT NULL, extra TEXT NOT NULL DEFAULT '',
            part INTEGER, mosaic TEXT NOT NULL DEFAULT '', subtitle INTEGER NOT NULL DEFAULT 0,
            size_bytes INTEGER NOT NULL, resolution_height INTEGER, category TEXT,
            target_path TEXT, folder_rel TEXT, target_name TEXT, source_path TEXT, source_name TEXT,
            spec_json TEXT NOT NULL DEFAULT '{}', first_organized_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        PRAGMA user_version = 1;
        """)
        conn.executemany(
            "INSERT INTO organized_videos (identity_key,number,extra,part,mosaic,subtitle,size_bytes,resolution_height,category,target_path,folder_rel,target_name,first_organized_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                ("k1", "XYZ-777", "", None, "-无码", 1, 9000, 2160, "其他", "/old/XYZ-777-无码-4K-C.mp4", "其他/XYZ/XYZ-777-无码-C", "XYZ-777-无码-4K-C.mp4", "2026-01-01T00:00:00+08:00", "2026-01-01T00:00:00+08:00"),
                ("k2", "XYZ-777", "", None, "-LTX", 0, 1000, 1080, "LTX", "/old/XYZ-777-LTX/XYZ-777-LTX.mp4", "LTX/XYZ-777-LTX", "XYZ-777-LTX.mp4", "2026-02-01T00:00:00+08:00", "2026-02-01T00:00:00+08:00"),
            ],
        )
        conn.commit()
        conn.close()
        migrated = HistoryDB.open_existing(v1_path)
        try:
            check(migrated is not None and migrated.migration_backup
                  and Path(migrated.migration_backup).exists()
                  and ".bak_schema1_" in migrated.migration_backup,
                  f"v1 历史库迁移应保留原库备份: {getattr(migrated, 'migration_backup', None)}")
            check(migrated.count() == 1, f"v1 迁移应压缩为每身份一条: {migrated.count()}")
            best = migrated.lookup_fields("XYZ-777", None, None, "", False)
            check(best is not None and best["version_tier"] == 5 and "LTX" in best["target_path"],
                  f"v1 迁移应按五档保留 LTX 最佳记录: {best}")
            if migrated.migration_backup:
                bconn = sqlite3.connect(migrated.migration_backup)
                try:
                    bcount = bconn.execute("SELECT COUNT(*) FROM organized_videos").fetchone()[0]
                finally:
                    bconn.close()
                check(bcount == 2, f"迁移备份应保留原始两条记录: {bcount}")
        finally:
            migrated.close()
        del migrated
        gc.collect()


def _run_retry_log_test(check):
    """明确 failed to get dst dir 时重试只退避不对账，且不逐次写 move_retry 日志。"""
    from .. import executor as executor_mod

    cfg = Config(
        temp_root="/media",
        source_root="/media/待整理",
        dest_root="/media/已整理",
        exclude_names=[], threshold_bytes=0, request_interval=0.1, workers=1,
        dir_settle_seconds=0.0,
    )

    class _RetryMock(_MockClient):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self.fail_left = 2
            self.list_calls = 0

        def list_all(self, *a, **kw):
            self.list_calls += 1
            return super().list_all(*a, **kw)

        def move(self, *a, **kw):
            if self.fail_left > 0:
                self.fail_left -= 1
                raise ApiError("500", "failed to get dst dir: object not found")
            return super().move(*a, **kw)

    client = _RetryMock(cfg, {
        "/media/待整理/ABP-146.mp4": 100,
        "/media/已整理/其他/ABP/ABP-146": None,
    })
    with tempfile.TemporaryDirectory() as td:
        plan = _make_plan_for_test(client, cfg)
        plan_path = Path(td) / "plan.json"
        plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
        ex = PlanExecutor(client, cfg, plan_path, workers=1)
        try:
            dest_dir = "/media/已整理/其他/ABP/ABP-146"
            lists_before = client.list_calls
            orig_sleep = executor_mod.time.sleep
            executor_mod.time.sleep = lambda _s: None
            try:
                attempts = ex._move_with_retry("/media/待整理", dest_dir, "ABP-146.mp4", "ABP-146.mp4", 100)
            finally:
                executor_mod.time.sleep = orig_sleep
            check(attempts == 3, f"重试序号应为 3，实际 {attempts}")
            check(ex.move_retries == 2, f"重试计数应为 2，实际 {ex.move_retries}")
            check(client.list_calls == lists_before,
                  "明确 failed to get dst dir 重试不应调用 list_all 对账")
            actions_text = ex.actions_path.read_text(encoding="utf-8")
            check("move_retry" not in actions_text,
                  f"动作日志不应逐次写 move_retry: {actions_text[:200]}")
            check(client.nodes.get(f"{dest_dir}/ABP-146.mp4") == 100, "重试后应移动成功")
        finally:
            ex.actions_fh.close()
