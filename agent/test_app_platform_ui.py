from __future__ import annotations

import ast
from pathlib import Path
import unittest


APP_PATH = Path(__file__).resolve().parents[1] / "app.py"


class AppPlatformUIWiringTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tree = ast.parse(APP_PATH.read_text(encoding="utf-8"))

    def test_full_auto_passes_platform_writeback_fields(self) -> None:
        start_function = next(
            node
            for node in self.tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "_start_auto_agent_run"
        )
        request_call = next(
            node
            for node in ast.walk(start_function)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "FullAgentRunRequest"
        )
        keywords = {keyword.arg for keyword in request_call.keywords}

        self.assertIn("platform_scenario_id", keywords)
        self.assertIn("platform_writeback_case_id", keywords)
        self.assertIn("platform_writeback_enabled", keywords)
        self.assertIn("platform_auto_resolve", keywords)

    def test_platform_writeback_is_default_off_and_kept_in_settings(self) -> None:
        source = APP_PATH.read_text(encoding="utf-8")
        self.assertIn('"platform_writeback_enabled": False', source)
        provider_function = next(
            node
            for node in self.tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "_provider_sidebar"
        )
        provider_source = ast.get_source_segment(source, provider_function) or ""
        self.assertIn('with st.expander("设置", expanded=False):', provider_source)
        self.assertIn('key="platform_writeback_enabled"', provider_source)
        self.assertIn('key="platform_scenario_id"', provider_source)
        self.assertIn('key="platform_writeback_case_id"', provider_source)


if __name__ == "__main__":
    unittest.main()
