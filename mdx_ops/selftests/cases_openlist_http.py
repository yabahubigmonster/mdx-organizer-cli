"""离线自测：OpenList HTTP 客户端（真实 urllib 驱动本地回环假服务，不联网、不 sleep）。"""
from __future__ import annotations

import contextlib
import socket
import time as _real_time
from typing import Any

from .. import openlist as ol_mod
from ..config import Config, ConfigError
from ..openlist import (
    ApiError,
    FatalAbort,
    NotFoundError,
    OpenListClient,
    RateLimiter,
    RateLimitError,
)
from .fake_openlist import DROP_CONNECTION, FakeOpenListServer

TOKEN = "TEST_SECRET_TOKEN_9f3a7c"


class _TimeProxy:
    """替换 openlist 模块内的 time：sleep 只记录不真睡，monotonic 可固定。"""

    def __init__(self, now: float | None = None):
        self.sleeps: list[float] = []
        self.now = now

    def sleep(self, sec):
        self.sleeps.append(float(sec))

    def monotonic(self):
        return _real_time.monotonic() if self.now is None else self.now

    def __getattr__(self, name):
        return getattr(_real_time, name)


@contextlib.contextmanager
def _fake_time(now: float | None = None):
    proxy = _TimeProxy(now)
    original = ol_mod.time
    setattr(ol_mod, "time", proxy)
    try:
        yield proxy
    finally:
        setattr(ol_mod, "time", original)


def _cfg(url: str, **overrides) -> Config:
    params: dict[str, Any] = dict(
        base_url=url, token=TOKEN, source_root="/盘/待整理", dest_root="/盘/已整理",
        failed_root="/盘/识别失败", exclude_names=["私密"], threshold_bytes=0,
        request_interval=0.1, max_retries=3, workers=1, dir_settle_seconds=0.0,
        history_db="", spec_cache="",
    )
    params.update(overrides)
    return Config(**params)


def _fast_client(cfg: Config) -> OpenListClient:
    """测试用客户端：不启用限速等待（仅验证重试退避的 sleep 序列）。"""
    client = OpenListClient(cfg)
    client.limiter = RateLimiter(0.0)
    return client


def _capture(fn):
    try:
        return fn(), None
    except Exception as exc:  # noqa: BLE001 - 断言具体异常类型
        return None, exc


