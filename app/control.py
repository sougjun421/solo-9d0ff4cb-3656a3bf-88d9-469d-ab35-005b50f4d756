"""控制目录协议：web 与写进程之间通过 JSON 文件 + SIGHUP 通信。

目录布局（CONTROL_DIR）：
  requests/<req_id>.json              web 下发的重开请求
  status/<req_id>__<writer_id>.json   各写进程回报的状态（原子 replace 写入）
  writer-<writer_id>.pid              写进程 PID

状态文件由写进程侧的异步上报线程写入（见 app/status.py），文件格式不变。
"""
from __future__ import annotations

import glob
import json
import os
import signal
import time
import uuid
from typing import Any

REQUESTS = "requests"
STATUS = "status"


def ensure_dirs(control_dir: str) -> tuple[str, str]:
    requests_dir = os.path.join(control_dir, REQUESTS)
    status_dir = os.path.join(control_dir, STATUS)
    os.makedirs(requests_dir, exist_ok=True)
    os.makedirs(status_dir, exist_ok=True)
    return requests_dir, status_dir


def list_writer_pids(control_dir: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for path in sorted(glob.glob(os.path.join(control_dir, "writer-*.pid"))):
        writer_id = os.path.basename(path)[len("writer-") : -len(".pid")]
        try:
            with open(path, "r", encoding="utf-8") as fh:
                pid = int(fh.read().strip())
            os.kill(pid, 0)  # 确认进程还活着
        except (OSError, ValueError):
            continue
        out[writer_id] = pid
    return out


def issue_reopen_request(
    control_dir: str,
    inode: int,
    delay_before_open: float,
    delay_after_open: float,
    simulate_fail: bool = False,
) -> str:
    requests_dir, _ = ensure_dirs(control_dir)
    req_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]
    payload = {
        "req_id": req_id,
        "inode": inode,
        "delay_before_open": delay_before_open,
        "delay_after_open": delay_after_open,
        "simulate_fail": simulate_fail,
        "issued_at": time.time(),
    }
    tmp = os.path.join(requests_dir, f"{req_id}.json.tmp")
    final = os.path.join(requests_dir, f"{req_id}.json")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False)
        fh.flush()
        os.fsync(fh.fileno())
    os.rename(tmp, final)

    # SIGHUP 让写进程立刻看到请求；轮询是兜底
    for pid in list_writer_pids(control_dir).values():
        try:
            os.kill(pid, signal.SIGHUP)
        except OSError:
            pass
    return req_id


def read_task(control_dir: str, req_id: str) -> dict[str, Any] | None:
    requests_dir, status_dir = ensure_dirs(control_dir)
    req_path = os.path.join(requests_dir, f"{req_id}.json")
    if not os.path.exists(req_path):
        return None
    with open(req_path, "r", encoding="utf-8") as fh:
        request = json.load(fh)

    reports: list[dict[str, Any]] = []
    for path in sorted(glob.glob(os.path.join(status_dir, f"{req_id}__*.json"))):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                reports.append(json.load(fh))
        except (OSError, json.JSONDecodeError):
            continue
    return {"request": request, "reports": reports}


def list_tasks(control_dir: str) -> list[dict[str, Any]]:
    requests_dir, _ = ensure_dirs(control_dir)
    tasks = []
    for path in sorted(glob.glob(os.path.join(requests_dir, "*.json"))):
        req_id = os.path.basename(path)[: -len(".json")]
        task = read_task(control_dir, req_id)
        if task:
            tasks.append(task)
    return tasks


def dismiss_task(control_dir: str, req_id: str) -> bool:
    requests_dir, status_dir = ensure_dirs(control_dir)
    req_path = os.path.join(requests_dir, f"{req_id}.json")
    if not os.path.exists(req_path):
        return False
    os.remove(req_path)
    for path in glob.glob(os.path.join(status_dir, f"{req_id}__*.json")):
        try:
            os.remove(path)
        except OSError:
            pass
    return True
