"""本地令牌加密存储：Windows DPAPI / POSIX 本地密钥 + HMAC-SHA256 认证加密。

设计要点：
- 零第三方依赖，仅使用 Python 标准库与 Windows 自带 API。
- Windows：当前用户作用域 DPAPI（``CRYPTPROTECT_UI_FORBIDDEN``），密文前缀 ``dpapi:v1:``。
- POSIX：本地密钥文件 ``~/.config/mdx-tool/secret.key``（32 字节随机值，创建即 0600，
  已存在则校验长度并收紧权限）；随机 16B nonce，HMAC-SHA256 派生 enc/mac 密钥，
  HMAC-CTR 流加密 + HMAC 标签（encrypt-then-MAC，先校验标签再解密），密文前缀
  ``local:v1:``，载荷为 ``nonce(16) + tag(32) + ciphertext``。
- 解密失败（缺密钥、换机器/用户、密文损坏或被篡改）抛出友好错误；
  错误信息不包含密文或明文。
"""
from __future__ import annotations

import base64
import binascii
import ctypes
import hashlib
import hmac
import os
from pathlib import Path
from typing import Any

DPAPI_PREFIX = "dpapi:v1:"
LOCAL_PREFIX = "local:v1:"
DEFAULT_LOCAL_KEY_PATH = ("~/.config/mdx-tool/secret.key")

_KEY_LEN = 32
_NONCE_LEN = 16
_TAG_LEN = 32
_BLOCK_LEN = 32
_DPAPI_UI_FORBIDDEN = 0x1
_DPAPI_ENTROPY = b"mdx-tool-token-v1"
_LOCAL_ENC_INFO = b"mdx-secret-v1-enc"
_LOCAL_MAC_INFO = b"mdx-secret-v1-mac"
_LOCAL_TAG_INFO = b"mdx-secret-v1-tag"


class SecretStoreError(RuntimeError):
    """令牌加密/解密失败（错误信息不含密文或明文）。"""


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.c_void_p)]


def _friendly_decrypt_error(detail: str = "") -> str:
    msg = "无法解密已保存的令牌"
    if detail:
        msg += f"（{detail}）"
    return msg + "；请重新运行 config-init 生成配置，或设置 OPENLIST_TOKEN 环境变量"


def default_local_key_path() -> Path:
    return Path(DEFAULT_LOCAL_KEY_PATH).expanduser()


def _ensure_key_permissions(path: Path) -> None:
    if os.name != "posix":
        return
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _read_key_file(path: Path, *, create: bool) -> bytes:
    path = Path(path)
    if not path.exists():
        if not create:
            raise SecretStoreError(_friendly_decrypt_error("未找到本地密钥文件"))
        try:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            key = os.urandom(_KEY_LEN)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            if hasattr(os, "O_BINARY"):
                flags |= getattr(os, "O_BINARY")
            try:
                fd = os.open(str(path), flags, 0o600)
            except FileExistsError:
                pass
            else:
                try:
                    try:
                        fchmod = getattr(os, "fchmod", None)
                        if fchmod is not None:
                            fchmod(fd, 0o600)
                    except OSError:
                        pass
                    with os.fdopen(fd, "wb") as fh:
                        fh.write(key)
                except Exception:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                    raise
                _ensure_key_permissions(path)
                return key
        except SecretStoreError:
            raise
        except OSError as exc:
            raise SecretStoreError(f"无法创建本地密钥文件：{exc.strerror or 'IO 错误'}") from exc
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise SecretStoreError(_friendly_decrypt_error(f"无法读取本地密钥文件：{exc.strerror or 'IO 错误'}")) from exc
    if len(data) != _KEY_LEN:
        raise SecretStoreError(_friendly_decrypt_error("本地密钥文件长度异常"))
    _ensure_key_permissions(path)
    return data


def _derive_keys(key: bytes, nonce: bytes) -> tuple[bytes, bytes]:
    enc_key = hmac.new(key, _LOCAL_ENC_INFO + nonce, hashlib.sha256).digest()
    mac_key = hmac.new(key, _LOCAL_MAC_INFO + nonce, hashlib.sha256).digest()
    return enc_key, mac_key


def _xor_keystream(data: bytes, enc_key: bytes, nonce: bytes) -> bytes:
    """HMAC-CTR 流：keystream_block(i) = HMAC-SHA256(enc_key, nonce || i)。"""
    out = bytearray(len(data))
    counter = 0
    pos = 0
    while pos < len(data):
        block = hmac.new(
            enc_key, nonce + counter.to_bytes(8, "big"), hashlib.sha256
        ).digest()
        chunk = data[pos:pos + _BLOCK_LEN]
        for idx, byte in enumerate(chunk):
            out[pos + idx] = byte ^ block[idx]
        pos += len(chunk)
        counter += 1
    return bytes(out)


def _local_tag(mac_key: bytes, nonce: bytes, ciphertext: bytes) -> bytes:
    return hmac.new(mac_key, _LOCAL_TAG_INFO + nonce + ciphertext, hashlib.sha256).digest()


def _b64decode(text: str) -> bytes:
    try:
        return base64.b64decode(text.encode("ascii"), validate=True)
    except (binascii.Error, ValueError, UnicodeEncodeError) as exc:
        raise SecretStoreError(_friendly_decrypt_error("密文格式无效")) from exc


