"""系统回收站后端（纯标准库）：Windows 预检 + SHFileOperationW，Linux freedesktop.org Trash 1.0。

安全红线：
- 任何回收站不可用、容量不足、权限不足或操作失败都抛 ``SystemTrashError``，绝不回退永久删除源文件。
- 仅确实为空的目录允许直接 ``os.rmdir``（无内容可丢）。
- Windows 的 WinDLL / winreg 仅在 ``sys.platform == 'win32'`` 且实际实例化调用时加载；Linux CI 可直接导入本模块。
- 业务层只在 ``backend='local'``（默认关闭的附属功能）时经 ``LocalClient`` 调用本模块；openlist 模式不经过这里。
"""

from __future__ import annotations

import ctypes
import errno
import ntpath
import os
import re
import shutil
import stat
import sys
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Any

# Windows Shell / 卷常量
DRIVE_FIXED = 3
FO_DELETE = 3
FOF_SILENT = 0x0004
FOF_NOCONFIRMATION = 0x0010
FOF_ALLOWUNDO = 0x0040
FOF_NOERRORUI = 0x0400
FOF_WANTNUKEWARNING = 0x4000
# 不带 FOF_WANTNUKEWARNING（可能弹 UI 或允许确认后永久删除），全部走静默不确认
WIN32_DELETE_FLAGS = FOF_SILENT | FOF_NOCONFIRMATION | FOF_ALLOWUNDO | FOF_NOERRORUI
FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
DEFAULT_RECYCLE_CAP_PCT = 0.05
PER_ITEM_OVERHEAD_BYTES = 4096

_BITBUCKET_KEY_FMT = r"Software\Microsoft\Windows\CurrentVersion\Explorer\BitBucket\Volume\{}"
_EXPLORER_POLICY_KEY = r"Software\Microsoft\Windows\CurrentVersion\Policies\Explorer"
_VOL_GUID_RE = re.compile(r"\{[0-9A-Fa-f-]+\}")


class SystemTrashError(RuntimeError):
    """移入系统回收站失败；调用方必须视为未删除并保留源文件。"""


class _SHQUERYRBINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint),
        ("i64Size", ctypes.c_longlong),
        ("i64NumItems", ctypes.c_longlong),
    ]


class _SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [
        ("hwnd", ctypes.c_void_p),
        ("wFunc", ctypes.c_uint),
        ("pFrom", ctypes.c_wchar_p),
        ("pTo", ctypes.c_wchar_p),
        ("fFlags", ctypes.c_ushort),
        ("fAnyOperationsAborted", ctypes.c_int),
        ("hNameMappings", ctypes.c_void_p),
        ("lpszProgressTitle", ctypes.c_wchar_p),
    ]


def _build_delete_shfileop(abs_path: str) -> tuple[Any, Any]:
    """构造 FO_DELETE 的 SHFILEOPSTRUCTW；pFrom 用独立 Unicode 缓冲保存双 NUL 结尾防 GC 回收。"""
    normalized = ntpath.normpath(str(abs_path))
    # create_unicode_buffer 默认再补 1 个 NUL，配合字符串尾部显式 1 个 NUL 形成双 NUL 终止
    from_buf = ctypes.create_unicode_buffer(normalized + "\0")
    op = _SHFILEOPSTRUCTW()
    op.hwnd = None
    op.wFunc = FO_DELETE
    op.pFrom = ctypes.cast(from_buf, ctypes.c_wchar_p)
    op.pTo = None
    op.fFlags = WIN32_DELETE_FLAGS
    op.fAnyOperationsAborted = False
    op.hNameMappings = None
    op.lpszProgressTitle = None
    return op, from_buf


