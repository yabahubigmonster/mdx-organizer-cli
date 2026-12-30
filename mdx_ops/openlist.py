"""OpenList API 客户端：限速、重试、路径白名单。"""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request

from .config import Config, ConfigError, norm_path
from .http_safety import build_no_redirect_opener
from .privacy import scrub_secrets


class ApiError(RuntimeError):
    def __init__(self, code, message):
        self.code = str(code)
        self.message = str(message)
        super().__init__(f"[{self.code}] {self.message}")


class NotFoundError(ApiError):
    pass


class RateLimitError(ApiError):
    pass


class FatalAbort(RuntimeError):
    pass


class RateLimiter:
    def __init__(self, interval: float):
        self.interval = float(interval)
        self.lock = threading.Lock()
        self.next_time = 0.0

    def wait(self):
        with self.lock:
            now = time.monotonic()
            wait_s = max(0.0, self.next_time - now)
            self.next_time = max(now, self.next_time) + self.interval
        if wait_s > 0:
            time.sleep(wait_s)


class OpenListClient:
    is_local = False

    def __init__(self, cfg: Config):
        if not cfg.token:
            raise ConfigError("未配置 OpenList 令牌：请设置环境变量 OPENLIST_TOKEN 或在配置文件中填写 token")
        self.cfg = cfg
        self.base = cfg.base_url.rstrip("/")
        self.token = cfg.token
        self.interval = cfg.request_interval
        self.max_retries = cfg.max_retries
        self.limiter = RateLimiter(self.interval)
        self.stats_lock = threading.Lock()
        self.call_count = 0

    def _bump(self):
        with self.stats_lock:
            self.call_count += 1

    def _raw_post(self, path: str, body: dict) -> dict:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self.base + path, data=data,
            headers={"Authorization": self.token, "Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        with build_no_redirect_opener().open(req, timeout=60) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("OpenList 响应顶层不是 JSON 对象")
        return payload

    def api(self, path: str, body: dict) -> dict:
        # 所有接口都强制落在临时目录内，且排除目录不可进入
        for key in ("path", "src_dir", "dst_dir", "dir"):
            if key in body and body[key]:
                self.cfg.assert_under_temp(body[key])
        last = None
        for attempt in range(1, self.max_retries + 1):
            self.limiter.wait()
            self._bump()
            try:
                payload = self._raw_post(path, body)
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")[:300]
                last = ApiError(str(exc.code), scrub_secrets(f"HTTP {exc.code}: {detail}", secrets=[self.token]))
                if exc.code == 429 or exc.code >= 500:
                    time.sleep(min(20, 2 ** attempt))
                    continue
                raise last
            except Exception as exc:
                last = ApiError("network", scrub_secrets(repr(exc), secrets=[self.token]))
                time.sleep(min(15, 2 ** attempt))
                continue
            code = payload.get("code")
            if code == 200:
                return payload.get("data") or {}
            msg = scrub_secrets(str(payload.get("message") or ""), secrets=[self.token])
            low = msg.lower()
            if any(k in low for k in ("object not found", "not exist", "no such", "not found")):
                raise NotFoundError(code, msg)
            if str(code) == "429" or any(k in low for k in ("rate", "limit")) or any(k in msg for k in ("频繁", "受限")):
                last = RateLimitError(code, msg)
                time.sleep(min(20, 2 ** attempt))
                continue
            raise ApiError(code, msg)
        raise FatalAbort(f"API 重试耗尽 {path}: {last}")

    def list_all(self, path: str, refresh: bool = True, per_page: int = 1000):
        """返回目录条目列表；目录不存在返回 None。"""
        p = norm_path(path)
        items: list[dict] = []
        page = 1
        while True:
            try:
                data = self.api("/api/fs/list", {
                    "path": p, "password": "", "page": page, "per_page": per_page,
                    "refresh": bool(refresh and page == 1),
                })
            except NotFoundError:
                return None
            content = data.get("content") or []
            items.extend(content)
            total = int(data.get("total") or 0)
            if not content or len(items) >= total:
                break
            page += 1
            if page > 500:
                raise FatalAbort(f"分页过多: {p}")
        return items

    def get_file_info(self, path: str) -> dict:
        """只读读取文件信息（含 raw_url 下载直链），供规格探测的本地 Range 代理使用。"""
        return self.api("/api/fs/get", {"path": norm_path(path), "password": ""})

    def mkdir(self, path: str):
        return self.api("/api/fs/mkdir", {"path": norm_path(path)})

    def move(self, src_dir: str, dst_dir: str, name: str):
        return self.api("/api/fs/move", {
            "src_dir": norm_path(src_dir), "dst_dir": norm_path(dst_dir), "names": [name],
            "overwrite": False, "skip_existing": True, "follow_seed": False,
        })

    def rename(self, path: str, new_name: str):
        return self.api("/api/fs/rename", {
            "path": norm_path(path), "name": new_name, "overwrite": False, "follow_seed": False,
        })

    def remove(self, dir_path: str, names: list[str]):
        return self.api("/api/fs/remove", {"dir": norm_path(dir_path), "names": list(names)})