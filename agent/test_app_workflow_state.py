from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

_ORIGINAL_ENVIRONMENT = dict(os.environ)
import app
os.environ.clear()
os.environ.update(_ORIGINAL_ENVIRONMENT)
from agent.schemas import FailureTriageResult, HealerRunResult, PlannerRunResult, RunnerResult


class _SessionState(dict):
    def __getattr__(self, name: str) -> object:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    def __setattr__(self, name: str, value: object) -> None:
        self[name] = value


def _base_state() -> _SessionState:
    return _SessionState(
        workflow_stage="planner",
        plan_text="# Approved plan\n",
        plan_text_editor="# Approved plan",
        _plan_text_editor_last_synced_value="# Approved plan",
        _sync_plan_editor=False,
        plan_approved=True,
        approved_plan_snapshot="# Approved plan\n",
        generated_code="generated code",
        generated_code_editor="generated code",
        _generated_code_editor_last_synced_value="generated code",
        _sync_generated_code_editor=False,
        generated_code_origin="generator",
        manual_generated_code_override="",
        manual_generated_code_case_id="",
        manual_generated_code_instruction="",
        healed_code="",
        healed_code_editor="",
        _healed_code_editor_last_synced_value="",
        _sync_healed_code_editor=False,
        failure_context="",
        failure_context_editor="",
        _failure_context_editor_last_synced_value="",
        _sync_failure_context_editor=False,
    )


