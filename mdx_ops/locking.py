"""运行目录进程级互斥锁：防止两个终端同时对同一计划/修复目录执行写操作。"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import BinaryIO

from .openlist import FatalAbort


class RunDirLock:
    """跨平台独占文件锁；进程退出或 release 时由操作系统自动释放。"""

    def __init__(self, run_dir, filename: str = "run.lock"):
        self.path = Path(run_dir) / filename
        self._fh: BinaryIO | None = None

    def acquire(self) -> RunDirLock:
        if self._fh is not None:
            return self
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+b")
        try:
            if sys.platform == "win32":
                import msvcrt
                fh.seek(0, os.SEEK_END)
                if fh.tell() == 0:
                    fh.write(b"\0")
                    fh.flush()
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            try:
                fh.close()
            except OSError:
                pass
            raise FatalAbort(
                "该运行目录正在被另一个进程执行（未获取到进程锁）；"
                "请等待其结束或确认无并发任务后重试"
            ) from exc
        self._fh = fh
        return self

    def release(self):
        """释放锁并尽量删除锁文件（避免运行目录残留 0 字节 apply.lock/repair.lock）。"""
        fh = self._fh
        if fh is None:
            return
        self._fh = None
        if sys.platform == "win32":
            # Windows 无法删除仍被打开的文件：先解锁并关闭，再尽力删除；
            # 若此刻恰有别的进程已打开同一锁文件，删除会失败，残留空文件无害。
            try:
                import msvcrt
                try:
                    fh.seek(0)
                    try:
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
                finally:
                    try:
                        fh.close()
                    except OSError:
                        pass
            finally:
                try:
                    self.path.unlink()
                except OSError:
                    pass
        else:
            # POSIX：持锁期间先 unlink 再解锁关闭；即使有进程在 unlink 后新建同名文件
            # 并加锁，也是在本进程临界区结束之后，不会出现两个持锁者同时写。
            try:
                self.path.unlink()
            except OSError:
                pass
            try:
                import fcntl
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            finally:
                try:
                    fh.close()
                except OSError:
                    pass

    def __enter__(self) -> RunDirLock:
        return self.acquire()

    def __exit__(self, exc_type, exc, tb):
        self.release()
        return False