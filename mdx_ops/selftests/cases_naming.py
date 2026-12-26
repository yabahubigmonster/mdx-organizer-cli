"""离线自测：番号/版本命名规则回归。"""
from __future__ import annotations

from ..naming import (
    extract_number_and_target,
    folder_name_for,
    is_split_group,
    is_uncensored_number,
    parse_media_name,
    resolve_category,
    series_prefix,
)

_NAMING_CASES = [
    ("www.98T.la@ABP-146.mp4", "ABP-146", "ABP-146-LTX.mp4", "ABP-146.mp4", "catalog"),
    ("www.98T.laSNIS-824.mp4", "SNIS-824", "SNIS-824-LTX.mp4", "SNIS-824.mp4", "catalog"),
    ("FLAB-004_00.32.13.553-00.42.28.519.mp4", "FLAB-004", "FLAB-004_00.32.13.553-00.42.28.519-LTX.mp4", "FLAB-004_00.32.13.553-00.42.28.519.mp4", "flab_clip"),
    ("FC2-PPV-1234567.mp4", "FC2-1234567", "FC2-1234567-LTX.mp4", "FC2-1234567.mp4", "fc2"),
    ("xxx-av-12345.mp4", "XXX-AV-12345", "XXX-AV-12345-LTX.mp4", "XXX-AV-12345-无码.mp4", "xxx"),
    ("MKY-ABC-123.mp4", "MKY-ABC-123", "MKY-ABC-123-LTX.mp4", "MKY-ABC-123.mp4", "mky"),
    ("H4610-abc123.mp4", "H4610-ABC123", "H4610-ABC123-LTX.mp4", "H4610-ABC123.mp4", "h4610"),
    ("S2MBD-123.mp4", "S2MBD-123", "S2MBD-123-LTX.mp4", "S2MBD-123.mp4", "s2m"),
    ("MCB3D-12.mp4", "MCB3D-12", "MCB3D-12-LTX.mp4", "MCB3D-12.mp4", "mcb"),
    ("heyzo-1234.mp4", "HEYZO-1234", "HEYZO-1234-LTX.mp4", "HEYZO-1234-无码.mp4", "heyzo"),
    ("TH101-123-12345.mp4", "th101-123-12345", "th101-123-12345-LTX.mp4", "th101-123-12345.mp4", "th101"),
    ("T28-123.mp4", "T28-123", "T28-123-LTX.mp4", "T28-123.mp4", "t28"),
    ("sivr00512.mp4", "SIVR-512", "SIVR-512-LTX.mp4", "SIVR-512.mp4", "dmm_concat"),
    ("sivr00512-CD2.mp4", "SIVR-512", "SIVR-512-LTX-cd2.mp4", "SIVR-512-cd2.mp4", "dmm_concat_part"),
    ("259LUXU-1141.mp4", "259LUXU-1141", "259LUXU-1141-LTX.mp4", "259LUXU-1141.mp4", "amateur"),
    ("200GANA-3497-part1.mp4", "200GANA-3497", "200GANA-3497-LTX-cd1.mp4", "200GANA-3497-cd1.mp4", "amateur_part"),
    ("120115_318.mp4", "120115_318", "120115_318-LTX.mp4", "120115_318.mp4", "six_digit"),
    ("2017-01-21SNIS-824.mp4", "SNIS-824", "SNIS-824-LTX.mp4", "SNIS-824.mp4", "catalog"),
    ("IBW-518z.mp4", "IBW-518Z", "IBW-518Z-LTX.mp4", "IBW-518Z.mp4", "catalog"),
    # MDx 标准命名顺序：{mosaic} 在前、{subtitle} 在后；无码输出 -无码
    ("IPZZ-081C.mp4", "IPZZ-081", "IPZZ-081-LTX-C.mp4", "IPZZ-081-C.mp4", "catalog"),
    ("IPZZ-081C(破解版)-有水印.mp4", "IPZZ-081", "IPZZ-081-LTX-C.mp4", "IPZZ-081-破解-C.mp4", "catalog"),
    ("START-227v_restored_wm.mp4", "START-227", "START-227-LTX.mp4", "START-227.mp4", "catalog"),
    ("ABC-123-V.mp4", "ABC-123", "ABC-123-LTX.mp4", "ABC-123.mp4", "catalog"),
    ("ABC-123-R.mp4", "ABC-123", "ABC-123-LTX.mp4", "ABC-123.mp4", "catalog"),
    ("ABC-123-B.mp4", "ABC-123", "ABC-123-LTX.mp4", "ABC-123.mp4", "catalog"),
    ("ABC-123-S.mp4", "ABC-123", "ABC-123-LTX.mp4", "ABC-123.mp4", "catalog"),
    ("ABC-123-E.mp4", "ABC-123", "ABC-123-LTX.mp4", "ABC-123.mp4", "catalog"),
    ("ABC-123-Z.mp4", "ABC-123-Z", "ABC-123-Z-LTX.mp4", "ABC-123-Z.mp4", "catalog"),
    ("TEK-080-U.mp4", "TEK-080", "TEK-080-LTX.mp4", "TEK-080-破解.mp4", "catalog"),
    ("ANKK-015-C.mp4", "ANKK-015", "ANKK-015-LTX-C.mp4", "ANKK-015-C.mp4", "catalog"),
    ("ABC-123-UC.mp4", "ABC-123", "ABC-123-LTX-C.mp4", "ABC-123-破解-C.mp4", "catalog"),
    ("ABC-123CU.mp4", "ABC-123", "ABC-123-LTX-C.mp4", "ABC-123-破解-C.mp4", "catalog"),
    ("ABC-123-CH.mp4", "ABC-123", "ABC-123-LTX-C.mp4", "ABC-123-C.mp4", "catalog"),
    ("ABC-123-C-CD2.mp4", "ABC-123", "ABC-123-LTX-C-cd2.mp4", "ABC-123-C-cd2.mp4", "catalog_part"),
    ("ABC-123-C-2.mp4", "ABC-123", "ABC-123-LTX-C-cd2.mp4", "ABC-123-C-cd2.mp4", "catalog_part"),
    ("ABC-123-UC-cd1.mp4", "ABC-123", "ABC-123-LTX-C-cd1.mp4", "ABC-123-破解-C-cd1.mp4", "catalog_part"),
    ("ABC-123-U-LTX.mp4", "ABC-123", "ABC-123-LTX.mp4", "ABC-123-LTX.mp4", "catalog"),
    ("ABC-123_LTX-C.mp4", "ABC-123", "ABC-123-LTX-C.mp4", "ABC-123-LTX-C.mp4", "catalog"),
    ("ABC-123 - [有码][1080P]-U-LTX.mp4", "ABC-123", "ABC-123-LTX.mp4", "ABC-123-LTX.mp4", "catalog"),
    ("FC2-PPV-1234567 中文标题-C.mp4", "FC2-1234567", "FC2-1234567-LTX-C.mp4", "FC2-1234567-C.mp4", "fc2"),
    ("ABC-123-C_LTX.mp4", "ABC-123", "ABC-123-LTX-C.mp4", "ABC-123-LTX-C.mp4", "catalog"),
    ("259LUXU-1141-U.mp4", "259LUXU-1141", "259LUXU-1141-LTX.mp4", "259LUXU-1141-破解.mp4", "amateur"),
    ("FC2-PPV-1234567-C.mp4", "FC2-1234567", "FC2-1234567-LTX-C.mp4", "FC2-1234567-C.mp4", "fc2"),
    ("390JAC-040.mp4", "390JAC-040", "390JAC-040-LTX.mp4", "390JAC-040.mp4", "amateur"),
    ("JAC-040.mp4", "390JAC-040", "390JAC-040-LTX.mp4", "390JAC-040.mp4", "catalog"),
    ("SHN-123.mp4", "116SHN-123", "116SHN-123-LTX.mp4", "116SHN-123.mp4", "catalog"),
    ("abp146.mp4", "ABP-146", "ABP-146-LTX.mp4", "ABP-146.mp4", "concat"),
    ("jufd610hhb2.mp4", "JUFD-610", "JUFD-610-LTX-cd2.mp4", "JUFD-610-cd2.mp4", "concat_part"),
    ("不明文件_无番号.mp4", None, None, None, "no_number"),
    ("SOE-695_restored_wm.mp4 LTX", "SOE-695", "SOE-695-LTX.mp4", "SOE-695.mp4", "catalog"),
    ("SNOS-471_restored.mp4 LTX", "SNOS-471", "SNOS-471-LTX.mp4", "SNOS-471.mp4", "catalog"),
    ("ABP-146.txt", None, None, None, "unsupported_ext"),
    ("91CM-182【AI画质增强】.mp4", "91CM-182", "91CM-182-LTX.mp4", "91CM-182.mp4", "amateur"),
    ("104DANDY-958[4K].mkv", "104DANDY-958", "104DANDY-958-LTX.mkv", "104DANDY-958.mkv", "amateur"),
    ("FC2PPV- 4828968.mp4", "FC2-4828968", "FC2-4828968-LTX.mp4", "FC2-4828968.mp4", "fc2"),
    ("heyzo_hd_1751_full.mp4", "HEYZO-1751", "HEYZO-1751-LTX.mp4", "HEYZO-1751-无码.mp4", "heyzo"),
    ("S2M-050.mpg", "S2M-050", "S2M-050-LTX.mpg", "S2M-050-无码.mpg", "s2m"),
    ("MDSR-0005-3《少妇白洁》.mp4", "MDSR-0005", "MDSR-0005-LTX-cd3.mp4", "MDSR-0005-cd3.mp4", "catalog_part"),
    ("【AI增强】MD-0165-2-EP2少年阿宾.mp4", "MD-0165", "MD-0165-LTX-cd2.mp4", "MD-0165-cd2.mp4", "catalog_part"),
    ("FC2PPV4856696-2.mp4", "FC2-4856696", "FC2-4856696-LTX-cd2.mp4", "FC2-4856696-cd2.mp4", "fc2_part"),
    ("FC2-PPV-4512992_1.mp4", "FC2-4512992", "FC2-4512992-LTX-cd1.mp4", "FC2-4512992-cd1.mp4", "fc2_part"),
    ("gc2048.com-ks-029-01.mp4", "KS-029", "KS-029-LTX-cd1.mp4", "KS-029-cd1.mp4", "catalog_part"),
    ("【AI增强】MD-0100EP2-2六人行.mp4", "MD-0100", "MD-0100-LTX-cd2.mp4", "MD-0100-cd2.mp4", "catalog_part"),
    ("www.98T.la@259LUXU-1475_5restored.mp4", "259LUXU-1475", "259LUXU-1475-LTX.mp4", "259LUXU-1475.mp4", "amateur"),
    # 属性与 mosaic 优先级（无码按用户拍板输出 -无码；流出仍 -流出）
    ("ABC-123-流出.mp4", "ABC-123", "ABC-123-LTX.mp4", "ABC-123-流出.mp4", "catalog"),
    ("ABC-123-无码.mp4", "ABC-123", "ABC-123-LTX.mp4", "ABC-123-无码.mp4", "catalog"),
    ("ABC-123-无码流出.mp4", "ABC-123", "ABC-123-LTX.mp4", "ABC-123-流出.mp4", "catalog"),
    ("ABC-123-中字.mp4", "ABC-123", "ABC-123-LTX-C.mp4", "ABC-123-C.mp4", "catalog"),
    ("ABC-123-A.mp4", "ABC-123", "ABC-123-LTX.mp4", "ABC-123.mp4", "catalog"),
    ("ABC-123-C-破解.mp4", "ABC-123", "ABC-123-LTX-C.mp4", "ABC-123-破解-C.mp4", "catalog"),
    ("HEYZO-1199-C-无码.mp4", "HEYZO-1199", "HEYZO-1199-LTX-C.mp4", "HEYZO-1199-无码-C.mp4", "heyzo"),
    ("HEYZO-1199-C.mp4", "HEYZO-1199", "HEYZO-1199-LTX-C.mp4", "HEYZO-1199-无码-C.mp4", "heyzo"),
]