class Win32TrashApi:
    """Windows Shell32/Kernel32/注册表封装（仅 win32 实例化；参数类型在实例化时绑定）。"""

    _kernel32: Any
    _shell32: Any

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise SystemTrashError("当前系统不是 Windows，无法加载 Windows 回收站接口，源文件已保留")
        windll = getattr(ctypes, "WinDLL", None)
        if windll is None:
            raise SystemTrashError("当前环境不支持 ctypes.WinDLL，已保留源文件")
        self._kernel32 = windll("kernel32", use_last_error=True)
        self._shell32 = windll("shell32", use_last_error=True)

        self._kernel32.GetDriveTypeW.argtypes = [ctypes.c_wchar_p]
        self._kernel32.GetDriveTypeW.restype = ctypes.c_uint

        self._kernel32.GetVolumeNameForVolumeMountPointW.argtypes = [
            ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32,
        ]
        self._kernel32.GetVolumeNameForVolumeMountPointW.restype = ctypes.c_int

        self._kernel32.GetDiskFreeSpaceExW.argtypes = [
            ctypes.c_wchar_p, ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint64), ctypes.c_void_p,
        ]
        self._kernel32.GetDiskFreeSpaceExW.restype = ctypes.c_int

        self._shell32.SHQueryRecycleBinW.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(_SHQUERYRBINFO)]
        self._shell32.SHQueryRecycleBinW.restype = ctypes.c_int32

        self._shell32.SHFileOperationW.argtypes = [ctypes.POINTER(_SHFILEOPSTRUCTW)]
        self._shell32.SHFileOperationW.restype = ctypes.c_int

    def get_drive_type(self, root: str) -> int:
        return int(self._kernel32.GetDriveTypeW(root))

    def get_volume_guid(self, root: str) -> str:
        buf = ctypes.create_unicode_buffer(128)
        ok = self._kernel32.GetVolumeNameForVolumeMountPointW(root, buf, len(buf))
        if not ok or not buf.value:
            raise SystemTrashError("无法获取磁盘卷 GUID，无法核查回收站配置，已保留文件")
        m = _VOL_GUID_RE.search(buf.value)
        return m.group(0) if m else buf.value.rstrip("\\").rsplit("\\", 1)[-1]

    def get_volume_total_bytes(self, root: str) -> int:
        total = ctypes.c_uint64(0)
        ok = self._kernel32.GetDiskFreeSpaceExW(root, None, ctypes.byref(total), None)
        if not ok or total.value <= 0:
            raise SystemTrashError("无法读取卷总容量，无法预估回收站容量，已保留文件")
        return int(total.value)

    def read_registry_dword(self, hive: str, key_path: str, value_name: str) -> int | None:
        if sys.platform != "win32":
            raise SystemTrashError("当前系统不是 Windows，拒绝读取 Windows 注册表，已保留文件")
        import winreg

        hive_const = winreg.HKEY_CURRENT_USER if hive.upper() == "HKCU" else winreg.HKEY_LOCAL_MACHINE
        try:
            with winreg.OpenKey(hive_const, key_path, 0, winreg.KEY_READ) as key:
                try:
                    value, vtype = winreg.QueryValueEx(key, value_name)
                except FileNotFoundError:
                    return None
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise SystemTrashError(
                f"读取回收站注册表配置失败（{exc.strerror or type(exc).__name__}），已保留文件"
            ) from exc
        if vtype == winreg.REG_DWORD and isinstance(value, int):
            return int(value) & 0xFFFFFFFF
        return None

    def query_recycle_bin(self, root: str) -> tuple[int, int]:
        """返回 (i64Size, i64NumItems)；查询失败抛 SystemTrashError 由预检拒绝删除。"""
        info = _SHQUERYRBINFO()
        info.cbSize = ctypes.sizeof(_SHQUERYRBINFO)
        hr = int(self._shell32.SHQueryRecycleBinW(root, ctypes.byref(info)))
        if hr != 0:
            raise SystemTrashError(f"查询 Windows 回收站当前占用失败（HRESULT={hr:#x}），已保留文件")
        if info.i64Size < 0 or info.i64NumItems < 0:
            raise SystemTrashError("Windows 回收站占用统计异常，已保留文件")
        return int(info.i64Size), int(info.i64NumItems)

    def sh_file_delete(self, abs_path: str) -> tuple[int, bool]:
        """调用 SHFileOperationW（FO_DELETE + FOF_ALLOWUNDO 等静默标志），返回 (返回码, 是否中止)。"""
        op, from_buf = _build_delete_shfileop(abs_path)
        _ = from_buf  # 保持缓冲引用存活至调用结束
        ret = int(self._shell32.SHFileOperationW(ctypes.byref(op)))
        return ret, bool(op.fAnyOperationsAborted)


def _is_reparse_point(st: os.stat_result) -> bool:
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & FILE_ATTRIBUTE_REPARSE_POINT)


def measure_item_size_and_count(path: str) -> tuple[int, int]:
    """递归统计待删除项总字节数与文件项数（不跟随符号链接目录或 reparse point）。"""
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return max(0, int(st.st_size)), 1
    total = 0
    files = 0
    stack = [path]
    while stack:
        cur = stack.pop()
        with os.scandir(cur) as it:
            for entry in it:
                try:
                    est = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if stat.S_ISDIR(est.st_mode) and not _is_reparse_point(est):
                    stack.append(entry.path)
                else:
                    total += max(0, int(est.st_size))
                    files += 1
    return total, max(1, files)


