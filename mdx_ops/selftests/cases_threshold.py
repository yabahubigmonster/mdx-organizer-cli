"""离线自测：固定 50 MiB 广告小视频剔除 + 可选低阈值剔除（plan_version=19）。

- 固定广告剔除：AD_VIDEO_MAX_BYTES=50 MiB，恒定不可配置/不可关闭，reason=below_ad_threshold；
- 可选低阈值：DEFAULT_THRESHOLD_BYTES=0 默认关闭，配置或单次 --below-gib 启用，reason=below_threshold；
- 同时命中只记广告，不重复计入可选阈值统计；config-threshold 持久化与 B 类静默。
"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any

from ..config import (
    AD_VIDEO_MAX_BYTES,
    DEFAULT_THRESHOLD_BYTES,
    PLAN_VERSION,
    Config,
    save_config_document,
)
from ..history import HistoryDB
from ..planner import (
    build_plan,
    classify_rows,
    is_below_ad_video,
    is_below_threshold_video,
    row_is_video,
)
from ..probe import probe_rows
from ..scanner import scan_sources, scan_target_parents
from .cli_support import IsolatedHome, invoke_cli
from .fake_openlist import FakeOpenListServer
from .support import _MockClient

MB = 1024 * 1024
GIB = 1024 ** 3
AD = 50 * MB
CONFIG_THRESHOLD = 3 * GIB
TOKEN = "THRESHOLD_SECRET_TOKEN_9a3c"


def _plan_from_snapshot(cfg, files, threshold=None, threshold_source=None):
    client = _MockClient(cfg, files)
    snap = scan_sources(client, cfg)
    thr = cfg.threshold_bytes if threshold is None else threshold
    pre_rows = classify_rows(snap, thr, cfg.to_public_dict())
    parent_rels = sorted({
        r["parent_rel"] for r in pre_rows
        if r.get("parent_rel") and not is_below_ad_video(r) and not is_below_threshold_video(r, thr)
    })
    target_before = scan_target_parents(client, cfg, parent_rels)
    plan = build_plan(snap, target_before, thr, {}, cfg.to_public_dict(), rows=pre_rows,
                      threshold_source=threshold_source)
    return client, snap, pre_rows, plan


def _cfg(**overrides) -> Config:
    params: dict[str, Any] = dict(
        temp_root="/media",
        source_root="/media/待整理",
        dest_root="/media/已整理",
        failed_root="/media/识别失败",
        exclude_names=[], history_db="off", spec_cache="off",
        request_interval=0.1, workers=1, dir_settle_seconds=0.0,
    )
    params.update(overrides)
    return Config(**params)


def _run_threshold_plan_test(check):
    """纯逻辑：常量/默认值、固定广告优先剔除、可选阈值、互不重复计数、probe 过滤、版本 18。"""
    from ..executor import validate_plan_compatibility
    from ..openlist import FatalAbort

    check(AD_VIDEO_MAX_BYTES == AD and DEFAULT_THRESHOLD_BYTES == 0 and PLAN_VERSION == 19,
          f"广告/可选阈值常量或计划版本异常: {AD_VIDEO_MAX_BYTES}/{DEFAULT_THRESHOLD_BYTES}/{PLAN_VERSION}")
    cfg = _cfg()
    check(cfg.threshold_bytes == 0, f"缺省配置可选阈值应默认关闭: {cfg.threshold_bytes}")

    fake_name = "广告推广 SUU-28 片段.mp4"
    no_num_name = "广告片段-001.mp4"
    files = {
        f"/media/待整理/{no_num_name}": 10 * MB,
        f"/media/待整理/{fake_name}": 22 * MB,
        "/media/待整理/[失败-分辨率未知] FAIL-001.mp4": 5 * MB,
        "/media/待整理/SUU-28-正常版.mp4": 600 * MB,
        "/media/待整理/BND-001.mp4": AD,
        "/media/待整理/BND-002.mp4": AD - 1,
        "/media/待整理/附属/说明.srt": 100,
        "/media/待整理/附属/封面.jpg": 100,
        "/media/待整理/附属/info.nfo": 100,
    }
    client, snap, pre_rows, plan = _plan_from_snapshot(cfg, files)
    rows_by_name = {r["name"]: r for r in plan["rows"]}
    s = plan["summary"]

    check(plan["plan_version"] == 19 and plan["ad_threshold_bytes"] == AD
          and plan["threshold_bytes"] == 0 and plan["threshold_enabled"] is False
          and plan["threshold_source"] == "off",
          f"默认计划阈值字段异常: v={plan.get('plan_version')} ad={plan.get('ad_threshold_bytes')} "
          f"thr={plan.get('threshold_bytes')}/{plan.get('threshold_enabled')}/{plan.get('threshold_source')}")

    # 固定广告剔除（threshold_bytes=0 时仍生效）：无番号/假番号/失败前缀/边界
    r_no = rows_by_name[no_num_name]
    check(r_no["action"] == "trash" and r_no["reason"] == "below_ad_threshold"
          and r_no["below_ad_threshold"] is True and r_no["below_threshold"] is False
          and r_no.get("failed_target_path") in (None, "")
          and r_no.get("failed_marked_name") in (None, ""),
          f"无番号小视频应直接 trash/below_ad_threshold: {r_no.get('action')}/{r_no.get('reason')}")
    r_fake = rows_by_name[fake_name]
    check(r_fake.get("number") == "SUU-28"
          and r_fake["action"] == "trash" and r_fake["reason"] == "below_ad_threshold"
          and r_fake["below_ad_threshold"] is True,
          f"假番号小视频应被固定广告规则优先剔除: number={r_fake.get('number')} "
          f"action={r_fake.get('action')} reason={r_fake.get('reason')}")
    r_marked_small = rows_by_name["[失败-分辨率未知] FAIL-001.mp4"]
    check(r_marked_small["action"] == "trash" and r_marked_small["reason"] == "below_ad_threshold"
          and not r_marked_small.get("failed_marker_reason")
          and not r_marked_small.get("failed_marked_name")
          and not r_marked_small.get("failed_target_path")
          and not r_marked_small.get("failed_already_marked"),
          f"带失败前缀的小视频应改为 trash/below_ad_threshold 并清理失败字段: {r_marked_small}")
    r_eq = rows_by_name["BND-001.mp4"]
    r_lt = rows_by_name["BND-002.mp4"]
    check(r_eq["action"] == "archive" and r_eq.get("reason") != "below_ad_threshold",
          f"size==AD 不应按广告剔除: {r_eq.get('action')}/{r_eq.get('reason')}")
    check(r_lt["action"] == "trash" and r_lt["reason"] == "below_ad_threshold",
          f"size==AD-1 应按广告剔除: {r_lt.get('action')}/{r_lt.get('reason')}")
    r_suu_big = rows_by_name["SUU-28-正常版.mp4"]
    check(r_suu_big["action"] == "archive",
          f"同番号大视频应正常归档: {r_suu_big.get('action')}/{r_suu_big.get('reason')}")
    check(all(x["name"] != fake_name for x in plan["rows"] if x["action"] == "archive"),
          "假番号小视频不得进入归档集合")
    for n in ("说明.srt", "封面.jpg", "info.nfo"):
        r = rows_by_name[n]
        check(not row_is_video(r) and not is_below_ad_video(r) and not is_below_threshold_video(r, AD)
              and r["action"] != "trash" and r.get("reason") != "below_ad_threshold",
              f"非视频小文件不应受广告/阈值规则影响: {n} action={r.get('action')} reason={r.get('reason')}")
    ad_bytes = 10 * MB + 22 * MB + 5 * MB + (AD - 1)
    check(s["trash_reasons"].get("below_ad_threshold") == 4
          and s["ad_excluded_count"] == 4 and s["ad_excluded_bytes"] == ad_bytes
          and s["ad_excluded_GiB"] == round(ad_bytes / GIB, 3)
          and s["below_threshold_count"] == 0 and s["below_threshold_bytes"] == 0,
          f"固定广告剔除统计异常: reasons={s['trash_reasons']} ad={s.get('ad_excluded_count')}/"
          f"{s.get('ad_excluded_bytes')} opt={s.get('below_threshold_count')}/{s.get('below_threshold_bytes')}")

    # 可选低阈值剔除生效（配置 threshold_bytes>0）：覆盖假番号/失败前缀/本应 hold/无番号，
    # 同时命中固定广告只记广告，不重复计入可选阈值统计
    cfg_opt = _cfg(threshold_bytes=CONFIG_THRESHOLD)
    opt_files = {
        "/media/待整理/TINY-001.mp4": 10 * MB,       # 同时 < AD 与 < 3GiB -> 只记广告
        "/media/待整理/SMALL-002.mp4": 100 * MB,     # > AD 且 < 3GiB -> 可选阈值
        "/media/待整理/EQ-003.mp4": CONFIG_THRESHOLD,   # == 阈值不剔
        "/media/待整理/LT-004.mp4": CONFIG_THRESHOLD - 1,
        f"/media/待整理/{fake_name}": 100 * MB,       # 假番号 -> 可选阈值
        "/media/待整理/[失败-分辨率未知] FAIL-006.mp4": 100 * MB,  # 失败前缀 -> 可选阈值
        "/media/待整理/附属/说明.srt": 100,
    }
    _, _, _, plan_opt = _plan_from_snapshot(cfg_opt, opt_files, threshold_source="config")
    rows_opt = {r["name"]: r for r in plan_opt["rows"]}
    s_opt = plan_opt["summary"]
    check(plan_opt["threshold_bytes"] == CONFIG_THRESHOLD and plan_opt["threshold_enabled"] is True
          and plan_opt["threshold_source"] == "config",
          f"配置阈值计划字段异常: {plan_opt.get('threshold_bytes')}/{plan_opt.get('threshold_source')}")
    check(rows_opt["TINY-001.mp4"]["reason"] == "below_ad_threshold"
          and rows_opt["TINY-001.mp4"]["below_ad_threshold"] is True
          and rows_opt["TINY-001.mp4"]["below_threshold"] is False,
          f"同时命中广告与可选阈值应只记广告: {rows_opt['TINY-001.mp4'].get('reason')}")
    check(rows_opt["SMALL-002.mp4"]["action"] == "trash"
          and rows_opt["SMALL-002.mp4"]["reason"] == "below_threshold"
          and rows_opt["SMALL-002.mp4"]["below_threshold"] is True,
          f"可选阈值应剔除 SMALL-002: {rows_opt['SMALL-002.mp4'].get('action')}/"
          f"{rows_opt['SMALL-002.mp4'].get('reason')}")
    check(rows_opt[fake_name]["reason"] == "below_threshold"
          and rows_opt["[失败-分辨率未知] FAIL-006.mp4"]["reason"] == "below_threshold"
          and not rows_opt["[失败-分辨率未知] FAIL-006.mp4"].get("failed_marker_reason")
          and not rows_opt["[失败-分辨率未知] FAIL-006.mp4"].get("failed_target_path"),
          "可选阈值应覆盖假番号与失败前缀并清理失败字段")
    check(rows_opt["EQ-003.mp4"]["action"] == "archive"
          and rows_opt["LT-004.mp4"]["reason"] == "below_threshold",
          f"可选阈值边界异常: EQ={rows_opt['EQ-003.mp4'].get('action')} "
          f"LT={rows_opt['LT-004.mp4'].get('reason')}")
    opt_bytes = 100 * MB + (CONFIG_THRESHOLD - 1) + 100 * MB + 100 * MB
    check(s_opt["ad_excluded_count"] == 1 and s_opt["ad_excluded_bytes"] == 10 * MB
          and s_opt["below_threshold_count"] == 4 and s_opt["below_threshold_bytes"] == opt_bytes
          and s_opt["trash_reasons"].get("below_ad_threshold") == 1
          and s_opt["trash_reasons"].get("below_threshold") == 4,
          f"广告/可选阈值统计应互斥: ad={s_opt.get('ad_excluded_count')}/{s_opt.get('ad_excluded_bytes')} "
          f"opt={s_opt.get('below_threshold_count')}/{s_opt.get('below_threshold_bytes')} "
          f"reasons={s_opt.get('trash_reasons')}")
    check(all(x["reason"] != "below_threshold" for x in plan_opt["rows"] if x["name"] == "TINY-001.mp4"),
          "同时命中行不得再计入 below_threshold")

    # rows= 外来/旧行：陈旧 below 标记被重算；本应 hold 的行也被广告/可选阈值优先剔除
    hcfg = _cfg()
    client_h = _MockClient(hcfg, {
        f"/media/待整理/{no_num_name}": 10 * MB,
        f"/media/待整理/{fake_name}": 22 * MB,
        "/media/待整理/HOLD-001.mp4": 10 * MB,
        "/media/待整理/ABC-123-正常.mp4": 500 * MB,
    })
    snap_h = scan_sources(client_h, hcfg)
    rows_h = classify_rows(snap_h, 0, hcfg.to_public_dict())
    for r in rows_h:
        r.pop("below_threshold", None)
        r.pop("below_ad_threshold", None)
        if r["name"] in (no_num_name, fake_name):
            r["ext"] = ""  # 旧快照/缺 ext，需从文件名兜底识别视频
            r["below_threshold"] = False
        if r["name"] == "HOLD-001.mp4":
            r["action"] = "hold"
            r["reason"] = "manual_hold"
    target_h = scan_target_parents(client_h, hcfg, sorted({r["parent_rel"] for r in rows_h if r.get("parent_rel")}))
    plan_h = build_plan(snap_h, target_h, 0, {}, hcfg.to_public_dict(), rows=rows_h)
    rows_h_by_name = {r["name"]: r for r in plan_h["rows"]}
    check(rows_h_by_name[no_num_name]["action"] == "trash"
          and rows_h_by_name[no_num_name]["reason"] == "below_ad_threshold"
          and rows_h_by_name[fake_name]["reason"] == "below_ad_threshold"
          and rows_h_by_name["HOLD-001.mp4"]["reason"] == "below_ad_threshold"
          and rows_h_by_name["ABC-123-正常.mp4"]["action"] == "archive"
          and plan_h["summary"]["ad_excluded_count"] == 3
          and plan_h["summary"]["below_threshold_count"] == 0,
          f"rows= 旧行应按固定广告重算（含原 hold）: "
          f"{rows_h_by_name[no_num_name].get('reason')}/{rows_h_by_name['HOLD-001.mp4'].get('reason')} "
          f"ad={plan_h['summary'].get('ad_excluded_count')}")

    # 可选阈值同样先于 hold
    rows_hold_opt = classify_rows(snap_h, 0, hcfg.to_public_dict())
    for r in rows_hold_opt:
        if r["name"] == "ABC-123-正常.mp4":
            r["size"] = 100 * MB
            r["action"] = "hold"
            r["reason"] = "manual_hold"
    plan_hold_opt = build_plan(snap_h, target_h, CONFIG_THRESHOLD, {}, hcfg.to_public_dict(),
                               rows=rows_hold_opt, threshold_source="cli")
    rh = {r["name"]: r for r in plan_hold_opt["rows"]}
    check(rh["ABC-123-正常.mp4"]["action"] == "trash"
          and rh["ABC-123-正常.mp4"]["reason"] == "below_threshold"
          and plan_hold_opt["threshold_source"] == "cli",
          f"可选阈值应覆盖原 hold 行: {rh['ABC-123-正常.mp4'].get('reason')}")

    # probe_rows 不探测固定广告/可选阈值行（含旧行无标记兜底判断）
    probe_cfg = _cfg(threshold_bytes=CONFIG_THRESHOLD)
    probe_rows_input = [
        dict(r) for r in classify_rows(snap_h, CONFIG_THRESHOLD, hcfg.to_public_dict())
        if r.get("number") and r["name"] in (fake_name, "ABC-123-正常.mp4")
    ]
    for r in probe_rows_input:
        if r["name"] == "ABC-123-正常.mp4":
            r["size"] = 100 * MB  # < 3GiB 可选阈值
        r["action"] = "archive"
        r.pop("below_threshold", None)
        r.pop("below_ad_threshold", None)
    called = []

    def _probe_fn(row):
        called.append(row["name"])
        raise AssertionError("广告/低于阈值视频不应调用 probe_fn")

    probe_summary = probe_rows(probe_rows_input, None, probe_cfg, probe_fn=_probe_fn)
    check(probe_summary["candidates"] == 0 and probe_summary["probed"] == 0 and not called,
          f"probe_rows 应排除广告/低于阈值视频: {probe_summary} called={called}")

    # 当前计划版本 19；旧 18/17 计划应被 apply 拒绝
    for old_v in (18, 17):
        try:
            validate_plan_compatibility(dict(plan, plan_version=old_v), cfg)
            check(False, f"plan_version={old_v} 的旧计划应被 apply 拒绝")
        except FatalAbort as exc:
            check("plan_version" in str(exc) or "重新" in str(exc),
                  f"拒绝旧计划提示异常: {exc}")


def _run_threshold_cli_test(check):
    """CLI 端到端：广告/可选阈值统计、--below-gib 单次覆盖与 apply 绑定、config-threshold、默认 0。"""
    with tempfile.TemporaryDirectory() as td, IsolatedHome(Path(td) / "home"):
        base = Path(td).resolve()
        hist_path = base / "history.sqlite3"
        files = {
            "/盘/待整理/广告片段-001.mp4": 10 * MB,
            "/盘/待整理/广告推广 SUU-28 片段.mp4": 22 * MB,
            "/盘/待整理/MED-001.mp4": 60 * MB,
            "/盘/待整理/BIG-002.mp4": 4 * GIB,
            "/盘/待整理/[失败-分辨率未知] FAIL-003.mp4": 60 * MB,
        }
        with FakeOpenListServer(files=files, dirs=["/盘/已整理", "/盘/识别失败"]) as srv:
            cfg_path = base / "config.json"
            doc = {
                "base_url": srv.url, "token": TOKEN,
                "source_root": "/盘/待整理", "dest_root": "/盘/已整理",
                "failed_root": "/盘/识别失败", "history_db": str(hist_path),
                "spec_cache": str(base / "spec_cache.json"), "probe_specs": False,
                "request_interval": 0.1, "workers": 1, "dir_settle_seconds": 0.0,
                "report_retention": 0, "ffprobe_path": "auto", "exclude_names": [],
            }
            save_config_document(cfg_path, doc)
            check(Config.load(str(cfg_path), use_env=False).threshold_bytes == 0,
                  "配置文件缺省 threshold_bytes 应加载为 0（可选阈值默认关闭）")

            # 1) 默认配置（可选阈值关闭）：仅固定广告剔除生效
            run_dir = base / "plan_default"
            rc, out, err, _ = invoke_cli([
                "plan", "--config", str(cfg_path), "--no-probe", "--run-dir", str(run_dir), "--json",
            ])
            plan = json.loads((run_dir / "plan.json").read_text(encoding="utf-8")) if rc == 0 else {}
            s = plan.get("summary") or {}
            check(rc == 0 and plan.get("plan_version") == 19
                  and plan.get("threshold_bytes") == 0 and plan.get("threshold_enabled") is False
                  and plan.get("threshold_source") == "off"
                  and plan.get("ad_threshold_bytes") == AD,
                  f"默认计划阈值字段异常: rc={rc} plan={plan.get('threshold_bytes')}/"
                  f"{plan.get('threshold_enabled')}/{plan.get('threshold_source')} err={err[:200]}")
            check(s.get("ad_excluded_count") == 2 and s.get("ad_excluded_bytes") == 32 * MB
                  and s.get("ad_excluded_GiB") == round(32 * MB / GIB, 3)
                  and s.get("below_threshold_count") == 0
                  and s.get("trash_reasons") == {"below_ad_threshold": 2}
                  and s.get("archive_count") == 2 and s.get("failed_count") == 1,
                  f"默认计划统计异常: ad={s.get('ad_excluded_count')}/{s.get('ad_excluded_bytes')} "
                  f"opt={s.get('below_threshold_count')} reasons={s.get('trash_reasons')} "
                  f"archive={s.get('archive_count')} failed={s.get('failed_count')}")
            rows = {r["name"]: r for r in plan.get("rows") or []}
            check(rows["广告片段-001.mp4"]["reason"] == "below_ad_threshold"
                  and rows["广告推广 SUU-28 片段.mp4"]["reason"] == "below_ad_threshold"
                  and rows["MED-001.mp4"]["action"] == "archive"
                  and rows["BIG-002.mp4"]["action"] == "archive"
                  and rows["[失败-分辨率未知] FAIL-003.mp4"]["action"] == "failed",
                  "默认计划行结果异常（小视频广告剔除，中等/大视频归档，失败前缀保留失败）")
            report_before = (run_dir / "report.md").read_text(encoding="utf-8")
            check("广告小视频剔除（固定 50 MiB）：2 条" in report_before
                  and "低于阈值剔除（可选阈值）：0 条" in report_before
                  and "阈值 0 B，关闭" in report_before,
                  f"计划报告应分列广告/可选阈值: {report_before[:600]}")
            rc, out_txt, err, _ = invoke_cli([
                "plan", "--config", str(cfg_path), "--no-probe", "--run-dir", str(base / "plan_text"),
            ])
            check(rc == 0 and "广告小视频剔除（固定 50 MiB）" in out_txt
                  and "可选低阈值剔除：已关闭" in out_txt
                  and "广告小视频剔除（固定 50 MiB）：2 条" in out_txt,
                  f"计划文本应分列广告与可选阈值: {out_txt[:900]}")

            # 2) plan --below-gib 3：单次覆盖生效、不写配置
            run3 = base / "plan_3"
            rc, out3, err, _ = invoke_cli([
                "plan", "--config", str(cfg_path), "--no-probe", "--run-dir", str(run3),
                "--below-gib", "3", "--json",
            ])
            plan3 = json.loads((run3 / "plan.json").read_text(encoding="utf-8")) if rc == 0 else {}
            s3 = plan3.get("summary") or {}
            check(rc == 0 and plan3.get("threshold_bytes") == CONFIG_THRESHOLD
                  and plan3.get("threshold_enabled") is True
                  and plan3.get("threshold_source") == "cli"
                  and Config.load(str(cfg_path), use_env=False).threshold_bytes == 0,
                  f"plan --below-gib 应单次生效且不写配置: rc={rc} thr={plan3.get('threshold_bytes')}/"
                  f"{plan3.get('threshold_source')} cfg={Config.load(str(cfg_path), use_env=False).threshold_bytes}")
            check(s3.get("ad_excluded_count") == 2 and s3.get("ad_excluded_bytes") == 32 * MB
                  and s3.get("below_threshold_count") == 2
                  and s3.get("below_threshold_bytes") == 120 * MB
                  and s3.get("trash_reasons") == {"below_ad_threshold": 2, "below_threshold": 2},
                  f"plan --below-gib 3 统计异常: ad={s3.get('ad_excluded_count')} "
                  f"opt={s3.get('below_threshold_count')}/{s3.get('below_threshold_bytes')} "
                  f"reasons={s3.get('trash_reasons')}")
            rows3 = {r["name"]: r for r in plan3.get("rows") or []}
            check(rows3["MED-001.mp4"]["reason"] == "below_threshold"
                  and rows3["[失败-分辨率未知] FAIL-003.mp4"]["reason"] == "below_threshold"
                  and not rows3["[失败-分辨率未知] FAIL-003.mp4"].get("failed_target_path")
                  and rows3["BIG-002.mp4"]["action"] == "archive",
                  "plan --below-gib 3 行结果异常（可选阈值覆盖失败前缀，大视频归档）")
            rep3 = (run3 / "report.md").read_text(encoding="utf-8")
            check("广告小视频剔除（固定 50 MiB）：2 条" in rep3
                  and "低于阈值剔除（可选阈值）：2 条" in rep3 and "3221225472 B，启用" in rep3
                  and "cli" in rep3,
                  f"选择阈值计划报告异常: {rep3[:700]}")
            rc, out3_txt, _, _ = invoke_cli([
                "plan", "--config", str(cfg_path), "--no-probe", "--run-dir", str(base / "plan_3_text"),
                "--below-gib", "3",
            ])
            check(rc == 0 and "可选低阈值剔除：已启用" in out3_txt
                  and "单次 --below-gib 覆盖" in out3_txt and "3.0 GiB" in out3_txt
                  and "--below-gib 3" in out3_txt,
                  f"plan --below-gib 文本说明异常: {out3_txt[:800]}")

            # 3) plan --below-gib 0：本次关闭
            run0 = base / "plan_0"
            rc, _, err, _ = invoke_cli([
                "plan", "--config", str(cfg_path), "--no-probe", "--run-dir", str(run0),
                "--below-gib", "0", "--json",
            ])
            plan0 = json.loads((run0 / "plan.json").read_text(encoding="utf-8")) if rc == 0 else {}
            check(rc == 0 and plan0.get("threshold_bytes") == 0
                  and plan0.get("threshold_enabled") is False
                  and plan0.get("threshold_source") == "off"
                  and plan0.get("summary", {}).get("below_threshold_count") == 0
                  and plan0.get("summary", {}).get("ad_excluded_count") == 2,
                  f"plan --below-gib 0 本次关闭异常: {plan0.get('threshold_source')}/"
                  f"{plan0.get('summary', {}).get('below_threshold_count')}")

            # 隐私计划输出不泄露（在 apply 前执行，源目录仍完整）
            run_priv = base / "plan_priv"
            rc, out_priv, _, _ = invoke_cli([
                "plan", "--config", str(cfg_path), "--no-probe", "--run-dir", str(run_priv),
                "--below-gib", "3", "--privacy", "--json",
            ])
            check(rc == 0 and "广告片段-001" not in out_priv and "广告推广" not in out_priv
                  and "/盘" not in out_priv and TOKEN not in out_priv
                  and '"below_threshold_count": 2' in out_priv
                  and '"ad_excluded_count": 2' in out_priv,
                  f"隐私计划 JSON 泄露或统计缺失: {out_priv[-500:]}")

            # 4) apply 绑定：plan --below-gib 3 后，不传或传不同值均被拒；传相同值通过
            rc, out_bad, err_bad, _ = invoke_cli([
                "apply", str(run3 / "plan.json"), "--config", str(cfg_path), "--yes",
            ])
            check(rc == 1 and "threshold_bytes" in err_bad
                  and ("--below-gib" in err_bad or "重新" in err_bad),
                  f"apply 未传 --below-gib 应因阈值不一致被拒: rc={rc} err={err_bad[:300]}")
            rc, _, err_bad2, _ = invoke_cli([
                "apply", str(run3 / "plan.json"), "--config", str(cfg_path), "--yes",
                "--below-gib", "0",
            ])
            check(rc == 1 and "threshold_bytes" in err_bad2,
                  f"apply --below-gib 0 与 plan 3GiB 不一致应被拒: rc={rc} err={err_bad2[:300]}")
            srv.reset_requests()
            rc, out_apply, err, _ = invoke_cli([
                "apply", str(run3 / "plan.json"), "--config", str(cfg_path), "--yes",
                "--below-gib", "3", "--privacy",
            ])
            check(rc == 0 and "执行并复核通过" in out_apply
                  and "广告片段-001" not in out_apply and "广告推广" not in out_apply
                  and "/盘" not in out_apply and TOKEN not in out_apply,
                  f"apply --below-gib 3 隐私执行失败或泄露: rc={rc} err={err[:300]} out={out_apply[-500:]}")
            ex_summary = json.loads((run3 / "exec_summary.json").read_text(encoding="utf-8"))
            counts = ex_summary.get("counts") or {}
            check(ex_summary.get("errors") == []
                  and ex_summary.get("ad_excluded_trash_count") == 2
                  and ex_summary.get("ad_excluded_trash_done") == 2
                  and ex_summary.get("ad_excluded_trash_bytes") == 32 * MB
                  and ex_summary.get("below_threshold_trash_count") == 2
                  and ex_summary.get("below_threshold_trash_done") == 2
                  and ex_summary.get("below_threshold_trash_bytes") == 120 * MB
                  and counts.get("ad_excluded_trash_total") == 2
                  and counts.get("ad_excluded_trash_done") == 2
                  and counts.get("below_threshold_trash_total") == 2
                  and counts.get("below_threshold_trash_done") == 2
                  and counts.get("trash_total") == 4 and counts.get("trash_done") == 4
                  and counts.get("archive_files_done") == 1,
                  f"执行汇总广告/可选阈值统计异常: errors={ex_summary.get('errors')} "
                  f"ad={ex_summary.get('ad_excluded_trash_count')}/{ex_summary.get('ad_excluded_trash_done')} "
                  f"opt={ex_summary.get('below_threshold_trash_count')}/"
                  f"{ex_summary.get('below_threshold_trash_done')} counts={counts}")
            nodes = srv.snapshot_nodes()
            check("/盘/待整理/广告片段-001.mp4" not in nodes
                  and "/盘/待整理/广告推广 SUU-28 片段.mp4" not in nodes
                  and "/盘/待整理/MED-001.mp4" not in nodes
                  and "/盘/待整理/[失败-分辨率未知] FAIL-003.mp4" not in nodes
                  and not any(p.startswith("/盘/识别失败/") for p in nodes)
                  and "/盘/已整理/其他/BIG/BIG-002/BIG-002.mp4" in nodes,
                  f"执行后节点异常: {sorted(nodes)}")
            hist_apply = HistoryDB.open_existing(hist_path)
            try:
                check(hist_apply is not None and hist_apply.count() == 1,
                      f"仅大视频应写入历史库: {hist_apply.count() if hist_apply else None}")
            finally:
                if hist_apply is not None:
                    hist_apply.close()
            report_after = (run3 / "report.md").read_text(encoding="utf-8")
            check("广告小视频剔除（固定 50 MiB）：2/2" in report_after
                  and "低阈值剔除（可选阈值）：2/2" in report_after
                  and "33554432 B" in report_after
                  and "125829120 B" in report_after,
                  f"执行报告应分列广告/可选阈值完成统计: {report_after[-700:]}")

        # 5) organize --below-gib：内部 plan/apply 用同一覆盖值，不写配置
        org_files = {
            "/盘/待整理/广告片段-001.mp4": 10 * MB,
            "/盘/待整理/MED-001.mp4": 60 * MB,
            "/盘/待整理/BIG-002.mp4": 4 * GIB,
        }
        with FakeOpenListServer(files=org_files, dirs=["/盘/已整理"]) as srv2:
            cfg_org = base / "config_org.json"
            save_config_document(cfg_org, {
                "base_url": srv2.url, "token": TOKEN,
                "source_root": "/盘/待整理", "dest_root": "/盘/已整理",
                "failed_root": "", "history_db": "off", "spec_cache": "off",
                "probe_specs": False, "request_interval": 0.1, "workers": 1,
                "dir_settle_seconds": 0.0, "report_retention": 0, "ffprobe_path": "auto",
                "exclude_names": [], "runs_dir": str(base / "org_runs"),
            })
            rc, out_org, err, _ = invoke_cli([
                "organize", "--config", str(cfg_org), "--no-probe", "--below-gib", "3",
            ])
            nodes2 = srv2.snapshot_nodes()
            check(rc == 0 and "/盘/待整理/MED-001.mp4" not in nodes2
                  and "/盘/待整理/广告片段-001.mp4" not in nodes2
                  and "/盘/已整理/其他/BIG/BIG-002/BIG-002.mp4" in nodes2
                  and Config.load(str(cfg_org), use_env=False).threshold_bytes == 0,
                  f"organize --below-gib 3 应应用同一单次阈值且不写配置: rc={rc} err={err[:300]} "
                  f"nodes={sorted(nodes2)} cfg={Config.load(str(cfg_org), use_env=False).threshold_bytes}")
            rc, _, err, _ = invoke_cli([
                "organize", "--config", str(cfg_org), "--no-probe", "--below-gib", "-1",
            ])
            check(rc == 2 and "below-gib" in err, f"organize 非法 --below-gib 应报配置错误: rc={rc} {err[:200]}")

        # 6) config-init 新配置默认 0；已有显式值保留
        common = [
            "config-init", "--base-url", "http://127.0.0.1:5244", "--token", TOKEN,
            "--source-root", "/盘/源", "--dest-root", "/盘/目标", "--failed-root", "",
            "--history-db", str(base / "new_hist.sqlite3"), "--spec-cache", str(base / "new_spec.json"),
            "--ffprobe-path", "auto", "--report-retention", "0",
        ]
        new_cfg = base / "new_config.json"
        rc, out, err, _ = invoke_cli(common + ["--output", str(new_cfg)])
        raw_new = json.loads(new_cfg.read_text(encoding="utf-8")) if new_cfg.exists() else {}
        check(rc == 0 and raw_new.get("threshold_bytes") == 0
              and Config.load(str(new_cfg), use_env=False).threshold_bytes == 0,
              f"config-init 新建配置默认阈值应为 0: rc={rc} raw={raw_new.get('threshold_bytes')} err={err[:200]}")

        old_cfg = base / "old_val.json"
        save_config_document(old_cfg, {
            "base_url": "http://127.0.0.1:5244", "token": TOKEN,
            "source_root": "/盘/源", "dest_root": "/盘/目标", "failed_root": "",
            "history_db": "off", "spec_cache": "off", "probe_specs": False,
            "exclude_names": [], "threshold_bytes": 123456,
        })
        check(Config.load(str(old_cfg), use_env=False).threshold_bytes == 123456,
              "已有配置显式 threshold_bytes 加载应保留原值")
        rc, _, _, _ = invoke_cli([
            "config-init", "--output", str(old_cfg), "--base-url", "http://127.0.0.1:5244",
            "--token", TOKEN, "--source-root", "/盘/源", "--dest-root", "/盘/目标",
            "--failed-root", "", "--history-db", "off", "--spec-cache", "off",
            "--ffprobe-path", "auto", "--report-retention", "0", "--force",
        ])
        raw_old = json.loads(old_cfg.read_text(encoding="utf-8")) if old_cfg.exists() else {}
        check(rc == 0 and raw_old.get("threshold_bytes") == 123456,
              f"config-init --force 应保留已有显式 threshold_bytes: rc={rc} raw={raw_old.get('threshold_bytes')}")

        # 7) config-threshold：设置/关闭/互斥/非法值/保留其它字段与加密 token/备份/B 类静默
        ct_cfg = base / "ct_config.json"
        rc, _, err, _ = invoke_cli([
            "config-init", "--output", str(ct_cfg), "--base-url", "http://127.0.0.1:5244",
            "--token", TOKEN, "--source-root", "/盘/源", "--dest-root", "/盘/目标",
            "--failed-root", "", "--history-db", "off", "--spec-cache", "off",
            "--ffprobe-path", "auto", "--report-retention", "0",
        ])
        before_doc = json.loads(ct_cfg.read_text(encoding="utf-8")) if ct_cfg.exists() else {}
        check(rc == 0 and before_doc.get("threshold_bytes") == 0
              and "token_enc" in before_doc and "token" not in before_doc,
              f"config-init 应生成加密令牌且阈值 0: rc={rc} keys={sorted(before_doc)}")
        backups_before = set(base.glob("ct_config.json.bak_*"))
        rc, out_ct, err, _ = invoke_cli([
            "config-threshold", "--config", str(ct_cfg), "--below-gib", "3",
        ])
        after_doc = json.loads(ct_cfg.read_text(encoding="utf-8")) if ct_cfg.exists() else {}
        backups_after = set(base.glob("ct_config.json.bak_*"))
        check(rc == 0 and after_doc.get("threshold_bytes") == CONFIG_THRESHOLD
              and after_doc.get("token_enc") == before_doc.get("token_enc")
              and after_doc.get("base_url") == before_doc.get("base_url")
              and after_doc.get("source_root") == before_doc.get("source_root")
              and after_doc.get("dest_root") == before_doc.get("dest_root")
              and "已启用" in out_ct and "3.000 GiB" in out_ct and "备份" in out_ct
              and TOKEN not in out_ct
              and "任务总结报告" not in out_ct
              and len(backups_after - backups_before) == 1
              and not list((base / "runs" / "_summaries").glob("*config-threshold*")),
              f"config-threshold 设置异常: rc={rc} out={out_ct[:300]!r} err={err[:200]!r} "
              f"thr={after_doc.get('threshold_bytes')} backups={len(backups_after - backups_before)}")

        rc, out_ct2, err, _ = invoke_cli(["config-threshold", "--config", str(ct_cfg), "--off"])
        after_off = json.loads(ct_cfg.read_text(encoding="utf-8")) if ct_cfg.exists() else {}
        check(rc == 0 and after_off.get("threshold_bytes") == 0
              and after_off.get("token_enc") == before_doc.get("token_enc")
              and "已关闭" in out_ct2 and "任务总结报告" not in out_ct2
              and not list((base / "runs" / "_summaries").glob("*config-threshold*")),
              f"config-threshold --off 异常: rc={rc} thr={after_off.get('threshold_bytes')} out={out_ct2[:200]!r}")

        # 互斥 / 缺失 / 非法值（0、负数、非数字）均 ConfigError(rc=2)，不改文件
        snap_before_bad = ct_cfg.read_text(encoding="utf-8")
        bad_invocations = [
            ["config-threshold", "--config", str(ct_cfg)],
            ["config-threshold", "--config", str(ct_cfg), "--below-gib", "3", "--off"],
            ["config-threshold", "--config", str(ct_cfg), "--below-gib", "0"],
            ["config-threshold", "--config", str(ct_cfg), "--below-gib", "-1"],
            ["config-threshold", "--config", str(ct_cfg), "--below-gib", "abc"],
            ["config-threshold", "--config", str(ct_cfg), "--below-gib", "nan"],
            ["config-threshold", "--config", str(base / "no_such_cfg.json"), "--off"],
        ]
        for inv in bad_invocations:
            rc_b, out_b, err_b, _ = invoke_cli(inv)
            check(rc_b == 2 and "配置错误" in err_b and ct_cfg.read_text(encoding="utf-8") == snap_before_bad,
                  f"config-threshold 非法调用应报配置错误且不改文件: {inv[3:]} rc={rc_b} err={err_b[:200]!r}")

        # 8) config.example.json threshold_bytes 为 0
        example = Path(__file__).resolve().parents[2] / "config.example.json"
        if example.exists():
            ex_doc = json.loads(example.read_text(encoding="utf-8"))
            check(ex_doc.get("threshold_bytes") == 0, "config.example.json threshold_bytes 应为 0")
        else:
            check(False, f"未找到 config.example.json: {example}")
