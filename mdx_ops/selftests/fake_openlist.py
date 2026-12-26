"""本地回环假 OpenList 服务：真实 HTTP（urllib）+ 内存文件树，供离线客户端/CLI 测试使用。

不联网、不接触真实 OpenList；只监听 127.0.0.1 随机端口，测试结束即关闭。
响应结构按 OpenList `/api/fs/list|get|mkdir|move|rename|remove` 的真实形态构造：
成功为 HTTP 200 + `{"code": 200, "message": "success", "data": ...}`；
业务错误为 HTTP 200 + `{"code": <非200>, "message": "...", "data": null}`。
"""
from __future__ import annotations

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from ..config import ConfigError, norm_path

DROP_CONNECTION = object()
READ_PATHS = frozenset({"/api/fs/list", "/api/fs/get"})

_DEFAULT_MODIFIED = "2026-01-02T03:04:05.000000+08:00"


class FakeOpenListServer:
    """可编程的最小 OpenList：nodes 中 None 表示目录，int 表示文件大小。"""

    def __init__(self, files: dict[str, int] | None = None, dirs: list[str] | None = None):
        self.lock = threading.Lock()
        self.nodes: dict[str, int | None] = {"/": None}
        self.requests: list[dict] = []
        self.fail_hook = None  # callable(path, body) -> None | (status, payload) | DROP_CONNECTION
        for d in dirs or []:
            self._ensure_dir(d)
        for path, size in (files or {}).items():
            self._ensure_dir(path.rsplit("/", 1)[0] or "/")
            self.nodes[path] = int(size)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(self))
        self.server.daemon_threads = True
        self._thread = threading.Thread(
            target=lambda: self.server.serve_forever(poll_interval=0.02), daemon=True,
        )

    # ---- 生命周期 ----
    @property
    def url(self) -> str:
        host, port = self.server.server_address[:2]
        host_text = host.decode("ascii", errors="replace") if isinstance(host, bytes) else str(host)
        return f"http://{host_text}:{int(port)}"

    def start(self) -> FakeOpenListServer:
        self._thread.start()
        return self

    def stop(self) -> None:
        try:
            self.server.shutdown()
        finally:
            self.server.server_close()
            self._thread.join(timeout=5)

    def __enter__(self) -> FakeOpenListServer:
        return self.start()

    def __exit__(self, exc_type, exc, tb):
        self.stop()
        return False

    # ---- 断言辅助 ----
    def reset_requests(self) -> None:
        with self.lock:
            self.requests.clear()

    def write_requests(self) -> list[dict]:
        with self.lock:
            return [r for r in self.requests if r["path"] not in READ_PATHS]

    def request_paths(self) -> list[str]:
        with self.lock:
            return [r["path"] for r in self.requests]

    def snapshot_nodes(self) -> dict[str, int | None]:
        with self.lock:
            return dict(self.nodes)

    # ---- 内存文件树 ----
    def _ensure_dir(self, path: str) -> None:
        parts = [p for p in str(path).strip("/").split("/") if p]
        cur = ""
        for part in parts:
            cur = f"{cur}/{part}"
            self.nodes.setdefault(cur, None)

    def _children(self, directory: str) -> list[dict]:
        prefix = directory.rstrip("/") + "/"
        out = []
        for p in sorted(self.nodes):
            if p.startswith(prefix) and p != directory:
                rest = p[len(prefix):]
                if "/" not in rest:
                    val = self.nodes[p]
                    is_dir = val is None
                    out.append({
                        "name": rest,
                        "size": self._agg(p) if is_dir else int(val if val is not None else 0),
                        "is_dir": is_dir,
                        "modified": _DEFAULT_MODIFIED,
                        "created": _DEFAULT_MODIFIED,
                        "sign": "",
                        "thumb": "",
                        "type": 2 if is_dir else 1,
                        "hashinfo": "{}",
                        "hash_info": None,
                    })
        return out

    def _agg(self, directory: str) -> int:
        prefix = directory.rstrip("/") + "/"
        total = 0
        for p, val in self.nodes.items():
            if p.startswith(prefix) and val is not None:
                total += int(val)
        return total

    def _subtree(self, path: str) -> list[str]:
        prefix = path + "/"
        return [p for p in self.nodes if p == path or p.startswith(prefix)]

    # ---- 接口分发 ----
    def handle(self, path: str, body: dict) -> tuple[int, object]:
        if self.fail_hook is not None:
            res = self.fail_hook(path, body)
            if res is not None:
                return res
        try:
            with self.lock:
                return self._dispatch(path, body or {})
        except ConfigError as exc:
            return 200, {"code": 400, "message": str(exc), "data": None}

    def _dispatch(self, path: str, body: dict) -> tuple[int, object]:
        if path == "/api/fs/list":
            p = norm_path(body.get("path") or "/")
            if p not in self.nodes or self.nodes[p] is not None:
                return 200, {"code": 500, "message": f"object not found: {p}", "data": None}
            items = self._children(p)
            page = max(1, int(body.get("page") or 1))
            per_page = max(1, int(body.get("per_page") or 1000))
            start = (page - 1) * per_page
            content = items[start:start + per_page]
            return 200, {
                "code": 200, "message": "success",
                "data": {
                    "content": content, "total": len(items), "readme": "",
                    "write": True, "provider": "fake", "storage": {},
                },
            }
        if path == "/api/fs/get":
            p = norm_path(body.get("path") or "")
            if p not in self.nodes or self.nodes[p] is None:
                return 200, {"code": 500, "message": f"object not found: {p}", "data": None}
            name = p.rsplit("/", 1)[-1]
            return 200, {
                "code": 200, "message": "success",
                "data": {
                    "name": name, "size": int(self.nodes[p] or 0), "is_dir": False,
                    "modified": _DEFAULT_MODIFIED, "created": _DEFAULT_MODIFIED,
                    "sign": "", "thumb": "", "type": 1, "hashinfo": "{}",
                    "header": "", "raw_url": f"{self.url}/d/{name}?sign=fake",
                    "provider": "fake",
                },
            }
        if path == "/api/fs/mkdir":
            p = norm_path(body.get("path") or "")
            self._ensure_dir(p)
            return 200, {"code": 200, "message": "success", "data": None}
        if path == "/api/fs/move":
            src_dir = norm_path(body.get("src_dir") or "")
            dst_dir = norm_path(body.get("dst_dir") or "")
            if dst_dir not in self.nodes or self.nodes[dst_dir] is not None:
                return 200, {"code": 500, "message": f"object not found: {dst_dir}", "data": None}
            overwrite = bool(body.get("overwrite"))
            skip_existing = bool(body.get("skip_existing"))
            for name in body.get("names") or []:
                src = norm_path(f"{src_dir}/{name}")
                dst = norm_path(f"{dst_dir}/{name}")
                if src not in self.nodes:
                    return 200, {"code": 500, "message": f"object not found: {src}", "data": None}
                if dst in self.nodes:
                    if overwrite:
                        for key in self._subtree(dst):
                            self.nodes.pop(key, None)
                    elif skip_existing:
                        continue
                    else:
                        return 200, {"code": 500, "message": f"file exists: {dst}", "data": None}
                for key in self._subtree(src):
                    new_key = dst + key[len(src):]
                    self.nodes[new_key] = self.nodes.pop(key)
            return 200, {"code": 200, "message": "success", "data": None}
        if path == "/api/fs/rename":
            src = norm_path(body.get("path") or "")
            name = str(body.get("name") or "")
            if src not in self.nodes:
                return 200, {"code": 500, "message": f"object not found: {src}", "data": None}
            parent = src.rsplit("/", 1)[0] or "/"
            dst = norm_path(f"{parent}/{name}")
            if dst in self.nodes and not bool(body.get("overwrite")):
                return 200, {"code": 500, "message": f"file exists: {dst}", "data": None}
            for key in self._subtree(src):
                new_key = dst + key[len(src):]
                self.nodes[new_key] = self.nodes.pop(key)
            return 200, {"code": 200, "message": "success", "data": None}
        if path == "/api/fs/remove":
            dir_path = norm_path(body.get("dir") or "")
            for name in body.get("names") or []:
                target = norm_path(f"{dir_path}/{name}")
                if target not in self.nodes:
                    return 200, {"code": 500, "message": f"object not found: {target}", "data": None}
                for key in self._subtree(target):
                    self.nodes.pop(key, None)
            return 200, {"code": 200, "message": "success", "data": None}
        return 200, {"code": 404, "message": f"unknown api: {path}", "data": None}


def _make_handler(app: FakeOpenListServer):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, fmt, *args):  # noqa: A003 - 静默测试日志
            pass

        def _send(self, status: int, payload) -> None:
            if isinstance(payload, (bytes, bytearray)):
                raw = bytes(payload)
            elif isinstance(payload, str):
                raw = payload.encode("utf-8")
            else:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):  # noqa: N802 - http.server 约定
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length > 0 else b""
            try:
                body = json.loads(raw.decode("utf-8")) if raw else {}
            except Exception:
                self._send(400, {"code": 400, "message": "invalid json", "data": None})
                return
            record = {
                "path": self.path,
                "body": body,
                "headers": {k.lower(): v for k, v in self.headers.items()},
                "method": self.command,
            }
            with app.lock:
                app.requests.append(record)
            try:
                status, payload = app.handle(self.path, body)
            except Exception as exc:  # pragma: no cover - 测试辅助自身异常要显式暴露
                self._send(500, {"code": 500, "message": f"fake server error: {exc!r}", "data": None})
                return
            if payload is DROP_CONNECTION:
                self.close_connection = True
                try:
                    self.connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    self.connection.close()
                except OSError:
                    pass
                return
            self._send(status, payload)

    return Handler