def _extract_guid_key_name(volume_guid: str) -> str:
    m = _VOL_GUID_RE.search(str(volume_guid or ""))
    if m:
        return m.group(0)
    tail = str(volume_guid or "").rstrip("\\").rsplit("\\", 1)[-1]
    return tail


def _drive_root_for_windows_path(path: str) -> tuple[str, str]:
    raw = str(path or "").strip()
    if not raw or "\x00" in raw or raw.startswith(("\\\\", "//")):
        raise SystemTrashError("路径不是本地盘符绝对路径（UNC/网络路径不支持），Windows 回收站不可用，已保留文件")
    drive, _ = ntpath.splitdrive(raw)
    if not re.match(r"^[A-Za-z]:$", drive or ""):
        raise SystemTrashError("路径缺少本地盘符（UNC/相对路径不支持），Windows 回收站不可用，已保留文件")
    abs_path = ntpath.normpath(raw)
    if not ntpath.isabs(abs_path):
        raise SystemTrashError("路径不是完整绝对路径，Windows 回收站不可用，已保留文件")
    return abs_path, f"{drive.upper()}\\"


def windows_volume_trash_precheck(
    drive_root: str,
    *,
    api: Any,
    item_size: int,
    item_count: int,
) -> tuple[int, int]:
    """删除前逐项预检；返回删除前回收站占用 ``(used_size, used_items)``，不通过抛 SystemTrashError。"""
    drive_type = api.get_drive_type(drive_root)
    if drive_type != DRIVE_FIXED:
        raise SystemTrashError(
            f"不在本地固定磁盘（GetDriveType={drive_type}，U盘/可移动盘/网络映射/光驱等），"
            "Windows 回收站不可用，已保留文件"
        )

    policy_values: dict[str, list[int | None]] = {}
    for hive in ("HKCU", "HKLM"):
        policy_values[hive] = [
            api.read_registry_dword(hive, _EXPLORER_POLICY_KEY, "NoRecycleFiles"),
            api.read_registry_dword(hive, _EXPLORER_POLICY_KEY, "RecycleBinSize"),
        ]
    if any(no_rec == 1 for no_rec, _ in policy_values.values()):
        raise SystemTrashError("组策略已禁用回收站（NoRecycleFiles=1），删除将永久删除文件，已保留文件")

    size_pcts = [int(pct) for _no, pct in policy_values.values() if pct is not None]
    if any(pct <= 0 for pct in size_pcts):
        raise SystemTrashError("组策略回收站容量比例 RecycleBinSize<=0（已禁用），已保留文件")

    vol_guid = api.get_volume_guid(drive_root)
    guid_key = _extract_guid_key_name(vol_guid)
    bitbucket_key = _BITBUCKET_KEY_FMT.format(guid_key)
    nuke = api.read_registry_dword("HKCU", bitbucket_key, "NukeOnDelete")
    if nuke == 1:
        raise SystemTrashError("该磁盘回收站已被关闭（NukeOnDelete=1），删除会永久删除文件，已保留文件")

    max_capacity_mb = api.read_registry_dword("HKCU", bitbucket_key, "MaxCapacity")
    total_bytes = api.get_volume_total_bytes(drive_root)
    if max_capacity_mb is not None:
        cap = int(max_capacity_mb) * 1024 * 1024
    else:
        cap = int(total_bytes * DEFAULT_RECYCLE_CAP_PCT)
    for pct in size_pcts:
        cap = min(cap, int(total_bytes * pct / 100))

    used_size, used_items = api.query_recycle_bin(drive_root)
    if cap <= 0 or (used_size + int(item_size) + PER_ITEM_OVERHEAD_BYTES * max(1, int(item_count))) >= cap:
        raise SystemTrashError(
            f"回收站剩余容量不足/项目过大（项目约 {item_size} B，回收站上限 {cap} B、已用 {used_size} B），"
            "放不进回收站，已保留文件（不永久删除）；可清空回收站、调大回收站容量后重试"
        )
    return int(used_size), int(used_items)