def _dpapi_call(data: bytes, *, protect: bool) -> bytes:
    windll: Any = getattr(ctypes, "windll", None)
    if windll is None:
        raise SecretStoreError("当前平台不支持 Windows DPAPI")
    crypt32 = windll.crypt32
    kernel32 = windll.kernel32
    if protect:
        func = crypt32.CryptProtectData
        func.argtypes = [
            ctypes.POINTER(_DataBlob), ctypes.c_wchar_p, ctypes.POINTER(_DataBlob),
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(_DataBlob),
        ]
    else:
        func = crypt32.CryptUnprotectData
        func.argtypes = [
            ctypes.POINTER(_DataBlob), ctypes.c_void_p, ctypes.POINTER(_DataBlob),
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(_DataBlob),
        ]
    func.restype = ctypes.c_int
    local_free = kernel32.LocalFree
    local_free.argtypes = [ctypes.c_void_p]
    local_free.restype = ctypes.c_void_p

    in_buf = ctypes.create_string_buffer(data, max(len(data), 1))
    ent_buf = ctypes.create_string_buffer(_DPAPI_ENTROPY, len(_DPAPI_ENTROPY))
    in_blob = _DataBlob(len(data), ctypes.cast(in_buf, ctypes.c_void_p))
    ent_blob = _DataBlob(len(_DPAPI_ENTROPY), ctypes.cast(ent_buf, ctypes.c_void_p))
    out_blob = _DataBlob()
    description = ctypes.c_wchar_p("MDx整理工具 OpenList 令牌")

    if protect:
        ok = func(
            ctypes.byref(in_blob), description, ctypes.byref(ent_blob),
            None, None, _DPAPI_UI_FORBIDDEN, ctypes.byref(out_blob),
        )
    else:
        ok = func(
            ctypes.byref(in_blob), None, ctypes.byref(ent_blob),
            None, None, _DPAPI_UI_FORBIDDEN, ctypes.byref(out_blob),
        )
    if not ok:
        err = kernel32.GetLastError()
        if protect:
            raise SecretStoreError(f"DPAPI 加密失败（错误码 {err}）")
        raise SecretStoreError(_friendly_decrypt_error(f"DPAPI 解密失败，错误码 {err}"))
    try:
        if not out_blob.pbData or out_blob.cbData <= 0:
            raise SecretStoreError(_friendly_decrypt_error("DPAPI 返回空结果"))
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        local_free(out_blob.pbData)


def protect_secret(text: str, *, backend: str | None = None,
                   key_path: str | os.PathLike[str] | None = None) -> str:
    """加密令牌文本，返回带前缀的密文字符串。

    backend: ``"dpapi"`` / ``"local"``；默认 Windows 用 DPAPI，其它平台用本地密钥。
    key_path: 仅 local 后端使用，默认 ``~/.config/mdx-tool/secret.key``。
    """
    if not isinstance(text, str):
        raise SecretStoreError("待加密令牌必须是字符串")
    mode = backend or ("dpapi" if os.name == "nt" else "local")
    raw = text.encode("utf-8")
    if mode == "dpapi":
        if os.name != "nt":
            raise SecretStoreError("当前平台不支持 DPAPI 加密")
        return DPAPI_PREFIX + base64.b64encode(_dpapi_call(raw, protect=True)).decode("ascii")
    if mode == "local":
        path = Path(key_path) if key_path is not None else default_local_key_path()
        key = _read_key_file(path, create=True)
        nonce = os.urandom(_NONCE_LEN)
        enc_key, mac_key = _derive_keys(key, nonce)
        ciphertext = _xor_keystream(raw, enc_key, nonce)
        tag = _local_tag(mac_key, nonce, ciphertext)
        payload = nonce + tag + ciphertext
        return LOCAL_PREFIX + base64.b64encode(payload).decode("ascii")
    raise SecretStoreError(f"未知的加密后端：{mode}")


def unprotect_secret(blob: str, *, key_path: str | os.PathLike[str] | None = None) -> str:
    """解密由 ``protect_secret`` 生成的密文；失败抛出 SecretStoreError（不含密文/明文）。"""
    if not isinstance(blob, str) or not blob:
        raise SecretStoreError(_friendly_decrypt_error("密文为空"))
    if blob.startswith(DPAPI_PREFIX):
        if os.name != "nt":
            raise SecretStoreError(_friendly_decrypt_error("该密文由 Windows DPAPI 生成，当前平台无法解密"))
        data = _b64decode(blob[len(DPAPI_PREFIX):])
        raw = _dpapi_call(data, protect=False)
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SecretStoreError(_friendly_decrypt_error("明文编码无效")) from exc
    if blob.startswith(LOCAL_PREFIX):
        payload = _b64decode(blob[len(LOCAL_PREFIX):])
        if len(payload) < _NONCE_LEN + _TAG_LEN:
            raise SecretStoreError(_friendly_decrypt_error("密文长度异常"))
        nonce = payload[:_NONCE_LEN]
        tag = payload[_NONCE_LEN:_NONCE_LEN + _TAG_LEN]
        ciphertext = payload[_NONCE_LEN + _TAG_LEN:]
        path = Path(key_path) if key_path is not None else default_local_key_path()
        key = _read_key_file(path, create=False)
        enc_key, mac_key = _derive_keys(key, nonce)
        expected = _local_tag(mac_key, nonce, ciphertext)
        if not hmac.compare_digest(tag, expected):
            raise SecretStoreError(_friendly_decrypt_error("密文校验失败或密钥不匹配"))
        raw = _xor_keystream(ciphertext, enc_key, nonce)
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SecretStoreError(_friendly_decrypt_error("明文编码无效")) from exc
    raise SecretStoreError(_friendly_decrypt_error("不支持的密文格式"))