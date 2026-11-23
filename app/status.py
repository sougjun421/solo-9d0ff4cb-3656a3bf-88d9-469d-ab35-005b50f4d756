"""异步任务状态上报。

原实现里状态文件（含 ``fsync`` + ``rename``）是在写进程的全局锁内同步落盘的，
状态目录一旦变慢，写线程就抢不到锁，日志追加被卡住；状态写失败还会抛异常，
把重开流程打断在"已切换 fd、尚未关闭旧 fd"的位置。

这里的 :class:`StatusReporter` 把上报拆成独立线程：

- 写进程只做一次很轻的入队，绝不等待磁盘 I/O，因此日志追加和 fd 切换不受影响；
- 上报线程按顺序原子写 ``status/<req_id>__<writer_id>.json``，写失败时保留条目、
  退避重试，恢复后把各任务的实际终态补齐；
- 同一任务已经产生终态后，积压的 ``in_progress`` 进度直接丢弃，终态不会被旧进度覆盖；
- 补报只重写状态文件，不会重新执行重开动作。

落盘使用「同目录临时文件 + ``os.replace``」的原子替换，临时文件名带 pid 与序号，
正常运行时不会有多余文件残留。状态文件字段与原格式保持一致：``writer_id``、
``pid``、``state``、``phase``、``message`` 以及各阶段附带的 ``target_inode`` /
``held_inode`` 等。
"""
from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass
from typing import Any

#: 终态集合：出现后不再被后续进度覆盖。
TERMINAL_STATES = frozenset({"done", "failed", "skipped", "noop"})


@dataclass
class _Pending:
    req_id: str
    payload: dict[str, Any]
    terminal: bool


class StatusReporter:
    """单线程、非阻塞入队的状态上报器。

    :param write_delay: 每次真正落盘前的人为延迟（秒），用于演示/自测"慢上报"。
    :param fail_attempts: 前 N 次写尝试失败，用于演示/自测"暂时写入失败"。
    :param fail_window: 启动后的前 N 秒内写尝试失败（与 ``fail_attempts`` 取或）。
    :param retry_delay: 写失败后的退避时间（秒）。
    """

    def __init__(
        self,
        writer_id: str,
        status_dir: str,
        *,
        write_delay: float = 0.0,
        fail_attempts: int = 0,
        fail_window: float = 0.0,
        retry_delay: float = 0.2,
    ) -> None:
        self.writer_id = writer_id
        self.status_dir = os.path.abspath(status_dir)
        self.write_delay = max(0.0, float(write_delay))
        self.fail_attempts = max(0, int(fail_attempts))
        self.fail_window = max(0.0, float(fail_window))
        self.retry_delay = max(0.0, float(retry_delay))

        self._cond = threading.Condition()
        self._queue: list[_Pending] = []
        # 已经出现过终态的 req_id：用于丢弃之后到达/积压的进度上报。
        self._terminal_seen: set[str] = set()
        self._stop = threading.Event()
        self._in_flight: _Pending | None = None
        self._started_at = 0.0
        self._fail_attempts_left = self.fail_attempts
        self._thread = threading.Thread(
            target=self._run, name=f"{writer_id}-status", daemon=True
        )

    # ---------------------------------------------------------------- 生命周期
    def start(self) -> None:
        self._started_at = time.monotonic()
        os.makedirs(self.status_dir, exist_ok=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        with self._cond:
            self._cond.notify_all()
        if self._thread.is_alive():
            self._thread.join(timeout=timeout)

    # ---------------------------------------------------------------- 入队
    def submit(self, req_id: str, payload: dict[str, Any]) -> bool:
        """非阻塞入队；返回是否接受。

        终态总是接受并清掉该任务积压的进度；任务已有终态后再来的进度会被丢弃。
        """
        terminal = payload.get("state") in TERMINAL_STATES
        item = _Pending(req_id, dict(payload), terminal)
        with self._cond:
            if terminal:
                self._queue = [p for p in self._queue if p.req_id != req_id]
                self._queue.append(item)
                self._terminal_seen.add(req_id)
            else:
                if req_id in self._terminal_seen:
                    # 终态已经确定：过时的进度直接略过，保证页面结论不回退。
                    return False
                # 同一任务积压的旧进度没有保留价值，只留最新一条。
                self._queue = [
                    p for p in self._queue
                    if not (p.req_id == req_id and not p.terminal)
                ]
                self._queue.append(item)
            self._cond.notify()
        return True

    # ---------------------------------------------------------------- 观测（测试/自检）
    def pending_count(self) -> int:
        with self._cond:
            return len(self._queue) + (1 if self._in_flight else 0)

    def wait_idle(self, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        with self._cond:
            while self._queue or self._in_flight:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(remaining)
        return True

    # ---------------------------------------------------------------- 上报线程
    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._queue and not self._stop.is_set():
                    self._cond.wait(1.0)
                if self._stop.is_set() or not self._queue:
                    return
                item = self._queue.pop(0)
                self._in_flight = item
            ok = False
            try:
                ok = self._attempt(item)
            finally:
                with self._cond:
                    self._in_flight = None
                    if not ok and not self._stop.is_set() and not self._superseded(item):
                        # 失败项放到队尾，让后面任务（尤其是终态）先走，避免单条
                        # 坏记录把整条上报链路堵死；稍后仍会被重试补齐。
                        self._queue.append(item)
                    self._cond.notify_all()
            if not ok and not self._stop.is_set():
                self._stop.wait(self.retry_delay)

    def _superseded(self, item: _Pending) -> bool:
        if item.terminal:
            return False
        with self._cond:
            if item.req_id in self._terminal_seen:
                return True
        return False

    def _attempt(self, item: _Pending) -> bool:
        """尝试写一条状态，返回是否成功；失败由调用方决定退避与重排。"""
        if self._superseded(item) or self._terminal_on_disk(item.req_id):
            # 积压的进度已经过时：略过，避免拖慢后面的终态补报。
            return True
        if self.write_delay and self._stop.wait(self.write_delay):
            return False
        if self._superseded(item):
            return True
        try:
            self._write_file(item)
            return True
        except Exception as exc:  # noqa: BLE001 - 状态上报不能打死写进程
            print(
                f"[{self.writer_id}] status write failed for {item.req_id} "
                f"({item.payload.get('state')}): {exc}; will retry",
                flush=True,
            )
            return False

    def _terminal_on_disk(self, req_id: str) -> bool:
        path = os.path.join(self.status_dir, f"{req_id}__{self.writer_id}.json")
        try:
            with open(path, "r", encoding="utf-8") as fh:
                return json.load(fh).get("state") in TERMINAL_STATES
        except (OSError, ValueError):
            return False

    def _injected_failure(self) -> None:
        """演示/自测用的故障注入，不参与正常业务判断。"""
        if self._fail_attempts_left > 0:
            self._fail_attempts_left -= 1
            raise OSError("injected status write failure (attempt budget)")
        if self.fail_window and (time.monotonic() - self._started_at) < self.fail_window:
            raise OSError("injected status write failure (time window)")

    def _write_file(self, item: _Pending) -> None:
        self._injected_failure()
        os.makedirs(self.status_dir, exist_ok=True)
        path = os.path.join(
            self.status_dir, f"{item.req_id}__{self.writer_id}.json"
        )
        tmp = f"{path}.{os.getpid()}.tmp"
        data = json.dumps(item.payload, ensure_ascii=False)
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        finally:
            # 失败时别留下半截临时文件；成功时 replace 后它已不存在。
            try:
                os.remove(tmp)
            except OSError:
                pass