def move_to_trash_windows(
    path: str | os.PathLike[str],
    *,
    api: Any = None,
    platform: str | None = None,
    measure_fn: Any = None,
    lexists_fn: Any = None,
) -> None:
    """Windows 单项移入系统回收站；预检或执行/复核失败抛 SystemTrashError。"""
    plat = sys.platform if platform is None else platform
    if plat != "win32":
        raise SystemTrashError(f"当前平台（{plat}）不是 Windows，拒绝调用 Windows 回收站接口，源文件已保留")

    abs_path, drive_root = _drive_root_for_windows_path(os.fspath(path))
    backend = api if api is not None else Win32TrashApi()
    measure = measure_fn or measure_item_size_and_count
    lexists = lexists_fn or os.path.lexists

    try:
        item_size, item_count = measure(abs_path)
    except SystemTrashError:
        raise
    except OSError as exc:
        raise SystemTrashError(
            f"无法统计待删除项目大小/数量（{exc.strerror or type(exc).__name__}），已保留文件"
        ) from exc

    used_size, used_items = windows_volume_trash_precheck(
        drive_root, api=backend, item_size=int(item_size), item_count=int(item_count),
    )

    try:
        ret, aborted = backend.sh_file_delete(abs_path)
    except SystemTrashError:
        raise
    except Exception as exc:
        raise SystemTrashError(
            f"调用 Windows 回收站删除接口异常（{type(exc).__name__}），已保留文件"
        ) from exc

    still_exists = bool(lexists(abs_path))
    if ret != 0 or aborted:
        raise SystemTrashError(
            f"Windows 移入回收站失败（返回码 {ret}，操作中止={aborted}），"
            + ("源文件仍在原位已保留，未视为删除成功" if still_exists else "源路径已消失但 Shell 返回失败，请人工核查")
        )
    if still_exists:
        raise SystemTrashError("SHFileOperationW 后源文件仍存在，删除未完成，源文件已保留")

    after_size, after_items = backend.query_recycle_bin(drive_root)
    if after_items <= used_items and after_size <= used_size:
        raise SystemTrashError(
            "未能确认进入回收站，可能已被永久删除（源文件已消失但回收站统计未增长；"
            "此情况无法自动回滚，请立即人工核查系统回收站）"
        )


# ---------------- Linux / freedesktop.org Trash 1.0 ----------------


def get_home_trash_dir(*, env: dict[str, str] | None = None, home: Path | None = None) -> Path:
    """``$XDG_DATA_HOME/Trash``（未设或空则 ``~/.local/share/Trash``）；动态读取 HOME 便于隔离。"""
    environ = os.environ if env is None else env
    xdg = str(environ.get("XDG_DATA_HOME") or "").strip()
    if xdg:
        return Path(xdg) / "Trash"
    base_home = Path(home) if home is not None else Path.home()
    return base_home / ".local" / "share" / "Trash"


def _prepare_trash_dirs(trash_dir: Path) -> tuple[Path, Path]:
    """确保 trash_dir 下 files/ 与 info/ 存在、是目录且可写/可进入；失败抛 OSError。"""
    trash_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    files_dir = trash_dir / "files"
    info_dir = trash_dir / "info"
    files_dir.mkdir(exist_ok=True, mode=0o700)
    info_dir.mkdir(exist_ok=True, mode=0o700)
    for sub in (files_dir, info_dir):
        st = os.lstat(sub)
        if not stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode):
            raise PermissionError(errno.EACCES, f"回收站子目录不是普通目录：{sub.name}")
        if not os.access(sub, os.W_OK | os.X_OK):
            raise PermissionError(errno.EACCES, f"回收站子目录权限不足不可写：{sub.name}")
    return files_dir, info_dir


def _is_usable_sticky_dot_trash(dot_trash: Path, access_fn, lstat_fn) -> bool:
    try:
        st = lstat_fn(dot_trash)
    except OSError:
        return False
    return (
        stat.S_ISDIR(st.st_mode)
        and not stat.S_ISLNK(st.st_mode)
        and bool(st.st_mode & stat.S_ISVTX)
        and bool(access_fn(dot_trash, os.W_OK | os.X_OK))
    )


def _is_usable_plain_dir(path: Path, access_fn, lstat_fn) -> bool:
    try:
        st = lstat_fn(path)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode) and bool(access_fn(path, os.W_OK | os.X_OK))


