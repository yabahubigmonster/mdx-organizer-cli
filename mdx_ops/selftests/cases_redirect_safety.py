"""离线自测：带令牌请求不跟随重定向（避免 Authorization 被 3xx 带到其他主机）。"""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from ..config import Config
from ..http_safety import build_no_redirect_opener
from ..openlist import ApiError, OpenListClient, RateLimiter
from ..tgto_sync import trigger_strm_sync

OL_TOKEN = "OL_REDIRECT_SECRET_TOKEN_5x8z"
TGTO_TOKEN = "TGTO_REDIRECT_SECRET_TOKEN_2w4y"
REDIRECT_CODES = (301, 302, 303, 307, 308)


class _TinyServer:
    """记录请求并按 responder 返回 (status, headers, body) 的本地 HTTP 服务。"""

    def __init__(self, responder: Callable[[dict], tuple[int, dict[str, str], bytes]]):
        self.lock = threading.Lock()
        self.requests: list[dict] = []
        self.responder = responder
        app = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, fmt, *args):  # noqa: A003 - 静默测试日志
                pass

            def _handle(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length > 0 else b""
                record = {
                    "method": self.command,
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": raw,
                }
                with app.lock:
                    app.requests.append(record)
                status, headers, body = app.responder(record)
                try:
                    self.send_response(status)
                    for key, value in headers.items():
                        self.send_header(key, value)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    if body:
                        self.wfile.write(body)
                except OSError:
                    pass

            do_GET = _handle
            do_POST = _handle

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(
            target=lambda: self.server.serve_forever(poll_interval=0.02), daemon=True,
        )

    @property
    def url(self) -> str:
        host, port = self.server.server_address[:2]
        host_text = host.decode("ascii", errors="replace") if isinstance(host, bytes) else str(host)
        return f"http://{host_text}:{int(port)}"

    def start(self) -> _TinyServer:
        self.thread.start()
        return self

    def stop(self) -> None:
        try:
            self.server.shutdown()
        finally:
            self.server.server_close()
            self.thread.join(timeout=5)

    def __enter__(self) -> _TinyServer:
        return self.start()

    def __exit__(self, exc_type, exc, tb):
        self.stop()
        return False

    def snapshot(self) -> list[dict]:
        with self.lock:
            return list(self.requests)

    def reset(self) -> None:
        with self.lock:
            self.requests.clear()


def _json_responder(status: int, payload: dict) -> Callable[[dict], tuple[int, dict[str, str], bytes]]:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def responder(_record: dict) -> tuple[int, dict[str, str], bytes]:
        return status, {"Content-Type": "application/json"}, raw

    return responder


def _redirect_responder(status: int, location: str) -> Callable[[dict], tuple[int, dict[str, str], bytes]]:
    def responder(_record: dict) -> tuple[int, dict[str, str], bytes]:
        return status, {"Location": location}, b""

    return responder


def _ol_cfg(url: str) -> Config:
    return Config(
        base_url=url, token=OL_TOKEN, source_root="/盘/待整理", dest_root="/盘/已整理",
        failed_root="/盘/识别失败", exclude_names=["私密"], threshold_bytes=0,
        request_interval=0.0, max_retries=3, workers=1, dir_settle_seconds=0.0,
        history_db="", spec_cache="",
    )


def _tg_cfg(url: str) -> Config:
    return Config(
        base_url="http://127.0.0.1:5244", token="OL_TEST_TOKEN_x",
        source_root="/盘/待整理", dest_root="/盘/已整理", failed_root="",
        exclude_names=[], history_db="", spec_cache="", probe_specs=False,
        tgto_sync_enabled=True, tgto_base_url=url, tgto_token=TGTO_TOKEN,
        tgto_group_id="group-ok-0001",
    )


def _run_redirect_safety_test(check):
    canary: _TinyServer = _TinyServer(_json_responder(200, {"ok": True})).start()
    try:
        # a. 底层 helper：302 直接抛 HTTPError(302)，不访问 Location 目标
        with _TinyServer(_redirect_responder(302, f"{canary.url}/direct")) as direct_srv:
            req = urllib.request.Request(
                direct_srv.url + "/x", data=b"{}",
                headers={"Authorization": "Bearer TEST", "Content-Type": "application/json"},
                method="POST",
            )
            caught: Any = None
            try:
                build_no_redirect_opener().open(req, timeout=10)
            except urllib.error.HTTPError as exc:
                caught = exc
            check(isinstance(caught, urllib.error.HTTPError) and caught.code == 302 and canary.snapshot() == [],
                  f"build_no_redirect_opener 对 302 应抛 HTTPError(302) 且不访问 Location，实际 {caught!r}")

        # b. OpenList：301/302/303/307/308 均不跟随、不重试、不泄露令牌
        for code in REDIRECT_CODES:
            canary.reset()
            with _TinyServer(_redirect_responder(code, f"{canary.url}/ol-{code}")) as srv:
                client = OpenListClient(_ol_cfg(srv.url))
                client.limiter = RateLimiter(0.0)
                err: Any = None
                try:
                    client.api("/api/fs/list", {"path": "/盘/待整理"})
                except ApiError as exc:
                    err = exc
                check(isinstance(err, ApiError) and err.code == str(code),
                      f"OpenList 收到 HTTP {code} 应以 ApiError({code}) 失败，实际 {err!r}")
                check(canary.snapshot() == [] and len(srv.snapshot()) == 1 and client.call_count == 1,
                      f"OpenList 收到 HTTP {code} 不得跟随重定向/重试："
                      f"canary={len(canary.snapshot())} 请求={len(srv.snapshot())} 调用={client.call_count}")
                check(OL_TOKEN not in str(err), f"OpenList HTTP {code} 错误信息不得包含令牌")

        # c. TgtoDrive：301/302/303/307/308 均返回 ok=False/status=<code>，不访问 Location，结果无令牌
        for code in REDIRECT_CODES:
            canary.reset()
            with _TinyServer(_redirect_responder(code, f"{canary.url}/tg-{code}")) as srv:
                res = trigger_strm_sync(_tg_cfg(srv.url))
                text = json.dumps(res, ensure_ascii=False)
                check(res.get("attempted") is True and res.get("ok") is False and res.get("status") == code,
                      f"TgtoDrive 收到 HTTP {code} 应返回 ok=False/status={code}，实际 {res!r}")
                check(canary.snapshot() == [], f"TgtoDrive 收到 HTTP {code} 不得跟随重定向到 Location 目标")
                check(TGTO_TOKEN not in text, f"TgtoDrive HTTP {code} 结果不得包含令牌：{text}")

        # d. 对照：禁止重定向不影响正常响应
        with _TinyServer(_json_responder(200, {"code": 200, "message": "success", "data": {"x": 1}})) as ok_srv:
            client = OpenListClient(_ol_cfg(ok_srv.url))
            client.limiter = RateLimiter(0.0)
            data = client.api("/api/fs/list", {"path": "/盘/待整理"})
            check(data == {"x": 1}, f"禁止重定向不应影响 OpenList 正常 200 响应，实际 {data!r}")
        with _TinyServer(_json_responder(202, {"success": True, "task_id": "task-ok-001"})) as ok_srv:
            res = trigger_strm_sync(_tg_cfg(ok_srv.url))
            check(res.get("ok") is True and res.get("status") == 202 and res.get("task_id") == "task-ok-001",
                  f"禁止重定向不应影响 TgtoDrive 正常 202 响应，实际 {res!r}")
    finally:
        canary.stop()
