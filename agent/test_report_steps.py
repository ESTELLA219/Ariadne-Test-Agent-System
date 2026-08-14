from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from agent import run_artifacts
from agent.run_artifacts import save_run_artifact
from agent.runner import _build_runner_report, build_agent_report_data
from agent.schemas import AgentRunReport, RunnerResult
from agent.service import AgentService


class AgentReportStepLanguageTests(unittest.TestCase):
    def test_platform_authored_steps_are_used_instead_of_generated_locator_text(self) -> None:
        instruction = """
## 用例信息
名称：关闭处理建议弹窗

## 步骤与预期
1. 步骤：在“处理建议”弹窗中点击“关闭”
   预期：处理建议弹窗关闭
2. 步骤：验证订单详情页面正常显示
   预期：订单详情内容可见

## 生成约束
必须生成可执行代码。
"""
        report = _build_runner_report(
            success=True,
            summary="测试通过",
            exit_code=0,
            instruction=instruction,
            initial_url="https://example.test",
            case_id="case-natural-language",
            generated_code="await expect(activePage.locator('body')).toBeVisible();",
            steps=["validate activePage.locator('body') 满足 toBeVisible"],
        )

        self.assertIn("1. 在“处理建议”弹窗中点击“关闭”", report)
        self.assertIn("2. 验证订单详情页面正常显示", report)
        self.assertNotIn("activePage.locator", report)
        self.assertNotIn("toBeVisible", report)

    def test_generated_locator_assertion_has_a_business_description_fallback(self) -> None:
        report = _build_runner_report(
            success=True,
            summary="测试通过",
            exit_code=0,
            instruction="打开目标页面并确认页面加载完成",
            initial_url="https://example.test",
            case_id="case-generated-fallback",
            generated_code="await expect(activePage.locator('body')).toBeVisible();",
        )

        self.assertIn("验证页面内容可见", report)
        self.assertNotIn("activePage.locator", report)
        self.assertNotIn("toBeVisible", report)

    def test_structured_report_uses_the_same_step_and_timing_fields(self) -> None:
        report_data = build_agent_report_data(
            success=True,
            summary="测试通过",
            instruction=(
                "## 步骤与预期\n"
                "1. 步骤：在“处理建议”弹窗中点击“关闭”\n"
                "   预期：处理建议弹窗关闭"
            ),
            initial_url="https://example.test",
            case_id="case-contract",
            started_at=datetime(2026, 8, 4, 10, 0, 0),
            finished_at=datetime(2026, 8, 4, 10, 0, 2),
            duration_seconds=2.0,
            screenshots=["screenshots/final.png"],
        )
        report = AgentRunReport.model_validate(report_data)
        external = report.model_dump(mode="json", by_alias=True, exclude_none=True)

        self.assertEqual(1, external["schemaVersion"])
        self.assertEqual("passed", external["status"])
        self.assertEqual(2000, external["timing"]["durationMs"])
        self.assertEqual("在“处理建议”弹窗中点击“关闭”", external["steps"][0]["businessAction"])
        self.assertEqual("处理建议弹窗关闭", external["steps"][0]["expectedResult"])
        self.assertEqual("screenshots/final.png", external["evidence"]["screenshots"][0])

    def test_archived_report_keeps_structured_evidence_paths_relative_to_the_run(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source-evidence" / "final.png"
            source.parent.mkdir(parents=True)
            source.write_bytes(b"not-a-real-image")
            report_data = build_agent_report_data(
                success=True,
                summary="测试通过",
                instruction="确认页面加载完成",
                initial_url="https://example.test",
                case_id="case-archive",
                screenshots=[str(source)],
            )
            result = RunnerResult(
                success=True,
                summary="测试通过",
                report_markdown=f"![截图]({source})",
                screenshots=[str(source)],
                steps=[f"Runner evidence file: {source}"],
                report=AgentRunReport.model_validate(report_data),
            )
            with patch.object(run_artifacts, "PROJECT_ROOT", root), patch.object(
                run_artifacts, "RUNTIME_ROOT", root
            ), patch.object(run_artifacts, "RUNS_DIR", root / "runs"):
                artifact = save_run_artifact(
                    stage="runner",
                    result=result,
                    initial_url="https://example.test",
                    instruction="确认页面加载完成",
                    llm_provider="none",
                    llm_model="playwright",
                    case_id="case-archive",
                )

            archived = json.loads(artifact.result_path.read_text(encoding="utf-8"))
            self.assertEqual("screenshots/final.png", archived["report"]["evidence"]["screenshots"][0])
            self.assertEqual("screenshots/final.png", archived["screenshots"][0])

    def test_archived_report_collects_structured_evidence_without_step_log_paths(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            evidence_root = root / "source-evidence"
            evidence_root.mkdir(parents=True)
            screenshot = evidence_root / "final.png"
            trace = evidence_root / "run.zip"
            error_context = evidence_root / "error-context.md"
            page_snapshot = evidence_root / "active-page-snapshot.txt"
            for path in (screenshot, trace, error_context, page_snapshot):
                path.write_bytes(b"evidence")

            report_data = build_agent_report_data(
                success=False,
                summary="娴嬭瘯鏈€氳繃",
                instruction="纭椤甸潰鍔犺浇瀹屾垚",
                initial_url="https://example.test",
                case_id="case-structured-evidence",
                screenshots=[str(screenshot)],
                trace_paths=[str(trace)],
                error_context_paths=[str(error_context)],
                page_snapshot_paths=[str(page_snapshot)],
            )
            result = RunnerResult(
                success=False,
                summary="娴嬭瘯鏈€氳繃",
                screenshots=[str(screenshot)],
                trace_paths=[str(trace)],
                error_context_paths=[str(error_context)],
                page_snapshot_paths=[str(page_snapshot)],
                steps=["Runner completed without repeating evidence paths."],
                report=AgentRunReport.model_validate(report_data),
            )
            with patch.object(run_artifacts, "PROJECT_ROOT", root), patch.object(
                run_artifacts, "RUNTIME_ROOT", root
            ), patch.object(run_artifacts, "RUNS_DIR", root / "runs"):
                artifact = save_run_artifact(
                    stage="runner",
                    result=result,
                    initial_url="https://example.test",
                    instruction="纭椤甸潰鍔犺浇瀹屾垚",
                    llm_provider="none",
                    llm_model="playwright",
                    case_id="case-structured-evidence",
                )

            archived = json.loads(artifact.result_path.read_text(encoding="utf-8"))
            evidence_names = {
                Path(item["stored_as"]).name for item in json.loads(artifact.evidence_path.read_text(encoding="utf-8"))["copied_files"]
            }
            self.assertEqual({"final.png", "run.zip", "error-context.md", "active-page-snapshot.txt"}, evidence_names)
            self.assertTrue(Path(archived["screenshots"][0]).is_file())
            self.assertTrue(Path(archived["trace_paths"][0]).is_file())
            self.assertTrue(Path(archived["error_context_paths"][0]).is_file())
            self.assertTrue(Path(archived["page_snapshot_paths"][0]).is_file())

    def test_historical_report_returns_the_structured_report_with_public_field_names(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            run_dir = Path(temporary) / "runner-history"
            run_dir.mkdir()
            report_data = build_agent_report_data(
                success=True,
                summary="测试通过",
                instruction=(
                    "## 步骤与预期\n"
                    "1. 步骤：在“处理建议”弹窗中点击“关闭”\n"
                    "   预期：处理建议弹窗关闭"
                ),
                initial_url="https://example.test",
                case_id="case-history",
            )
            (run_dir / "report.md").write_text("# Runner 测试执行报告\n", encoding="utf-8")
            (run_dir / "result.json").write_text(
                json.dumps(
                    {
                        "report": AgentRunReport.model_validate(report_data).model_dump(),
                        "screenshots": [],
                        "trace_paths": [],
                        "videos": [],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (run_dir / "evidence.json").write_text("{}", encoding="utf-8")

            report = AgentService.__new__(AgentService)._report_from_path(
                run_dir / "report.md",
                job_id="job-history",
                run_id="run-history",
                case_id="case-history",
            )

            self.assertEqual(1, report.schema_version)
            self.assertEqual("passed", report.report["status"])
            self.assertEqual(
                "在“处理建议”弹窗中点击“关闭”",
                report.report["steps"][0]["businessAction"],
            )


if __name__ == "__main__":
    unittest.main()