def find_mount_topdir(path: Path, *, lstat_fn=None) -> Path:
    """从目标（按 lstat，不跟随符号链接本体）所在目录向上按 st_dev 找挂载根目录。"""
    lstat = lstat_fn or os.lstat
    src = Path(os.path.abspath(str(path)))
    st = lstat(src)
    probe = src if (stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode)) else src.parent
    while True:
        parent = probe.parent
        if parent == probe:
            return probe
        try:
            if lstat(probe).st_dev != lstat(parent).st_dev:
                return probe
        except OSError:
            return probe
        probe = parent


def _device_of_nearest_existing(path: Path) -> int | None:
    cur = path
    while True:
        if os.path.lexists(cur):
            try:
                return int(os.stat(cur).st_dev)
            except OSError:
                return None
        if cur.parent == cur:
            return None
        cur = cur.parent


def select_linux_trash(
    src: Path,
    st: os.stat_result,
    *,
    home_trash: Path | None = None,
    topdir: Path | None = None,
    uid: int | None = None,
    access_fn=None,
    lstat_fn=None,
) -> tuple[Path, Path | None]:
    """按规范选择回收站目录，返回 ``(trash_dir, topdir_for_relative_or_None)``。

    - 与 home trash 同设备 → home trash；
    - 跨设备依次尝试 ``$topdir/.Trash/<uid>``（要求 .Trash 存在、目录、非链接、sticky、可写）与 ``$topdir/.Trash-<uid>``；
    - topdir 两个均不可用/创建失败 → 回退 home trash（后续跨设备复制）；
    - 全部不可用 → 抛 SystemTrashError，绝不擦除源文件。
    """
    access = access_fn or os.access
    lstat = lstat_fn or os.lstat
    uid_val = int(uid) if uid is not None else (int(os.getuid()) if hasattr(os, "getuid") else 0)
    ht = Path(home_trash) if home_trash is not None else get_home_trash_dir()
    tp = Path(topdir) if topdir is not None else find_mount_topdir(src, lstat_fn=lstat)

    home_dev = _device_of_nearest_existing(ht)
    if home_dev is not None and home_dev == int(st.st_dev):
        try:
            _prepare_trash_dirs(ht)
            return ht, None
        except OSError as exc:
            raise SystemTrashError(
                f"Home trash 目录权限不足/不可写（{exc.strerror or type(exc).__name__}），已保留源文件"
            ) from exc

    # 跨设备：1) $topdir/.Trash/<uid>
    dot_trash = tp / ".Trash"
    if _is_usable_sticky_dot_trash(dot_trash, access, lstat):
        user_trash = dot_trash / str(uid_val)
        try:
            if os.path.lexists(user_trash) and not _is_usable_plain_dir(user_trash, access, lstat):
                raise PermissionError(errno.EACCES, "已有 .Trash/<uid> 不可用")
            _prepare_trash_dirs(user_trash)
            return user_trash, tp
        except OSError:
            pass

    # 2) $topdir/.Trash-<uid>
    dash_trash = tp / f".Trash-{uid_val}"
    try:
        created = not os.path.lexists(dash_trash)
        if created:
            dash_trash.mkdir(mode=0o700)
            try:
                os.chmod(dash_trash, 0o700)
            except OSError:
                pass
        if not _is_usable_plain_dir(dash_trash, access, lstat):
            raise PermissionError(errno.EACCES, ".Trash-<uid> 不是可写目录")
        _prepare_trash_dirs(dash_trash)
        return dash_trash, tp
    except OSError:
        pass

    # 3) failsafe 回退 home trash（跨设备复制）
    try:
        _prepare_trash_dirs(ht)
        return ht, None
    except OSError as exc:
        raise SystemTrashError(
            f"系统回收站均不可用（topdir 回收站与 home trash 均不可写/权限不足："
            f"{exc.strerror or type(exc).__name__}），已拒绝并保留源文件"
        ) from exc


def build_trashinfo_text(path_value: str, *, now: datetime | None = None) -> str:
    """生成 ``.trashinfo`` 内容（UTF-8 字节 percent-encoded Path、本地时间 DeletionDate）。"""
    encoded = urllib.parse.quote(str(path_value), safe="/", encoding="utf-8", errors="strict")
    stamp = (now or datetime.now()).strftime("%Y-%m-%dT%H:%M:%S")
    return f"[Trash Info]\nPath={encoded}\nDeletionDate={stamp}\n"


