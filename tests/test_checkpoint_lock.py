"""Exercise separate CLI processes against one checkpoint."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
from checkpoint_lock import checkpoint_lock  # noqa: E402

# Widen the window between read and replacement to exercise the entire transaction.
SLOW_WRITER = """
import sys, time
import checkpoint_state as cs
save = cs.save_state
def slow_save(path, state):
    time.sleep(0.15)
    save(path, state)
cs.save_state = slow_save
sys.exit(cs.main())
"""


class TestConcurrentCheckpoint(unittest.TestCase):
    def test_parallel_writers_preserve_all_updates(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            subprocess.run([sys.executable, "checkpoint_state.py", "--file", str(path),
                            "init", "--scope", "parallel"], cwd=SCRIPTS, check=True,
                           timeout=15, capture_output=True)

            def add(name):
                subprocess.run([sys.executable, "-c", SLOW_WRITER, "--file", str(path),
                                "node-add", "--id", name], cwd=SCRIPTS, check=True,
                               timeout=15, capture_output=True)

            names = {"script", "music", "caption", "design"}
            with ThreadPoolExecutor(max_workers=len(names)) as pool:
                list(pool.map(add, names))
            self.assertEqual(set(json.loads(path.read_text(encoding="utf-8"))["nodes"]), names)
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_timeout_leaves_owner_alone_and_process_exit_releases_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text("{}", encoding="utf-8")
            probe = """
import os, sys
from pathlib import Path
from checkpoint_lock import checkpoint_lock
try:
    with checkpoint_lock(Path(sys.argv[1]), timeout=0):
        os._exit(42)  # Simulate a crash without running context manager cleanup.
except TimeoutError:
    sys.exit(23)
"""

            def run_probe():
                result = subprocess.run([sys.executable, "-c", probe, str(path)],
                                        cwd=SCRIPTS, capture_output=True, timeout=15)
                return result.returncode

            with checkpoint_lock(path):
                self.assertEqual(run_probe(), 23)
                self.assertEqual(run_probe(), 23)
            self.assertEqual(run_probe(), 42)
            self.assertEqual(run_probe(), 42)
            self.assertEqual(path.read_text(encoding="utf-8"), "{}")
            self.assertEqual(list(path.parent.iterdir()), [path])
