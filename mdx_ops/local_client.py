"""原生本地直连后端（LocalClient）：仅访问配置的本地三个根目录，删除移入系统回收站（空目录 rmdir）。"""

from __future__ import annotations

import errno
import os
import re
import shutil
import stat as stat_mod
import threading
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import system_trash
from .config import Config, ConfigError, is_local_path_under, normalize_local_path
from .openlist import ApiError, NotFoundError


def _iso_mtime(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone().isoformat(timespec="seconds")


def _validate_name(name: str) -> str:
    value = str(name or "")
    if not value or value in (".", "..") or "/" in value or "\\" in value or "\x00" in value:
        raise ConfigError(f"非法的文件/目录名称：{name!r}")
    if re.match(r"^[A-Za-z]:", value):
        raise ConfigError(f"名称不能包含盘符：{name!r}")
    return value


def _tree_sizes(root: Path) -> dict[str, int]:
    """统计目录下常规文件/符号链接的字节数（符号链接按链接长度计，不跟随）。"""
    out: dict[str, int] = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        kept_dirs = []
        for dname in dirnames:
            full = Path(dirpath) / dname
            if os.path.islink(full):
                out[str(full.relative_to(root)).replace("\\", "/")] = os.lstat(full).st_size
            else:
                kept_dirs.append(dname)
        dirnames[:] = kept_dirs
        for fname in filenames:
            full = Path(dirpath) / fname
            out[str(full.relative_to(root)).replace("\\", "/")] = os.lstat(full).st_size
    return out


class LocalClient:
    """与 OpenListClient 同接口的本机文件系统客户端。

    - ``list_all`` 目录不存在返回 None；权限等其它错误抛 ApiError，不吞成空列表。
    - 不跟随目录符号链接；文件符号链接按链接本体扫描和移动。
    - ``move``/``rename`` 绝不覆盖已有目标；跨设备 EXDEV 走复制→校验→无覆盖落位→删源。
    - ``remove`` 移入系统回收站（``system_trash``；确实为空的目录直接 ``os.rmdir``），失败抛错并保留源文件。
    """

    is_local = True

    def __init__(self, cfg: Config, trash_fn: Callable[[str], None] | None = None):
        if getattr(cfg, "backend", "openlist") != "local":
            raise ConfigError("LocalClient 只能用于 backend=local 的配置")
        self.cfg = cfg
        self.base = ""
        self.token = ""
        self.limiter = None
        self.call_count = 0
        self._lock = threading.RLock()
        self._trash_fn = trash_fn
        self.roots = [r for r in (cfg.source_root, cfg.dest_root, cfg.failed_root) if r]

    # ---------------- 路径安全 ----------------

    def _roots_contain(self, canonical: str) -> bool:
        return any(is_local_path_under(canonical, root) for root in self.roots)

    def assert_under_roots(self, canonical: str, *, follow_final: bool = False) -> str:
        """验证规范路径位于允许的三个根内，且父目录真实路径不借符号链接逃逸。"""
        c = normalize_local_path(canonical)
        if not self._roots_contain(c):
            raise ConfigError(f"本地操作路径越界（只允许 source_root/dest_root/failed_root）：{c}")
        # 词法解析父目录的真实位置，拦截根内指向根外的符号链接目录
        parent_real = Path(c).parent.resolve(strict=False).as_posix()
        roots_real = [Path(r).resolve(strict=False).as_posix() for r in self.roots]
        is_root_itself = any(is_local_path_under(c, r) and len(c) == len(r) for r in self.roots)
        if not is_root_itself and not any(is_local_path_under(parent_real, rr) for rr in roots_real):
            raise ConfigError(f"本地操作父目录经符号链接指向允许根之外，已拒绝：{c}")
        if follow_final:
            final_real = Path(c).resolve(strict=False).as_posix()
            if not any(is_local_path_under(final_real, rr) for rr in roots_real):
                raise ConfigError(f"本地目标经符号链接指向允许根之外，已拒绝：{c}")
        self.cfg.assert_under_temp(c)
        return c

    def fs_path(self, canonical: str, *, follow_final: bool = False) -> Path:
        """把业务规范路径转换为本机 Path（转换前强制校验位于三个根之内）。"""
        c = self.assert_under_roots(canonical, follow_final=follow_final)
        return Path(c)

    def local_fs_path(self, path: str) -> str:
        """供规格探测使用：返回校验后的本机文件路径字符串（不解析文件链接目标）。"""
        return str(self.fs_path(path))

    # ---------------- 基础元信息 ----------------

    @staticmethod
    def _entry_from_stat(name: str, st: os.stat_result) -> dict[str, Any]:
        return {
            "name": name,
            "is_dir": stat_mod.S_ISDIR(st.st_mode),
            "size": 0 if stat_mod.S_ISDIR(st.st_mode) else int(st.st_size),
            "modified": _iso_mtime(st.st_mtime),
            "id": f"{int(st.st_dev)}:{int(st.st_ino)}",
            "raw_url": "",
        }

    def list_all(self, path, refresh=True, per_page=1000) -> list[dict] | None:
        self.call_count += 1
        c = normalize_local_path(path)
        full = self.fs_path(c, follow_final=True)
        try:
            with os.scandir(full) as it:
                entries = list(it)
        except FileNotFoundError:
            return None
        except PermissionError as exc:
            raise ApiError("local_permission", f"本地目录无读取权限：{c}（{exc.strerror or 'PermissionError'}）") from exc
        except OSError as exc:
            if exc.errno == errno.ENOTDIR:
                raise ApiError("local_not_dir", f"本地路径不是目录：{c}") from exc
            raise ApiError("local_fs", f"本地目录读取失败：{c}（{type(exc).__name__}: {exc.strerror or exc}）") from exc
        out = []
        for entry in entries:
            child = f"{c}/{entry.name}"
            try:
                # 不跟随符号链接：链接到目录的条目 is_dir=False，业务层不会递归进入
                st = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise ApiError("local_fs", f"本地条目读取失败：{child}（{type(exc).__name__}）") from exc
            out.append(self._entry_from_stat(entry.name, st))
        return out

    def get_file_info(self, path) -> dict:
        self.call_count += 1
        full = self.fs_path(normalize_local_path(path), follow_final=False)
        try:
            st = os.lstat(full)
        except FileNotFoundError as exc:
            raise NotFoundError("local_missing", f"本地文件不存在：{path}") from exc
        except OSError as exc:
            raise ApiError("local_fs", f"本地文件状态读取失败：{path}（{type(exc).__name__}）") from exc
        return self._entry_from_stat(full.name, st)

    def mkdir(self, path):
        self.call_count += 1
        full = self.fs_path(normalize_local_path(path), follow_final=True)
        try:
            os.makedirs(full, exist_ok=True)
        except OSError as exc:
            raise ApiError("local_fs", f"本地目录创建失败：{path}（{type(exc).__name__}）") from exc
        return {}

    # ---------------- 移动/改名（不覆盖 + 跨盘回退） ----------------

    @staticmethod
    def _ensure_dir_exists(full: Path, label: str) -> None:
        try:
            ok = full.is_dir()
        except OSError as exc:
            raise ApiError("local_fs", f"{label}状态检查失败：{type(exc).__name__}") from exc
        if not ok:
            raise ApiError("local_fs", f"{label}不存在或不是目录：{full}")

    @staticmethod
    def _atomic_rename_noreplace(tmp: Path, dst: Path) -> None:
        """把已复制到同目录的临时文件原子落位为最终名，绝不覆盖已存在的最终文件。"""
        if dst.exists() or os.path.lexists(dst):
            raise FileExistsError(errno.EEXIST, "目标已存在", str(dst))
        try:
            # os.link 同盘原子创建硬链接且不覆盖目标；随后删除临时名
            os.link(tmp, dst)
        except FileExistsError:
            raise
        except OSError:
            # 不支持硬链接的文件系统：Windows os.rename 本身不覆盖；POSIX 先再查一次后 rename
            if os.name != "nt" and (dst.exists() or os.path.lexists(dst)):
                raise FileExistsError(errno.EEXIST, "目标已存在", str(dst))
            os.rename(tmp, dst)
        else:
            os.unlink(tmp)

    def _copy_move_cross_device(self, src: Path, dst: Path, st: os.stat_result) -> None:
        is_link = stat_mod.S_ISLNK(st.st_mode)
        is_dir = stat_mod.S_ISDIR(st.st_mode) and not is_link
        is_file = stat_mod.S_ISREG(st.st_mode) and not is_link
        if not (is_link or is_dir or is_file):
            raise ApiError("local_fs", f"跨盘移动不支持该特殊文件类型：{src.name}")

        needed = int(st.st_size)
        if is_dir:
            needed = sum(_tree_sizes(src).values())
        try:
            free = shutil.disk_usage(dst.parent).free
        except OSError as exc:
            raise ApiError("local_fs", f"无法检查跨盘目标磁盘空间：{dst.parent}（{type(exc).__name__}）") from exc
        if free < needed:
            raise ApiError("local_fs", "跨盘移动目标磁盘剩余空间不足，已取消（源文件未动）")

        ext = "" if (is_dir or is_link) else src.suffix
        tmp = dst.parent / f".mdx_tmp_{os.getpid()}_{os.urandom(6).hex()}{ext}"
        committed = False
        try:
            if is_link:
                target = os.readlink(src)
                target_is_dir = False
                try:
                    target_is_dir = stat_mod.S_ISDIR(os.stat(src).st_mode)
                except OSError:
                    pass
                os.symlink(target, tmp, target_is_directory=target_is_dir)
                if not os.path.islink(tmp) or os.readlink(tmp) != target:
                    raise OSError("跨盘符号链接复制校验失败")
            elif is_file:
                with open(src, "rb") as fin, open(tmp, "xb") as fout:
                    shutil.copyfileobj(fin, fout, length=1024 * 1024)
                    fout.flush()
                    os.fsync(fout.fileno())
                if os.lstat(tmp).st_size != int(st.st_size):
                    raise OSError(f"跨盘复制大小校验失败：期望 {st.st_size}，实际 {os.lstat(tmp).st_size}")
            else:
                shutil.copytree(src, tmp, symlinks=True)
                if _tree_sizes(tmp) != _tree_sizes(src):
                    raise OSError("跨盘目录复制大小校验失败")

            try:
                self._atomic_rename_noreplace(tmp, dst)
            except FileExistsError as exc:
                raise ApiError("local_exists", f"目标已存在，拒绝覆盖：{dst.name}") from exc
            committed = True
        except ApiError:
            raise
        except OSError as exc:
            raise ApiError("local_fs", f"跨盘复制/落位失败，源文件已保留：{type(exc).__name__}（{exc.strerror or 'IO 错误'}）") from exc
        finally:
            if not committed and os.path.lexists(tmp):
                try:
                    if tmp.is_dir() and not os.path.islink(tmp):
                        shutil.rmtree(tmp)
                    else:
                        os.unlink(tmp)
                except OSError:
                    pass

        # 最终目标已完整落位，最后才删除源；删除源失败时保留源并报错（不丢数据）
        try:
            if is_dir:
                shutil.rmtree(src)
            else:
                os.unlink(src)
        except OSError as exc:
            raise ApiError("local_fs", f"目标已写入，但源删除失败（源数据仍保留，请人工核对清理）：{src.name}（{type(exc).__name__}）") from exc

    def _move_fs_noreplace(self, src: Path, dst: Path) -> None:
        if os.path.normcase(str(src)) == os.path.normcase(str(dst)):
            return
        try:
            st = os.lstat(src)
        except FileNotFoundError as exc:
            raise ApiError("local_fs", f"源条目不存在：{src.name}") from exc
        except OSError as exc:
            raise ApiError("local_fs", f"无法读取源条目状态：{src.name}（{type(exc).__name__}）") from exc
        if dst.exists() or os.path.lexists(dst):
            raise ApiError("local_exists", f"目标已存在，拒绝覆盖：{dst.name}")
        try:
            os.rename(src, dst)
            return
        except OSError as exc:
            if dst.exists() or os.path.lexists(dst):
                raise ApiError("local_exists", f"目标已存在，拒绝覆盖：{dst.name}") from exc
            if exc.errno != errno.EXDEV:
                raise ApiError("local_fs", f"本地移动失败：{src.name} → {dst.parent.name}（{type(exc).__name__}）") from exc
        self._copy_move_cross_device(src, dst, st)

    def move(self, src_dir, dst_dir, name):
        self.call_count += 1
        name = _validate_name(name)
        with self._lock:
            src_parent = self.fs_path(normalize_local_path(src_dir), follow_final=True)
            dst_parent = self.fs_path(normalize_local_path(dst_dir), follow_final=True)
            self._ensure_dir_exists(src_parent, "源目录")
            self._ensure_dir_exists(dst_parent, "目标目录")
            src = self.fs_path(f"{src_parent.as_posix()}/{name}")
            dst = self.fs_path(f"{dst_parent.as_posix()}/{name}")
            self._move_fs_noreplace(src, dst)
            return {}

    def rename(self, path, new_name):
        self.call_count += 1
        new_name = _validate_name(new_name)
        with self._lock:
            src = self.fs_path(normalize_local_path(path), follow_final=False)
            parent = self.fs_path(normalize_local_path(src.parent.as_posix()), follow_final=True)
            dst = self.fs_path(f"{parent.as_posix()}/{new_name}")
            self._move_fs_noreplace(src, dst)
            return {}

    # ---------------- 删除 = 移入系统回收站 ----------------

    def remove(self, dir_path, names):
        """把 dir_path 下的条目移入系统回收站（确实为空的目录直接 rmdir）。

        任何回收站不可用/容量不足/权限不足/移动失败均抛 ApiError，绝不回退永久删除；
        调用方沿用既有 remove 语义（异常或回读仍存在 → 记失败、不更新历史库）。
        """
        name_list = list(names or [])
        self.call_count += 1
        if not name_list:
            return {}
        with self._lock:
            parent_c = self.assert_under_roots(normalize_local_path(dir_path), follow_final=True)
            parent_fs = self.fs_path(parent_c, follow_final=True)
            self._ensure_dir_exists(parent_fs, "目标父目录")
            mover = self._trash_fn or system_trash.move_to_trash
            for raw_name in name_list:
                name = _validate_name(raw_name)
                src_c = self.assert_under_roots(f"{parent_c}/{name}")
                src = Path(src_c)
                try:
                    os.lstat(src)
                except FileNotFoundError as exc:
                    raise ApiError("local_fs", f"待回收条目不存在：{name}") from exc
                except OSError as exc:
                    raise ApiError("local_fs", f"读取待回收条目失败：{name}（{type(exc).__name__}）") from exc
                try:
                    mover(str(src))
                except system_trash.SystemTrashError as exc:
                    raise ApiError("local_fs", f"移入系统回收站失败，源文件已保留：{name}（{exc}）") from exc
                except Exception as exc:
                    raise ApiError(
                        "local_fs",
                        f"移入系统回收站异常（{type(exc).__name__}），未视为删除成功：{name}",
                    ) from exc
                if os.path.lexists(src):
                    raise ApiError("local_fs", f"移入系统回收站后源条目仍存在，未视为删除成功：{name}")
            return {}