def _claim_trash_name(
    info_dir: Path, files_dir: Path, orig_name: str, path_value: str, *, now: datetime | None = None,
) -> tuple[str, Path]:
    """先在 info/ 以 O_CREAT|O_EXCL 原子占名（同名冲突依次 <stem>.1、<stem>.2…），绝不覆盖 files 已有内容。"""
    base = Path(orig_name)
    seq = 0
    while True:
        cand = orig_name if seq == 0 else f"{base.stem}.{seq}{base.suffix}"
        seq += 1
        dst_files = files_dir / cand
        if os.path.lexists(dst_files):
            continue
        info_path = info_dir / f"{cand}.trashinfo"
        try:
            fd = os.open(str(info_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        except OSError as exc:
            raise SystemTrashError(
                f"创建 .trashinfo 失败（{exc.strerror or type(exc).__name__}），未移动源文件"
            ) from exc
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                f.write(build_trashinfo_text(path_value, now=now))
                f.flush()
                os.fsync(f.fileno())
        except OSError as exc:
            _remove_path_quietly(info_path)
            raise SystemTrashError(
                f"写入 .trashinfo 失败（{exc.strerror or type(exc).__name__}），已清理未完整信息文件并保留源文件"
            ) from exc
        return cand, info_path


def _tree_rel_sizes(root: Path) -> dict[str, int]:
    out: dict[str, int] = {}
    stack = [root]
    while stack:
        cur = stack.pop()
        with os.scandir(cur) as it:
            for entry in it:
                est = entry.stat(follow_symlinks=False)
                rel = (Path(entry.path).relative_to(root)).as_posix()
                if stat.S_ISDIR(est.st_mode) and not stat.S_ISLNK(est.st_mode) and not _is_reparse_point(est):
                    stack.append(Path(entry.path))
                else:
                    out[rel] = int(est.st_size)
    return out


def _remove_path_quietly(path: Path) -> bool:
    try:
        if not os.path.lexists(path):
            return True
        if stat.S_ISDIR(os.lstat(path).st_mode) and not stat.S_ISLNK(os.lstat(path).st_mode):
            shutil.rmtree(path)
        else:
            os.unlink(path)
        return not os.path.lexists(path)
    except OSError:
        return False


def _copy_cross_device_to_files(src: Path, files_dir: Path, cand: str, st: os.stat_result) -> Path:
    """跨设备：复制到 files/ 临时名 → 校验大小 → 同目录改名落位；任何失败清理临时文件并抛错（源不动）。"""
    dst = files_dir / cand
    is_link = stat.S_ISLNK(st.st_mode)
    is_dir = stat.S_ISDIR(st.st_mode) and not is_link
    if not (is_link or is_dir or stat.S_ISREG(st.st_mode)):
        raise SystemTrashError("跨设备回收不支持该特殊文件类型，已保留源文件")

    ext = "" if (is_dir or is_link) else src.suffix
    tmp = files_dir / f".mdx_trash_tmp_{os.getpid()}_{os.urandom(6).hex()}{ext}"
    try:
        if is_link:
            target = os.readlink(src)
            os.symlink(target, tmp)
            if not os.path.islink(tmp) or os.readlink(tmp) != target:
                raise OSError(errno.EIO, "符号链接回收复制校验失败")
        elif is_dir:
            shutil.copytree(src, tmp, symlinks=True, copy_function=shutil.copy2)
            if _tree_rel_sizes(tmp) != _tree_rel_sizes(src):
                raise OSError(errno.EIO, "跨设备目录回收大小校验不一致")
        else:
            with open(src, "rb") as fin, open(tmp, "xb") as fout:
                shutil.copyfileobj(fin, fout, length=1024 * 1024)
                fout.flush()
                os.fsync(fout.fileno())
            if int(os.lstat(tmp).st_size) != int(st.st_size):
                raise OSError(errno.EIO, "跨设备文件回收大小校验不一致")
        if os.path.lexists(dst):
            raise FileExistsError(errno.EEXIST, "目标名已被占用")
        os.rename(tmp, dst)
        return dst
    except Exception as exc:
        _remove_path_quietly(tmp)
        if isinstance(exc, SystemTrashError):
            raise
        raise SystemTrashError(
            f"跨设备复制到系统回收站失败（{getattr(exc, 'strerror', None) or type(exc).__name__}），源文件已完整保留"
        ) from exc


def move_to_trash_freedesktop(
    path: str | os.PathLike[str],
    *,
    home_trash: Path | None = None,
    topdir: Path | None = None,
    uid: int | None = None,
    now: datetime | None = None,
    access_fn=None,
    lstat_fn=None,
) -> Path | None:
    """按 freedesktop.org Trash 1.0 将条目移入系统回收站；成功返回 files/ 内路径（空目录 rmdir 返回 None）。

    注意：now/access_fn/lstat_fn 仅用于自测注入；生产调用不传。
    """
    src = Path(os.path.abspath(str(path)))
    lstat = lstat_fn or os.lstat
    try:
        st = lstat(src)
    except OSError as exc:
        raise SystemTrashError(f"无法读取待回收条目状态（{type(exc).__name__}），源文件已保留") from exc

    is_real_dir = stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode)
    if is_real_dir:
        try:
            with os.scandir(src) as it:
                is_empty = next(it, None) is None
        except OSError as exc:
            raise SystemTrashError(f"无法检查目录是否为空（{type(exc).__name__}），已保留目录") from exc
        if is_empty:
            try:
                os.rmdir(src)
                return None
            except OSError as exc:
                raise SystemTrashError(f"空目录移除失败（{exc.strerror or type(exc).__name__}），已保留目录") from exc

    trash_dir, top_for_rel = select_linux_trash(
        src, st, home_trash=home_trash, topdir=topdir, uid=uid, access_fn=access_fn, lstat_fn=lstat,
    )
    try:
        files_dir, info_dir = _prepare_trash_dirs(trash_dir)
    except OSError as exc:
        raise SystemTrashError(f"回收站目录准备失败（{exc.strerror or type(exc).__name__}），已保留源文件") from exc

    if top_for_rel is not None:
        try:
            rel = src.relative_to(Path(os.path.abspath(str(top_for_rel)))).as_posix()
        except ValueError:
            rel = ""
        if not rel or rel.startswith("/") or ".." in rel.split("/"):
            # 无法得到合法相对 topdir 路径时拒绝，避免写出含 .. 或错误相对基准的 trashinfo
            raise SystemTrashError("无法计算相对回收站挂载根的路径，已拒绝并保留源文件")
        path_value = rel
    else:
        path_value = src.as_posix()

    orig_name = src.name
    if not orig_name:
        raise SystemTrashError("待回收条目名称非法，已保留源文件")

    cand, info_path = _claim_trash_name(info_dir, files_dir, orig_name, path_value, now=now)
    files_dst: Path | None = None
    renamed_direct = False
    succeeded = False
    try:
        files_dst = files_dir / cand
        try:
            os.rename(src, files_dst)
            renamed_direct = True
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise SystemTrashError(
                    f"移入回收站目录失败（{exc.strerror or type(exc).__name__}），源文件已保留"
                ) from exc
            files_dst = _copy_cross_device_to_files(src, files_dir, cand, st)

        if not renamed_direct:
            # 跨设备复制已落位并校验后才删源；删源失败回滚回收站副本并保留源
            try:
                if is_real_dir:
                    shutil.rmtree(src)
                else:
                    os.unlink(src)
            except OSError as exc:
                rolled_back = _remove_path_quietly(files_dst)
                raise SystemTrashError(
                    "回收站副本已写入但删除源文件失败"
                    + ("，已回滚回收站副本并保留源文件" if rolled_back else "（回收站副本回滚未完成，源文件仍保留）")
                    + f"：{exc.strerror or type(exc).__name__}"
                ) from exc
        succeeded = True
        return files_dst
    finally:
        if not succeeded:
            # 注意顺序：先确保回收站 files 内本次新建副本已清理，再删 info，避免 info/files 错配
            if files_dst is not None and not renamed_direct and os.path.lexists(files_dst):
                _remove_path_quietly(files_dst)
            _remove_path_quietly(info_path)


# ---------------- 统一入口与 doctor 非破坏检查 ----------------


def _rmdir_if_truly_empty(path: str | os.PathLike[str]) -> bool:
    """若 path 是确实为空的真实目录（非符号链接）则直接 os.rmdir 并返回 True；非空目录返回 False。"""
    st = os.lstat(path)
    if not (stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode)):
        return False
    try:
        with os.scandir(path) as it:
            is_empty = next(it, None) is None
    except OSError as exc:
        raise SystemTrashError(f"无法检查目录是否为空（{type(exc).__name__}），已保留目录") from exc
    if not is_empty:
        return False
    try:
        os.rmdir(path)
        return True
    except OSError as exc:
        raise SystemTrashError(f"空目录移除失败（{exc.strerror or type(exc).__name__}），已保留目录") from exc


