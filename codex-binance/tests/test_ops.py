import json
import os
import tempfile
import unittest
from pathlib import Path

from binance_bot.ops import InstanceLock, pid_is_alive


class OpsTests(unittest.TestCase):
    def test_pid_probe_distinguishes_live_and_missing_processes(self):
        self.assertTrue(pid_is_alive(os.getpid()))
        self.assertFalse(pid_is_alive(999999))

    def test_instance_lock_does_not_steal_live_pid_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "runner.lock"
            path.write_text(
                json.dumps({"pid": os.getpid(), "startedAt": "now", "id": "live"}),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(RuntimeError, "已有实例锁"):
                InstanceLock(path).acquire()


if __name__ == "__main__":
    unittest.main()
