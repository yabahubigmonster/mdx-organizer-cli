"""离线自测：config 边界、配置加密备份、profile/环境变量覆盖与执行配置投影。"""
from __future__ import annotations

import contextlib
import json
import os
import tempfile
from pathlib import Path

from ..config import (
    CATEGORY_DIRS,
    CONFIG_SCHEMA_VERSION,
    EXECUTION_CONFIG_KEYS,
    Config,
    ConfigError,
    config_document_version,
    execution_config_mismatches,
    execution_config_projection,
    folder_rule_match_keys,
    norm_path,
    normalize_ffprobe_path,
    normalize_folder_pattern,
    normalize_folder_version,
    parse_folder_version_rules,
    prepare_config_document,
    read_config_document,
    resolve_config_path,
    save_config_document,
)
from .cli_support import IsolatedHome

TOKEN = "CFG_SECRET_TOKEN_314"


def _err(fn):
    try:
        fn()
    except ConfigError as exc:
        return exc
    return None


@contextlib.contextmanager
def _with_env(values: dict):
    saved = {k: os.environ.get(k) for k in values}
    os.environ.update({k: str(v) for k, v in values.items()})
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _run_config_edge_test(check):
    # ---------------- norm_path / pattern / version 解析 ----------------
    check(norm_path("") == "/" and norm_path("a/b/") == "/a/b"
          and norm_path("/a/b") == "/a/b" and norm_path("/a..b") == "/a..b",
          "norm_path 规范化结果异常")
    exc = _err(lambda: norm_path("/a/../b"))
    check(exc is not None and ".." in str(exc), f"norm_path 应拒绝 ..: {exc!r}")

    check(normalize_folder_pattern("") == "" and normalize_folder_pattern(" /a/b/ ") == "/a/b"
          and normalize_folder_pattern("\\A\\B\\") == "/A/B"
          and normalize_folder_pattern("*") == "*" and normalize_folder_pattern(".") == ".",
          "normalize_folder_pattern 结果异常")

    for raw, expected in [("ltx", "LTX"), ("CRACKED", "破解"), ("u", "破解"),
                          ("leak", "流出"), ("uncensored", "无码"), ("youma", "有码"),
                          ("none", "有码"), ("无码", "无码")]:
        check(normalize_folder_version(raw) == expected, f"版本别名 {raw!r} 应归一为 {expected}")
    exc = _err(lambda: normalize_folder_version("不存在的版本"))
    check(exc is not None and "无效的文件夹版本规则" in str(exc), f"非法版本应报错: {exc!r}")

    check(parse_folder_version_rules(None) == [] and parse_folder_version_rules("") == []
          and parse_folder_version_rules("   ") == [], "空规则应返回空列表")
    parsed = parse_folder_version_rules('[{"folder":" A/B ","version":"ltx"}]')
    check(parsed == [{"folder": "A/B", "version": "LTX"}], f"JSON 规则解析异常: {parsed}")
    parsed_dict = parse_folder_version_rules({"A/B": "cracked", " /X/ ": "流出"})
    check(parsed_dict == [{"folder": "A/B", "version": "破解"}, {"folder": "/X", "version": "流出"}],
          f"dict 规则解析异常: {parsed_dict}")
    parsed_path = parse_folder_version_rules([{"path": "A", "version": "ltx"},
                                             {"folder": "A", "version": "LTX"}])
    check(parsed_path == [{"folder": "A", "version": "LTX"}], f"path 键/去重解析异常: {parsed_path}")
    exc = _err(lambda: parse_folder_version_rules("{bad json"))
    check(exc is not None and "不是有效 JSON" in str(exc), f"非法 JSON 规则应报错: {exc!r}")
    exc = _err(lambda: parse_folder_version_rules(123))
    check(exc is not None and "必须是规则列表" in str(exc), f"非法类型规则应报错: {exc!r}")
    exc = _err(lambda: parse_folder_version_rules([1]))
    check(exc is not None and "必须是对象" in str(exc), f"规则项非对象应报错: {exc!r}")
    exc = _err(lambda: parse_folder_version_rules([{"version": "LTX"}]))
    check(exc is not None and "缺少 folder" in str(exc), f"规则缺少 folder 应报错: {exc!r}")
    exc = _err(lambda: parse_folder_version_rules([{"folder": "A", "version": "LTX"},
                                                   {"folder": "a", "version": "破解"}]))
    check(exc is not None and "冲突" in str(exc), f"同文件夹冲突规则应报错: {exc!r}")

    # folder_rule_match_keys 绝对/相对/旧 temp_root 归一
    check(folder_rule_match_keys("", "/盘/源", "") == {""}
          and folder_rule_match_keys("*", "/盘/源", "") == {"*"}
          and folder_rule_match_keys(".", "/盘/源", "") == {"."},
          "folder_rule_match_keys 空/通配符键异常")
    check(folder_rule_match_keys("合集A", "/盘/源", "") == {"rel:合集a"},
          f"相对规则键异常: {folder_rule_match_keys('合集A', '/盘/源', '')}")
    check(folder_rule_match_keys("/盘/源/合集A", "/盘/源", "") == {
        "abs:/盘/源/合集a", "rel:合集a"}, "绝对规则键异常")
    check(folder_rule_match_keys("/盘/源", "/盘/源", "") == {"abs:/盘/源", "rel:*"},
          "根目录绝对规则键异常")
    check(folder_rule_match_keys("/a/../b", "/盘/源", "") == {"abs:/a/../b"},
          "非法 .. 绝对规则键应只返回 abs")
    check(folder_rule_match_keys("源/子/专项", "/盘/源/子", "/盘") == {
        "rel:源/子/专项", "rel:专项"}, "旧 temp_root 前缀相对键异常")
    check(folder_rule_match_keys("源/子", "/盘/源/子", "/盘") == {"rel:源/子", "rel:*"},
          "旧 temp_root 前缀完全匹配应含 rel:*")
    check(folder_rule_match_keys("源", "/盘/源/子", "/盘") == {"rel:源"},
          "旧 temp_root 前缀不匹配时不应扩展")

    # ---------------- Config 根目录/字段校验与归一 ----------------
    err_cases = [
        (lambda: Config(temp_root="/"), "temp_root 不允许为根目录"),
        (lambda: Config(history_db="off", spec_cache="off"), "必须显式指定待整理目录"),
        (lambda: Config(source_root="/盘/源", history_db="off", spec_cache="off"), "必须显式指定已整理目录"),
        (lambda: Config(source_root="/", dest_root="/盘/目标"), "不允许为根目录"),
        (lambda: Config(source_root="/盘/源", dest_root="/盘/源"), "不能相同"),
        (lambda: Config(source_root="/盘/源", dest_root="/盘/源/子"), "不能互相嵌套"),
        (lambda: Config(source_root="/盘/源", dest_root="/盘/目标", failed_root="识别失败"), "必须是云盘内绝对路径"),
        (lambda: Config(source_root="/盘/源", dest_root="/盘/目标", failed_root="/"), "failed_root 不允许为根目录"),
        (lambda: Config(source_root="/盘/源", dest_root="/盘/目标", failed_root="/盘/源/失败"), "不能互相嵌套"),
        (lambda: Config(temp_root="/盘/临时", failed_root="识别失败"), "不能与 source_root/dest_root 相同或互相嵌套"),
        (lambda: Config(source_root="/盘/源", dest_root="/盘/目标", ltx_dir_name="a/b"), "ltx_dir_name 非法"),
        (lambda: Config(source_root="/盘/源", dest_root="/盘/目标", ltx_dir_name="/"), "ltx_dir_name 非法"),
        (lambda: Config(source_root="/盘/源", dest_root="/盘/目标",
                        folder_version_rules=[{"folder": "A", "version": "破解"},
                                              {"folder": "a", "version": "LTX"}]),
         "文件夹规则冲突"),
        (lambda: Config(source_root="/盘/源", dest_root="/盘/目标",
                        folder_version_rules=[{"folder": "/盘/源/合集", "version": "破解"},
                                              {"folder": "合集", "version": "LTX"}]),
         "同一文件夹存在冲突"),
    ]
    for fn, needle in err_cases:
        exc = _err(fn)
        check(exc is not None and needle in str(exc), f"Config 校验应报 {needle!r}: {exc!r}")

    cfg = Config(
        base_url="http://127.0.0.1:5244/", token=TOKEN,
        source_root="/盘/源/", dest_root="/盘/目标/", temp_root="/盘/临时/",
        failed_root="识别失败", ltx_dir_name="/LTX/",
        exclude_names=[" @eaDir ", "", " 私密 "], threshold_bytes="123",
        request_interval="0.01", workers="99", max_retries="0", dir_settle_seconds="999",
        history_db="off", spec_cache="none", probe_specs="yes",
        ffprobe_path="tools\\ffprobe\\ffprobe.exe", probe_timeout_seconds="1",
        report_retention="-5",
        folder_version_rules=[
            {"folder": " 合集A/ ", "version": "ltx"},
            {"folder": "合集A", "version": "LTX"},
            {"folder": "合集A/专项", "version": "ltx"},
        ],
    )
    check(cfg.base_url == "http://127.0.0.1:5244" and cfg.source_root == "/盘/源"
          and cfg.dest_root == "/盘/目标" and cfg.temp_root == "/盘/临时"
          and cfg.failed_root == "/盘/临时/识别失败" and cfg.ltx_dir_name == "LTX"
          and cfg.ltx_root == "/盘/目标/LTX" and cfg.category_root("破解") == "/盘/目标/破解",
          f"Config 路径字段归一异常: {cfg}")
    check(cfg.exclude_names == ["@eaDir", "私密"] and cfg.threshold_bytes == 123
          and cfg.request_interval == 0.1 and cfg.workers == 4 and cfg.max_retries == 1
          and cfg.dir_settle_seconds == 60.0 and cfg.history_db == "" and cfg.spec_cache == ""
          and cfg.probe_specs is True and cfg.ffprobe_path == "auto"
          and cfg.probe_timeout_seconds == 3.0 and cfg.report_retention == 0
          and cfg.folder_version_rules == [
              {"folder": "合集A", "version": "LTX"}, {"folder": "合集A/专项", "version": "LTX"}],
          f"Config 数值/列表归一异常: {cfg}")
    check(cfg.effective_folder_version_rules() == [
        {"folder": "合集A", "version": "LTX"}, {"folder": "合集A/专项", "version": "LTX"}],
        f"effective_folder_version_rules 归一异常: {cfg.effective_folder_version_rules()}")
    eff_copy = cfg.effective_folder_version_rules()
    eff_copy.append({"folder": "外部修改", "version": "有码"})
    check(cfg.effective_folder_version_rules() == [
        {"folder": "合集A", "version": "LTX"}, {"folder": "合集A/专项", "version": "LTX"}],
        "effective_folder_version_rules 应返回副本，外部修改不应影响配置")
    check(cfg.allowed_roots() == ["/盘/源", "/盘/目标", "/盘/临时/识别失败"],
          f"allowed_roots 异常: {cfg.allowed_roots()}")
    excluded = cfg.excluded_paths()
    check(excluded == {
        "/盘/源/@eaDir", "/盘/源/私密", "/盘/目标/@eaDir", "/盘/目标/私密",
        "/盘/临时/识别失败/@eaDir", "/盘/临时/识别失败/私密",
        "/盘/临时/@eaDir", "/盘/临时/私密",
    }, f"excluded_paths 异常: {excluded}")
    check(cfg.assert_under_temp("/盘/源/子/a.mp4") == "/盘/源/子/a.mp4"
          and cfg.assert_under_temp("/盘/目标/x") == "/盘/目标/x"
          and cfg.assert_under_temp("/盘/临时/识别失败/y") == "/盘/临时/识别失败/y",
          "assert_under_temp 允许路径异常")
    exc = _err(lambda: cfg.assert_under_temp("/盘/其他/x"))
    check(exc is not None and "拒绝访问配置目录" in str(exc), f"越界路径应拒绝: {exc!r}")
    for p in ("/盘/源/@eaDir/a.jpg", "/盘/目标/私密", "/盘/临时/识别失败/私密/a.mp4"):
        exc = _err(lambda p=p: cfg.assert_under_temp(p))
        check(exc is not None and "排除目录" in str(exc), f"排除路径 {p} 应拒绝: {exc!r}")
    check(cfg.is_excluded("/盘/源/@eaDir/x") and not cfg.is_excluded("/盘/源/正常")
          and cfg.is_excluded("/盘/目标/私密/sub"), "is_excluded 判断异常")
    pub = cfg.to_public_dict()
    check(pub["naming_model"] == "mdx-standard-v1" and pub["category_dirs"] == list(CATEGORY_DIRS)
          and pub["ltx_root"] == "/盘/目标/LTX" and pub["threshold_gib"] == 0.0
          and pub["profile"] == "" and pub["folder_version_rules"] == cfg.effective_folder_version_rules()
          and "ltx_source_folders" not in pub
          and "token" not in pub and TOKEN not in json.dumps(pub, ensure_ascii=False),
          f"to_public_dict 内容异常: {pub}")
    check(cfg.default_runs_dir == Path(__file__).resolve().parent.parent.parent / "runs",
          f"默认 runs 目录异常: {cfg.default_runs_dir}")

    leg = Config(temp_root="/盘/根", exclude_names=["@eaDir"], history_db="off", spec_cache="off")
    check(leg.source_root == "/盘/根" and leg.dest_root == "/盘/根" and leg.failed_root == ""
          and leg.allowed_roots() == ["/盘/根", "/盘/根"]
          and leg.excluded_paths() == {"/盘/根/@eaDir"} and leg.ltx_root == "/盘/根/LTX",
          f"旧 temp_root 兼容配置异常: {leg}")

    check(normalize_ffprobe_path("auto") == "auto" and normalize_ffprobe_path("bundled") == "auto"
          and normalize_ffprobe_path("tools\\ffprobe\\ffprobe.exe") == "auto"
          and normalize_ffprobe_path("/usr/bin/ffprobe") == "/usr/bin/ffprobe"
          and normalize_ffprobe_path("") == "", "normalize_ffprobe_path 异常")

    # ---------------- 配置文档版本/加密准备/读取 ----------------
    check(config_document_version({}) == 1 and config_document_version({"config_version": ""}) == 1
          and config_document_version({"config_version": 1}) == 1
          and config_document_version({"config_version": "2"}) == 2, "配置版本解析异常")
    for bad in (0, -1, 3, "abc", "x"):
        exc = _err(lambda bad=bad: config_document_version({"config_version": bad}))
        check(exc is not None and ("不支持" in str(exc) or "非法" in str(exc)),
              f"非法配置版本 {bad!r} 应报错: {exc!r}")

    exc = _err(lambda: prepare_config_document(["not", "dict"]))
    check(exc is not None and "顶层必须是对象" in str(exc), f"非对象配置应报错: {exc!r}")
    exc = _err(lambda: prepare_config_document({"x": object()}))
    check(exc is not None and "无法序列化" in str(exc), f"不可序列化配置应报错: {exc!r}")
    prepared = prepare_config_document({
        "token": TOKEN, "source_root": "/盘/源", "dest_root": "/盘/目标",
        "profiles": {
            "bt": {"token": "PROFILE_TOKEN_999", "privacy": True},
            "enc": {"token_enc": "EXISTING_ENC", "token": "PLAIN_SHOULD_DROP"},
        },
    })
    check(prepared["config_version"] == CONFIG_SCHEMA_VERSION and "token" not in prepared
          and prepared.get("token_enc") and TOKEN not in json.dumps(prepared, ensure_ascii=False)
          and "token" not in prepared["profiles"]["bt"]
          and prepared["profiles"]["bt"].get("token_enc")
          and "PROFILE_TOKEN_999" not in json.dumps(prepared, ensure_ascii=False)
          and prepared["profiles"]["enc"] == {"token_enc": "EXISTING_ENC"},
          f"prepare_config_document 加密/清理异常: {prepared}")

    with tempfile.TemporaryDirectory() as td, IsolatedHome(Path(td) / "home"):
        base = Path(td).resolve()
        exc = _err(lambda: read_config_document(base / "missing.json"))
        check(exc is not None and "配置文件不存在" in str(exc), f"读取缺失配置应报错: {exc!r}")
        bad_json = base / "bad.json"
        bad_json.write_text("{oops", encoding="utf-8")
        exc = _err(lambda: read_config_document(bad_json))
        check(exc is not None and "读取配置失败" in str(exc), f"读取损坏配置应报错: {exc!r}")
        list_json = base / "list.json"
        list_json.write_text("[1,2]", encoding="utf-8")
        exc = _err(lambda: read_config_document(list_json))
        check(exc is not None and "顶层必须是对象" in str(exc), f"顶层非对象应报错: {exc!r}")
        bom_json = base / "bom.json"
        bom_json.write_text(json.dumps({"a": 1}), encoding="utf-8-sig")
        check(read_config_document(bom_json) == {"a": 1}, "应兼容 UTF-8 BOM 配置文件")

        # ---------------- save_config_document 加密/备份/失败不改原文件 ----------------
        cfg_path = base / "cfg.json"
        data1 = {"base_url": "http://127.0.0.1:5244", "token": TOKEN,
                 "source_root": "/盘/源", "dest_root": "/盘/目标2",
                 "history_db": "off", "spec_cache": "off"}
        b1 = save_config_document(cfg_path, data1)
        text1 = cfg_path.read_text(encoding="utf-8")
        check(b1 == "" and TOKEN not in text1 and json.loads(text1)["config_version"] == 2
              and Config.load(str(cfg_path), use_env=False).token == TOKEN
              and not list(base.glob("*.tmp")) and not list(base.glob("*.validate.tmp")),
              "首次保存配置应加密令牌且无临时文件残留")
        data2 = dict(data1, dest_root="/盘/目标3", token="NEW_TOKEN_777")
        b2 = save_config_document(cfg_path, data2)
        check(bool(b2) and Path(b2).exists()
              and "token_enc" in Path(b2).read_text(encoding="utf-8")
              and TOKEN not in Path(b2).read_text(encoding="utf-8"),
              "再次保存应生成加密备份且不含明文令牌")
        check(Config.load(str(cfg_path), use_env=False).token == "NEW_TOKEN_777"
              and Config.load(b2, use_env=False).token == TOKEN,
              "备份应保留旧令牌（加密）且主配置写入新令牌")
        save_config_document(cfg_path, dict(data2, token="THIRD_TOKEN_555"))
        b3_paths = sorted(base.glob("cfg.json.bak_*"))
        check(len(b3_paths) == 2 and len(set(b3_paths)) == 2, "同秒多次备份应生成唯一备份名")

        raw_path = base / "raw.json"
        raw_path.write_text(json.dumps({
            "base_url": "http://127.0.0.1:5244", "token": "PLAINSECRET_999",
            "source_root": "/盘/源", "dest_root": "/盘/目标"}, ensure_ascii=False), encoding="utf-8")
        b_raw = save_config_document(raw_path, data1)
        check(b_raw and "PLAINSECRET_999" not in Path(b_raw).read_text(encoding="utf-8")
              and Config.load(b_raw, use_env=False).token == "PLAINSECRET_999",
              "旧明文配置备份应先加密再落盘")

        corrupt_path = base / "corrupt.json"
        corrupt_path.write_text('{"token": "PLAINSECRET_999", broken', encoding="utf-8")
        b_cor = save_config_document(corrupt_path, data1)
        bcor_text = Path(b_cor).read_text(encoding="utf-8")
        check(b_cor and "PLAINSECRET_999" not in bcor_text and '"token": "***"' in bcor_text,
              f"损坏旧配置备份应兜底清洗明文令牌: {bcor_text!r}")

        before_text = cfg_path.read_text(encoding="utf-8")
        before_baks = set(base.glob("cfg.json.bak_*"))
        exc = _err(lambda: save_config_document(cfg_path, dict(data1, dest_root="")))
        check(exc is not None and cfg_path.read_text(encoding="utf-8") == before_text
              and set(base.glob("cfg.json.bak_*")) == before_baks
              and not list(base.glob("*.validate.tmp")) and not list(base.glob("*.tmp")),
              "校验失败时不得改动原配置或留临时文件")

        # ---------------- Config.load：profile / 环境变量 / 默认值 ----------------
        prof_path = base / "prof.json"
        save_config_document(prof_path, {
            "base_url": "http://127.0.0.1:5244", "token": TOKEN,
            "source_root": "/盘/源", "dest_root": "/盘/目标",
            "history_db": "off", "spec_cache": "off", "probe_specs": False,
            "profiles": {
                "bt": {"base_url": "http://127.0.0.1:6000/", "source_root": "/盘/源B",
                       "dest_root": "/盘/目标B", "privacy": True},
                "tok": {"token": "PROFILE_TOKEN_456"},
                "bad": "not-a-dict",
            },
        })
        c_default = Config.load(str(prof_path), use_env=False)
        check(c_default.profile == "" and c_default.token == TOKEN
              and c_default.source_root == "/盘/源" and c_default.probe_specs is False
              and c_default.report_retention == 0 and c_default.history_db == ""
              and c_default.spec_cache == "", f"Config.load 基础加载异常: {c_default}")
        c_bt = Config.load(str(prof_path), profile="bt", use_env=False)
        check(c_bt.profile == "bt" and c_bt.base_url == "http://127.0.0.1:6000"
              and c_bt.source_root == "/盘/源B" and c_bt.dest_root == "/盘/目标B"
              and c_bt.privacy is True and c_bt.token == TOKEN,
              f"profile 合并/令牌继承异常: {c_bt}")
        c_tok = Config.load(str(prof_path), profile="tok", use_env=False)
        check(c_tok.token == "PROFILE_TOKEN_456" and c_tok.source_root == "/盘/源",
              f"profile 令牌覆盖异常: {c_tok}")
        exc = _err(lambda: Config.load(str(prof_path), profile="nope", use_env=False))
        check(exc is not None and "不存在 profile" in str(exc), f"缺失 profile 应报错: {exc!r}")
        exc = _err(lambda: Config.load(str(prof_path), profile="bad", use_env=False))
        check(exc is not None and "profile 必须是对象" in str(exc), f"非对象 profile 应报错: {exc!r}")
        with _with_env({"MDX_PROFILE": "bt"}):
            c_env_prof = Config.load(str(prof_path), use_env=True)
        check(c_env_prof.profile == "bt" and c_env_prof.source_root == "/盘/源B",
              "MDX_PROFILE 环境变量应选中 profile")

        env_path = base / "env.json"
        save_config_document(env_path, {
            "base_url": "http://127.0.0.1:5244", "token": TOKEN,
            "source_root": "/盘/源", "dest_root": "/盘/目标",
            "failed_root": "", "exclude_names": ["@eaDir"],
            "folder_version_rules": [], "history_db": "off", "spec_cache": "off",
        })
        env_vals = {
            "OPENLIST_URL": "http://127.0.0.1:7777/", "OPENLIST_TOKEN": "ENVTOKEN_987",
            "MDX_SOURCE_ROOT": "/盘/源2", "MDX_DEST_ROOT": "/盘/目标2",
            "MDX_FAILED_ROOT": "/盘/失败2", "MDX_DIR_NAME": "/LTX2/",
            "MDX_THRESHOLD_BYTES": "1234", "MDX_WORKERS": "2", "MDX_REQUEST_INTERVAL": "0.2",
            "MDX_DIR_SETTLE_SECONDS": "0.5", "MDX_PRIVACY": "true", "MDX_PROBE_SPECS": "false",
            "MDX_HISTORY_DB": "off", "MDX_SPEC_CACHE": "off", "MDX_REPORT_RETENTION": "-7",
            "MDX_FOLDER_VERSION_RULES": '{"合集C":"破解"}',
            "MDX_EXCLUDES": '["x","y"]', "MDX_FFPROBE": "tools/ffprobe/ffprobe",
        }
        with _with_env(env_vals):
            c_env = Config.load(str(env_path), use_env=True)
            c_noenv = Config.load(str(env_path), use_env=False)
        check(c_env.base_url == "http://127.0.0.1:7777" and c_env.token == "ENVTOKEN_987"
              and c_env.source_root == "/盘/源2" and c_env.dest_root == "/盘/目标2"
              and c_env.failed_root == "/盘/失败2" and c_env.ltx_dir_name == "LTX2"
              and c_env.threshold_bytes == 1234 and c_env.workers == 2
              and c_env.request_interval == 0.2 and c_env.dir_settle_seconds == 0.5
              and c_env.privacy is True and c_env.probe_specs is False
              and c_env.history_db == "" and c_env.spec_cache == ""
              and c_env.report_retention == 0
              and c_env.folder_version_rules == [{"folder": "合集C", "version": "破解"}]
              and c_env.exclude_names == ["x", "y"] and c_env.ffprobe_path == "auto",
              f"配置环境变量覆盖异常: {c_env}")
        check(c_noenv.token == TOKEN and c_noenv.source_root == "/盘/源"
              and c_noenv.base_url == "http://127.0.0.1:5244" and c_noenv.privacy is False,
              "use_env=False 不应读取环境变量")

        with _with_env({"MDX_EXCLUDES": "a, b"}):
            c_excl = Config.load(str(env_path), use_env=True)
        check(c_excl.exclude_names == ["a", "b"], f"逗号分隔排除名解析异常: {c_excl.exclude_names}")
        with _with_env({"FH_WORKERS": "9"}):
            c_fh = Config.load(str(env_path), use_env=True)
        check(c_fh.workers == 4, f"FH_ 旧环境变量应兼容并限幅: {c_fh.workers}")
        with _with_env({"MDX_SOURCE_ROOT": "/盘/同", "MDX_DEST_ROOT": "/盘/同"}):
            exc = _err(lambda: Config.load(str(env_path), use_env=True))
        check(exc is not None and "不能相同" in str(exc), f"环境变量覆盖根后应重新校验: {exc!r}")
        with _with_env({"MDX_SOURCE_ROOT": "/盘/a", "MDX_DEST_ROOT": "/盘/a/b"}):
            exc = _err(lambda: Config.load(str(env_path), use_env=True))
        check(exc is not None and "不能互相嵌套" in str(exc), f"环境变量嵌套根应拒绝: {exc!r}")

        # 旧明文 token / token_enc 加载，OPENLIST_TOKEN 优先
        v1_path = base / "v1.json"
        v1_path.write_text(json.dumps({
            "base_url": "http://127.0.0.1:5244", "token": "V1_PLAIN_TOKEN",
            "source_root": "/盘/源", "dest_root": "/盘/目标",
            "history_db": "off", "spec_cache": "off"}, ensure_ascii=False), encoding="utf-8")
        check(Config.load(str(v1_path), use_env=False).token == "V1_PLAIN_TOKEN",
              "v1 明文 token 应继续兼容")
        with _with_env({"OPENLIST_TOKEN": "ENV_OVERRIDE_TOKEN"}):
            check(Config.load(str(v1_path), use_env=True).token == "ENV_OVERRIDE_TOKEN",
                  "OPENLIST_TOKEN 应优先于配置内 token")
        future = base / "future.json"
        future.write_text(json.dumps({"config_version": 99, "source_root": "/盘/源",
                                      "dest_root": "/盘/目标"}, ensure_ascii=False), encoding="utf-8")
        exc = _err(lambda: Config.load(str(future), use_env=False))
        check(exc is not None and "不支持的配置版本" in str(exc), f"未来版本配置应拒绝: {exc!r}")
        exc = _err(lambda: Config.load(str(base / "nope.json"), use_env=False))
        check(exc is not None and "配置文件不存在" in str(exc), f"显式配置不存在应报错: {exc!r}")

        # resolve_config_path 优先级：显式参数 > MDX > FH > LTX > 默认路径
        with _with_env({"MDX_TOOL_CONFIG": str(base / "m.json"),
                        "FH_TOOL_CONFIG": str(base / "f.json"),
                        "LTX_TOOL_CONFIG": str(base / "l.json")}):
            check(resolve_config_path(str(base / "explicit.json")) == base / "explicit.json"
                  and resolve_config_path(None) == base / "m.json",
                  "显式 --config / MDX_TOOL_CONFIG 优先级异常")
            os.environ.pop("MDX_TOOL_CONFIG")
            check(resolve_config_path(None) == base / "f.json", "FH_TOOL_CONFIG 回退异常")
            os.environ.pop("FH_TOOL_CONFIG")
            check(resolve_config_path(None) == base / "l.json", "LTX_TOOL_CONFIG 回退异常")
            os.environ.pop("LTX_TOOL_CONFIG")
            check(resolve_config_path(None) == Path.home() / ".config" / "mdx-tool" / "config.json",
                  "无环境变量时应回退默认配置路径")

    # ---------------- 执行配置投影/差异 ----------------
    c1 = Config(source_root="/盘/源", dest_root="/盘/目标",
                exclude_names=["@eaDir"], threshold_bytes=0, history_db="off", spec_cache="off")
    proj = execution_config_projection(c1)
    check(tuple(proj) == EXECUTION_CONFIG_KEYS and proj["dest_root"] == "/盘/目标"
          and "token" not in proj, f"执行配置投影异常: {proj}")
    check(execution_config_projection(dict(proj)) == proj, "投影函数应兼容普通 dict")
    check(execution_config_mismatches(proj, c1) == [], "相同配置不应有差异")
    changed = dict(proj)
    changed["dest_root"] = "/盘/别的目标"
    changed["threshold_bytes"] = 999
    changed["privacy"] = True  # 隐私模式不参与执行指纹
    check(execution_config_mismatches(changed, c1) == ["dest_root", "threshold_bytes"],
          f"执行配置差异字段/顺序异常: {execution_config_mismatches(changed, c1)}")