class WorkflowStateStabilityTests(unittest.TestCase):
    def test_streamlit_auto_runs_one_existing_case_without_architect_options(self) -> None:
        state = _SessionState(
            current_case_id="case-existing",
            platform_writeback_case_id="platform-case-1",
            platform_scenario_id="scenario-1",
            platform_writeback_enabled=True,
            platform_auto_resolve=False,
            runner_headless=True,
            planner_explorer_enabled=True,
            generator_live_verify_enabled=True,
            max_permission_mode=False,
            allow_security_challenges=False,
        )
        captured: dict[str, object] = {}

        class FakeService:
            def start_full_agent_run(self, request: object) -> object:
                captured["request"] = request
                return SimpleNamespace(
                    job_id="job-1",
                    case_id="case-existing",
                    model_dump=lambda: {"job_id": "job-1"},
                )

        with (
            patch.object(app.st, "session_state", state),
            patch("app._clear_case_assets_from_state"),
            patch("app.get_default_service", return_value=FakeService()),
        ):
            app._start_auto_agent_run(
                initial_url="https://example.test",
                instruction="检查消息列表筛选区",
                provider="openai",
                model="test-model",
            )

        request = captured["request"]
        self.assertEqual("case-existing", request.case_id)
        self.assertEqual("platform-case-1", request.platform_case_id)
        self.assertTrue(request.closed_loop_required)
        self.assertTrue(request.auto_heal)
        self.assertFalse(request.require_architect_approval)
        self.assertIsNone(request.max_drafts)

    def test_completed_auto_status_distinguishes_execution_from_test_verdict(self) -> None:
        self.assertEqual(
            "已完成 / 测试通过",
            app._auto_status_with_verdict({"status": "completed", "result": {"success": True}}),
        )
        self.assertEqual(
            "已完成 / 测试失败",
            app._auto_status_with_verdict({"status": "completed", "result": {"success": False}}),
        )

    def test_legacy_auto_preferences_migrate_to_unattended_full_suite_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            preference_path = Path(tempdir) / "preferences.json"
            preference_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "values": {
                            "auto_agent_require_architect_approval": True,
                            "auto_agent_max_items": 10,
                        },
                    }
                ),
                encoding="utf-8",
            )
            with patch.object(app, "USER_PREFERENCES_PATH", preference_path):
                preferences = app._load_user_preferences()

        self.assertFalse(preferences["auto_agent_require_architect_approval"])
        self.assertEqual(30, preferences["auto_agent_max_items"])

    def test_explicit_version_two_auto_preferences_are_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            preference_path = Path(tempdir) / "preferences.json"
            preference_path.write_text(
                json.dumps(
                    {
                        "version": 2,
                        "values": {
                            "auto_agent_require_architect_approval": True,
                            "auto_agent_max_items": 7,
                        },
                    }
                ),
                encoding="utf-8",
            )
            with patch.object(app, "USER_PREFERENCES_PATH", preference_path):
                preferences = app._load_user_preferences()

        self.assertTrue(preferences["auto_agent_require_architect_approval"])
        self.assertEqual(7, preferences["auto_agent_max_items"])

    def test_stage_switch_persists_only_the_active_editor(self) -> None:
        state = _base_state()

        with patch.object(app.st, "session_state", state):
            app._persist_current_editor_values()

        self.assertEqual("generator", state.generated_code_origin)
        self.assertEqual("generated code", state.generated_code)
        self.assertTrue(state.plan_approved)

    def test_editor_line_endings_do_not_revoke_plan_approval(self) -> None:
        state = _base_state()
        state.plan_text_editor = "# Approved plan\r\n"

        with patch.object(app.st, "session_state", state):
            app._update_plan_text_from_editor()

        self.assertTrue(state.plan_approved)
        self.assertEqual("# Approved plan\n", state.approved_plan_snapshot)

    def test_real_plan_edit_revokes_approval(self) -> None:
        state = _base_state()
        state.plan_text_editor = "# Changed plan"

        with patch.object(app.st, "session_state", state):
            app._update_plan_text_from_editor()

        self.assertFalse(state.plan_approved)
        self.assertEqual("", state.approved_plan_snapshot)

    def test_unchanged_generator_editor_does_not_become_manual_code(self) -> None:
        state = _base_state()
        state.workflow_stage = "generator"

        with patch.object(app.st, "session_state", state):
            app._persist_current_editor_values()

        self.assertEqual("generator", state.generated_code_origin)
        self.assertEqual("", state.manual_generated_code_override)

    def test_streamlit_planner_generator_switch_preserves_artifacts(self) -> None:
        script = textwrap.dedent(
            """
            from streamlit.testing.v1 import AppTest

            test_app = AppTest.from_file('app.py', default_timeout=40).run()
            state = test_app.session_state
            stable_code = "import { test } from '@playwright/test';\\ntest('stable', async () => {});"
            state['plan_text'] = '# Stable approved plan\\n'
            state['plan_text_editor'] = '# Stable approved plan'
            state['_plan_text_editor_last_synced_value'] = '# Stable approved plan'
            state['_sync_plan_editor'] = False
            state['plan_approved'] = True
            state['approved_plan_snapshot'] = '# Stable approved plan\\n'
            state['generated_code'] = stable_code
            state['generated_code_editor'] = stable_code
            state['_generated_code_editor_last_synced_value'] = stable_code
            state['_sync_generated_code_editor'] = False
            state['generated_code_origin'] = 'generator'

            test_app.radio[0].set_value('planner').run()
            test_app.radio[0].set_value('generator').run()
            test_app.radio[0].set_value('planner').run()

            assert len(test_app.exception) == 0
            assert state['plan_approved'] is True
            assert state['approved_plan_snapshot'] == '# Stable approved plan\\n'
            assert state['generated_code'] == stable_code
            assert state['generated_code_origin'] == 'generator'
            """
        )
        completed = subprocess.run(
            [sys.executable, "-c", script],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=90,
            check=False,
        )

        self.assertEqual(0, completed.returncode, f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}")

    def test_planner_timeout_fallback_is_saved_as_visible_draft(self) -> None:
        state = _base_state()
        state.plan_text = ""
        state.plan_text_editor = ""
        state._plan_text_editor_last_synced_value = ""
        state.plan_approved = False
        state.approved_plan_snapshot = ""
        state.planner_steps = []
        state.planner_error = ""
        state.planner_tools = []
        state.planner_connected = False
        state.max_permission_mode = False
        state.allow_security_challenges = False

        async def fake_planner_agent(**kwargs: object) -> PlannerRunResult:
            return PlannerRunResult(
                success=True,
                plan_markdown="# Partial recovery draft\n\n- Continue the requested route.",
                steps=["Planner automatic Explorer retry also timed out; a partial draft was persisted."],
                planner_recovery_used=True,
                confidence="partial",
            )

        with (
            patch.object(app.st, "session_state", state),
            patch("app.run_planner_agent", side_effect=fake_planner_agent),
            patch("app._active_route_asset_ids", return_value=[]),
            patch("app._active_work_prepared_route_context", return_value=""),
            patch("app._active_work_setup_action_dsl", return_value=""),
            patch("app._active_route_matches_instruction", return_value=False),
            patch("app._mark_active_architect_draft_status"),
        ):
            result = app._run_planner(
                instruction="Open the requested route.",
                initial_url="https://example.test",
                provider="openai",
                model="test",
            )

        self.assertTrue(result.success)
        self.assertIn("Partial recovery draft", state.plan_text)
        self.assertTrue(state._sync_plan_editor)
        self.assertEqual("", state.planner_error)

    def test_manual_auto_recovery_routes_failed_regeneration_to_healer(self) -> None:
        state = _base_state()
        state.runner_success = False
        state.runner_summary = "Generator retry still failed."
        state.runner_error = "No visible candidate locator found"
        state.failure_context = "Latest Runner evidence"
        state.auto_recovery_steps = ["Planner and Generator retry failed."]
        state.auto_heal_steps = []
        state.auto_heal_history = []
        state.code_promotion_notice = ""
        state.healer_error = ""
        triage = FailureTriageResult(
            category="planner_observation_gap",
            confidence=0.9,
            summary="The live target still did not match.",
            recommended_action="rerun_planner_explorer_then_generator_live",
            recommended_owner="planner_generator",
            healer_allowed=True,
            should_rerun_planner=True,
            should_rerun_generator=True,
        )
        calls = {"recommended": 0, "healer": 0, "runner": 0}

        def fake_recommended(**kwargs: object) -> None:
            calls["recommended"] += 1

        def fake_healer(**kwargs: object) -> HealerRunResult:
            calls["healer"] += 1
            return HealerRunResult(
                success=True,
                healed_code="import { test } from '@playwright/test';\ntest('healed', async () => {});",
            )

        def fake_runner(**kwargs: object) -> RunnerResult:
            calls["runner"] += 1
            state.runner_success = True
            return RunnerResult(success=True, summary="PASS")

        with (
            patch.object(app.st, "session_state", state),
            patch("app._current_failure_triage", return_value=triage),
            patch("app._run_recommended_failure_action", side_effect=fake_recommended),
            patch("app._run_healer", side_effect=fake_healer),
            patch("app._apply_healed_code_to_generated", return_value=None),
            patch("app._run_runner", side_effect=fake_runner),
        ):
            app._run_auto_heal_loop(
                instruction="Open the target.",
                initial_url="https://example.test",
                provider="openai",
                model="test",
                case_id="case_manual_auto_heal",
                max_cycles=1,
            )

        self.assertEqual({"recommended": 1, "healer": 1, "runner": 1}, calls)
        self.assertTrue(state.runner_success)
        self.assertTrue(any("routing the latest Runner evidence to Healer" in item for item in state.auto_heal_history))


if __name__ == "__main__":
    unittest.main()
