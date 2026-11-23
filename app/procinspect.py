"""通过 /proc 扫描日志目录下仍被进程持有的（含已删除）文件。

只依赖标准库，所有信息直接来自 Linux 的 /proc/<pid>/fd 与 /proc/<pid>/fdinfo。
"""
from __future__ import annotations

import os
import stat
from dataclasses import dataclass, field


@dataclass
class Holder:
    pid: int
    comm: str
    cmdline: str
    fd: int
    flags: int
    mode: str

    @property
    def flags_text(self) -> str:
        parts = []
        if self.flags & os.O_APPEND:
            parts.append("O_APPEND")
        if self.flags & os.O_WRONLY:
            parts.append("O_WRONLY")
        elif self.flags & os.O_RDWR:
            parts.append("O_RDWR")
        elif self.flags & os.O_RDONLY:
            parts.append("O_RDONLY")
        if self.flags & os.O_NONBLOCK:
            parts.append("O_NONBLOCK")
        return "|".join(parts) or "0"

    @property
    def is_appender(self) -> bool:
        return bool(self.flags & os.O_APPEND)

    def as_dict(self) -> dict:
        return {
            "pid": self.pid,
            "comm": self.comm,
            "cmdline": self.cmdline,
            "fd": self.fd,
            "flags": self.flags,
            "mode": self.mode,
            "flags_text": self.flags_text,
            "is_appender": self.is_appender,
        }


@dataclass
class HeldFile:
    dev: int
    inode: int
    deleted_path: str
    exists_on_disk: bool
    size_bytes: int
    allocated_bytes: int
    blocks: int
    nlink: int
    holders: list[Holder] = field(default_factory=list)

    @property
    def key(self) -> str:
        return f"{self.dev}:{self.inode}"


def _read_comm(pid: int) -> str:
    try:
        with open(f"/proc/{pid}/comm", "r", encoding="utf-8", errors="replace") as fh:
            return fh.read().strip()
    except OSError:
        return "?"


def _read_cmdline(pid: int) -> str:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            raw = fh.read().replace(b"\x00", b" ").strip()
        return raw.decode("utf-8", errors="replace")
    except OSError:
        return ""


def _list_pids() -> list[int]:
    pids: list[int] = []
    for name in os.listdir("/proc"):
        if name.isdigit():
            pids.append(int(name))
    return sorted(pids)


def scan_held_files(log_dir: str) -> dict[str, HeldFile]:
    """扫描 log_dir 下所有被进程打开的文件，按 (dev, inode) 聚合。

    路径被删除但 fd 仍然持有的文件也会出现在结果中，这正是本页面要回收的目标。
    """
    log_dir = os.path.abspath(log_dir)
    result: dict[str, HeldFile] = {}

    for pid in _list_pids():
        fd_dir = f"/proc/{pid}/fd"
        try:
            fd_names = os.listdir(fd_dir)
        except OSError:
            # 进程刚好退出，或权限不足
            continue

        for fd_name in fd_names:
            try:
                fd = int(fd_name)
            except ValueError:
                continue
            try:
                target = os.readlink(f"{fd_dir}/{fd_name}")
            except OSError:
                continue

            deleted = target.endswith(" (deleted)")
            path = target[: -len(" (deleted)")] if deleted else target
            if os.path.dirname(os.path.abspath(path)) != log_dir:
                continue

            try:
                st = os.stat(f"{fd_dir}/{fd_name}")
                with open(f"/proc/{pid}/fdinfo/{fd_name}", "r", encoding="utf-8") as fh:
                    fdinfo = fh.read()
            except OSError:
                continue

            flags = 0
            for line in fdinfo.splitlines():
                if line.startswith("flags:"):
                    flags = int(line.split()[1], 8)
                    break

            holder = Holder(
                pid=pid,
                comm=_read_comm(pid),
                cmdline=_read_cmdline(pid),
                fd=fd,
                flags=flags,
                mode=stat.filemode(st.st_mode),
            )

            key = f"{st.st_dev}:{st.st_ino}"
            held = result.get(key)
            if held is None:
                held = HeldFile(
                    dev=st.st_dev,
                    inode=st.st_ino,
                    deleted_path=path,
                    exists_on_disk=os.path.exists(path),
                    size_bytes=st.st_size,
                    allocated_bytes=st.st_blocks * 512,
                    blocks=st.st_blocks,
                    nlink=st.st_nlink,
                )
                result[key] = held
            held.holders.append(holder)

    return result


def find_holders_for_inode(log_dir: str, inode: int) -> list[Holder]:
    """确认指定 inode 目前还有哪些持有者（用于"是否真正释放"的判定）。"""
    out: list[Holder] = []
    for held in scan_held_files(log_dir).values():
        if held.inode == inode:
            out.extend(held.holders)
    return out


def find_holders_for_path(log_dir: str, path: str) -> list[Holder]:
    """按当前磁盘路径找持有者（当前日志面板使用）。"""
    out: list[Holder] = []
    path = os.path.abspath(path)
    for held in scan_held_files(log_dir).values():
        if held.deleted_path == path:
            out.extend(held.holders)
    return out
