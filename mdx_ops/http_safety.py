"""HTTP 安全辅助：禁止自动跟随重定向，避免 Authorization/令牌被 3xx 带到其他主机。

urllib 默认的 ``HTTPRedirectHandler`` 遇到 301/302/303/307/308 会跟随 ``Location``，
并保留 ``Authorization`` 等请求头；带令牌请求（OpenList、TgtoDrive）一律用
``build_no_redirect_opener`` 构建的 opener，3xx 会按 HTTP 错误上抛、不自动重发。
"""
from __future__ import annotations

import urllib.request
from typing import Any


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """拒绝一切自动重定向：不跟随 Location，也不向新地址重发请求头。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def build_no_redirect_opener(*handlers: Any) -> urllib.request.OpenerDirector:
    """返回带“禁止重定向”策略的 opener，可叠加自定义 HTTP/HTTPS handler。"""
    return urllib.request.build_opener(NoRedirectHandler(), *handlers)
