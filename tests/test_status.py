"""StatusReporter 单元测试：非阻塞入队、终态保持、失败重试补齐。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import status  # noqa: E402


def wait_until(predicate, timeout: float = 5.0, interval: float = 0.02, label: str = ""):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    raise AssertionError(f"等待超时：{label}")


class StatusReporterTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="status-unit-")

    def tearDown(self) -> None:
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)

    def report(self, req_id: str) -> dict:
        path = os.path.join(self.dir, f"{req_id}__w1.json")
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)

    def test_submit_is_non_blocking_even_when_disk_is_slow(self) -> None:
        reporter = status.StatusReporter("w1", self.dir, write_delay=1.0)
        reporter.start()
        try:
            started = time.monotonic()
            reporter.submit("r1", {"state": "in_progress", "phase": "holding",
                                   "message": "hold"})
            reporter.submit("r1", {"state": "done", "message": "ok"})
            elapsed = time.monotonic() - started
            # 两次入队本身不应等待 1s 的落盘延迟
            self.assertLess(elapsed, 0.5, "入队不得被慢盘阻塞")
            self.assertTrue(reporter.wait_idle(timeout=8.0), "终态最终应落盘")
            self.assertEqual(self.report("r1")["state"], "done")
        finally:
            reporter.stop()

    def test_terminal_state_is_not_overwritten_by_stale_progress(self) -> None:
        reporter = status.StatusReporter("w1", self.dir)
        reporter.start()
        try:
            self.assertTrue(reporter.submit("r1", {"state": "in_progress",
                                                   "phase": "holding", "message": "a"}))
            reporter.submit("r1", {"state": "done", "message": "finished"})
            # 终态之后的进度必须被拒绝（页面已显示终态则保持该结论）
            self.assertFalse(reporter.submit("r1", {"state": "in_progress",
                                                    "phase": "switched", "message": "b"}))
            self.assertTrue(reporter.wait_idle())
            self.assertEqual(self.report("r1")["state"], "done")
        finally:
            reporter.stop()

    def test_transient_failure_retries_and_terminal_is_completed(self) -> None:
        reporter = status.StatusReporter(
            "w1", self.dir, fail_attempts=3, retry_delay=0.05
        )
        reporter.start()
        try:
            reporter.submit("r1", {"state": "in_progress", "phase": "holding",
                                   "message": "hold"})
            reporter.submit("r1", {"state": "done", "message": "ok"})
            self.assertTrue(reporter.wait_idle(timeout=8.0), "恢复后应补齐终态")
            self.assertEqual(self.report("r1")["state"], "done")
        finally:
            reporter.stop()

    def test_status_file_fields_match_legacy_format(self) -> None:
        reporter = status.StatusReporter("w1", self.dir)
        reporter.start()
        try:
            reporter.submit("r1", {"writer_id": "w1", "pid": 1234,
                                   "state": "done", "message": "m",
                                   "target_inode": 7, "held_inode": 9,
                                   "new_inode": 9})
            self.assertTrue(reporter.wait_idle())
            data = self.report("r1")
            for key in ("writer_id", "pid", "state", "message",
                        "target_inode", "held_inode", "new_inode"):
                self.assertIn(key, data, f"状态文件应保留原字段 {key}")
        finally:
            reporter.stop()

    def test_stuck_item_does_not_block_other_tasks_terminal(self) -> None:
        """单个任务一直写不出去时，其他任务的终态仍要能落盘。"""
        reporter = status.StatusReporter("w1", self.dir, retry_delay=0.02)
        real = reporter._write_file

        def flaky(item):
            if item.req_id == "stuck":
                raise OSError("persistent failure for stuck task")
            return real(item)

        reporter._write_file = flaky  # type: ignore[method-assign]
        reporter.start()
        try:
            reporter.submit("stuck", {"state": "in_progress", "phase": "holding",
                                      "message": "x"})
            reporter.submit("ok", {"state": "done", "message": "other task done"})
            wait_until(lambda: os.path.exists(os.path.join(self.dir, "ok__w1.json")),
                       label="其他任务终态落盘")
            self.assertEqual(self.report("ok")["state"], "done")
        finally:
            reporter.stop()

    def test_progress_skipped_when_terminal_already_on_disk(self) -> None:
        """写进程重启后重放旧请求：磁盘上已有终态，积压进度不得覆盖。"""
        path = os.path.join(self.dir, "r1__w1.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"state": "done", "message": "from previous run"}, fh)
        reporter = status.StatusReporter("w1", self.dir)
        reporter.start()
        try:
            reporter.submit("r1", {"state": "in_progress", "phase": "holding",
                                   "message": "stale"})
            self.assertTrue(reporter.wait_idle())
            self.assertEqual(self.report("r1")["state"], "done",
                             "已落盘的终态不应被积压进度覆盖")
        finally:
            reporter.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