def _run_removed_ltx_source_folders_test(check):
    """旧字段 ltx_source_folders 移除：空残留忽略并在保存时清理；非空报错并给迁移指引；环境变量不再生效。"""
    from ..planner import build_plan

    base_doc = {
        "base_url": "http://127.0.0.1:5244", "token": TOKEN,
        "source_root": "/盘/源", "dest_root": "/盘/目标",
        "history_db": "off", "spec_cache": "off",
    }
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        # 1) 空值旧残留：顶层各种空形式加载均成功，不报错
        for idx, empty_val in enumerate(([], None, "", ["", "  "])):
            p = base / f"empty_{idx}.json"
            p.write_text(json.dumps({**base_doc, "ltx_source_folders": empty_val},
                                    ensure_ascii=False), encoding="utf-8")
            c_empty = Config.load(str(p), use_env=False)
            pub = c_empty.to_public_dict()
            check(c_empty.folder_version_rules == [] and "ltx_source_folders" not in pub
                  and not hasattr(c_empty, "ltx_source_folders"),
                  f"空旧字段 {empty_val!r} 应忽略且不进入配置: {pub}")
        # 顶层 + profiles 里的空旧键：加载成功，public/plan 不含旧键，保存后文件内空键被移除
        p_empty = base / "empty_profile.json"
        p_empty.write_text(json.dumps({
            **base_doc, "ltx_source_folders": [],
            "profiles": {"p1": {"ltx_source_folders": [], "privacy": True},
                         "p2": {"ltx_source_folders": [""]}},
        }, ensure_ascii=False), encoding="utf-8")
        c_ep = Config.load(str(p_empty), use_env=False)
        pub_ep = c_ep.to_public_dict()
        plan_ep = build_plan(
            {"files": [], "source_dirs": [], "excluded_seen": [], "errors": []},
            {"parents": {}}, 0, {}, pub_ep,
        )
        check("ltx_source_folders" not in pub_ep and "ltx_source_folders" not in plan_ep,
              f"空旧字段不应出现在 public/plan: {list(pub_ep)}/{list(plan_ep)}")
        prepared = prepare_config_document(read_config_document(p_empty))
        check("ltx_source_folders" not in prepared
              and all("ltx_source_folders" not in v for v in prepared.get("profiles", {}).values()),
              f"prepare_config_document 应清理顶层与 profiles 的空旧键: {prepared}")
        save_config_document(p_empty, read_config_document(p_empty))
        saved_ep = json.loads(p_empty.read_text(encoding="utf-8"))
        check("ltx_source_folders" not in saved_ep
              and all("ltx_source_folders" not in v for v in (saved_ep.get("profiles") or {}).values()),
              f"保存配置后空旧键应被自动移除: {saved_ep}")

        # 2) 非空旧配置（顶层）：加载报错，信息含旧字段名、已移除与迁移指引；保存时也不得静默删除
        p_old = base / "old_top.json"
        p_old.write_text(json.dumps({**base_doc, "ltx_source_folders": ["A"]},
                                    ensure_ascii=False), encoding="utf-8")
        for use_env in (False, True):
            exc = _err(lambda use_env=use_env: Config.load(str(p_old), use_env=use_env))
            msg = str(exc or "")
            check(exc is not None and "ltx_source_folders" in msg and "已移除" in msg
                  and "folder-rule add" in msg and "--version LTX" in msg and "A" in msg,
                  f"非空旧配置加载应报错并给迁移指引 (use_env={use_env}): {exc!r}")
        prepared_old = prepare_config_document(read_config_document(p_old))
        check(prepared_old.get("ltx_source_folders") == ["A"],
              "非空旧字段不应被 prepare_config_document 静默删除")
        exc = _err(lambda: save_config_document(p_old, read_config_document(p_old)))
        check(exc is not None and "ltx_source_folders" in str(exc),
              f"含非空旧字段的配置保存应被校验拦截: {exc!r}")
        check(json.loads(p_old.read_text(encoding="utf-8")).get("ltx_source_folders") == ["A"],
              "校验失败不应改写含非空旧字段的原配置文件")

        # 3) profile：以选中 profile 合并后的结果为准
        p_prof = base / "old_profile.json"
        p_prof.write_text(json.dumps({
            **base_doc, "ltx_source_folders": ["TOP"],
            "profiles": {
                "p_old": {"ltx_source_folders": ["P"]},
                "p_clear": {"ltx_source_folders": []},
            },
        }, ensure_ascii=False), encoding="utf-8")
        exc = _err(lambda: Config.load(str(p_prof), use_env=False))
        check(exc is not None and "TOP" in str(exc) and "已移除" in str(exc),
              f"顶层非空旧字段应报错: {exc!r}")
        exc = _err(lambda: Config.load(str(p_prof), profile="p_old", use_env=False))
        check(exc is not None and "P" in str(exc) and "已移除" in str(exc)
              and "folder-rule add" in str(exc),
              f"选中 profile 合并出非空旧字段应报错: {exc!r}")
        c_clear = Config.load(str(p_prof), profile="p_clear", use_env=False)
        check(c_clear.profile == "p_clear" and "ltx_source_folders" not in c_clear.to_public_dict(),
              "选中 profile 将旧字段覆盖为空应视为空残留而忽略")

        # 4) 旧环境变量不再读取：残留设置被忽略，不能重新引入规则
        env_cfg_path = base / "env_cfg.json"
        env_cfg_path.write_text(json.dumps({
            **base_doc, "folder_version_rules": [{"folder": "A", "version": "破解"}],
        }, ensure_ascii=False), encoding="utf-8")
        for env_name in ("MDX_LTX_SOURCE_FOLDERS", "FH_LTX_SOURCE_FOLDERS", "LTX_LTX_SOURCE_FOLDERS"):
            with _with_env({env_name: '["A","来源X"]'}):
                c_env = Config.load(str(env_cfg_path), use_env=True)
                pub_env = c_env.to_public_dict()
            check(c_env.folder_version_rules == [{"folder": "A", "version": "破解"}]
                  and "ltx_source_folders" not in pub_env
                  and not hasattr(c_env, "ltx_source_folders")
                  and "来源X" not in json.dumps(pub_env, ensure_ascii=False),
                  f"{env_name} 不应再生效: {pub_env.get('folder_version_rules')}")
        plain_env_path = base / "env_plain.json"
        plain_env_path.write_text(json.dumps(base_doc, ensure_ascii=False), encoding="utf-8")
        with _with_env({"MDX_LTX_SOURCE_FOLDERS": "来源X"}):
            c_plain_env = Config.load(str(plain_env_path), use_env=True)
        check(c_plain_env.folder_version_rules == []
              and "ltx_source_folders" not in c_plain_env.to_public_dict(),
              f"MDX_LTX_SOURCE_FOLDERS 不应引入 folder_version_rules: {c_plain_env.to_public_dict()}")