def _run_openlist_http_test(check):
    # ---------------- a. list_all 分页 / 空目录 / 不存在 / 终止 ----------------
    files = {f"/盘/待整理/分页/f{i:02d}.mp4": i * 10 for i in range(1, 6)}
    with FakeOpenListServer(files=files, dirs=["/盘/待整理/分页", "/盘/待整理/空"]) as srv:
        cfg = _cfg(srv.url)
        with _fake_time():
            client = _fast_client(cfg)
            items = client.list_all("/盘/待整理/分页", per_page=2)
            names = [x["name"] for x in items]
            check(names == [f"f0{i}.mp4" for i in range(1, 6)],
                  f"list_all 多页合并结果异常: {names}")
            check(len(srv.requests) == 3, f"list_all 应翻 3 页，实际请求 {len(srv.requests)} 次")
            bodies = [r["body"] for r in srv.requests]
            check([b.get("page") for b in bodies] == [1, 2, 3],
                  f"分页 page 参数应按 1,2,3 递增: {[b.get('page') for b in bodies]}")
            check([b.get("refresh") for b in bodies] == [True, False, False],
                  f"refresh 只应第一页为 True: {[b.get('refresh') for b in bodies]}")
            check(all(b.get("path") == "/盘/待整理/分页" and b.get("per_page") == 2
                      and b.get("password") == "" for b in bodies),
                  f"list_all body 字段异常: {bodies}")
            check(all(r["path"] == "/api/fs/list" and r["method"] == "POST" for r in srv.requests),
                  "list_all 应全部 POST /api/fs/list")
            check([x["size"] for x in items] == [10, 20, 30, 40, 50], "list_all 条目大小顺序异常")

            # refresh=False 时第一页也不刷新
            srv.reset_requests()
            items_off = client.list_all("/盘/待整理/分页", refresh=False, per_page=3)
            check(len(items_off) == 5 and [r["body"].get("refresh") for r in srv.requests] == [False, False],
                  f"refresh=False 应所有页均为 False: {[r['body'].get('refresh') for r in srv.requests]}")

            # 空目录
            srv.reset_requests()
            check(client.list_all("/盘/待整理/空") == [], "空目录应返回空列表")
            check(len(srv.requests) == 1, "空目录应只请求一次")

            # 目录不存在返回 None（业务 not found 分类）
            srv.reset_requests()
            check(client.list_all("/盘/待整理/不存在") is None, "目录不存在应返回 None")
            check(len(srv.requests) == 1, "目录不存在不应重试")

            # 终止条件：len(items) >= total
            srv.reset_requests()
            srv.fail_hook = lambda p, b: (200, {
                "code": 200, "message": "success",
                "data": {"content": [{"name": "a.mp4", "is_dir": False, "size": 1}], "total": 1},
            })
            check(len(client.list_all("/盘/待整理/分页", per_page=1)) == 1 and len(srv.requests) == 1,
                  "len(items)>=total 应立即停止翻页")

            # 终止条件：content 为 null / 空列表（即使 total 很大）
            srv.reset_requests()
            srv.fail_hook = lambda p, b: (200, {
                "code": 200, "message": "success", "data": {"content": None, "total": 50},
            })
            check(client.list_all("/盘/待整理/分页") == [] and len(srv.requests) == 1,
                  "content=null 应立即停止并返回空列表")
            srv.reset_requests()
            srv.fail_hook = lambda p, b: (200, {
                "code": 200, "message": "success", "data": {"content": [], "total": 50},
            })
            check(client.list_all("/盘/待整理/分页") == [] and len(srv.requests) == 1,
                  "content=[] 应立即停止并返回空列表")

            # 终止条件：页数上限保护
            srv.reset_requests()
            srv.fail_hook = lambda p, b: (200, {
                "code": 200, "message": "success",
                "data": {"content": [{"name": "x", "is_dir": False, "size": 0}], "total": 10 ** 6},
            })
            data, exc = _capture(lambda: client.list_all("/盘/待整理/分页", per_page=1))
            check(isinstance(exc, FatalAbort) and "分页过多" in str(exc),
                  f"分页超过上限应抛出 FatalAbort: {exc!r}")
            check(len(srv.requests) == 500, f"分页保护应在第 500 页后中止，实际 {len(srv.requests)} 次")
            srv.fail_hook = None

    # ---------------- b. get/mkdir/move/rename/remove 的 URL/头/body ----------------
    with FakeOpenListServer(files={"/盘/待整理/待处理.mp4": 123456},
                            dirs=["/盘/已整理/LTX"]) as srv:
        with _fake_time():
            client = _fast_client(_cfg(srv.url))
            info = client.get_file_info("/盘/待整理/待处理.mp4")
            check(info.get("name") == "待处理.mp4" and info.get("size") == 123456
                  and str(info.get("raw_url", "")).startswith("http://127.0.0.1"),
                  f"get_file_info 应返回含 raw_url 的真实结构: {info}")
            check(client.mkdir("/盘/已整理/LTX/ABC-123/") == {}, "mkdir data=null 应返回空 dict")
            check("/盘/已整理/LTX/ABC-123" in srv.snapshot_nodes(), "mkdir 应在服务端创建目录")
            moved = client.move("/盘/待整理", "/盘/已整理/LTX/ABC-123", "待处理.mp4")
            check(moved == {} and "/盘/已整理/LTX/ABC-123/待处理.mp4" in srv.snapshot_nodes()
                  and "/盘/待整理/待处理.mp4" not in srv.snapshot_nodes(),
                  f"move 应在服务端移动文件: {srv.snapshot_nodes()}")
            check(client.rename("/盘/已整理/LTX/ABC-123/待处理.mp4", "ABC-123.mp4") == {},
                  "rename 应返回空 dict")
            check("/盘/已整理/LTX/ABC-123/ABC-123.mp4" in srv.snapshot_nodes()
                  and "/盘/已整理/LTX/ABC-123/待处理.mp4" not in srv.snapshot_nodes(),
                  "rename 应在服务端改名")
            check(client.remove("/盘/已整理/LTX/ABC-123", ["ABC-123.mp4"]) == {},
                  "remove 应返回空 dict")
            check("/盘/已整理/LTX/ABC-123/ABC-123.mp4" not in srv.snapshot_nodes(),
                  "remove 应从服务端移除目标")

        check(srv.request_paths() == [
            "/api/fs/get", "/api/fs/mkdir", "/api/fs/move", "/api/fs/rename", "/api/fs/remove",
        ], f"端点 URL 异常: {srv.request_paths()}")
        bodies = [r["body"] for r in srv.requests]
        check(bodies[0] == {"path": "/盘/待整理/待处理.mp4", "password": ""},
              f"get body 异常: {bodies[0]}")
        check(bodies[1] == {"path": "/盘/已整理/LTX/ABC-123"}, f"mkdir body 异常: {bodies[1]}")
        check(bodies[2] == {
            "src_dir": "/盘/待整理", "dst_dir": "/盘/已整理/LTX/ABC-123",
            "names": ["待处理.mp4"], "overwrite": False, "skip_existing": True, "follow_seed": False,
        }, f"move body 异常: {bodies[2]}")
        check(bodies[3] == {
            "path": "/盘/已整理/LTX/ABC-123/待处理.mp4", "name": "ABC-123.mp4",
            "overwrite": False, "follow_seed": False,
        }, f"rename body 异常: {bodies[3]}")
        check(bodies[4] == {"dir": "/盘/已整理/LTX/ABC-123", "names": ["ABC-123.mp4"]},
              f"remove body 异常: {bodies[4]}")
        for r in srv.requests:
            check(r["method"] == "POST", "所有接口应使用 POST")
            check(r["headers"].get("authorization") == TOKEN,
                  f"Authorization 头异常: {r['headers'].get('authorization')!r}")
            check(r["headers"].get("content-type", "").lower() == "application/json; charset=utf-8",
                  f"Content-Type 头异常: {r['headers'].get('content-type')!r}")

    # ---------------- c. 业务/HTTP/网络/非 JSON 错误语义与重试 ----------------
    with FakeOpenListServer(dirs=["/盘/待整理"]) as srv:
        cfg = _cfg(srv.url, max_retries=3)
        with _fake_time() as tp:
            client = _fast_client(cfg)

            # 业务 not found 文案分类
            for msg in ("object not found: /x", "file not exist", "no such file", "Not Found"):
                srv.reset_requests()
                tp.sleeps.clear()
                srv.fail_hook = lambda p, b, m=msg: (200, {"code": 500, "message": m, "data": None})
                data, exc = _capture(lambda: client.api("/api/fs/list", {"path": "/盘/待整理/x"}))
                check(isinstance(exc, NotFoundError) and not isinstance(exc, RateLimitError)
                      and exc.code == "500" and msg in str(exc),
                      f"业务文案 {msg!r} 应分类为 NotFoundError: {exc!r}")
                check(len(srv.requests) == 1 and not tp.sleeps,
                      f"业务 not found 不应重试或退避: req={len(srv.requests)} sleeps={tp.sleeps}")

            # 其他业务错误：直接 ApiError，不重试
            srv.reset_requests()
            tp.sleeps.clear()
            srv.fail_hook = lambda p, b: (200, {"code": 403, "message": "permission denied", "data": None})
            data, exc = _capture(lambda: client.api("/api/fs/list", {"path": "/盘/待整理"}))
            check(type(exc) is ApiError and exc.code == "403" and "permission denied" in str(exc),
                  f"业务 code!=200 应直接抛 ApiError: {exc!r}")
            check(len(srv.requests) == 1 and not tp.sleeps, "普通业务错误不应重试")

            # 业务 429 / 限流文案：退避重试后 FatalAbort
            srv.reset_requests()
            tp.sleeps.clear()
            srv.fail_hook = lambda p, b: (200, {"code": 429, "message": "too many requests", "data": None})
            data, exc = _capture(lambda: client.api("/api/fs/list", {"path": "/盘/待整理"}))
            check(isinstance(exc, FatalAbort) and "API 重试耗尽" in str(exc) and "[429]" in str(exc),
                  f"业务 429 重试耗尽应抛 FatalAbort: {exc!r}")
            check(len(srv.requests) == 3 and tp.sleeps == [2.0, 4.0, 8.0],
                  f"业务 429 应重试 3 次并退避 2/4/8 秒: req={len(srv.requests)} sleeps={tp.sleeps}")

            # 多个限流文案变体：失败一次后成功
            for msg in ("rate limit exceeded", "Rate Limit", "请求过于频繁", "访问受限"):
                srv.reset_requests()
                tp.sleeps.clear()
                seq = [(200, {"code": 500, "message": msg, "data": None}), None]
                srv.fail_hook = lambda p, b, q=seq: q.pop(0) if q else None
                data, exc = _capture(lambda: client.api("/api/fs/list", {"path": "/盘/待整理"}))
                check(exc is None and isinstance(data, dict) and len(srv.requests) == 2
                      and tp.sleeps == [2.0],
                      f"限流文案 {msg!r} 应退避重试后成功: exc={exc!r} sleeps={tp.sleeps}")

            # HTTP 429 / 5xx 退避后成功
            srv.reset_requests()
            tp.sleeps.clear()
            seq = [(429, "slow down"), (500, "server error"), None]
            srv.fail_hook = lambda p, b, q=seq: q.pop(0) if q else None
            data, exc = _capture(lambda: client.api("/api/fs/list", {"path": "/盘/待整理"}))
            check(exc is None and isinstance(data, dict) and len(srv.requests) == 3
                  and tp.sleeps == [2.0, 4.0],
                  f"HTTP 429/500 应退避重试后成功: exc={exc!r} sleeps={tp.sleeps}")

            # HTTP 5xx 重试耗尽
            srv.reset_requests()
            tp.sleeps.clear()
            cfg2 = _cfg(srv.url, max_retries=2)
            client2 = _fast_client(cfg2)
            srv.fail_hook = lambda p, b: (503, "service unavailable")
            data, exc = _capture(lambda: client2.api("/api/fs/list", {"path": "/盘/待整理"}))
            check(isinstance(exc, FatalAbort) and "HTTP 503" in str(exc),
                  f"HTTP 503 重试耗尽应抛 FatalAbort: {exc!r}")
            check(len(srv.requests) == 2 and tp.sleeps == [2.0, 4.0],
                  f"HTTP 503 应重试 2 次并退避 2/4 秒: req={len(srv.requests)} sleeps={tp.sleeps}")

            # HTTP 401/403：不重试直接 ApiError，且不泄露 token
            for status in (401, 403):
                srv.reset_requests()
                tp.sleeps.clear()
                srv.fail_hook = lambda p, b, st=status: (st, f"bad auth token {TOKEN}")
                data, exc = _capture(lambda: client.api("/api/fs/list", {"path": "/盘/待整理"}))
                check(type(exc) is ApiError and exc.code == str(status) and TOKEN not in str(exc)
                      and TOKEN not in exc.message,
                      f"HTTP {status} 应直接 ApiError 且脱敏 token: {exc!r}")
                check(len(srv.requests) == 1 and not tp.sleeps,
                      f"HTTP {status} 不应重试: req={len(srv.requests)} sleeps={tp.sleeps}")

            # 连接被服务端直接断开：按网络错误重试
            srv.reset_requests()
            tp.sleeps.clear()
            srv.fail_hook = lambda p, b: DROP_CONNECTION
            data, exc = _capture(lambda: client2.api("/api/fs/list", {"path": "/盘/待整理"}))
            check(isinstance(exc, FatalAbort) and "API 重试耗尽" in str(exc),
                  f"连接被断开重试耗尽应抛 FatalAbort: {exc!r}")
            check(len(srv.requests) == 2 and tp.sleeps == [2.0, 4.0],
                  f"连接断开应重试并退避: req={len(srv.requests)} sleeps={tp.sleeps}")

            # 非 JSON 文本响应：按网络/解析错误重试
            srv.reset_requests()
            tp.sleeps.clear()
            srv.fail_hook = lambda p, b: (200, b"<html>bad gateway</html>")
            data, exc = _capture(lambda: client2.api("/api/fs/list", {"path": "/盘/待整理"}))
            check(isinstance(exc, FatalAbort) and len(srv.requests) == 2
                  and tp.sleeps == [2.0, 4.0],
                  f"非 JSON 响应应重试耗尽: exc={exc!r} req={len(srv.requests)} sleeps={tp.sleeps}")

            # 合法 JSON 但顶层不是对象（数组/字符串/null）：不得抛出未捕获 AttributeError
            for bad in (b"[]", b"null", b'"oops"'):
                srv.reset_requests()
                tp.sleeps.clear()
                srv.fail_hook = lambda p, b, q=bad: (200, q)
                data, exc = _capture(lambda: client2.api("/api/fs/list", {"path": "/盘/待整理"}))
                check(isinstance(exc, FatalAbort) and len(srv.requests) == 2,
                      f"非对象 JSON {bad!r} 应走重试耗尽而非崩溃: {exc!r}")

            # code=200 但 data 缺失/null：返回空 dict
            srv.reset_requests()
            srv.fail_hook = lambda p, b: (200, {"code": 200, "message": "success"})
            data, exc = _capture(lambda: client.api("/api/fs/list", {"path": "/盘/待整理"}))
            check(exc is None and data == {}, f"data 缺失应返回空 dict: {data!r}/{exc!r}")
            srv.fail_hook = lambda p, b: (200, {"code": 200, "message": "success", "data": None})
            data, exc = _capture(lambda: client.api("/api/fs/list", {"path": "/盘/待整理"}))
            check(exc is None and data == {}, f"data=null 应返回空 dict: {data!r}/{exc!r}")

        # 连接被拒绝（无监听端口）：网络错误重试
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        with _fake_time() as tp:
            refused_cfg = _cfg(f"http://127.0.0.1:{port}", max_retries=1)
            refused = _fast_client(refused_cfg)
            data, exc = _capture(lambda: refused.api("/api/fs/list", {"path": "/盘/待整理"}))
            check(isinstance(exc, FatalAbort) and "API 重试耗尽" in str(exc),
                  f"连接被拒绝应重试耗尽: {exc!r}")
            check(tp.sleeps == [2.0], f"连接被拒绝应退避重试: {tp.sleeps}")

    # ---------------- d. 错误消息脱敏 token + 路径白名单先拦截 ----------------
    with FakeOpenListServer(dirs=["/盘/待整理"]) as srv:
        with _fake_time() as tp:
            client = _fast_client(_cfg(srv.url, max_retries=2))
            srv.fail_hook = lambda p, b: (
                200, {"code": 500, "message": f"invalid token {TOKEN} rejected", "data": None})
            data, exc = _capture(lambda: client.api("/api/fs/list", {"path": "/盘/待整理"}))
            check(isinstance(exc, ApiError) and TOKEN not in str(exc) and TOKEN not in exc.message
                  and "***" in exc.message,
                  f"业务错误回显 token 必须清洗: {exc!r}")

            srv.fail_hook = lambda p, b: (
                200, {"code": 429, "message": f"rate limit for {TOKEN}", "data": None})
            data, exc = _capture(lambda: client.api("/api/fs/list", {"path": "/盘/待整理"}))
            check(isinstance(exc, FatalAbort) and TOKEN not in str(exc),
                  f"重试耗尽异常也不得包含 token: {exc!r}")
            srv.fail_hook = None

            srv.reset_requests()
            before = len(srv.requests)
            bad_calls = [
                ("list 越界", lambda: client.list_all("/其他/x")),
                ("get 越界", lambda: client.get_file_info("/其他/a.mp4")),
                ("mkdir 越界", lambda: client.mkdir("/其他/x")),
                (".. 穿越", lambda: client.list_all("/盘/待整理/../已整理")),
                ("move dst 越界", lambda: client.move("/盘/待整理", "/其他", "a.mp4")),
                ("move src 越界", lambda: client.move("/其他", "/盘/已整理/ABC-123", "a.mp4")),
                ("rename 越界", lambda: client.rename("/其他/ABC-123.mp4", "b.mp4")),
                ("remove 越界", lambda: client.remove("/其他", ["a"])),
                ("排除目录", lambda: client.remove("/盘/待整理/私密", ["a"])),
                ("排除目录子路径", lambda: client.mkdir("/盘/待整理/私密/sub")),
            ]
            for label, fn in bad_calls:
                data, exc = _capture(fn)
                check(isinstance(exc, ConfigError), f"{label} 应被路径白名单拦截: {exc!r}")
            check(len(srv.requests) == before,
                  f"路径白名单应在发 HTTP 前拦截，实际多发了 {len(srv.requests) - before} 次请求")

            # failed_root 属于允许根：可正常请求
            srv.reset_requests()
            check(client.mkdir("/盘/识别失败/新目录") == {}
                  and "/盘/识别失败/新目录" in srv.snapshot_nodes()
                  and len(srv.requests) == 1,
                  "failed_root 应在白名单内并可创建子目录")

            # 未配置令牌：构造客户端即拒绝，不发任何请求
            srv.reset_requests()
            no_token_cfg = Config(
                base_url=srv.url, token="", source_root="/盘/待整理", dest_root="/盘/已整理",
                exclude_names=[], history_db="", spec_cache="",
            )
            data, exc = _capture(lambda: OpenListClient(no_token_cfg))
            check(isinstance(exc, ConfigError) and "令牌" in str(exc),
                  f"无 token 应抛 ConfigError: {exc!r}")
            check(not srv.requests, "无 token 时不应发出任何 HTTP 请求")

    # ---------------- e. RateLimiter 受控时钟行为 ----------------
    with _fake_time(now=100.0) as tp:
        limiter = RateLimiter(0.5)
        limiter.wait()
        check(tp.sleeps == [] and abs(limiter.next_time - 100.5) < 1e-6,
              f"首次 wait 不应睡眠并推进 next_time: {tp.sleeps}/{limiter.next_time}")
        tp.now = 100.1
        limiter.wait()
        check(len(tp.sleeps) == 1 and abs(tp.sleeps[0] - 0.4) < 1e-6
              and abs(limiter.next_time - 101.0) < 1e-6,
              f"第二次 wait 应补足 0.4 秒间隔: {tp.sleeps}/{limiter.next_time}")
        tp.now = 102.0
        limiter.wait()
        check(len(tp.sleeps) == 1 and abs(limiter.next_time - 102.5) < 1e-6,
              f"空闲后 wait 不应睡眠: {tp.sleeps}/{limiter.next_time}")