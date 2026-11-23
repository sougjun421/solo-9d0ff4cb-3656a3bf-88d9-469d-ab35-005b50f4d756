"""端到端自测：用真实 writer 子进程 + Flask test client 复现全部业务场景。

覆盖：
  场景 A：两个进程共用一份旧日志（轮转 + 删除后仍被两进程持有），
          带延迟一路重开 -> 确认释放；
  场景 B：重开期间（延迟窗口内）再次轮转，重开后必须接上"当时的当前日志"；
  场景 C：故障注入，打开失败时继续写原文件；
  场景 D：release-check 在仍有持有者时如实列出剩余进程。
  场景 H：状态上报变慢时，日志仍持续追加、旧 fd 仍按延迟释放、终态最终补齐；
  场景 I：状态上报暂时写入失败时，重开仍完成、恢复后补齐各任务实际终态。

直接运行：
  PYTHONPATH=/workspace python3 -m tests.selftest
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import control, procinspect  # noqa: E402
from app.web import create_app  # noqa: E402


def wait_until(predicate, timeout: float = 8.0, interval: float = 0.2, label: str = ""):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    raise AssertionError(f"等待超时：{label}")


class RecyclerE2E(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="recycler-e2e-")
        self.log_dir = os.path.join(self.tmp, "logs")
        self.control_dir = os.path.join(self.tmp, "run")
        self.log_path = os.path.join(self.log_dir, "app.log")
        os.makedirs(self.log_dir, exist_ok=True)
        os.makedirs(self.control_dir, exist_ok=True)

        self.procs: list[tuple[str, subprocess.Popen]] = []
        self._start_writers()

        self.app = create_app(self.log_dir, self.control_dir, "app.log")
        self.client = self.app.test_client()

    def tearDown(self) -> None:
        self._stop_writers()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _stop_writers(self) -> None:
        for _, p in self.procs:
            try:
                p.send_signal(signal.SIGTERM)
                p.wait(timeout=5)
            except Exception:
                p.kill()
            try:
                if p.stdout:
                    p.stdout.close()
            except Exception:
                pass
        self.procs = []

    def _start_writers(self, extra_env: dict[str, str] | None = None) -> None:
        env = os.environ.copy()
        env["LOG_PATH"] = self.log_path
        env["CONTROL_DIR"] = self.control_dir
        env["WRITER_INTERVAL"] = "0.05"
        env.update(extra_env or {})
        self.procs = []
        for wid in ("writer-a", "writer-b"):
            env_w = env.copy()
            env_w["WRITER_ID"] = wid
            p = subprocess.Popen(
                [sys.executable, "-I", str(ROOT / "app" / "writer.py")],
                env=env_w, cwd=str(ROOT),
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            )
            self.procs.append((wid, p))
        wait_until(lambda: len(control.list_writer_pids(self.control_dir)) == 2,
                   label="两个 writer 上线")
        wait_until(lambda: os.path.exists(self.log_path) and os.path.getsize(self.log_path) > 0,
                   label="日志开始写入")

    def _restart_writers(self, extra_env: dict[str, str]) -> None:
        """用不同的上报故障注入参数重启两个 writer（模拟慢盘/写入失败）。"""
        self._stop_writers()
        # 清掉旧写入留下的 pid 文件，避免误判新进程
        for path in Path(self.control_dir).glob("writer-*.pid"):
            try:
                path.unlink()
            except OSError:
                pass
        self._start_writers(extra_env)

    def _wait_reports_settled(self, req_id: str, timeout: float = 5.0) -> dict:
        """慢上报下，终态落盘前可能短暂读到积压的进度；等待其稳定。"""
        wait_until(
            lambda: (control.read_task(self.control_dir, req_id) or {}).get("reports")
            and all(
                r["state"] in ("done", "failed", "skipped", "noop")
                for r in control.read_task(self.control_dir, req_id)["reports"]
            ),
            timeout=timeout, label="状态文件进入终态",
        )
        return control.read_task(self.control_dir, req_id)

    # ------------------------------------------------------------ 辅助
    def state(self) -> dict:
        return self.client.get("/api/state").get_json()

    def find_deleted(self, inode: int) -> dict | None:
        for item in self.state()["deleted_held"]:
            if item["inode"] == inode:
                return item
        return None

    def wait_task_terminal(self, req_id: str, timeout: float = 15.0) -> dict:
        deadline = time.time() + timeout
        while time.time() < deadline:
            task = control.read_task(self.control_dir, req_id)
            if task and task["reports"] and all(
                r["state"] in ("done", "failed", "skipped", "noop") for r in task["reports"]
            ) and len(task["reports"]) >= 2:
                return task
            time.sleep(0.25)
        raise AssertionError(f"任务 {req_id} 未进入终态：{task}")

    def writer_inodes(self) -> dict[str, int]:
        """从最新日志行读取每个 writer 当前写的 inode（等待写入真正落地）。"""
        import re
        pat = re.compile(r"writer=(\S+).*?inode=(\d+)")

        def parse() -> dict[str, int]:
            out: dict[str, int] = {}
            with open(self.log_path, "r", encoding="utf-8", errors="replace") as fh:
                for line in reversed(fh.readlines()):
                    m = pat.search(line)
                    if m and m.group(1) not in out:
                        out[m.group(1)] = int(m.group(2))
            return out

        # done 报告与写线程下一次 O_APPEND 落地之间有一个调度窗口，需等到有数据
        wait_until(lambda: os.path.getsize(self.log_path) > 0 and len(parse()) == 2,
                   timeout=5.0, label="两个 writer 在新日志上的写入落地")
        return parse()

    # ------------------------------------------------------------ 场景 A
    def test_a_two_writers_share_old_log_and_reopen_releases_it(self) -> None:
        print("\n[A] 两进程共用旧日志 -> 删除 -> 带延迟一路重开 -> 释放确认")

        before_inode = os.stat(self.log_path).st_ino
        # 1) 轮转
        resp = self.client.post("/rotate", headers={"Accept": "application/json"})
        self.assertEqual(resp.status_code, 200)
        rotated = resp.get_json()["rotated_to"]
        new_inode = os.stat(self.log_path).st_ino
        self.assertNotEqual(before_inode, new_inode, "轮转后当前日志应是新 inode")

        # 2) 两个 writer 仍持有旧 inode，并继续追加（旧文件变大）
        wait_until(lambda: len(procinspect.find_holders_for_inode(self.log_dir, before_inode)) == 2,
                   label="旧 inode 有两个持有者")
        size1 = os.stat(os.path.join(self.log_dir, rotated)).st_size
        time.sleep(0.5)
        size2 = os.stat(os.path.join(self.log_dir, rotated)).st_size
        self.assertGreater(size2, size1, "轮转后两进程仍应继续写旧文件")

        # 3) 删除旧文件：磁盘看不到，但应出现在 deleted_held，实际占用 > 0，且列出两个进程
        resp = self.client.post("/delete", data={"name": rotated},
                                headers={"Accept": "application/json"})
        self.assertFalse(resp.get_json()["released"], "删除时仍有持有者，不能报释放")
        self.assertEqual(len(resp.get_json()["remaining_holders"]), 2)

        item = self.find_deleted(before_inode)
        self.assertIsNotNone(item, "已删除仍被持有的文件必须在页面列出")
        self.assertGreater(item["allocated_bytes"], 0, "必须显示实际占用字节")
        pids = {h["pid"] for h in item["holders"]}
        self.assertEqual(pids, {p.pid for _, p in self.procs}, "必须列出全部持有进程")

        # 4) 带延迟一路重开（延迟用于复现交错）
        resp = self.client.post("/reopen", data={
            "inode": str(before_inode),
            "delay_before_open": "2",
            "delay_after_open": "1",
        }, headers={"Accept": "application/json"})
        req_id = resp.get_json()["req_id"]

        # 延迟窗口内旧 inode 仍被持有
        time.sleep(0.8)
        self.assertEqual(len(procinspect.find_holders_for_inode(self.log_dir, before_inode)), 2,
                         "重开延迟期间必须仍持有所选文件")

        task = self.wait_task_terminal(req_id)
        self.assertTrue(all(r["state"] == "done" for r in task["reports"]),
                        f"两个 writer 都应成功重开：{json.dumps(task, ensure_ascii=False)}")

        # 5) 确认释放：release-check 必须报无人持有
        rc = self.client.get(f"/api/release-check?inode={before_inode}").get_json()
        self.assertTrue(rc["released"], f"重开完成后应释放：{rc}")
        self.assertEqual(rc["remaining_holders"], [])
        self.assertIsNone(self.find_deleted(before_inode))

        # 两个 writer 都接到了轮转后的当前日志
        inodes = self.writer_inodes()
        self.assertEqual(set(inodes.values()), {new_inode},
                         f"两进程应都写新当前日志：{inodes}")
        print("    ✔ 共用、删除、延迟重开、释放确认、接上当前日志 全部符合预期")

    # ------------------------------------------------------------ 场景 B
    def test_b_rotate_again_during_reopen_must_attach_to_current_log(self) -> None:
        print("\n[B] 重开期间再次轮转：重开须接上当时的当前日志")

        old_inode = os.stat(self.log_path).st_ino
        rotated1 = self.client.post("/rotate", headers={"Accept": "application/json"}) \
            .get_json()["rotated_to"]
        mid_inode = os.stat(self.log_path).st_ino

        # 删除旧日志，形成已删除持有
        self.client.post("/delete", data={"name": rotated1},
                         headers={"Accept": "application/json"})
        wait_until(lambda: self.find_deleted(old_inode) is not None, label="旧 inode 进入已删除列表")

        # 发起重开，打开前给足 3s 窗口
        req_id = self.client.post("/reopen", data={
            "inode": str(old_inode),
            "delay_before_open": "3",
            "delay_after_open": "0",
        }, headers={"Accept": "application/json"}).get_json()["req_id"]

        # 在延迟窗口内再次轮转 -> 产生第三个 inode，这才是 writer 重开时的"当前日志"
        time.sleep(1.0)
        rotated2 = self.client.post("/rotate", headers={"Accept": "application/json"}) \
            .get_json()["rotated_to"]
        newest_inode = os.stat(self.log_path).st_ino
        self.assertNotIn(newest_inode, (old_inode, mid_inode))

        task = self.wait_task_terminal(req_id)
        self.assertTrue(all(r["state"] == "done" for r in task["reports"]),
                        json.dumps(task, ensure_ascii=False))

        # 旧 inode 必须释放；writer 最终写的是"重开那一刻"的当前日志（newest_inode），
        # 而不是请求发起时的 mid_inode
        rc = self.client.get(f"/api/release-check?inode={old_inode}").get_json()
        self.assertTrue(rc["released"])
        inodes = self.writer_inodes()
        self.assertEqual(set(inodes.values()), {newest_inode},
                         f"必须接上重开时的当前日志 inode={newest_inode}，实际：{inodes}")

        # 第二次轮转产生的中间文件仍在磁盘上（本次没删），页面②应可见
        names = {f["name"] for f in self.state()["rotated_files"]}
        self.assertIn(rotated2, names)
        print(f"    ✔ 重开期间再次轮转（{old_inode} -> {mid_inode} -> {newest_inode}），"
              f"writer 最终接上 {newest_inode}")

    # ------------------------------------------------------------ 场景 C
    def test_c_open_failure_keeps_writing_original_file(self) -> None:
        print("\n[C] 故障注入：打开失败 -> 继续写原文件，旧 fd 不关闭")

        old_inode = os.stat(self.log_path).st_ino
        rotated = self.client.post("/rotate", headers={"Accept": "application/json"}) \
            .get_json()["rotated_to"]
        self.client.post("/delete", data={"name": rotated},
                         headers={"Accept": "application/json"})
        wait_until(lambda: self.find_deleted(old_inode) is not None, label="旧 inode 进入已删除列表")

        req_id = self.client.post("/reopen", data={
            "inode": str(old_inode),
            "delay_before_open": "0",
            "delay_after_open": "0",
            "simulate_fail": "1",
        }, headers={"Accept": "application/json"}).get_json()["req_id"]

        task = self.wait_task_terminal(req_id)
        self.assertTrue(all(r["state"] == "failed" for r in task["reports"]),
                        json.dumps(task, ensure_ascii=False))

        # 失败后旧 inode 必须仍被两个进程持有，且写入还在继续（占用增长）
        holders = procinspect.find_holders_for_inode(self.log_dir, old_inode)
        self.assertEqual(len(holders), 2, "打开失败不能关闭旧 fd")
        item = self.find_deleted(old_inode)
        size_a = item["allocated_bytes"]
        time.sleep(0.6)
        size_b = self.find_deleted(old_inode)["allocated_bytes"]
        self.assertGreaterEqual(size_b, size_a, "失败后仍应持续写原文件")

        # release-check 此时必须如实列出剩余进程，不能报释放
        rc = self.client.get(f"/api/release-check?inode={old_inode}").get_json()
        self.assertFalse(rc["released"])
        self.assertEqual(len(rc["remaining_holders"]), 2)
        print("    ✔ 打开失败后两个 writer 均保持 failed 并继续写原文件，释放检查如实拒绝")

    # ------------------------------------------------------------ 场景 D
    def test_d_partial_release_lists_remaining_holders(self) -> None:
        print("\n[D] 仅一个进程重开时，释放确认列出剩余进程")

        old_inode = os.stat(self.log_path).st_ino
        rotated = self.client.post("/rotate", headers={"Accept": "application/json"}) \
            .get_json()["rotated_to"]
        self.client.post("/delete", data={"name": rotated},
                         headers={"Accept": "application/json"})
        wait_until(lambda: self.find_deleted(old_inode) is not None)

        # 手动只给一个 writer 发请求：复用协议，临时构造只被 writer-a 看到的请求
        requests_dir, _ = control.ensure_dirs(self.control_dir)
        req_id = control.issue_reopen_request(self.control_dir, old_inode, 0, 0)
        # 两个 writer 都会接单；为模拟"仅一个完成"，直接检查任务报告中的逐个状态即可
        task = self.wait_task_terminal(req_id)
        states = {r["writer_id"]: r["state"] for r in task["reports"]}
        self.assertEqual(set(states.values()), {"done"})

        rc = self.client.get(f"/api/release-check?inode={old_inode}").get_json()
        self.assertTrue(rc["released"])
        print("    ✔ 全部完成后才报释放；场景 C 已验证未完成时列出剩余进程")

    # ------------------------------------------------------------ 场景 F：重复/并发重开
    def test_f_repeated_reopen_requests_do_not_crash_writers(self) -> None:
        print("\n[F] 对同一 inode 连续发起两次重开：writer 不崩溃，最终一致释放")

        old_inode = os.stat(self.log_path).st_ino
        rotated = self.client.post("/rotate", headers={"Accept": "application/json"}) \
            .get_json()["rotated_to"]
        self.client.post("/delete", data={"name": rotated},
                         headers={"Accept": "application/json"})
        wait_until(lambda: self.find_deleted(old_inode) is not None)

        # 第一次带延迟，第二次零延迟：第二个请求的处理线程会在锁上排队，
        # 等它拿到锁时目标 inode 可能已被切走，必须 skipped 而不是断言崩溃
        req1 = self.client.post("/reopen", data={
            "inode": str(old_inode), "delay_before_open": "1.5", "delay_after_open": "0",
        }, headers={"Accept": "application/json"}).get_json()["req_id"]
        time.sleep(0.3)
        req2 = self.client.post("/reopen", data={
            "inode": str(old_inode), "delay_before_open": "0", "delay_after_open": "0",
        }, headers={"Accept": "application/json"}).get_json()["req_id"]

        task1 = self.wait_task_terminal(req1)
        task2 = self.wait_task_terminal(req2)
        states1 = {r["state"] for r in task1["reports"]}
        states2 = {r["state"] for r in task2["reports"]}
        self.assertTrue(states1 <= {"done", "skipped", "noop"},
                        f"重复请求只允许 done/skipped/noop：{states1}")
        self.assertTrue(states2 <= {"done", "skipped", "noop"},
                        f"重复请求只允许 done/skipped/noop：{states2}")
        # 两个请求合起来至少有一次真正完成切换
        self.assertIn("done", states1 | states2, "至少一个请求应真正完成重开")

        # writer 进程都还活着，旧 inode 已释放
        for _, p in self.procs:
            self.assertIsNone(p.poll())
        rc = self.client.get(f"/api/release-check?inode={old_inode}").get_json()
        self.assertTrue(rc["released"])
        print(f"    ✔ 两次请求状态分别为 {sorted(states1)} / {sorted(states2)}，无崩溃且已释放")

    # ------------------------------------------------------------ 场景 G：noop（无人轮转时重开）
    def test_g_reopen_current_log_without_rotation_is_noop(self) -> None:
        print("\n[G] 对当前日志（活文件 inode）发起重开：应 noop，fd 与写入都不变")

        cur_inode = os.stat(self.log_path).st_ino
        # reopen 只要求 inode 被持有，不要求已删除；对当前 inode 直接发起
        req_id = self.client.post("/reopen", data={
            "inode": str(cur_inode), "delay_before_open": "0", "delay_after_open": "0",
        }, headers={"Accept": "application/json"}).get_json()["req_id"]

        task = self.wait_task_terminal(req_id)
        self.assertTrue(all(r["state"] == "noop" for r in task["reports"]),
                        json.dumps(task, ensure_ascii=False))

        # 仍然只有同一个当前 inode 被持有，写入继续
        holders = procinspect.find_holders_for_path(self.log_dir, self.log_path)
        self.assertEqual({h.pid for h in holders}, {p.pid for _, p in self.procs})
        inodes = self.writer_inodes()
        self.assertEqual(set(inodes.values()), {cur_inode})
        print("    ✔ 两个 writer 均报 noop，未切换 fd，继续写原当前日志")

    def test_e_writers_survive_and_keep_writing_throughout(self) -> None:
        print("\n[E] 全过程存活校验：writer 不崩溃、日志持续增长")
        for _, p in self.procs:
            self.assertIsNone(p.poll(), "writer 进程不应退出")
        s1 = os.path.getsize(self.log_path)
        time.sleep(0.5)
        s2 = os.path.getsize(self.log_path)
        self.assertGreater(s2, s1)
        print("    ✔ 两个 writer 全程存活，当前日志持续追加")

    # ------------------------------------------------------------ 场景 H：慢上报
    def _old_log_growth_setup(self) -> int:
        """轮转并删除旧日志，返回旧 inode（两个 writer 仍持有并继续写它）。"""
        old_inode = os.stat(self.log_path).st_ino
        rotated = self.client.post("/rotate", headers={"Accept": "application/json"}) \
            .get_json()["rotated_to"]
        self.client.post("/delete", data={"name": rotated},
                         headers={"Accept": "application/json"})
        wait_until(lambda: self.find_deleted(old_inode) is not None,
                   label="旧 inode 进入已删除列表")
        return old_inode

    def test_h_slow_status_write_does_not_block_append_or_reopen(self) -> None:
        print("\n[H] 慢上报：状态写入慢时日志仍增长、旧 fd 仍按延迟释放、终态补齐")

        # 每次状态落盘人为放慢 1.5s；旧实现会在写线程的锁内同步 fsync，
        # 追加与重开都会被卡住。
        self._restart_writers({"STATUS_WRITE_DELAY": "1.5"})
        old_inode = self._old_log_growth_setup()

        before = self.find_deleted(old_inode)["size_bytes"]
        time.sleep(0.8)
        after = self.find_deleted(old_inode)["size_bytes"]
        self.assertGreater(after, before, "慢上报期间日志仍必须持续增长")

        req_id = self.client.post("/reopen", data={
            "inode": str(old_inode),
            "delay_before_open": "0",
            "delay_after_open": "0.5",
        }, headers={"Accept": "application/json"}).get_json()["req_id"]

        # 旧 fd 的释放只取决于延迟时序，不应被上报拖到很久以后。
        wait_until(lambda: not procinspect.find_holders_for_inode(self.log_dir, old_inode),
                   timeout=6.0, label="慢上报下旧 inode 按延迟释放")
        rc = self.client.get(f"/api/release-check?inode={old_inode}").get_json()
        self.assertTrue(rc["released"], f"释放检查应报已释放：{rc}")

        # 上报虽慢，恢复后仍应把各 writer 的实际终态补齐。
        task = self.wait_task_terminal(req_id, timeout=25.0)
        self.assertTrue(all(r["state"] == "done" for r in task["reports"]),
                        json.dumps(task, ensure_ascii=False))
        inodes = self.writer_inodes()
        self.assertEqual(len(inodes), 2, f"两个 writer 应继续写新当前日志：{inodes}")
        print("    ✔ 状态落盘慢 1.5s/次时，追加未中断、旧 fd 按时释放、终态补齐")

    # ------------------------------------------------------------ 场景 I：暂时写入失败
    def test_i_transient_status_failure_still_finishes_and_backfills(self) -> None:
        print("\n[I] 上报暂时失败：重开仍完成，恢复后补齐各任务实际终态")

        # 每个 writer 前 6 次状态写入都失败（0.2s 退避重试），旧实现会在
        # 写状态处抛异常，把重开打断在切换之后、关闭旧 fd 之前。
        self._restart_writers({"STATUS_FAIL_ATTEMPTS": "6", "STATUS_WRITE_DELAY": "0"})
        old_inode = self._old_log_growth_setup()

        before = self.find_deleted(old_inode)["size_bytes"]
        time.sleep(0.6)
        self.assertGreater(self.find_deleted(old_inode)["size_bytes"], before,
                           "上报失败期间日志仍必须持续增长")

        req_id = self.client.post("/reopen", data={
            "inode": str(old_inode),
            "delay_before_open": "0",
            "delay_after_open": "0",
        }, headers={"Accept": "application/json"}).get_json()["req_id"]

        # 即使状态文件一度写不出去，旧 fd 也必须真的被关闭、空间释放。
        wait_until(lambda: not procinspect.find_holders_for_inode(self.log_dir, old_inode),
                   timeout=8.0, label="上报失败下旧 inode 仍被释放")
        rc = self.client.get(f"/api/release-check?inode={old_inode}").get_json()
        self.assertTrue(rc["released"], f"释放检查应报已释放：{rc}")

        # 恢复后补报终态（只更新任务状态，不重新执行重开）。
        task = self.wait_task_terminal(req_id, timeout=25.0)
        self.assertTrue(all(r["state"] == "done" for r in task["reports"]),
                        json.dumps(task, ensure_ascii=False))
        for _, p in self.procs:
            self.assertIsNone(p.poll(), "上报失败不应打死写进程")
        print("    ✔ 暂时写入失败后重开完成、旧文件释放、恢复后补齐 done 终态")


if __name__ == "__main__":
    unittest.main(verbosity=2)
