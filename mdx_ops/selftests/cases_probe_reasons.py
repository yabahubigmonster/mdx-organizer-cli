"""离线自测：规格探测失败原因细分 8 类、非视频魔数识别与 ffprobe 参数增强。"""
from __future__ import annotations

import tempfile
from pathlib import Path
from unittest import mock

from .. import cli, executor, planner
from ..config import Config
from ..failed_marker import (
    FAILED_NAME_PREFIXES,
    FAILED_PREFIX_TO_REASON,
    failed_marked_name,
    failed_marker_prefix,
    split_failed_marker,
)
from ..openlist import FatalAbort
from ..planner import FAILED_PROBE_REASONS, FAILED_REASON_LABELS, build_plan, classify_rows
from ..probe import (
    CACHE_SCHEMA,
    NON_VIDEO_MAGICS,
    PROBE_ERROR_REASONS,
    ProbeError,
    SpecCache,
    apply_probe_entry,
    build_ffprobe_cmd,
    classify_probe_error,
    detect_non_video_container,
    make_unknown_entry,
    probe_file,
    probe_rows,
)


def _ok_video_data() -> dict:
    return {
        "streams": [{"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080}],
        "format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2", "duration": "1.0"},
    }


class _FakeLocalClient:
    is_local = True

    def __init__(self, target: str):
        self.target = target

    def local_fs_path(self, path: str) -> str:
        return self.target


class _FakeLimiter:
    def __init__(self):
        self.waits = 0

    def wait(self) -> None:
        self.waits += 1


class _FakeRemoteClient:
    is_local = False
    base = "https://openlist.example"
    token = "probe-reasons-secret-token"

    def __init__(self, info: dict):
        self._info = info
        self.limiter = _FakeLimiter()

    def get_file_info(self, path: str) -> dict:
        return dict(self._info)


class _FakeResponse:
    def __init__(self, data: bytes, status: int = 206):
        self._data = data
        self._status = status
        self.read_sizes: list[int] = []
        self.closed = False

    def getcode(self) -> int:
        return self._status

    def read(self, size: int = -1) -> bytes:
        self.read_sizes.append(size)
        if size < 0:
            raise AssertionError("嗅探不得整文件无长度读取")
        return self._data[:size]

    def close(self) -> None:
        self.closed = True


def _test_magics(check) -> None:
    rar5 = bytes.fromhex("52 61 72 21 1A 07 01 00")
    rar4 = bytes.fromhex("52 61 72 21 1A 07 00")
    tar = bytearray(300)
    tar[257:262] = b"ustar"
    positives = [
        ("rar5", rar5 + b"payload", "rar5"),
        ("rar4", rar4 + b"payload", "rar4"),
        ("zip", b"PK\x03\x04" + b"z" * 30, "zip"),
        ("zip_empty", b"PK\x05\x06" + b"\x00" * 18, "zip"),
        ("zip_spanned", b"PK\x07\x08" + b"z" * 20, "zip"),
        ("7z", bytes.fromhex("37 7A BC AF 27 1C") + b"payload", "7z"),
        ("gzip", b"\x1f\x8b\x08\x00rest", "gzip"),
        ("bzip2", b"BZh91AY&SY", "bzip2"),
        ("xz", bytes.fromhex("FD 37 7A 58 5A 00") + b"rest", "xz"),
        ("zstd", bytes.fromhex("28 B5 2F FD") + b"rest", "zstd"),
        ("lz4", bytes.fromhex("04 22 4D 18") + b"rest", "lz4"),
        ("tar", bytes(tar), "tar"),
        ("jpeg", b"\xff\xd8\xff\xe0\x00\x10JFIF", "jpeg"),
        ("png", bytes.fromhex("89 50 4E 47 0D 0A 1A 0A") + b"rest", "png"),
        ("gif87a", b"GIF87a" + b"rest", "gif"),
        ("gif89a", b"GIF89a" + b"rest", "gif"),
        ("bmp", b"BM" + b"\x00" * 40, "bmp"),
        ("webp", b"RIFF\x24\x00\x00\x00WEBPVP8 ", "webp"),
        ("pdf", b"%PDF-1.7\n", "pdf"),
        ("ole", bytes.fromhex("D0 CF 11 E0 A1 B1 1A E1") + b"rest", "ole"),
    ]
    for label, head, expected in positives:
        check(detect_non_video_container(head) == expected,
              f"魔数应命中 {label}: got={detect_non_video_container(head)!r}")

    # TS 构造 0/188/376 三处同步字节；RIFF AVI 与 WebP 共享 RIFF 但 offset 8 不同。
    ts = (b"\x47\x40\x00\x10" + b"\x00" * 184) * 3
    negatives = [
        ("EBML/MKV", bytes.fromhex("1A 45 DF A3") + b"\x00" * 32),
        ("MPEG-TS", ts),
        ("RIFF-AVI", b"RIFF\x24\x00\x00\x00AVI LIST" + b"\x00" * 20),
        ("FLV", b"FLV\x01\x05\x00\x00\x00\x09"),
        ("MPEG-PS", bytes.fromhex("00 00 01 BA") + b"\x00" * 16),
        ("MP4-ftyp", b"\x00\x00\x00\x20ftypisom" + b"\x00" * 16),
        ("MPEG-audio", b"\xff\xfb\x90\x64" + b"\x00" * 32),
        ("ID3-audio", b"ID3\x03\x00\x00\x00\x00\x00\x00"),
        ("empty", b""),
        ("short-1", b"R"),
        ("short-pk", b"PK"),
        ("short-rar4", rar4[:6]),
        ("short-rar5", rar5[:-1]),
        ("short-webp", b"RIFF\x00\x00\x00\x00WEB"),
        ("short-tar-261", bytes(261)),
    ]
    for label, head in negatives:
        try:
            got = detect_non_video_container(head)
            check(got is None, f"{label} 不应判为非视频容器: got={got!r}")
        except Exception as exc:
            check(False, f"{label} 短字节/魔数判断抛异常: {exc!r}")
    # 只检查前 512 字节：把 tar ustar 放到 512 之后不得命中。
    late = bytearray(600)
    late[520:525] = b"ustar"
    check(detect_non_video_container(bytes(late)) is None, "魔数判断不得超过前 512 字节")
    check(len(NON_VIDEO_MAGICS) >= 15 and NON_VIDEO_MAGICS["rar5"] == rar5,
          "NON_VIDEO_MAGICS 白名单结构异常")


def _test_classify_error(check) -> None:
    table = [
        ("not_video_container", ["not_video_container:rar5", "ProbeError: NOT_VIDEO_CONTAINER by magic"]),
        ("no_video_stream", ["ProbeError: no_video_stream", "ffprobe_exit=1: NO_VIDEO_STREAM in result"]),
        ("probe_invalid_data", [
            "ProbeError: ffprobe_exit=1: Invalid data found when processing input",
            "ProbeError: moov atom not found",
            "Could not find codec parameters for stream 0",
            "ffprobe_exit=1: End of file",
            "error while decoding MB 2 1",
            "Invalid NAL unit 3",
        ]),
        ("probe_timeout", [
            "ProbeError: ffprobe_timeout", "TimeoutError: operation timed out",
            "read failed: TIMED OUT after 10s",
        ]),
        ("probe_missing_raw_url", ["ProbeError: missing_raw_url", "MISSING_RAW_URL in file info"]),
        ("probe_network_error", [
            "ProbeError: upstream_http_503", "URLError: <urlopen error Connection refused>",
            "Server returned 4XX Client Error", "Server returned 503 Service Unavailable",
            "HTTPError: HTTP Error 403: Forbidden", "byte_budget_exhausted",
            "RemoteDisconnected('Remote end closed connection without response')",
            "http.client.IncompleteRead(12 bytes read)", "BrokenPipeError: Broken pipe",
        ]),
        ("probe_tool_error", [
            "ProbeError: ffprobe_not_found", "ProbeError: ffprobe_spawn_failed:FileNotFoundError",
            "ProbeError: ffprobe_invalid_json", "ProbeError: ffprobe_path_empty",
            "ProbeError: invalid_video_dimensions", "ffprobe_json_not_object",
            "ffprobe_streams_invalid", "FileNotFoundError: [WinError 2] ffprobe.exe",
        ]),
        ("resolution_probe_unknown", [
            "WeirdError: xyz", "", "ffprobe_exit=1: mysterious unclassified failure",
        ]),
    ]
    for expected, samples in table:
        for text in samples:
            got = classify_probe_error(text)
            check(got == expected, f"classify_probe_error 误分类: {text!r} -> {got!r}（期望 {expected}）")

    # 顺序冲突专项：Invalid data 先于 ffprobe_exit/tool，timeout 先于工具，FileNotFound 归工具。
    conflicts = [
        ("ffprobe_exit=1: Invalid data found when processing input", "probe_invalid_data"),
        ("ffprobe_spawn_failed:FileNotFoundError", "probe_tool_error"),
        ("ffprobe_timeout", "probe_timeout"),
        ("ffprobe_exit=1: upstream_http_503: Invalid data found", "probe_network_error"),
    ]
    for text, expected in conflicts:
        check(classify_probe_error(text) == expected,
              f"分类优先级冲突异常: {text} -> {classify_probe_error(text)} != {expected}")
    default_entry = make_unknown_entry("Invalid data found when processing input")
    override_entry = make_unknown_entry("原始错误文本", error_kind="not_video_container")
    check(default_entry["error_kind"] == "probe_invalid_data" and default_entry["schema"] == CACHE_SCHEMA == 2,
          "make_unknown_entry 默认按文本分类且 CACHE_SCHEMA 保持 2")
    check(override_entry["error_kind"] == "not_video_container" and override_entry["error"] == "原始错误文本",
          "make_unknown_entry 显式 error_kind 不应污染原 error 文本")


def _test_build_cmd_and_local(check) -> None:
    cmd = build_ffprobe_cmd("/tools/ffprobe", "http://127.0.0.1:1234/token")
    expected = [
        "/tools/ffprobe", "-v", "error", "-hide_banner",
        "-probesize", "32M", "-analyzeduration", "10M",
        "-show_format", "-show_streams", "-of", "json", "http://127.0.0.1:1234/token",
    ]
    check(cmd == expected and cmd.index("32M") < len(cmd) - 1 and cmd.index("10M") < len(cmd) - 1,
          f"build_ffprobe_cmd 参数或顺序异常: {cmd}")

    rar5 = bytes.fromhex("52 61 72 21 1A 07 01 00")
    with tempfile.TemporaryDirectory() as td:
        rar_path = Path(td) / "disguised.mp4"
        rar_path.write_bytes(rar5 + b"archive-bytes")
        client = _FakeLocalClient(str(rar_path))
        with mock.patch("mdx_ops.probe.run_ffprobe_json",
                        side_effect=AssertionError("非视频魔数命中后不得调用 ffprobe")) as run_mock:
            entry = probe_file(client, "/x/disguised.mp4", ffprobe_path="ffprobe")
        check(entry["status"] == "unknown" and entry["error_kind"] == "not_video_container"
              and entry["error"] == "not_video_container:rar5" and run_mock.call_count == 0,
              f"本地 RAR5 伪装 .mp4 应免 ffprobe 直接判非视频容器: {entry}")

        video_path = Path(td) / "normal.mp4"
        video_path.write_bytes(b"\x00\x00\x00\x20ftypisom" + b"\x00" * 64)
        vclient = _FakeLocalClient(str(video_path))
        with mock.patch("mdx_ops.probe.run_ffprobe_json", return_value=_ok_video_data()) as run_ok:
            ok_entry = probe_file(vclient, "/x/normal.mp4", ffprobe_path="ffprobe", timeout=7.0)
        check(ok_entry["status"] == "ok" and ok_entry["width"] == 1920 and run_ok.call_count == 1
              and run_ok.call_args.args[1] == str(video_path),
              f"正常 MP4 魔数不应拦截，仍走 ffprobe: {ok_entry}")

        # 本地读文件失败（文件不存在）不改成非视频，继续走 ffprobe 并按 ffprobe 错误分类。
        missing_client = _FakeLocalClient(str(Path(td) / "missing.mp4"))
        with mock.patch("mdx_ops.probe.run_ffprobe_json", side_effect=ProbeError("ffprobe_timeout")):
            miss_entry = probe_file(missing_client, "/x/missing.mp4", ffprobe_path="ffprobe")
        check(miss_entry["status"] == "unknown" and miss_entry["error_kind"] == "probe_timeout",
              f"本地文件头读取失败应继续 ffprobe 并按超时分类: {miss_entry}")

        # 纯音频无视频流：ffprobe 成功返回流列表后由 parse_ffprobe_json 归 no_video_stream。
        audio_path = Path(td) / "audio.m4a"
        audio_path.write_bytes(b"\x00\x00\x00\x20ftypM4A " + b"\x00" * 64)
        with mock.patch("mdx_ops.probe.run_ffprobe_json",
                        return_value={"streams": [{"codec_type": "audio", "codec_name": "aac"}], "format": {}}):
            audio_entry = probe_file(_FakeLocalClient(str(audio_path)), "/x/audio.m4a", ffprobe_path="ffprobe")
        check(audio_entry["status"] == "unknown" and audio_entry["error_kind"] == "no_video_stream",
              f"纯音频无视频流应归 no_video_stream: {audio_entry}")


def _test_remote_probe(check) -> None:
    raw_url = "https://cloud.example/direct/file.mp4?sign=abc"
    info = {"raw_url": raw_url, "size": 11_000_000}
    err_text = "ffprobe_exit=1: Invalid data found when processing input"

    # 1) 失败 + ZIP 头 -> not_video_container，且保留原 ffprobe 错误文本，仅发一次 bytes=0-511。
    zip_resp = _FakeResponse(b"PK\x03\x04" + b"\x00" * 2000)
    client = _FakeRemoteClient(info)
    with mock.patch("mdx_ops.probe.run_ffprobe_json", side_effect=ProbeError(err_text)), \
            mock.patch("mdx_ops.probe._open_upstream", return_value=zip_resp) as open_up:
        entry = probe_file(client, "/盘/a.mp4", ffprobe_path="ffprobe", timeout=10)
    check(entry["status"] == "unknown" and entry["error_kind"] == "not_video_container"
          and err_text in str(entry["error"]) and open_up.call_count == 1,
          f"远程失败后嗅探 ZIP 应归 not_video_container 并保留原文: {entry}")
    check(open_up.call_args.args[:2] == (raw_url, "bytes=0-511")
          and zip_resp.closed and zip_resp.read_sizes == [512] and client.limiter.waits == 1,
          f"远程嗅探 Range/读取长度/关闭/limiter 约束异常: {open_up.call_args} read={zip_resp.read_sizes}")

    # 2) 状态 200 忽略 Range：只读 512 字节即关闭，仍能识别 RAR5。
    rar5_head = bytes.fromhex("52 61 72 21 1A 07 01 00") + b"\x00" * 5000
    resp200 = _FakeResponse(rar5_head, status=200)
    with mock.patch("mdx_ops.probe.run_ffprobe_json", side_effect=ProbeError(err_text)), \
            mock.patch("mdx_ops.probe._open_upstream", return_value=resp200):
        e200 = probe_file(client, "/盘/a.mp4", ffprobe_path="ffprobe", timeout=10)
    check(e200["error_kind"] == "not_video_container" and resp200.read_sizes == [512]
          and resp200.closed and len(rar5_head) > 512,
          f"状态 200 时应只读 512 字节并关闭: {e200.get('error_kind')} {resp200.read_sizes}")

    # 3) 非魔数头 -> 按原错误 probe_invalid_data。
    with mock.patch("mdx_ops.probe.run_ffprobe_json", side_effect=ProbeError(err_text)), \
            mock.patch("mdx_ops.probe._open_upstream", return_value=_FakeResponse(b"\x00\x00\x00\x20ftypisom")):
        non_magic = probe_file(client, "/盘/a.mp4", ffprobe_path="ffprobe", timeout=10)
    check(non_magic["error_kind"] == "probe_invalid_data" and err_text in str(non_magic["error"]),
          f"远程嗅探未命中魔数应按原 Invalid data 分类: {non_magic}")

    # 4) 嗅探抛异常 / 返回状态 416：均吞掉异常保持原错误分类与文本。
    with mock.patch("mdx_ops.probe.run_ffprobe_json", side_effect=ProbeError(err_text)), \
            mock.patch("mdx_ops.probe._open_upstream", side_effect=TimeoutError("sniff timeout")):
        sniff_fail = probe_file(client, "/盘/a.mp4", ffprobe_path="ffprobe", timeout=10)
    check(sniff_fail["error_kind"] == "probe_invalid_data" and "sniff timeout" not in str(sniff_fail["error"]),
          f"嗅探抛异常不得污染原错误分类或文本: {sniff_fail}")

    # 5) 远程网络错误文本且非魔数头 -> probe_network_error。
    net_err = "ffprobe_exit=1: Server returned 5XX Server Error"
    with mock.patch("mdx_ops.probe.run_ffprobe_json", side_effect=ProbeError(net_err)), \
            mock.patch("mdx_ops.probe._open_upstream", return_value=_FakeResponse(b"plain-data")):
        net_entry = probe_file(client, "/盘/a.mp4", ffprobe_path="ffprobe", timeout=10)
    check(net_entry["error_kind"] == "probe_network_error",
          f"远程 Server returned 5XX 应归网络或读取失败: {net_entry}")

    # 6) ffprobe 成功时零额外 _open_upstream 请求。
    with mock.patch("mdx_ops.probe.run_ffprobe_json", return_value=_ok_video_data()), \
            mock.patch("mdx_ops.probe._open_upstream",
                       side_effect=AssertionError("ffprobe 成功不得额外嗅探")) as no_up:
        ok_entry = probe_file(client, "/盘/a.mp4", ffprobe_path="ffprobe", timeout=10)
    check(ok_entry["status"] == "ok" and ok_entry["resolution"] == "1080P" and no_up.call_count == 0,
          f"远程 ffprobe 成功路径不得新增 HTTP 嗅探请求: {ok_entry}")

    # 7) 缺 raw_url：归 probe_missing_raw_url，不启动 ffprobe、不做嗅探。
    with mock.patch("mdx_ops.probe.run_ffprobe_json",
                    side_effect=AssertionError("缺 raw_url 不应调 ffprobe")), \
            mock.patch("mdx_ops.probe._open_upstream",
                       side_effect=AssertionError("缺 raw_url 不应嗅探")):
        missing_url = probe_file(_FakeRemoteClient({"raw_url": "", "size": 100}), "/盘/b.mp4",
                                 ffprobe_path="ffprobe", timeout=10)
    check(missing_url["error_kind"] == "probe_missing_raw_url",
          f"缺 raw_url 应归 probe_missing_raw_url: {missing_url}")

    # 8) FatalAbort 继续上抛且不做嗅探。
    try:
        with mock.patch("mdx_ops.probe.run_ffprobe_json", side_effect=FatalAbort("全局中止")), \
                mock.patch("mdx_ops.probe._open_upstream",
                           side_effect=AssertionError("FatalAbort 不应嗅探")):
            probe_file(client, "/盘/a.mp4", ffprobe_path="ffprobe", timeout=10)
        check(False, "FatalAbort 不应被吞成 unknown")
    except FatalAbort:
        check(True, "FatalAbort 正确上抛且不触发远程嗅探")


def _test_cache_and_apply(check) -> None:
    cfg = Config(
        temp_root="/media", source_root="/media/待整理", dest_root="/media/已整理",
        failed_root="/media/识别失败", exclude_names=[], threshold_bytes=0, dir_settle_seconds=0.0,
    )
    files = [
        {"path": f"/media/待整理/ABC-{101 + i}.mp4", "parent": "/media/待整理",
         "name": f"ABC-{101 + i}.mp4", "size": 1000 + i, "modified": "m1",
         "rel_path": f"ABC-{101 + i}.mp4"}
        for i in range(6)
    ]
    snap = {"files": files, "source_dirs": [], "excluded_seen": [], "errors": []}
    old_entries = [
        {"schema": 2, "status": "unknown", "error": "ProbeError: missing_raw_url"},
        {"schema": 2, "status": "unknown", "error": "WeirdError: xyz"},
        {"schema": 2, "status": "unknown", "error": "ProbeError: ffprobe_exit=1: Invalid data found"},
        {"schema": 2, "status": "unknown", "error": "archive sniffed", "error_kind": "not_video_container"},
    ]
    expected_reasons = {
        "probe_missing_raw_url": 2,  # 1 个旧缓存 + 1 个非法 error_kind 按文本兜底
        "resolution_probe_unknown": 1,
        "probe_invalid_data": 1,
        "not_video_container": 1,
        "probe_tool_error": 1,
    }

    with tempfile.TemporaryDirectory() as td:
        cp = Path(td) / "spec_cache.json"
        c0 = SpecCache(str(cp))
        rows0 = classify_rows(snap, 0, cfg.to_public_dict())
        for row, old in zip(rows0[:4], old_entries):
            c0.set(row["path"], row["size"], row.get("modified"), old)
        # 第 5 条也预置缓存：非法 error_kind 应按 error 文本兜底，且仍命中缓存。
        c0.set(rows0[4]["path"], rows0[4]["size"], rows0[4].get("modified"),
               {"schema": 2, "status": "unknown", "error": "missing_raw_url", "error_kind": "bogus_kind"})
        c0.close()

        rows1 = classify_rows(snap, 0, cfg.to_public_dict())

        def fake_probe(row):
            if row["name"] == "ABC-106.mp4":
                return make_unknown_entry("ffprobe_invalid_json")
            raise AssertionError(f"前 5 条应全部命中缓存，未预期探测: {row['name']}")

        s1 = probe_rows(rows1, None, cfg, cache=SpecCache(str(cp)), probe_fn=fake_probe)
        got_map = {r["name"]: r.get("probe_error_kind") for r in rows1}
        check(s1["unknown"] == 6 and s1["ok"] == 0 and s1["cache_unknown_hits"] == 5
              and s1["probed"] == 1 and s1["cache_hits"] == 5
              and s1["unknown_reasons"] == expected_reasons,
              f"probe_rows unknown_reasons（含旧/非法 kind 缓存命中）计数异常: {s1}")
        check(got_map["ABC-101.mp4"] == "probe_missing_raw_url"
              and got_map["ABC-102.mp4"] == "resolution_probe_unknown"
              and got_map["ABC-103.mp4"] == "probe_invalid_data"
              and got_map["ABC-104.mp4"] == "not_video_container"
              and got_map["ABC-105.mp4"] == "probe_missing_raw_url"
              and got_map["ABC-106.mp4"] == "probe_tool_error",
              f"缓存 unknown 行 probe_error_kind 分类异常: {got_map}")
        check(all(r.get("probe_error") for r in rows1) and all(r.get("action") == "hold" for r in rows1),
              "apply_probe_entry 应保留 probe_error 原文并标 hold")

        import json
        raw_cache = json.loads(cp.read_text(encoding="utf-8"))
        raw_entry = raw_cache["entries"][f"{rows0[0]['path']}|{rows0[0]['size']}|m1"]
        check(raw_cache.get("schema") == 2 and "error_kind" not in raw_entry,
              "SpecCache 应保持 schema=2 且不强制改写旧缓存条目字段")

        # 再次纯缓存复跑（6 条全命中，probe_fn 绝不调用），unknown_reasons 保持一致。
        rows2 = classify_rows(snap, 0, cfg.to_public_dict())

        def never_probe(row):
            raise AssertionError(f"第二次应全部命中缓存: {row['name']}")

        s2 = probe_rows(rows2, None, cfg, cache=SpecCache(str(cp)), probe_fn=never_probe)
        check(s2["probed"] == 0 and s2["cache_hits"] == 6 and s2["unknown_reasons"] == expected_reasons,
              f"第二次全缓存命中 unknown_reasons 应一致: {s2}")

    # 原有「其他原因 hold 不覆盖」保持；非法 error_kind 用文本兜底；ok 时 probe_error_kind=None。
    pre_hold = {"number": "ABC-201", "ext": ".mp4", "action": "hold", "reason": "possible_duplicate_same_size",
                "attributes": {}}
    apply_probe_entry(pre_hold, make_unknown_entry("ffprobe_timeout"))
    check(pre_hold["action"] == "hold" and pre_hold["reason"] == "possible_duplicate_same_size"
          and pre_hold["probe_error_kind"] == "probe_timeout",
          f"原本已因其他原因 hold 不应覆盖 reason: {pre_hold}")
    ok_row: dict[str, object] = {
        "number": "ABC-202", "ext": ".mp4", "action": None, "reason": None, "attributes": {},
    }
    apply_probe_entry(ok_row, {"status": "ok", "resolution": "1080P", "width": 1920, "height": 1080,
                               "subtitle_chinese": False, "summary": {}})
    check(ok_row.get("probe_error_kind") is None and ok_row.get("probe_error") is None
          and ok_row.get("resolution") == "1080P", "ok 行 probe_error_kind/probe_error 应为 None")


def _test_prefixes_and_planner(check) -> None:
    prefixes = list(FAILED_NAME_PREFIXES.values())
    reasons = list(FAILED_NAME_PREFIXES.keys())
    check(len(prefixes) == 11 and len(set(prefixes)) == 11
          and set(FAILED_PREFIX_TO_REASON.values()) == set(reasons),
          "失败前缀表应含 11 个互不重复前缀（8 探测 + manual_review + 2 番号）")
    for p in prefixes:
        others_prefix = any(p != q and p.startswith(q) for q in prefixes)
        check(p.startswith("[失败-") and p.endswith("] ") and not p.endswith("  ") and not others_prefix,
              f"失败前缀格式或互为前缀异常: {p!r}")

    for reason, prefix in FAILED_NAME_PREFIXES.items():
        original = "原名 ABC-1-C.mp4"
        marked = failed_marked_name(original, reason)
        check(marked == prefix + original and split_failed_marker(marked) == (reason, original)
              and failed_marker_prefix(reason) == prefix and FAILED_PREFIX_TO_REASON[prefix] == reason,
              f"前缀/原名往返失败: {reason} -> {marked!r}")
        again = failed_marked_name(marked, "not_video_container")
        check(again == marked, f"已带前缀再加前缀必须幂等: {reason} -> {again!r}")
        split_reason, split_base = split_failed_marker(prefix + original)
        check(split_reason == reason and split_base == original,
              f"split_failed_marker 还原异常: {prefix}")

    check(set(PROBE_ERROR_REASONS) == {
        "not_video_container", "no_video_stream", "probe_invalid_data", "probe_timeout",
        "probe_missing_raw_url", "probe_network_error", "probe_tool_error", "resolution_probe_unknown",
    } and set(FAILED_PROBE_REASONS) == set(PROBE_ERROR_REASONS) | {"resolution_manual_review"},
        "FAILED_PROBE_REASONS / PROBE_ERROR_REASONS 集合定义不符")

    expected_labels = {
        "not_video_container": "非视频容器（压缩包/图片等）",
        "no_video_stream": "无视频流",
        "probe_invalid_data": "探测数据无法解析",
        "probe_timeout": "探测超时",
        "probe_missing_raw_url": "缺少下载链接",
        "probe_network_error": "网络或读取失败",
        "probe_tool_error": "探测工具异常",
        "resolution_probe_unknown": "分辨率探测失败/未知",
        "resolution_manual_review": "分辨率无法自动分档",
        "number_unrecognized": "番号无法识别",
        "number_unsupported_ext": "视频格式暂不支持解析",
    }
    check(FAILED_REASON_LABELS == expected_labels and executor.FAILED_REASON_LABELS is FAILED_REASON_LABELS,
          f"FAILED_REASON_LABELS 或 executor 引用异常: {FAILED_REASON_LABELS}")
    for reason, label in expected_labels.items():
        check(cli._reason_text(reason) == f"{label}（{reason}）",
              f"cli._reason_text 未使用中文标签: {reason}")

    cfg = Config(
        temp_root="/media", source_root="/media/待整理", dest_root="/media/已整理",
        failed_root="/media/识别失败", exclude_names=[], threshold_bytes=0, dir_settle_seconds=0.0,
    )
    # 参数化验证每个探测/manual hold reason 被 planner 转成 failed 并加对应前缀。
    for idx, reason in enumerate(FAILED_PROBE_REASONS):
        name = f"ABC-{700 + idx}.mp4"
        f = {"path": f"/media/待整理/{name}", "parent": "/media/待整理", "name": name,
             "size": 500_000, "rel_path": name}
        rows = classify_rows({"files": [f], "source_dirs": [], "excluded_seen": [], "errors": []},
                             0, cfg.to_public_dict())
        row = rows[0]
        row["action"] = "hold"
        row["reason"] = reason
        snap = {"files": [f], "source_dirs": [], "excluded_seen": [], "errors": []}
        plan = build_plan(snap, {"parents": {}}, 0, {}, cfg.to_public_dict(), rows=rows,
                          probe_summary={"unknown": 1, "unknown_reasons": {reason: 1}}, probe_enabled=True)
        pr = plan["rows"][0]
        expected_marked = f"{failed_marker_prefix(reason)}{name}"
        check(pr["action"] == "failed" and pr["reason"] == reason
              and pr["failed_marked_name"] == expected_marked and pr["failed_already_marked"] is False
              and pr["failed_target_path"] == f"/media/识别失败/{expected_marked}",
              f"planner 未把 hold/{reason} 转 failed 或前缀错误: {pr}")
        check(plan["summary"]["failed_count"] == 1 and plan["summary"]["hold_count"] == 0
              and plan["summary"]["failed_reasons"] == {reason: 1}
              and plan["summary"]["probe_unknown_reasons"] == {reason: 1},
              f"planner failed_reasons / probe_unknown_reasons 汇总异常: {plan['summary']}")

    # 已带任意新旧前缀的视频重扫：跳过番号解析与探测，凭前缀恢复 reason，且 failed_marked_name 不变。
    for reason, prefix in FAILED_NAME_PREFIXES.items():
        name = f"{prefix}XYZ-888.mp4"
        f = {"path": f"/media/待整理/{name}", "parent": "/media/待整理", "name": name,
             "size": 500_000, "rel_path": name}
        snap = {"files": [f], "source_dirs": [], "excluded_seen": [], "errors": []}
        with mock.patch.object(planner, "parse_media_name",
                               side_effect=AssertionError("已带失败前缀不应解析番号")):
            rows = classify_rows(snap, 0, cfg.to_public_dict())
            probe_summary = probe_rows(
                rows, None, cfg,
                probe_fn=lambda row: (_ for _ in ()).throw(AssertionError(f"不应探测: {row['name']}")),
            )
            plan = build_plan(snap, {"parents": {}}, 0, {}, cfg.to_public_dict(), rows=rows)
        pr = plan["rows"][0]
        check(rows[0].get("failed_marker_reason") == reason and probe_summary["candidates"] == 0
              and pr["action"] == "failed" and pr["reason"] == reason
              and pr["failed_already_marked"] is True and pr["failed_marked_name"] == name,
              f"带前缀 {reason} 重扫未凭前缀恢复/跳过解析探测: {pr}")
    # 旧前缀 [失败-分辨率未知] 明确不重新分类为其他 reason。
    check(split_failed_marker("[失败-分辨率未知] old.mp4") == ("resolution_probe_unknown", "old.mp4"),
          "旧前缀分辨率未知映射保持不变")


def _test_cli_lines_and_empty_summary(check) -> None:
    line_move = cli._format_probe_review_line({
        "failed_root": "/media/识别失败", "resolution_manual_count": 1, "probe_unknown_count": 3,
        "probe_unknown_reasons": {"probe_invalid_data": 2, "not_video_container": 1},
    })
    check(line_move == (
        "规格探测人工复核：分辨率无法分档 1 条；探测失败/未知 3 条"
        "（非视频容器（压缩包/图片等） 1、探测数据无法解析 2）（均已列入识别失败迁入）"
    ), f"CLI 探测失败中文分项行（含 failed_root）异常: {line_move}")

    line_in_place = cli._format_probe_review_line({
        "failed_root": "", "resolution_manual_count": 0, "probe_unknown_count": 2,
        "probe_unknown_reasons": {"probe_timeout": 1, "probe_missing_raw_url": 1},
    })
    check(line_in_place == (
        "规格探测人工复核：分辨率无法分档 0 条；探测失败/未知 2 条"
        "（探测超时 1、缺少下载链接 1）（均已列入识别失败原地加前缀保留）"
    ), f"CLI 探测失败中文分项行（原地保留）异常: {line_in_place}")

    legacy_line = cli._format_probe_review_line({
        "failed_root": "/x", "resolution_manual_count": 2, "probe_unknown_count": 5,
        "probe_unknown_reasons": {},
    })
    check(legacy_line == "规格探测人工复核：分辨率无法分档 2 条；探测失败/未知 5 条（均已列入识别失败迁入）",
          f"无分项数据时应保持原输出文案: {legacy_line}")
    check(cli._format_probe_review_line({"resolution_manual_count": 0, "probe_unknown_count": 0}) == "",
          "无人工复核/未知时 _format_probe_review_line 应返回空串")

    # build_plan 未启用探测时不带 probe_unknown_reasons；probe_enabled=True 但无数据时给空 dict。
    cfg = Config(temp_root="/media", source_root="/media/待整理", dest_root="/media/已整理",
                 failed_root="/media/识别失败", exclude_names=[], threshold_bytes=0)
    empty_snap: dict[str, object] = {
        "files": [], "source_dirs": [], "excluded_seen": [], "errors": [],
    }
    p_off = build_plan(empty_snap, {"parents": {}}, 0, {}, cfg.to_public_dict())
    p_on = build_plan(empty_snap, {"parents": {}}, 0, {}, cfg.to_public_dict(), probe_enabled=True)
    check("probe_unknown_reasons" not in p_off["summary"]
          and p_on["summary"].get("probe_unknown_reasons") == {}, "probe_unknown_reasons 汇总挂载条件异常")


def _run_probe_reasons_test(check) -> None:
    """失败原因细分 8 类 + 魔数识别 + ffprobe 参数与缓存/前缀/计划/CLI 汇总。"""
    _test_magics(check)
    _test_classify_error(check)
    _test_build_cmd_and_local(check)
    _test_remote_probe(check)
    _test_cache_and_apply(check)
    _test_prefixes_and_planner(check)
    _test_cli_lines_and_empty_summary(check)
