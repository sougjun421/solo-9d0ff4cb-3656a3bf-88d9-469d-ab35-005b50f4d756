"""样例日志写进程。

行为要点（配合值班员的回收操作）：
- 持续以 O_APPEND 方式写当前日志文件；
- 收到重开请求后，先打开"当时的当前日志"，打开成功才替换 fd，
  打开失败则继续写原文件（旧 fd 不动）；
- 重开的两个延迟阶段内一直持有所选旧文件，期间网页仍可照常轮转；
- 同时支持轮询控制目录和 SIGHUP 两种触发方式。

状态上报是异步的（见 :mod:`app.status`）：写线程只做一次非阻塞入队，状态文件
落盘慢或暂时失败都不会卡住日志追加，也不会打断"接上新日志 -> 延迟 -> 关闭旧 fd"
的重开时序；上报线程会在恢复后把各任务的终态补齐。
"""
from __future__ import annotations

import json
import os
import signal
import sys
import threading
import time
from typing import Any

if __package__ in (None, ""):  # 允许 python -I /path/to/writer.py 直接启动
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from app import procinspect, status
else:
    from . import procinspect, status


class LoggerWriter:
    def __init__(
        self,
        writer_id: str,
        log_path: str,
        control_dir: str,
        interval: float = 0.2,
        status_write_delay: float = 0.0,
        status_fail_attempts: int = 0,
        status_fail_window: float = 0.0,
    ) -> None:
        self.writer_id = writer_id
        self.log_path = os.path.abspath(log_path)
        self.log_dir = os.path.dirname(self.log_path)
        self.control_dir = os.path.abspath(control_dir)
        self.requests_dir = os.path.join(self.control_dir, "requests")
        self.status_dir = os.path.join(self.control_dir, "status")
        self.interval = interval

        self._fd: int | None = None
        self._fd_inode: int | None = None
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._seen_requests: set[str] = set()
        self._counter = 0

        os.makedirs(self.requests_dir, exist_ok=True)
        os.makedirs(self.status_dir, exist_ok=True)
        os.makedirs(self.log_dir, exist_ok=True)

        # 状态上报与写入路径解耦：落盘慢/失败只影响上报线程，不阻塞追加与重开。
        self._reporter = status.StatusReporter(
            writer_id,
            self.status_dir,
            write_delay=status_write_delay,
            fail_attempts=status_fail_attempts,
            fail_window=status_fail_window,
        )

    # ------------------------------------------------------------------ 基本操作
    def _open_current_log(self) -> int:
        # O_APPEND 保证多进程/交错写入时不会互相覆盖
        return os.open(self.log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)

    def start(self) -> None:
        self._fd = self._open_current_log()
        self._fd_inode = os.fstat(self._fd).st_ino
        self._write_pidfile()
        self._reporter.start()

        signal.signal(signal.SIGHUP, self._on_sighup)
        signal.signal(signal.SIGTERM, self._on_sigterm)

        watcher = threading.Thread(target=self._watch, name=f"{self.writer_id}-watch", daemon=True)
        writer = threading.Thread(target=self._run, name=f"{self.writer_id}-write", daemon=True)
        watcher.start()
        writer.start()
        self._stop.wait()
        # 关停前尽最大努力把已入队的终态落盘；慢/失败也不能阻塞退出。
        self.flush_status(timeout=2.0)
        self._reporter.stop()

    def _on_sigterm(self, signum: int, frame: Any) -> None:
        self._stop.set()

    def _on_sighup(self, signum: int, frame: Any) -> None:
        # 轮询线程每秒也会检查，这里立即触发一次
        threading.Thread(target=self._poll_once, name="sighup-poll", daemon=True).start()

    def _pidfile(self) -> str:
        return os.path.join(self.control_dir, f"writer-{self.writer_id}.pid")

    def _write_pidfile(self) -> None:
        with open(self._pidfile(), "w", encoding="utf-8") as fh:
            fh.write(str(os.getpid()))

    def _write_line(self, note: str = "") -> None:
        line = (
            f"{time.strftime('%Y-%m-%dT%H:%M:%S')} pid={os.getpid()} "
            f"writer={self.writer_id} seq={self._counter} inode={self._fd_inode} {note}\n"
        )
        with self._lock:
            if self._fd is None:
                return
            try:
                os.write(self._fd, line.encode("utf-8"))
            except OSError as exc:
                # 写失败不应让进程崩溃
                print(f"[{self.writer_id}] write failed: {exc}", flush=True)

    def _run(self) -> None:
        while not self._stop.is_set():
            self._counter += 1
            self._write_line()
            self._stop.wait(self.interval)

    # ------------------------------------------------------------------ 重开请求
    def _watch(self) -> None:
        while not self._stop.is_set():
            try:
                self._poll_once()
            except Exception as exc:  # 控制目录异常不应打死进程
                print(f"[{self.writer_id}] poll error: {exc}", flush=True)
            self._stop.wait(1.0)

    def _poll_once(self) -> None:
        try:
            names = sorted(os.listdir(self.requests_dir))
        except FileNotFoundError:
            return
        for name in names:
            if not name.endswith(".json"):
                continue
            req_id = name[: -len(".json")]
            if req_id in self._seen_requests:
                continue
            if self._has_terminal_status(req_id):
                # 本进程此前（或重启前）已经给出终态：结论保持不变，
                # 不再重复执行重开，也不让新进度覆盖已显示的终态。
                self._seen_requests.add(req_id)
                continue
            req_path = os.path.join(self.requests_dir, name)
            try:
                with open(req_path, "r", encoding="utf-8") as fh:
                    req = json.load(fh)
            except (OSError, json.JSONDecodeError):
                continue
            self._seen_requests.add(req_id)
            threading.Thread(
                target=self._handle_request,
                args=(req_id, req),
                name=f"reopen-{req_id}",
                daemon=True,
            ).start()

    def _status_path(self, req_id: str) -> str:
        return os.path.join(self.status_dir, f"{req_id}__{self.writer_id}.json")

    def _has_terminal_status(self, req_id: str) -> bool:
        try:
            with open(self._status_path(req_id), "r", encoding="utf-8") as fh:
                return json.load(fh).get("state") in status.TERMINAL_STATES
        except (OSError, ValueError):
            return False

    def _write_status(self, req_id: str, status_payload: dict[str, Any]) -> None:
        """非阻塞上报：入队后立即返回，落盘由上报线程完成。

        旧实现会在这里做 ``fsync`` + ``rename``，慢盘时写线程被拖住、写失败时
        异常还会打断重开流程；现在写线程只付出一次入队开销。
        """
        payload = {"writer_id": self.writer_id, "pid": os.getpid(), **status_payload}
        self._reporter.submit(req_id, payload)

    def flush_status(self, timeout: float = 5.0) -> bool:
        """等待状态全部落盘（自测/关停时使用）。"""
        return self._reporter.wait_idle(timeout)

    def _handle_request(self, req_id: str, req: dict[str, Any]) -> None:
        """重开处理入口：任何意外异常都落一个终态，避免任务永远停在进度态。"""
        try:
            self._handle_request_inner(req_id, req)
        except Exception as exc:  # noqa: BLE001 - 单个任务失败不能打死写进程
            target_inode = req.get("inode")
            self._write_status(req_id, {
                "state": "failed",
                "phase": "internal_error",
                "message": f"重开处理异常：{type(exc).__name__}: {exc}",
                "target_inode": target_inode,
                "held_inode": self._fd_inode,
            })

    def _handle_request_inner(self, req_id: str, req: dict[str, Any]) -> None:
        target_inode = req.get("inode")
        if not isinstance(target_inode, int):
            return

        with self._lock:
            holding = self._fd_inode == target_inode
        if not holding:
            # 本进程没有持有目标文件（可能已被前一次重开切换走）
            self._write_status(req_id, {
                "state": "skipped",
                "message": "本进程未持有目标 inode（已切到别的日志）",
                "target_inode": target_inode,
                "held_inode": self._fd_inode,
            })
            return

        delay1 = float(req.get("delay_before_open", 0))
        delay2 = float(req.get("delay_after_open", 0))
        simulate_fail = bool(req.get("simulate_fail", False))

        def st(phase: str, message: str, **extra: Any) -> None:
            self._write_status(req_id, {
                "state": "in_progress",
                "phase": phase,
                "message": message,
                "target_inode": target_inode,
                "held_inode": self._fd_inode,
                **extra,
            })

        # 阶段 1：仍持有旧文件，网页可在此期间再次轮转
        st("holding", f"持有所选旧日志 inode={target_inode}，{delay1:.1f}s 后开始重开")
        if self._stop.wait(delay1):
            return

        with self._lock:
            old_fd = self._fd
            old_inode = self._fd_inode
            if old_fd is None or old_inode != target_inode:
                # 进入延迟窗口后 fd 被别的请求切换走了：本次请求放弃，不动当前 fd
                self._write_status(req_id, {
                    "state": "skipped",
                    "message": f"延迟结束时已不再持有目标 inode={target_inode}"
                               f"（当前 inode={old_inode}），跳过本次重开",
                    "target_inode": target_inode,
                    "held_inode": old_inode,
                })
                return

            if simulate_fail:
                # 故障注入：故意打开一个不存在目录里的文件，验证失败分支
                fail_path = os.path.join(self.log_dir, "no_such_dir", "will_fail.log")
                try:
                    new_fd = os.open(fail_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
                except OSError as exc:
                    new_fd = None
                    fail_error = f"{type(exc).__name__}: {exc.strerror or exc}"
            else:
                try:
                    new_fd = self._open_current_log()
                except OSError as exc:
                    new_fd = None
                    fail_error = f"{type(exc).__name__}: {exc.strerror or exc}"

            if new_fd is None:
                # 打开失败：不动旧 fd，继续写原文件
                self._write_status(req_id, {
                    "state": "failed",
                    "phase": "open_failed",
                    "message": f"打开当前日志失败，继续写原文件 inode={old_inode}：{fail_error}",
                    "target_inode": target_inode,
                    "held_inode": old_inode,
                })
                return

            try:
                new_inode = os.fstat(new_fd).st_ino
            except OSError as exc:
                os.close(new_fd)
                self._write_status(req_id, {
                    "state": "failed",
                    "phase": "stat_failed",
                    "message": f"stat 新日志失败，继续写原文件：{exc}",
                    "target_inode": target_inode,
                    "held_inode": old_inode,
                })
                return

            if new_inode == old_inode:
                # 当前日志就是自己（无人轮转）：无需切换，关掉新 fd 即可
                os.close(new_fd)
                self._write_status(req_id, {
                    "state": "noop",
                    "phase": "same_inode",
                    "message": "当前日志与所持文件为同一 inode，无需切换",
                    "target_inode": target_inode,
                    "held_inode": old_inode,
                })
                return

            # 阶段 2：新日志已打开、已接上，但旧文件仍持有，直到延迟结束
            self._fd = new_fd
            self._fd_inode = new_inode
            st("switched",
               f"已接上当时的当前日志 inode={new_inode}，仍持有旧 inode={old_inode}，{delay2:.1f}s 后关闭",
               new_inode=new_inode)

        if self._stop.wait(delay2):
            return

        with self._lock:
            try:
                os.close(old_fd)
            except OSError as exc:
                self._write_status(req_id, {
                    "state": "failed",
                    "phase": "close_failed",
                    "message": f"关闭旧 fd 失败：{exc}",
                    "target_inode": target_inode,
                    "held_inode": self._fd_inode,
                })
                return
            self._write_status(req_id, {
                "state": "done",
                "message": f"重开完成：旧 inode={old_inode} 已释放，当前写 inode={self._fd_inode}",
                "target_inode": target_inode,
                "held_inode": self._fd_inode,
                "new_inode": self._fd_inode,
            })

    # ------------------------------------------------------------------ 自检辅助
    def current_inode(self) -> int | None:
        with self._lock:
            return self._fd_inode

    def holders_view(self) -> list[procinspect.Holder]:
        return procinspect.find_holders_for_path(self.log_dir, self.log_path)


def main() -> None:
    writer_id = os.environ.get("WRITER_ID", "w1")
    log_path = os.environ.get("LOG_PATH", "/var/log/recycler/app.log")
    control_dir = os.environ.get("CONTROL_DIR", "/var/run/log-recycler")
    interval = float(os.environ.get("WRITER_INTERVAL", "0.2"))
    # 故障注入（演示/自测用）：让状态上报变慢或暂时失败，验证重开不被打断。
    status_write_delay = float(os.environ.get("STATUS_WRITE_DELAY", "0"))
    status_fail_attempts = int(os.environ.get("STATUS_FAIL_ATTEMPTS", "0"))
    status_fail_window = float(os.environ.get("STATUS_FAIL_WINDOW", "0"))

    writer = LoggerWriter(
        writer_id,
        log_path,
        control_dir,
        interval,
        status_write_delay=status_write_delay,
        status_fail_attempts=status_fail_attempts,
        status_fail_window=status_fail_window,
    )
    writer.start()


if __name__ == "__main__":
    main()