def move_to_trash(path: str | os.PathLike[str], *, platform: str | None = None) -> None:
    """按当前平台把条目移入系统回收站；失败抛 SystemTrashError，绝不永久删除源文件。

    仅确实为空的目录直接 ``os.rmdir``；不支持的平台一律拒绝并保留源。
    """
    plat = sys.platform if platform is None else platform
    if plat != "win32" and not (plat.startswith("linux") or plat in ("freebsd", "openbsd", "netbsd")):
        raise SystemTrashError(f"当前平台（{plat}）未配置系统回收站后端，已保留源文件（不永久删除）")
    try:
        if _rmdir_if_truly_empty(path):
            return
    except FileNotFoundError as exc:
        raise SystemTrashError("待回收条目不存在，未执行删除") from exc
    if plat == "win32":
        move_to_trash_windows(path)
    else:
        move_to_trash_freedesktop(path)


def check_linux_home_trash(*, home_trash: Path | None = None) -> tuple[bool, str]:
    """doctor 非破坏检查：home trash 目录或最近已存在父目录的可创建/可写性（不删除、不探测写文件）。"""
    ht = Path(home_trash) if home_trash is not None else get_home_trash_dir()
    try:
        if os.path.lexists(ht):
            st = os.lstat(ht)
            if not stat.S_ISDIR(st.st_mode):
                return False, f"Home trash 路径已存在但不是目录：{ht}（桌面/会话回收站不可用）"
            if not os.access(ht, os.W_OK | os.X_OK):
                return False, f"Home trash 权限不足不可写：{ht}（桌面/会话回收站不可用，删除会被拒绝）"
            for sub_name in ("files", "info"):
                sub = ht / sub_name
                if os.path.lexists(sub) and (not sub.is_dir() or not os.access(sub, os.W_OK | os.X_OK)):
                    return False, f"Home trash 子目录 {sub_name}/ 不可写或不是目录：{sub}（权限不足）"
            return True, f"Home trash 目录存在且可写：{ht}（遵循 freedesktop 回收站，桌面可见）"
        probe = ht.parent
        while not os.path.lexists(probe) and probe.parent != probe:
            probe = probe.parent
        if probe.is_dir() and os.access(probe, os.W_OK | os.X_OK):
            return True, f"Home trash 尚未创建但父目录可写、可自动创建：{ht}（桌面/会话回收站可用）"
        return False, f"Home trash 及其父目录权限不足/不可写，无法创建：{ht}"
    except OSError as exc:
        return False, f"检查 Home trash 状态失败（{exc.strerror or type(exc).__name__}）：{ht}"


