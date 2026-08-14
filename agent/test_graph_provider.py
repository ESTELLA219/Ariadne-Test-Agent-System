from __future__ import annotations

import unittest

from agent.graph import _normalize_provider


class ProviderNormalizationTests(unittest.TestCase):
    def test_openai_compatible_http_aliases_are_normalized(self) -> None:
        aliases = [
            "openai-http",
            "OpenAI-compatible HTTP",
            "openai compatible http",
            "openal-compatible http",
            "http_openai",
        ]

        for alias in aliases:
            with self.subTest(alias=alias):
                self.assertEqual("openai_http", _normalize_provider(alias))


if __name__ == "__main__":
    unittest.main()
