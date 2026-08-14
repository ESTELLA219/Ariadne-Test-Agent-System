from __future__ import annotations

import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from agent import service_store
from agent.service import AgentService
from agent.service_schemas import JobState


class ServiceStoreTests(unittest.TestCase):
    def test_successful_completion_can_clear_an_earlier_internal_job_error(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            original_job_state_dir = service_store.JOB_STATE_DIR
            service_store.JOB_STATE_DIR = Path(temp_dir) / "jobs"
            try:
                service_store.save_job_state(
                    JobState(
                        job_id="job_recovered_pass",
                        kind="platform_case",
                        status="running",
                        error="earlier Runner assertion failed",
                    )
                )
                service = AgentService(max_workers=1)
                updated = service._update_job(
                    "job_recovered_pass",
                    status="completed",
                    result={"success": True, "terminal_status": "PASSED"},
                    error="",
                )
            finally:
                service_store.JOB_STATE_DIR = original_job_state_dir

        self.assertEqual("completed", updated.status)
        self.assertEqual("", updated.error)
        self.assertTrue(updated.result["success"])

    def test_write_json_retries_transient_permission_error(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "state.json"
            original_replace = service_store.os.replace
            calls: list[tuple[Path, Path]] = []

            def flaky_replace(source: Path, target: Path) -> None:
                calls.append((Path(source), Path(target)))
                if len(calls) == 1:
                    raise PermissionError(5, "Access is denied", str(target))
                original_replace(source, target)

            with patch("agent.service_store.os.replace", side_effect=flaky_replace):
                service_store._write_json(path, {"status": "saved"})

            self.assertEqual({"status": "saved"}, json.loads(path.read_text(encoding="utf-8")))
            self.assertEqual(2, len(calls))
            self.assertFalse(calls[0][0].exists())

    def test_concurrent_writes_keep_state_file_valid(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "state.json"

            def write_state(index: int) -> None:
                service_store._write_json(path, {"index": index, "payload": "x" * 1000})

            with ThreadPoolExecutor(max_workers=8) as executor:
                list(executor.map(write_state, range(40)))

            payload = json.loads(path.read_text(encoding="utf-8"))
            self.assertIsInstance(payload["index"], int)
            self.assertEqual("x" * 1000, payload["payload"])
            self.assertEqual([], list(path.parent.glob("state.json.*.tmp")))

    def test_recover_interrupted_jobs_terminates_only_orphaned_work(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            original_job_state_dir = service_store.JOB_STATE_DIR
            service_store.JOB_STATE_DIR = Path(temp_dir) / "jobs"
            try:
                service_store.save_job_state(
                    JobState(
                        job_id="job_running",
                        kind="platform_batch",
                        status="running",
                        current_stage="platform_batch:planner",
                    )
                )
                service_store.save_job_state(
                    JobState(
                        job_id="job_completed",
                        kind="platform_batch",
                        status="completed",
                        current_stage="platform_batch",
                        progress=1.0,
                    )
                )

                recovered = service_store.recover_interrupted_jobs()
                interrupted = service_store.load_job_state("job_running")
                completed = service_store.load_job_state("job_completed")
            finally:
                service_store.JOB_STATE_DIR = original_job_state_dir

        self.assertEqual(["job_running"], recovered)
        self.assertIsNotNone(interrupted)
        self.assertEqual("failed", interrupted.status)  # type: ignore[union-attr]
        self.assertTrue(interrupted.result["interrupted_by_restart"])  # type: ignore[index,union-attr]
        self.assertEqual("completed", completed.status)  # type: ignore[union-attr]


    def test_stale_writer_cannot_overwrite_cancelled_job_state(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            original_job_state_dir = service_store.JOB_STATE_DIR
            service_store.JOB_STATE_DIR = Path(temp_dir) / "jobs"
            try:
                running = service_store.save_job_state(
                    JobState(
                        job_id="job_cancelled",
                        kind="platform_batch",
                        status="running",
                        current_stage="platform_batch:runner",
                    )
                )
                service_store.save_job_state(
                    running.model_copy(
                        update={
                            "status": "failed",
                            "progress": 1.0,
                            "result": {
                                "success": False,
                                "cancelled": True,
                                "cancellation_reason": "Stopped.",
                            },
                        }
                    )
                )

                preserved = service_store.save_job_state(
                    running.model_copy(update={"status": "running", "progress": 0.75})
                )
                loaded = service_store.load_job_state("job_cancelled")
            finally:
                service_store.JOB_STATE_DIR = original_job_state_dir

        self.assertEqual("failed", preserved.status)
if __name__ == "__main__":
    unittest.main()