def check_windows_trash_for_paths(paths: list[str], *, api: Any = None) -> tuple[bool, str]:
    """doctor 非破坏检查：各路径所在卷是否本地固定磁盘、回收站是否被关闭/禁用（不删文件、不弹 UI）。"""
    backend = api if api is not None else Win32TrashApi()
    roots: list[str] = []
    for raw in paths:
        try:
            _abs, root = _drive_root_for_windows_path(raw)
        except SystemTrashError as exc:
            return False, str(exc)
        if root not in roots:
            roots.append(root)
    try:
        for root in roots:
            dtype = backend.get_drive_type(root)
            if dtype != DRIVE_FIXED:
                return False, f"卷 {root} 不是本地固定磁盘（GetDriveType={dtype}），Windows 回收站不可用，本地删除会被拒绝"
            for hive in ("HKCU", "HKLM"):
                if backend.read_registry_dword(hive, _EXPLORER_POLICY_KEY, "NoRecycleFiles") == 1:
                    return False, f"组策略已禁用回收站（{hive} NoRecycleFiles=1），本地删除会被拒绝并保留文件"
                pct = backend.read_registry_dword(hive, _EXPLORER_POLICY_KEY, "RecycleBinSize")
                if pct is not None and int(pct) <= 0:
                    return False, f"组策略回收站容量比例无效/禁用（{hive} RecycleBinSize={pct}）"
            vol_guid = backend.get_volume_guid(root)
            bitbucket_key = _BITBUCKET_KEY_FMT.format(_extract_guid_key_name(vol_guid))
            if backend.read_registry_dword("HKCU", bitbucket_key, "NukeOnDelete") == 1:
                return False, f"卷 {root} 回收站已被关闭（NukeOnDelete=1），本地删除会被拒绝并保留文件"
        return True, (
            "三个根所在卷均为本地固定磁盘且回收站已启用（未做删除探测；单文件仍受回收站容量上限约束，"
            "超出时删除会被拒绝并保留文件）"
        )
    except SystemTrashError as exc:
        return False, str(exc)
