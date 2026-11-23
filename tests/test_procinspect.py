"""procinspect 的单元测试：真实打开临时文件制造持有/已删除场景。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import procinspect  # noqa: E402


class ProcInspectTest(unittest.TestCase):
    def setUp(self) -> None:
        self.log_dir = tempfile.mkdtemp(prefix="recycler-unit-")
        self.path = os.path.join(self.log_dir, "svc.log")
        self.fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        os.write(self.fd, b"hello log\n")
        self.inode = os.fstat(self.fd).st_ino

    def tearDown(self) -> None:
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass

    def test_live_file_scan(self) -> None:
        held = procinspect.scan_held_files(self.log_dir)
        entry = next(hf for hf in held.values() if hf.inode == self.inode)
        self.assertTrue(entry.exists_on_disk)
        self.assertGreater(entry.allocated_bytes, 0)
        self.assertTrue(any(h.pid == os.getpid() and h.is_appender for h in entry.holders))

    def test_deleted_file_still_visible_with_size_and_holder(self) -> None:
        os.remove(self.path)
        held = procinspect.scan_held_files(self.log_dir)
        entry = next(hf for hf in held.values() if hf.inode == self.inode)
        self.assertFalse(entry.exists_on_disk, "目录项已删，exists_on_disk 必须为 False")
        self.assertEqual(entry.nlink, 0)
        self.assertGreater(entry.size_bytes, 0, "fd 仍持有，逻辑大小仍可读")
        self.assertGreater(entry.allocated_bytes, 0, "实际占用字节必须可报")
        self.assertTrue(any(h.pid == os.getpid() for h in entry.holders))

        # 关闭后应彻底消失
        os.close(self.fd)
        self.fd = None  # type: ignore[assignment]
        held = procinspect.scan_held_files(self.log_dir)
        self.assertNotIn(self.inode, [hf.inode for hf in held.values()])

    def test_outside_dir_ignored(self) -> None:
        other = tempfile.NamedTemporaryFile(delete=False)
        other.write(b"x")
        other.flush()
        try:
            held = procinspect.scan_held_files(self.log_dir)
            self.assertNotIn(os.fstat(other.fileno()).st_ino,
                             [hf.inode for hf in held.values()])
        finally:
            other.close()
            os.unlink(other.name)


if __name__ == "__main__":
    unittest.main(verbosity=2)
