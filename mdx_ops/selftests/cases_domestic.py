"""离线自测：国产识别与 NFO 线索纯函数。"""
from __future__ import annotations

from ..config import CATEGORY_DIRS, Config
from ..naming import (
    detect_domestic_hints,
    folder_name_for,
    parse_media_name,
    resolve_category,
)
from ..planner import classify_rows


def _run_domestic_nfo_test(check):
    # 国产顶层分类与识别边界
    check("国产" in CATEGORY_DIRS, f"顶层分类应包含国产: {CATEGORY_DIRS}")
    p_dom = parse_media_name("MD-0165-LTX.mp4", ltx_suffix=False)
    check(p_dom["domestic"] and resolve_category(p_dom) == ("国产", None)
          and p_dom["target_name"] == "MD-0165-LTX.mp4"
          and p_dom["mosaic"] == "-LTX" and p_dom["version_tier"] == 5,
          f"国产 + LTX 应归国产且保留 -LTX 属性: {p_dom}")
    check(folder_name_for(p_dom["number"], mosaic=p_dom["mosaic"], subtitle=p_dom["subtitle"])
          == "MD-0165-LTX", "国产不改变目录模板")
    p_dom_crack = parse_media_name("MD-0165-UC.mp4", ltx_suffix=False)
    check(resolve_category(p_dom_crack) == ("国产", None)
          and p_dom_crack["mosaic"] == "-破解" and p_dom_crack["subtitle"] is True
          and p_dom_crack["target_name"] == "MD-0165-破解-C.mp4",
          f"国产 + 破解/字幕应归国产并保留版本/字幕后缀: {p_dom_crack}")
    p_dom_91 = parse_media_name("91CM-182-无码.mp4", ltx_suffix=False)
    check(p_dom_91["domestic"] and resolve_category(p_dom_91) == ("国产", None)
          and p_dom_91["mosaic"] == "-无码",
          f"91CM 应识别国产并保留版本属性: {p_dom_91}")
    p_dom_mky = parse_media_name("MKY-ABC-123.mp4", ltx_suffix=False)
    check(resolve_category(p_dom_mky) == ("国产", None),
          f"MKY 番号应识别国产: {resolve_category(p_dom_mky)}")
    for non_dom_name in ("MDON-079-LTX.mp4", "MDS-807-LTX.mp4", "MDHR-003-LTX.mp4",
                         "MDVR-1234-LTX.mp4"):
        p_non = parse_media_name(non_dom_name, ltx_suffix=False)
        check(not p_non["domestic"] and resolve_category(p_non) == ("LTX", None),
              f"3位MD/MDVR 不应误判国产: {non_dom_name} -> {p_non.get('domestic_reasons')}")
    p_kw = parse_media_name("ABC-123-麻豆.mp4", ltx_suffix=False)
    check(p_kw["domestic"] and resolve_category(p_kw) == ("国产", None)
          and p_kw["number"] == "ABC-123", f"文件名麻豆关键词应识别国产: {p_kw}")
    p_dir = parse_media_name("ABC-123.mp4", ltx_suffix=False,
                             source_dirs=["合集", "国产"])
    check(p_dir["domestic"] and resolve_category(p_dir) == ("国产", None)
          and "source_dir:kw:国产" in p_dir["domestic_reasons"],
          f"source_root 以下目录链应识别国产: {p_dir.get('domestic_reasons')}")
    p_parent = parse_media_name("ABC-123.mp4", ltx_suffix=False, parent_name="国产合集")
    check(p_parent["domestic"] and resolve_category(p_parent) == ("国产", None),
          f"直接父目录关键词应识别国产: {p_parent.get('domestic_reasons')}")
    p_fc2_dom = parse_media_name("FC2-PPV-7654321.mp4", ltx_suffix=False,
                                 source_dirs=["国产"])
    check(resolve_category(p_fc2_dom) == ("FC2", None),
          "FC2 顶层优先级仍高于国产")
    ok_dom, reasons_dom = detect_domestic_hints(number="random", filename="普通文件.mp4")
    check(not ok_dom and not reasons_dom, "普通文件不应误判国产")
    dom_snap = {
        "files": [{
            "path": "/media/来源A/国产/MD-0165-LTX.mp4",
            "parent": "/media/来源A/国产",
            "name": "MD-0165-LTX.mp4", "size": 100,
            "rel_path": "来源A/国产/MD-0165-LTX.mp4",
        }],
        "source_dirs": [], "excluded_seen": [], "errors": [],
    }
    dom_cfg = Config(temp_root="/media",
                     folder_version_rules=[{"folder": "来源A", "version": "LTX"}], exclude_names=[])
    dom_row = classify_rows(dom_snap, 0, dom_cfg.to_public_dict())[0]
    check(dom_row["domestic"] and dom_row["category"] == "国产"
          and dom_row["folder_rel"] == "国产/MD-0165-LTX"
          and dom_row["target_name"] == "MD-0165-LTX.mp4"
          and any(x.startswith("source_dir:") for x in dom_row["domestic_reasons"]),
          f"国产应覆盖 LTX 来源分类且保留 -LTX: {dom_row}")

    # NFO 国产线索接口（当前默认关闭，仅纯函数测试）
    from ..nfo_hints import (
        NFO_HINT_ENABLED_BY_DEFAULT,
        NfoHintTooLarge,
        build_nfo_hint_provider,
        detect_domestic_from_nfo_text,
    )
    check(NFO_HINT_ENABLED_BY_DEFAULT is False, "NFO 国产线索默认应关闭")
    provider0 = build_nfo_hint_provider()
    check(provider0.enabled is False and provider0.get_hint("/x.mp4", "/x.nfo") is None,
          "默认 NFO provider 应不读取且返回 None")
    try:
        build_nfo_hint_provider(enabled=True)
        check(False, "NFO provider 启用应提示待开发")
    except NotImplementedError:
        check(True, "NFO provider 启用已提示待开发")
    nr = detect_domestic_from_nfo_text(
        "<movie><tag>国产,剧情</tag><tag>有码</tag><countrycode>CN</countrycode></movie>"
    )
    check(nr.domestic is True and nr.confidence == "high"
          and any(x.startswith("conflict:") for x in nr.reasons)
          and nr.country_code == "CN", f"NFO 国产 tag 应识别并记录冲突: {nr}")
    nr = detect_domestic_from_nfo_text("<movie><tag>有码</tag></movie>")
    check(nr.domestic is False and nr.confidence == "high", f"NFO 有码 tag 应判非国产: {nr}")
    nr = detect_domestic_from_nfo_text("<movie><countrycode>CN</countrycode></movie>")
    check(nr.domestic is True and nr.confidence == "medium", f"NFO countrycode=CN 应作次级线索: {nr}")
    nr = detect_domestic_from_nfo_text("<movie><title>普通标题</title></movie>")
    check(nr.domestic is None and nr.confidence == "none", f"无 NFO 线索应返回未知: {nr}")
    broken = b"<movie><tag>\xb9\xfa\xb2\xfa</tag>"  # gb18030 的“国产”，畸形 XML 走 regex 回退
    nr = detect_domestic_from_nfo_text(broken)
    check(nr.domestic is True and nr.parser == "regex_fallback", f"畸形/旧 NFO 应可回退识别: {nr}")
    try:
        detect_domestic_from_nfo_text(b"x" * 20, max_bytes=10)
        check(False, "NFO 超限应拒绝")
    except NfoHintTooLarge:
        check(True, "NFO 超限已拒绝")
