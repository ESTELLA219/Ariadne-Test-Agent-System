from __future__ import annotations

import os
import sys
import threading
import time
import unittest
from pathlib import Path

from agent.runner import RunnerCancelledError, _run_cancellable_subprocess


class RunnerCancellationTests(unittest.TestCase):
    def test_cancellation_terminates_blocking_subprocess_promptly(self) -> None:
        cancel_event = threading.Event()
        timer = threading.Timer(0.2, cancel_event.set)
        started = time.monotonic()
        timer.start()
        try:
            with self.assertRaises(RunnerCancelledError) as captured:
                _run_cancellable_subprocess(
                    [
                        sys.executable,
                        "-c",
                        "import time; print('started', flush=True); time.sleep(30)",
                    ],
                    cwd=Path.cwd(),
                    env=os.environ.copy(),
                    timeout=10,
                    cancel_event=cancel_event,
                )
        finally:
            timer.cancel()

        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 5)
        self.assertIn("started", captured.exception.stdout)
        self.assertIn("cancelled", str(captured.exception).lower())


if __name__ == "__main__":
    unittest.main()