def _run_naming_cases_test(check):
    for src, exp_num, exp_ltx, exp_no_ltx, exp_kind in _NAMING_CASES:
        got_ltx = extract_number_and_target(src, ltx_suffix=True)
        check(got_ltx == (exp_num, exp_ltx, exp_kind),
              f"naming(ltx) {src}: got={got_ltx!r} expected={(exp_num, exp_ltx, exp_kind)!r}")
        if exp_num:
            got_no = extract_number_and_target(src, ltx_suffix=False)
            check(got_no == (exp_num, exp_no_ltx, exp_kind),
                  f"naming(no_ltx) {src}: got={got_no!r} expected={(exp_num, exp_no_ltx, exp_kind)!r}")

    # 属性语义回归
    r = parse_media_name("ABC-123-UC.mp4", ltx_suffix=False)
    check(r["number"] == "ABC-123" and r["mosaic"] == "-破解" and r["subtitle"] is True
          and r["attributes"]["cracked"] and r["attributes"]["subtitle"],
          f"UC 应拆成 破解+字幕: {r}")
    r = parse_media_name("ABC-123-U.mp4", ltx_suffix=False)
    check(r["number"] == "ABC-123" and r["mosaic"] == "-破解" and r["subtitle"] is False,
          f"U 应拆成破解属性: {r}")
    r = parse_media_name("ABC-123-CH.mp4", ltx_suffix=False)
    check(r["number"] == "ABC-123" and r["mosaic"] == "" and r["subtitle"] is True,
          f"CH 应等价于字幕 C: {r}")
    r = parse_media_name("IBW-518z.mp4", ltx_suffix=False)
    check(r["number"] == "IBW-518Z" and r["mosaic"] == "" and not any(r["attributes"].values()),
          f"Z 应保留在番号本体: {r}")
    r = parse_media_name("ABC-123-V.mp4", ltx_suffix=False)
    check(r["number"] == "ABC-123" and not any(r["attributes"].values()),
          f"V 应作为噪声忽略: {r}")
    r = parse_media_name("ABC-123-流出.mp4", ltx_suffix=False)
    check(r["number"] == "ABC-123" and r["mosaic"] == "-流出" and r["attributes"]["leaked"],
          f"流出属性异常: {r}")
    r = parse_media_name("ABC-123-无码.mp4", ltx_suffix=False)
    check(r["number"] == "ABC-123" and r["mosaic"] == "-无码"
          and r["target_name"] == "ABC-123-无码.mp4" and r["attributes"]["uncensored"],
          f"无码属性应输出 -无码 后缀: {r}")
    r = parse_media_name("HEYZO-1199-C.mp4", ltx_suffix=False)
    check(r["number"] == "HEYZO-1199" and r["attributes"]["uncensored"]
          and r["target_name"] == "HEYZO-1199-无码-C.mp4",
          f"第三方无码番号前缀表应识别 HEYZO（mosaic 在 -C 前）: {r}")
    r = parse_media_name("S2M-050.mp4", ltx_suffix=False)
    check(r["attributes"]["uncensored"] and r["target_name"] == "S2M-050-无码.mp4",
          f"第三方无码番号前缀表应识别 S2M: {r}")
    r = parse_media_name("xxx-av-12345.mp4", ltx_suffix=False)
    check(r["attributes"]["uncensored"] and r["target_name"] == "XXX-AV-12345-无码.mp4",
          f"第三方无码番号前缀表应识别 xxx-av: {r}")
    check(is_uncensored_number("n1234"), "第三方无码番号正则应识别 n\\d{4}")
    check(is_uncensored_number("x-art.12.01.23"), "第三方无码番号正则应识别日期式番号")
    r = parse_media_name("ABC-123.mp4", ltx_suffix=False)
    check(not r["attributes"]["uncensored"], f"普通番号不应误判无码: {r}")
    r = parse_media_name("ABC-123-LTX.mp4", ltx_suffix=False)
    check(r["number"] == "ABC-123" and r["mosaic"] == "-LTX" and r["attributes"]["ltx"],
          f"文件名自带 LTX 应保留: {r}")
    r = parse_media_name("ABC-123-UC.mp4", ltx_suffix=True)
    check(r["number"] == "ABC-123" and r["target_name"] == "ABC-123-LTX-C.mp4"
          and r["mosaic"] == "-LTX" and r["subtitle"] is True,
          f"MDx 标准命名顺序应为 mosaic 在前、字幕在后: {r}")
    check(folder_name_for("ABC-123", mosaic="-破解", subtitle=True, extra=None) == "ABC-123-破解-C",
          "目录字段命名应按 <番号>[mosaic][-C]")
    check(folder_name_for("ABC-123", mosaic="-LTX", subtitle=True, resolution="4K", part=2) == "ABC-123-LTX-C",
          "目录名不应包含分辨率和分集号")
    check(folder_name_for("ABC-123", mosaic="", subtitle=False) == "ABC-123",
          "无属性有码目录应保持裸番号")
    check(folder_name_for("ABC-123", mosaic="-无码", subtitle=False) == "ABC-123-无码",
          "无码目录应带 -无码")
    from .. import naming as naming_mod
    check(not hasattr(naming_mod, "pikpak_fallback_ltx"), "不应保留 PikPak 品牌兜底特殊规则")

    # 系列前缀
    check(series_prefix("ABC-123") == "ABC" and series_prefix("HUY-123") == "HUY"
          and series_prefix("FC2-125564") == "FC2" and series_prefix("259LUXU-1141") == "259LUXU"
          and series_prefix("120115_318") == "120115",
          "series_prefix 规则异常")

    # 分组判定
    check(is_split_group([{"kind": "catalog_part", "target_name": "DD-004-LTX-cd1.mp4"}]), "分集应判为 split")
    check(is_split_group([{"kind": "catalog_part", "target_name": "DD-004_CD1_LTX.mp4"}]), "旧 _CDN 应兼容 split")
    check(not is_split_group([{"kind": "catalog", "target_name": "ABP-417-LTX.mp4"}]), "普通同番号不应判为 split")
    check(not is_split_group([{"kind": "catalog", "target_name": "ABP-417.mp4"}]), "普通非 LTX 不应判为 split")

    # P6: 文件名/父目录/番号表/文件夹规则都没有版本线索 → version_label=unknown（不再默认有码）；
    # 档位仍为最低档 1、mosaic 为空、分类归 其他/<番号族>；显式 有码 标注/规则仍为 youma。
    r_unknown = parse_media_name("KS-029-cd1.mp4")
    check(r_unknown["number"] == "KS-029" and r_unknown["version_label"] == "unknown"
          and r_unknown["version_source"] == "default" and r_unknown["version_tier"] == 1
          and r_unknown["mosaic"] == "" and r_unknown["target_name"] == "KS-029-cd1.mp4"
          and resolve_category(r_unknown)[0] == "其他"
          and parse_media_name("坏名字.mp4")["version_label"] == "unknown",
          f"无版本线索应标记 unknown 并归入其他: {r_unknown}")
    r_youma = parse_media_name("ABC-123.mp4", forced_version="有码")
    check(r_youma["version_label"] == "youma" and r_youma["version_source"] == "folder_rule"
          and resolve_category(r_youma)[0] == "其他",
          f"显式有码规则应保持 youma: {r_youma}")
