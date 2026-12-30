"""离线自测：ffprobe 规格探测、本地限额 Range 代理与缓存。"""
from __future__ import annotations

import tempfile
import threading
from pathlib import Path

from ..config import Config
from ..history import HistoryDB
from ..planner import build_plan, classify_rows


def _run_spec_probe_test(check):
    """规格探测：命名顺序、分辨率映射、中文字幕宽松判定、缓存、Range 代理、计划接入。"""
    import http.server
    import re
    import socket
    import urllib.error
    import urllib.parse
    import urllib.request
    from concurrent.futures import ThreadPoolExecutor

    from ..naming import build_variant_key, format_target_name
    from ..probe import (
        LocalRangeProxy,
        ProbeError,
        ProbeLimits,
        SpecCache,
        apply_probe_entry,
        canonical_resolution_height,
        classify_resolution,
        classify_resolution_detail,
        make_unknown_entry,
        parse_ffprobe_json,
        probe_rows,
    )

    # --- 命名顺序 A：<number>[mosaic][-分辨率][-C][-cdN].<ext> ---
    check(format_target_name("ABC-123", ".mp4", ltx=True, resolution="4K", subtitle=True, part=2)
          == "ABC-123-LTX-4K-C-cd2.mp4", "命名顺序应为 LTX→4K→C→cd2")
    check(format_target_name("ABC-123", ".mp4", cracked=True, resolution="1080P", subtitle=True)
          == "ABC-123-破解-1080P-C.mp4", "破解属性应在分辨率前、C 在分辨率后")
    check(format_target_name("ABC-123", ".mp4", uncensored=True, resolution="8K", subtitle=True)
          == "ABC-123-无码-8K-C.mp4", "无码/8K/C 顺序异常")
    check(format_target_name("ABC-123", ".mp4", ltx=True, resolution=None, subtitle=True)
          == "ABC-123-LTX-C.mp4", "未知分辨率不应插入空段")
    check(build_variant_key("ABC-123", None, "", True, "1080P")
          != build_variant_key("ABC-123", None, "", True, "4K"),
          "不同分辨率应有不同 variant_key")

    # --- 分辨率映射（不做未知档：按标准像素几何中点归最近档，差距过大交人工）---
    for w, h, exp in [
        (7680, 4320, "8K"), (4320, 7680, "8K"), (5120, 2880, "4K"), (6144, 3160, "8K"),
        (3840, 2160, "4K"), (2160, 3840, "4K"), (4096, 2160, "4K"), (3840, 1600, "4K"),
        (3440, 1440, "4K"), (2880, 1620, "4K"), (2560, 1600, "1080P"),
        (1920, 1080, "1080P"), (1080, 1920, "1080P"), (1920, 1088, "1080P"),
        (2560, 1440, "1080P"), (1440, 2560, "1080P"), (1920, 800, "1080P"),
        (1600, 900, "1080P"), (1680, 1050, "1080P"), (2560, 1080, "1080P"),
        (1280, 720, "720P"), (720, 1280, "720P"), (1366, 768, "720P"),
        (1280, 544, "720P"), (1024, 768, "720P"), (1280, 800, "720P"),
        (1000, 1000, "720P"),
        (960, 540, ""), (1024, 576, ""), (854, 480, ""), (640, 360, ""),
        (3440, 1080, ""), (3840, 1200, ""), (0, 1080, ""), (None, None, ""),
    ]:
        got = classify_resolution(w, h)
        check(got == exp, f"分辨率映射异常 {w}x{h}: got={got!r} exp={exp!r}")
    check(classify_resolution_detail(854, 480) == ("", "below_720p_floor")
          and classify_resolution_detail(3440, 1080) == ("", "aspect_ratio_out_of_range")
          and classify_resolution_detail(2560, 1440) == ("1080P", "")
          and classify_resolution_detail(2880, 1620) == ("4K", "")
          and classify_resolution_detail(0, 1080) == ("", "invalid_dimensions"),
          "分辨率无法分档原因异常")
    check(canonical_resolution_height(1920, 1080) == 1080
          and canonical_resolution_height(1080, 1920) == 1080
          and canonical_resolution_height(3840, 2160) == 2160
          and canonical_resolution_height(0, 0) is None,
          "历史库规范分辨率高度异常")

    # --- ffprobe JSON 解析 + 中文字幕宽容规则 ---
    def probe_data(w=1920, h=1080, subs=None, hdr=False):
        streams = [{
            "index": 0, "codec_type": "video", "codec_name": "h264", "width": w, "height": h,
            "pix_fmt": "yuv420p", "r_frame_rate": "30000/1001", "avg_frame_rate": "30000/1001",
            "bit_rate": "800000",
            "color_transfer": "smpte2084" if hdr else "bt709",
            "color_primaries": "bt2020" if hdr else "bt709",
            "color_space": "bt2020nc" if hdr else "bt709",
            "side_data_list": [{"side_data_type": "Mastering display metadata"}] if hdr else [],
        }, {
            "index": 1, "codec_type": "audio", "codec_name": "aac", "channels": 2,
            "channel_layout": "stereo", "sample_rate": "48000", "tags": {"language": "jpn"},
        }]
        for i, tags in enumerate(subs or []):
            streams.append({"index": 2 + i, "codec_type": "subtitle", "codec_name": "mov_text", "tags": tags})
        return {
            "streams": streams,
            "format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2", "duration": "120.0",
                       "bit_rate": "1000000", "size": "15000000", "nb_streams": len(streams)},
        }

    p = parse_ffprobe_json(probe_data(1280, 720))
    check(p["resolution"] == "720P" and p["width"] == 1280 and p["height"] == 720
          and p["resolution_manual"] is False and p["resolution_reason"] == ""
          and p["subtitle_chinese"] is False and p["summary"]["fps"] == 29.97
          and p["summary"]["audio"][0]["sample_rate"] == "48000",
          f"基础 ffprobe 解析异常: {p.get('resolution')}/{p.get('subtitle_chinese')}")
    p_manual = parse_ffprobe_json(probe_data(854, 480))
    check(p_manual["resolution"] == "" and p_manual["resolution_manual"] is True
          and p_manual["resolution_reason"] == "below_720p_floor"
          and p_manual["width"] == 854 and p_manual["height"] == 480,
          f"低于 720P 下限应标人工判断: {p_manual}")

    p_hdr = parse_ffprobe_json(probe_data(3840, 2160, hdr=True))
    check(p_hdr["resolution"] == "4K" and p_hdr["summary"]["hdr"]["is_hdr"] is True
          and any("Mastering" in s for s in p_hdr["summary"]["hdr"]["signals"]),
          f"HDR 线索记录异常: {p_hdr['summary'].get('hdr')}")
    for tags, exp in [
        ({"language": "zh"}, True), ({"language": "chi"}, True), ({"language": "zho"}, True),
        ({"language": "zh-CN"}, True), ({"language": "und", "title": "简体中文"}, True),
        ({"language": "jpn", "title": "Japanese"}, False),
        ({"language": "und", "title": "Subtitle"}, False), ({}, False),
    ]:
        got = parse_ffprobe_json(probe_data(subs=[tags]))["subtitle_chinese"]
        check(got is exp, f"中文字幕判定异常 tags={tags}: got={got} exp={exp}")
    check(parse_ffprobe_json(probe_data(subs=[{"language": "jpn"}, {"language": "zho"}]))["subtitle_chinese"] is True,
          "多字幕轨中任一明确中文轨应判 True")
    try:
        parse_ffprobe_json({"streams": [{"codec_type": "audio"}], "format": {}})
        check(False, "无视频流应报错")
    except ProbeError:
        check(True, "无视频流已拒绝")
    try:
        parse_ffprobe_json({"streams": [{"codec_type": "video", "width": 0, "height": 0}], "format": {}})
        check(False, "无效宽高应报错")
    except ProbeError:
        check(True, "无效宽高已拒绝")

    # --- 缓存：路径+大小+修改时间；unknown 也命中、不重试 ---
    with tempfile.TemporaryDirectory() as td:
        cp = Path(td) / "spec_cache.json"
        c1 = SpecCache(str(cp), save_every=10)
        e_ok = {"schema": 2, "status": "ok", "resolution": "1080P",
                "resolution_manual": False, "resolution_reason": "", "resolution_height": 1080,
                "width": 1920, "height": 1080, "subtitle_chinese": True, "subtitle_evidence": ["language=chi"],
                "summary": {"fps": 30.0}, "error": None}
        e_unk = make_unknown_entry("probe_timeout")
        c1.set("/a.mp4", 100, "t1", e_ok)
        c1.set("/b.mp4", 200, "t2", e_unk)
        check(not cp.exists(), "save_every 未到不应立即写盘")
        c1.close()
        check(cp.exists(), "close 应写入 spec_cache.json")
        c2 = SpecCache(str(cp))
        check((c2.get("/a.mp4", 100, "t1") or {}).get("resolution") == "1080P"
              and (c2.get("/b.mp4", 200, "t2") or {}).get("status") == "unknown",
              "缓存按 路径+大小+修改时间 读取异常/no-retry unknown 未命中")
        check(c2.get("/a.mp4", 101, "t1") is None and c2.get("/a.mp4", 100, "t2") is None,
              "大小或修改时间变化应缓存未命中")
        c3 = SpecCache(str(Path(td) / "auto.json"), save_every=1)
        c3.set("/x.mp4", 1, "t", e_ok)
        check((Path(td) / "auto.json").exists(), "save_every=1 应立即落盘")

    # --- 计划接入、缓存复用、unknown 不重试、历史库分辨率优先 ---
    with tempfile.TemporaryDirectory() as td:
        cfg = Config(
            temp_root="/media", source_root="/media/待整理",
            dest_root="/media/已整理", failed_root="/media/识别失败",
            exclude_names=[], threshold_bytes=0, dir_settle_seconds=0.0,
        )
        snap = {
            "files": [
                {"path": "/media/待整理/ABC-123.mp4", "parent": "/media/待整理",
                 "name": "ABC-123.mp4", "size": 100, "rel_path": "ABC-123.mp4"},
                {"path": "/media/待整理/ABC-123-C.mp4", "parent": "/media/待整理",
                 "name": "ABC-123-C.mp4", "size": 90, "rel_path": "ABC-123-C.mp4"},
                {"path": "/media/待整理/ABC-456-破解.mp4", "parent": "/media/待整理",
                 "name": "ABC-456-破解.mp4", "size": 80, "rel_path": "ABC-456-破解.mp4"},
                {"path": "/media/待整理/ABC-789-流出.mp4", "parent": "/media/待整理",
                 "name": "ABC-789-流出.mp4", "size": 70, "rel_path": "ABC-789-流出.mp4"},
                {"path": "/media/待整理/notes.txt", "parent": "/media/待整理",
                 "name": "notes.txt", "size": 5, "rel_path": "notes.txt"},
            ],
            "source_dirs": [], "excluded_seen": [], "errors": [],
        }
        rows = classify_rows(snap, 0, cfg.to_public_dict())
        calls = []

        def fake_probe(row):
            calls.append(row["name"])
            if row["name"] == "ABC-123.mp4":
                return {"schema": 2, "status": "ok", "resolution": "1080P", "resolution_height": 1080,
                        "resolution_manual": False, "resolution_reason": "",
                        "width": 1920, "height": 1080, "subtitle_chinese": True,
                        "subtitle_evidence": ["language=chi"], "summary": {"fps": 30.0}, "error": None}
            if row["name"] == "ABC-123-C.mp4":
                return {"schema": 2, "status": "ok", "resolution": "4K", "resolution_height": 2160,
                        "resolution_manual": False, "resolution_reason": "",
                        "width": 3840, "height": 2160, "subtitle_chinese": False,
                        "subtitle_evidence": [], "summary": {"fps": 24.0}, "error": None}
            return {"schema": 2, "status": "ok", "resolution": "1080P", "resolution_height": 1080,
                    "resolution_manual": False, "resolution_reason": "",
                    "width": 1920, "height": 1080, "subtitle_chinese": False,
                    "subtitle_evidence": [], "summary": {"fps": 24.0}, "error": None}

        sp = Path(td) / "spec.json"
        cache = SpecCache(str(sp))
        summary = probe_rows(rows, None, cfg, cache=cache, probe_fn=fake_probe)
        by_name = {r["name"]: r for r in rows}
        check(summary["candidates"] == 4 and summary["probed"] == 4 and summary["ok"] == 4
              and summary["resolution_counts"] == {"1080P": 3, "4K": 1}
              and summary["resolution_manual"] == 0
              and summary["subtitle_embedded_added"] == 1 and summary["subtitle_from_name"] == 1
              and summary["subtitle_total"] == 2,
              f"探测汇总异常: {summary}")
        check(calls == ["ABC-123.mp4", "ABC-123-C.mp4", "ABC-456-破解.mp4", "ABC-789-流出.mp4"],
              f"只应串行探测计入的带番号视频候选: {calls}")
        r1 = by_name["ABC-123.mp4"]
        check(r1["target_name"] == "ABC-123-1080P-C.mp4" and r1["subtitle"] is True
              and r1["subtitle_source"] == "embedded" and r1["variant_key"] == "ABC-123|||-C|1080P"
              and r1["folder_rel"] == "其他/ABC/ABC-123-C"
              and r1["target_path"] == "/media/已整理/其他/ABC/ABC-123-C/ABC-123-1080P-C.mp4",
              f"内封中文字幕+分辨率命名异常: {r1.get('target_name')}/{r1.get('variant_key')}/{r1.get('folder_rel')}")
        r2 = by_name["ABC-123-C.mp4"]
        check(r2["target_name"] == "ABC-123-4K-C.mp4" and r2["subtitle_source"] == "name"
              and r2["subtitle_evidence"] == [],
              f"原文件名已有 C 应只取分辨率且保留 C: {r2.get('target_name')}/{r2.get('subtitle_source')}")
        r3 = by_name["ABC-456-破解.mp4"]
        check(r3["target_name"] == "ABC-456-破解-1080P.mp4" and r3["resolution"] == "1080P"
              and r3["resolution_height"] == 1080 and r3["width"] == 1920 and r3["height"] == 1080
              and r3["action"] is None and r3["reason"] is None,
              f"有效档位应进目标名并保留归档资格: {r3.get('target_name')}/{r3.get('action')}")
        r4 = by_name["ABC-789-流出.mp4"]
        check(r4.get("probe_status") == "ok" and r4["target_name"] == "ABC-789-流出-1080P.mp4"
              and r4["folder_rel"] == "其他/ABC/ABC-789-流出" and r4["action"] is None,
              "流出应作为正常版本探测并保留 -流出 字段")
        check(sp.exists(), "probe_rows 结束应保存缓存")

        # 第二次同源：全部命中缓存，不再调用探测函数
        rows2 = classify_rows(snap, 0, cfg.to_public_dict())
        cache2 = SpecCache(str(sp))
        def no_probe(_row):
            raise AssertionError("缓存命中不应再次探测")
        s2 = probe_rows(rows2, None, cfg, cache=cache2, probe_fn=no_probe)
        check(s2["cache_hits"] == 4 and s2["probed"] == 0 and s2["ok"] == 4,
              f"二次运行应全部命中缓存: {s2}")
        check({r["name"]: r["target_name"] for r in rows2}["ABC-123.mp4"] == "ABC-123-1080P-C.mp4",
              "缓存复用后目标名应一致")

        # unknown 缓存不重试；文件名已有 C 时失败也保留 C
        snap_u = {
            "files": [
                {"path": "/media/待整理/ABC-999.mp4", "parent": "/media/待整理",
                 "name": "ABC-999.mp4", "size": 10, "rel_path": "ABC-999.mp4"},
                {"path": "/media/待整理/ABC-888-C.mp4", "parent": "/media/待整理",
                 "name": "ABC-888-C.mp4", "size": 11, "rel_path": "ABC-888-C.mp4"},
            ], "source_dirs": [], "excluded_seen": [], "errors": [],
        }
        cache_u_path = Path(td) / "unknown.json"
        u_calls = []
        def fake_unknown(row):
            u_calls.append(row["name"])
            return make_unknown_entry("probe_timeout")
        rows_u = classify_rows(snap_u, 0, cfg.to_public_dict())
        su1 = probe_rows(rows_u, None, cfg, cache=SpecCache(str(cache_u_path)), probe_fn=fake_unknown)
        by_u = {r["name"]: r for r in rows_u}
        check(su1["unknown"] == 2 and by_u["ABC-999.mp4"]["probe_status"] == "unknown"
              and by_u["ABC-999.mp4"]["target_name"] == "ABC-999.mp4"
              and by_u["ABC-999.mp4"]["action"] == "hold"
              and by_u["ABC-999.mp4"]["reason"] == "probe_timeout"
              and by_u["ABC-999.mp4"]["probe_error_kind"] == "probe_timeout"
              and by_u["ABC-888-C.mp4"]["target_name"] == "ABC-888-C.mp4"
              and by_u["ABC-888-C.mp4"]["action"] == "hold"
              and by_u["ABC-888-C.mp4"]["reason"] == "probe_timeout"
              and by_u["ABC-888-C.mp4"]["probe_error_kind"] == "probe_timeout",
              f"探测超时应不输出分辨率/保留原 C/标 hold 并归因 probe_timeout: {su1}")
        rows_u2 = classify_rows(snap_u, 0, cfg.to_public_dict())
        su2 = probe_rows(rows_u2, None, cfg, cache=SpecCache(str(cache_u_path)), probe_fn=fake_unknown)
        check(su2["cache_hits"] == 2 and su2["probed"] == 0 and su2["cache_unknown_hits"] == 2
              and len(u_calls) == 2,
              f"unknown 应缓存命中不重试: {su2}/{u_calls}")

        # 分辨率无法稳定归入四档：不做未知档，转 hold 人工复核（不参与归档/重复回收）
        snap_m = {
            "files": [
                {"path": "/media/待整理/ABC-321-破解.mp4", "parent": "/media/待整理",
                 "name": "ABC-321-破解.mp4", "size": 20, "rel_path": "ABC-321-破解.mp4"},
                {"path": "/media/待整理/ABC-322.mp4", "parent": "/media/待整理",
                 "name": "ABC-322.mp4", "size": 21, "rel_path": "ABC-322.mp4"},
            ], "source_dirs": [], "excluded_seen": [], "errors": [],
        }
        def fake_manual(row):
            if row["name"].startswith("ABC-321"):
                return {"schema": 2, "status": "ok", "resolution": "", "resolution_manual": True,
                        "resolution_reason": "below_720p_floor", "resolution_height": 480,
                        "width": 854, "height": 480, "subtitle_chinese": False,
                        "subtitle_evidence": [], "summary": {"fps": 30.0}, "error": None}
            return {"schema": 2, "status": "ok", "resolution": "", "resolution_manual": True,
                    "resolution_reason": "aspect_ratio_out_of_range", "resolution_height": 1080,
                    "width": 3440, "height": 1080, "subtitle_chinese": False,
                    "subtitle_evidence": [], "summary": {"fps": 30.0}, "error": None}
        rows_m = classify_rows(snap_m, 0, cfg.to_public_dict())
        sm = probe_rows(rows_m, None, cfg, probe_fn=fake_manual)
        by_m = {r["name"]: r for r in rows_m}
        check(sm["resolution_manual"] == 2 and sm["resolution_counts"].get("manual") == 2
              and by_m["ABC-321-破解.mp4"]["resolution_manual"] is True
              and by_m["ABC-321-破解.mp4"]["action"] == "hold"
              and by_m["ABC-321-破解.mp4"]["reason"] == "resolution_manual_review"
              and by_m["ABC-321-破解.mp4"]["resolution_reason"] == "below_720p_floor"
              and by_m["ABC-321-破解.mp4"]["width"] == 854 and by_m["ABC-321-破解.mp4"]["height"] == 480
              and by_m["ABC-322.mp4"]["resolution_reason"] == "aspect_ratio_out_of_range"
              and by_m["ABC-322.mp4"]["action"] == "hold",
              f"无法分档应标 hold 交人工且不输出未知档: {sm}/{by_m}")
        plan_m = build_plan({"files": snap_m["files"], "source_dirs": [], "excluded_seen": [], "errors": []},
                            {"parents": {}}, 0, {}, cfg.to_public_dict(), rows=rows_m)
        check(plan_m["summary"]["hold_count"] == 0 and plan_m["summary"].get("failed_count") == 2
              and plan_m["summary"].get("failed_reasons", {}).get("resolution_manual_review") == 2
              and plan_m["summary"]["archive_count"] == 0 and plan_m["summary"]["trash_count"] == 0
              and all(r["action"] == "failed" and r.get("failed_target_path", "").startswith(plan_m["failed_root"] + "/")
                      for r in plan_m["rows"]),
              f"无法分档应转入识别失败目录: {plan_m['summary']}")

        # 历史库分辨率优先：1080P 9000B < 2160p 1000B；分辨率相同时才比字节
        db = HistoryDB(Path(td) / "h.sqlite3")
        base_row = dict(r3)
        base_row.update({"number": "ABC-555", "extra": None, "part": None, "mosaic": "", "subtitle": False,
                         "version_tier": 1, "version_label": "youma", "attributes": {},
                         "resolution": "4K", "resolution_height": 2160, "size": 1000,
                         "variant_key": "ABC-555||||"})
        check(db.record_success(base_row, "/media/已整理/其他/ABC/ABC-555/ABC-555-4K.mp4") == "inserted",
              "含分辨率基线入库失败")
        snap_h = {
            "files": [
                {"path": "/media/待整理/ABC-555.mp4", "parent": "/media/待整理",
                 "name": "ABC-555.mp4", "size": 9000, "rel_path": "ABC-555.mp4"},
            ], "source_dirs": [], "excluded_seen": [], "errors": [],
        }
        rows_h = classify_rows(snap_h, 0, cfg.to_public_dict())
        hrow = rows_h[0]
        apply_probe_entry(hrow, {"status": "ok", "resolution": "1080P", "resolution_height": 1080,
                                 "width": 1920, "height": 1080, "subtitle_chinese": False,
                                 "subtitle_evidence": [], "summary": {}},
                          "/media/已整理")
        plan_h = build_plan({"files": snap_h["files"], "source_dirs": [], "excluded_seen": [], "errors": []},
                            {"parents": {}}, 0, {}, cfg.to_public_dict(), history_db=db, rows=rows_h)
        check(plan_h["rows"][0]["action"] == "trash" and plan_h["rows"][0]["reason"] == "history_lower_spec"
              and plan_h["rows"][0]["history_guard"].get("best_resolution_height") == 2160,
              f"1080P 候选即使字节更大也应被历史库 4K 判较差入回收站: {plan_h['rows'][0].get('action')}/{plan_h['rows'][0].get('history_guard')}")
        db.close()

    # --- 本地限额 Range 代理（内存上游 + 假客户端，不访问云盘/不依赖 ffprobe）---
    data = bytes((i * 7 + 3) % 256 for i in range(100_000))

    class _Upstream(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        def log_message(self, fmt, *args):
            return
        def do_GET(self):
            rng = self.headers.get("Range") or ""
            if rng.startswith("bytes="):
                spec = rng[6:].split(",", 1)[0]
                s, e = spec.split("-", 1)
                if s == "":
                    n = int(e)
                    start, end = max(0, len(data) - n), len(data) - 1
                else:
                    start = int(s)
                    end = min(int(e) if e else len(data) - 1, len(data) - 1)
                if start >= len(data):
                    self.send_response(416)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                chunk = data[start:end + 1]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
                self.send_header("Content-Length", str(len(chunk)))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()
                self.wfile.write(chunk)
            else:
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

    upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
    upstream.daemon_threads = True
    up_port = upstream.server_address[1]
    threading.Thread(target=upstream.serve_forever, daemon=True).start()

    def fetch(url, range_header=None):
        req = urllib.request.Request(url, headers={"Range": range_header} if range_header else {})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as exc:
            body = exc.read()
            return exc.code, dict(exc.headers or {}), body

    try:
        # 代理 1：验首段限额、续段限额、剩余预算截短、预算耗尽
        lim1 = ProbeLimits(total_timeout=10, byte_budget=8192, max_range_bytes=4096,
                           first_range_cap=2048, max_requests=10)
        p1 = LocalRangeProxy(f"http://127.0.0.1:{up_port}/f", size=len(data), limits=lim1)
        with p1:
            st, hd, body = fetch(p1.file_url, "bytes=0-")
            check(st == 206 and hd.get("Content-Range") == f"bytes 0-2047/{len(data)}" and body == data[:2048],
                  f"首段开放式 Range 应限额 2048: {st}/{hd.get('Content-Range')}/{len(body)}")
            st, hd, body = fetch(p1.file_url, "bytes=50000-")
            check(st == 206 and hd.get("Content-Range") == f"bytes 50000-54095/{len(data)}"
                  and body == data[50000:54096],
                  f"续段开放式 Range 应限额 4096: {st}/{hd.get('Content-Range')}/{len(body)}")
            st, hd, body = fetch(p1.file_url, "bytes=90000-")
            check(st == 206 and hd.get("Content-Range") == f"bytes 90000-92047/{len(data)}"
                  and body == data[90000:92048],
                  f"剩余预算应截短 Range 到 2048: {st}/{hd.get('Content-Range')}/{len(body)}")
            st, hd, body = fetch(p1.file_url, "bytes=0-")
            check(st == 503 and p1.stats()["budget_exhausted"] is True and p1.stats()["bytes_used"] == 8192,
                  f"字节预算耗尽应返回 503 且不再取流: {st}/{p1.stats()}")
            check(p1.stats()["upstream_requests"] == 3 and p1.stats()["requests"] == 4,
                  f"Range 请求计数异常: {p1.stats()}")
            st, _, _ = fetch(p1.file_url.replace(p1.local_token, "wrong-token"))
            check(st == 403, f"错误本地 token 应 403: {st}")

        # 代理 2：HEAD、suffix Range、416、limiter 节奏
        class _Limiter:
            def __init__(self): self.waits = 0
            def wait(self): self.waits += 1
        limiter = _Limiter()
        lim2 = ProbeLimits(total_timeout=10, byte_budget=100_000, max_range_bytes=4096,
                           first_range_cap=2048, max_requests=10)
        p2 = LocalRangeProxy(f"http://127.0.0.1:{up_port}/f", size=len(data), limits=lim2, limiter=limiter)
        with p2:
            req = urllib.request.Request(p2.file_url, method="HEAD")
            with urllib.request.urlopen(req, timeout=5) as resp:
                check(resp.status == 200 and resp.headers.get("Content-Length") == str(len(data))
                      and resp.headers.get("Accept-Ranges") == "bytes",
                      f"HEAD 头信息异常: {resp.status}/{resp.headers.get('Content-Length')}")
            st, hd, body = fetch(p2.file_url, "bytes=-500")
            check(st == 206 and hd.get("Content-Range") == f"bytes {len(data)-500}-{len(data)-1}/{len(data)}"
                  and body == data[-500:], f"suffix Range 异常: {st}/{hd.get('Content-Range')}/{len(body)}")
            st, hd, body = fetch(p2.file_url, f"bytes={len(data)}-")
            check(st == 416, f"超界 Range 应 416: {st}")
            check(limiter.waits == p2.stats()["upstream_requests"] == 1,
                  f"上游 Range 应服从 limiter 节奏: waits={limiter.waits}/up={p2.stats()['upstream_requests']}")

        # --- 回归：206 响应头发出前已按 Content-Length 原子预占预算 ---
        # 慢速上游在发完响应头后先卡住再发 body：旧实现此时 bytes_used 仍是 0，新实现必须已预占。
        gate = threading.Event()

        class _SlowUpstream(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                rng = self.headers.get("Range") or ""
                spec = rng[6:].split(",", 1)[0] if rng.startswith("bytes=") else "0-"
                s_txt, e_txt = spec.split("-", 1)
                s = int(s_txt or 0)
                e = min(int(e_txt) if e_txt else len(data) - 1, len(data) - 1)
                chunk = data[s:e + 1]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {s}-{e}/{len(data)}")
                self.send_header("Content-Length", str(len(chunk)))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()
                gate.wait(5)
                try:
                    self.wfile.write(chunk)
                except Exception:
                    pass

        slow_upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _SlowUpstream)
        slow_upstream.daemon_threads = True
        slow_port = slow_upstream.server_address[1]
        threading.Thread(target=slow_upstream.serve_forever, daemon=True).start()
        try:
            lim3 = ProbeLimits(total_timeout=10, byte_budget=8192, max_range_bytes=4096,
                               first_range_cap=2048, max_requests=10)
            p3 = LocalRangeProxy(f"http://127.0.0.1:{slow_port}/f", size=len(data), limits=lim3)
            with p3:
                u3 = urllib.parse.urlsplit(p3.file_url)
                sock = socket.create_connection((u3.hostname, u3.port), timeout=5)
                try:
                    sock.sendall((
                        f"GET {u3.path} HTTP/1.1\r\nHost: {u3.hostname}:{u3.port}\r\n"
                        "Range: bytes=0-\r\nConnection: close\r\n\r\n"
                    ).encode("ascii"))
                    raw = b""
                    while b"\r\n\r\n" not in raw:
                        part = sock.recv(1024)
                        if not part:
                            break
                        raw += part
                    head, _, rest = raw.partition(b"\r\n\r\n")
                    head_lines = head.decode("latin-1").split("\r\n")
                    status_code = int(head_lines[0].split()[1]) if len(head_lines[0].split()) > 1 else 0
                    head_map = {}
                    for line in head_lines[1:]:
                        if ":" in line:
                            k, v = line.split(":", 1)
                            head_map[k.strip().lower()] = v.strip()
                    clen = int(head_map.get("content-length") or 0)
                    # 尚未读取任何 body 字节：预占必须已生效（旧实现此处 bytes_used == 0）。
                    check(status_code == 206 and clen == 2048 and p3.stats()["bytes_used"] >= clen,
                          f"206 响应头发出前应按 Content-Length 预占预算: {status_code}/{clen}/{p3.stats()}")
                    gate.set()
                    body = rest
                    while len(body) < clen:
                        part = sock.recv(clen - len(body))
                        if not part:
                            break
                        body += part
                    check(len(body) == clen and body == data[:clen]
                          and p3.stats()["bytes_used"] == clen and p3.stats()["budget_exhausted"] is False,
                          f"预占后应写满 Content-Length 且不重复记账: {len(body)}/{clen}/{p3.stats()}")
                finally:
                    gate.set()
                    sock.close()
        finally:
            gate.set()
            slow_upstream.shutdown()
            slow_upstream.server_close()

        # --- 回归：紧预算下并发/快速连发 Range 请求不得因预算竞态中途断流 ---
        # 允许：干净 206（body 长度/内容与 Content-Length、Content-Range 一致）或干净 503/416；
        # 不允许：IncompleteRead 等异常、半截 body、错误状态码或 bytes_used 超预算。
        conc_ranges = ("bytes=0-", "bytes=50000-", "bytes=90000-", "bytes=0-")
        for round_idx in range(12):
            lim_c = ProbeLimits(total_timeout=10, byte_budget=8192, max_range_bytes=4096,
                                first_range_cap=2048, max_requests=16)
            pc = LocalRangeProxy(f"http://127.0.0.1:{up_port}/f", size=len(data), limits=lim_c)
            problems: list[str] = []
            with pc:
                def _one(range_header):
                    st, hd, body = fetch(pc.file_url, range_header)
                    return range_header, st, hd, body

                with ThreadPoolExecutor(max_workers=4) as pool:
                    futures = [pool.submit(_one, rh) for rh in conc_ranges]
                    for fut in futures:
                        try:
                            rh, st, hd, body = fut.result(timeout=10)
                        except Exception as exc:
                            problems.append(f"{rh}:{type(exc).__name__}:{str(exc)[:80]}")
                            continue
                        if st == 206:
                            clen = int(hd.get("Content-Length") or -1)
                            m = re.match(r"bytes\s+(\d+)-(\d+)/(\d+)",
                                         str(hd.get("Content-Range") or ""))
                            if not m:
                                problems.append(f"{rh}:206 缺少合法 Content-Range: {hd.get('Content-Range')}")
                                continue
                            s, e = int(m.group(1)), int(m.group(2))
                            if not (len(body) == clen == e - s + 1 and body == data[s:e + 1]):
                                problems.append(
                                    f"{rh}:206 body 不完整 len={len(body)} clen={clen} 声明={e - s + 1}")
                        elif st not in (503, 416):
                            problems.append(f"{rh}:意外状态码 {st}")
            stats_c = pc.stats()
            check(not problems and stats_c["bytes_used"] <= lim_c.byte_budget and not stats_c["errors"],
                  f"第 {round_idx + 1} 轮并发 Range 请求出现断流/超预算: {problems[:3]}/{stats_c}")
    finally:
        upstream.shutdown()
        upstream.server_close()


def _run_ffprobe_resolution_test(check):
    """ffprobe 解析策略：显式 > 系统 PATH > 内置兜底，校验规则与本地 Range 代理不变量。"""
    import os
    import subprocess

    from .. import cli
    from .. import probe as probe_mod
    from ..config import FFPROBE_AUTO, ConfigError, normalize_ffprobe_path, save_config_document
    from ..ffprobe import (
        SOURCE_BUNDLED,
        SOURCE_EXPLICIT,
        SOURCE_SYSTEM,
        resolve_ffprobe,
        validate_ffprobe_candidate,
    )

    class _Proc:
        def __init__(self, returncode=0, stdout="", stderr=""):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    def _runner(version_rc=0, version_out="ffprobe version 8.1.2 Copyright (c) test\n",
                proto_rc=0, proto_out="Supported file protocols:\nInput:\n  file\n  http\n  https\nOutput:\n  file\n"):
        calls = []

        def run(cmd, timeout):
            calls.append((list(cmd), timeout))
            if cmd[-1] == "-version":
                return _Proc(version_rc, version_out, "")
            if cmd[-1] == "-protocols":
                return _Proc(proto_rc, proto_out, "")
            raise AssertionError(f"unexpected ffprobe probe args: {cmd}")

        return run, calls

    # --- 配置标准化：auto/旧内置引用统一保持 auto，不在加载期固化成本地路径 ---
    for raw in ("auto", "bundled", "default", "tools/ffprobe/ffprobe", "tools/ffprobe/ffprobe.exe"):
        check(normalize_ffprobe_path(raw) == FFPROBE_AUTO, f"ffprobe 引用应统一为 auto: {raw}")
    cfg_auto = Config(
        source_root="/盘/待整理", dest_root="/盘/已整理", ffprobe_path="auto",
        history_db="off", spec_cache="off",
    )
    check(cfg_auto.ffprobe_path == FFPROBE_AUTO, "Config.__post_init__ 应保留 auto 语义而不是提前固化路径")
    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "config.json"
        doc = {
            "source_root": "/盘/待整理", "dest_root": "/盘/已整理", "failed_root": "",
            "history_db": "off", "spec_cache": "off",
        }
        save_config_document(cfg_path, doc)
        cfg_loaded = Config.load(str(cfg_path), use_env=False)
        check(cfg_loaded.ffprobe_path == FFPROBE_AUTO, "配置文件缺省 ffprobe_path 时默认应为 auto")
        cfg_explicit = Config(
            source_root="/盘/待整理", dest_root="/盘/已整理", ffprobe_path="/opt/custom/ffprobe",
            history_db="off", spec_cache="off",
        )
        check(cfg_explicit.ffprobe_path == "/opt/custom/ffprobe", "显式 ffprobe_path 应原样保留")

    # --- 单个候选校验：存在性、-version、-protocols http；不能只靠 which ---
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        missing = base / "missing_ffprobe"
        ok, reason, _ = validate_ffprobe_candidate(str(missing))
        check(not ok and "不存在" in reason, f"不存在的 ffprobe 应校验失败: {ok}/{reason}")
        adir = base / "ffprobe_dir"
        adir.mkdir()
        ok, reason, _ = validate_ffprobe_candidate(str(adir))
        check(not ok and "不是普通文件" in reason, f"目录不是 ffprobe 可执行文件: {ok}/{reason}")
        fake = base / "ffprobe_fake"
        fake.write_text("not a real executable", encoding="utf-8")
        if os.name == "posix":
            os.chmod(fake, 0o755)
        run_ok, calls_ok = _runner()
        ok, reason, version = validate_ffprobe_candidate(str(fake), timeout=2, runner=run_ok)
        check(ok and reason == "" and version == "ffprobe 8.1.2"
              and calls_ok[0][0] == [str(fake), "-version"]
              and calls_ok[1][0] == [str(fake), "-protocols"]
              and calls_ok[0][1] == 2,
              f"合规 ffprobe 应通过 -version/-protocols 校验: {ok}/{reason}/{version}/{calls_ok}")

        run_badver, calls_badver = _runner(version_rc=1)
        ok, reason, _ = validate_ffprobe_candidate(str(fake), runner=run_badver)
        check(not ok and "退出码 1" in reason and len(calls_badver) == 1,
              f"-version 失败应直接判不可用且不再跑 -protocols: {ok}/{reason}/{calls_badver}")
        run_notfp, _ = _runner(version_out="hello world\n")
        ok, reason, _ = validate_ffprobe_candidate(str(fake), runner=run_notfp)
        check(not ok and "不是 ffprobe" in reason, f"非 ffprobe 程序应被拒绝: {ok}/{reason}")

        no_http_out = "Supported file protocols:\nInput:\n  file\n  https\nOutput:\n  file\n"
        run_nohttp, _ = _runner(proto_out=no_http_out)
        ok, reason, _ = validate_ffprobe_candidate(str(fake), runner=run_nohttp)
        check(not ok and "http" in reason and "不支持" in reason,
              f"不支持 http 协议的系统 ffprobe 应校验失败: {ok}/{reason}")
        run_badproto, _ = _runner(proto_rc=2)
        ok, reason, _ = validate_ffprobe_candidate(str(fake), runner=run_badproto)
        check(not ok and "退出码 2" in reason, f"-protocols 非零退出应判不可用: {ok}/{reason}")

        def timeout_runner(cmd, timeout):
            raise subprocess.TimeoutExpired(cmd, timeout)

        ok, reason, _ = validate_ffprobe_candidate(str(fake), runner=timeout_runner)
        check(not ok and "超时" in reason, f"校验超时应判不可用: {ok}/{reason}")

        if os.name == "posix":
            noexec = base / "ffprobe_noexec"
            noexec.write_text("x", encoding="utf-8")
            os.chmod(noexec, 0o644)
            run_noexec, calls_noexec = _runner()
            ok, reason, _ = validate_ffprobe_candidate(str(noexec), runner=run_noexec)
            check(not ok and "可执行权限" in reason and calls_noexec == [],
                  f"POSIX 缺少可执行权限应直接拒绝: {ok}/{reason}/{calls_noexec}")
        else:
            check(True, "Windows 不依赖 POSIX 可执行位（沿用 -version/-protocols 校验）")

    # --- auto 解析：系统可用优先；系统候选任何校验失败都回退内置 ---
    def ok_validator(path):
        return True, "", "ffprobe 9.9"

    with tempfile.TemporaryDirectory() as td:
        tbase = Path(td)
        sys_fake = str(tbase / "sys" / "ffprobe")
        bundle_fake = str(tbase / "bundle" / "ffprobe")
        explicit_fake = str(tbase / "custom" / "ffprobe")
        explicit_missing = str(tbase / "custom" / "missing-ffprobe")

        res = resolve_ffprobe(
            "auto", which=lambda name: sys_fake if name == "ffprobe" else None,
            validator=ok_validator, bundled_path=bundle_fake,
        )
        check(res.ok and res.source == SOURCE_SYSTEM and Path(res.path) == Path(sys_fake)
              and len(res.attempts) == 1 and res.attempts[0].ok,
              f"auto 在系统 ffprobe 可用时应优先选系统版: {res}")

        for fail_reason in ("路径不存在", "缺少可执行权限", "ffprobe -version 退出码 1",
                            "不支持 http 协议（无法配合本地 Range 代理）"):
            seen = []

            def fallback_validator(path, _reason=fail_reason):
                seen.append(path)
                if Path(path) == Path(sys_fake):
                    return False, _reason, ""
                return True, "", "ffprobe 8.1.2"

            res = resolve_ffprobe(
                "auto", which=lambda name: sys_fake,
                validator=fallback_validator, bundled_path=bundle_fake,
            )
            check(res.ok and res.source == SOURCE_BUNDLED and Path(res.path) == Path(bundle_fake)
                  and len(res.attempts) == 2 and not res.attempts[0].ok
                  and res.attempts[0].reason == fail_reason
                  and [Path(p) for p in seen] == [Path(sys_fake), Path(bundle_fake)],
                  f"系统候选失败（{fail_reason}）应回退内置版: {res}")
            check("系统候选未采用" in res.detail() and sys_fake in res.detail(),
                  f"回退内置时 doctor 详情应说明系统候选未采用原因: {res.detail()}")

        def path_only_bundle_validator(path):
            if Path(path) == Path(bundle_fake):
                return True, "", "ffprobe 8.1.2"
            return False, "路径不存在", ""

        res = resolve_ffprobe(
            "auto", which=lambda name: None,
            validator=path_only_bundle_validator, bundled_path=bundle_fake,
        )
        check(res.ok and res.source == SOURCE_BUNDLED
              and res.attempts[0].source == SOURCE_SYSTEM and not res.attempts[0].ok
              and "未找到" in res.attempts[0].reason,
              f"系统 PATH 无 ffprobe 时应回退内置: {res}")

        res = resolve_ffprobe(
            "auto", which=lambda name: sys_fake,
            validator=lambda path: (False, "路径不存在", ""), bundled_path=bundle_fake,
        )
        check(not res.ok and res.error_kind == "auto" and len(res.attempts) == 2
              and "系统与内置 ffprobe 均不可用" in res.error_message()
              and sys_fake in res.error_message() and bundle_fake in res.error_message()
              and "未找到" in res.privacy_detail(),
              f"系统与内置均不可用时应给出候选与原因: {res.error_message()}")

        # --- 显式配置：最高优先级；不可用时直接报错，不回退其他版本 ---
        def explicit_validator(path):
            if Path(path) == Path(explicit_fake):
                return True, "", "ffprobe custom"
            return False, "路径不存在", ""

        res = resolve_ffprobe(
            explicit_fake, which=lambda name: bundle_fake,
            validator=explicit_validator, bundled_path=bundle_fake,
        )
        check(res.ok and res.source == SOURCE_EXPLICIT and Path(res.path) == Path(explicit_fake),
              f"显式 ffprobe 可用时优先使用显式配置: {res}")

        explicit_seen = []

        def bad_explicit(path):
            explicit_seen.append(path)
            return False, "路径不存在", ""

        res = resolve_ffprobe(
            explicit_missing, which=lambda name: bundle_fake,
            validator=bad_explicit, bundled_path=bundle_fake,
        )
        check(not res.ok and res.error_kind == "explicit"
              and [Path(p) for p in explicit_seen] == [Path(explicit_missing)]
              and len(res.attempts) == 1 and res.attempts[0].source == SOURCE_EXPLICIT
              and "不会回退" in res.error_message(),
              f"显式 ffprobe 无效时必须直接报错且不回退: {res}/{explicit_seen}")

        res = resolve_ffprobe("", validator=ok_validator)
        check(not res.ok and res.error_kind == "empty" and "未配置 ffprobe_path" in res.error_message(),
              "空 ffprobe_path 应报未配置")

        root = tbase / "proj"
        cand = root / "bin" / "ffprobe"
        cand.parent.mkdir(parents=True)
        cand.write_text("x", encoding="utf-8")
        res = resolve_ffprobe(
            "bin/ffprobe", project_root=root, validator=lambda path: (True, "", "ffprobe 8.1.2"),
            bundled_path=bundle_fake,
        )
        check(res.ok and res.source == SOURCE_EXPLICIT and Path(res.path) == cand.resolve(),
              f"显式相对路径应相对项目根解析: {res.path} / {cand.resolve()}")

        res = resolve_ffprobe(
            "ffprobe-custom", which=lambda name: sys_fake,
            validator=lambda path: (True, "", "ffprobe 8.1.2"), bundled_path=bundle_fake,
        )
        check(res.ok and res.source == SOURCE_EXPLICIT and Path(res.path) == Path(sys_fake),
              f"显式命令名应通过 PATH 解析: {res}")

    # --- 预检/doctor 对不可用候选的报错语义 ---
    bad = resolve_ffprobe(
        "auto", which=lambda name: "/sys/bin/ffprobe",
        validator=lambda path: (False, "路径不存在", ""), bundled_path="/bundle/ffprobe",
    )
    orig_resolver = cli.resolve_ffprobe

    def fake_cli_resolve(value):
        return bad

    cli.resolve_ffprobe = fake_cli_resolve
    try:
        cfg_bad = Config(
            source_root="/盘/待整理", dest_root="/盘/已整理", ffprobe_path="auto",
            history_db="off", spec_cache="off",
        )
        try:
            cli._resolve_ffprobe(cfg_bad)
            check(False, "预检在 ffprobe 不可用时应抛 ConfigError")
        except ConfigError as exc:
            check("系统与内置 ffprobe 均不可用" in str(exc), f"预检报错应列出候选原因: {exc}")
        dok, detail, priv = cli._resolve_ffprobe_for_doctor(cfg_bad)
        check(dok is False and "系统与内置 ffprobe 均不可用" in detail and "路径" not in priv,
              f"doctor 应报告 ffprobe 不可用且隐私详情不含路径: {dok}/{detail}/{priv}")
        cfg_off = Config(
            source_root="/盘/待整理", dest_root="/盘/已整理", probe_specs=False,
            history_db="off", spec_cache="off",
        )
        dok_off, detail_off, priv_off = cli._resolve_ffprobe_for_doctor(cfg_off)
        check(dok_off is True and "probe_specs=false" in detail_off and priv_off == detail_off,
              f"关闭规格探测时 doctor 应说明跳过: {dok_off}/{detail_off}/{priv_off}")
    finally:
        cli.resolve_ffprobe = orig_resolver

    # --- 强制本地 Range 代理：ffprobe 只能收到 127.0.0.1 随机 token URL，拿不到云盘直链 ---
    captured = {}

    class _FakeClient:
        base = "https://openlist.example"
        token = "openlist-secret-token"
        limiter = None

        def get_file_info(self, path):
            return {
                "raw_url": "https://cloud.example/direct/secret.mp4?sign=raw-secret",
                "size": 1024,
            }

    def fake_run_ffprobe_json(ffprobe_path, url, timeout):
        captured["ffprobe_path"] = ffprobe_path
        captured["url"] = url
        captured["timeout"] = timeout
        return {
            "streams": [{"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080}],
            "format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2"},
        }

    orig_run = probe_mod.run_ffprobe_json
    probe_mod.run_ffprobe_json = fake_run_ffprobe_json
    try:
        entry = probe_mod.probe_file(
            _FakeClient(), "/盘/待整理/ABC-123.mp4", ffprobe_path="/sys/bin/ffprobe",
            size=1024, timeout=10,
        )
    finally:
        probe_mod.run_ffprobe_json = orig_run
    check(entry.get("status") == "ok" and entry.get("resolution") == "1080P",
          f"系统 ffprobe 接入 probe_file 应正常解析本地代理结果: {entry.get('status')}/{entry.get('error')}")
    check(captured.get("ffprobe_path") == "/sys/bin/ffprobe"
          and captured.get("url", "").startswith("http://127.0.0.1:")
          and "127.0.0.1" in captured.get("url", "")
          and "cloud.example" not in captured.get("url", "")
          and "raw-secret" not in captured.get("url", "")
          and "openlist-secret-token" not in captured.get("url", ""),
          f"ffprobe 调用不得接收云盘直链，只能访问本地 Range 代理: {captured}")
