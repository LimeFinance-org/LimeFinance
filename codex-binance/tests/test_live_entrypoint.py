import os
import unittest
from unittest.mock import patch

import run_live


class LiveEntrypointTests(unittest.TestCase):
    def test_credentials_prefer_complete_environment(self):
        with patch.dict(
            os.environ,
            {"BINANCE_API_KEY": "test-key", "BINANCE_API_SECRET": "test-secret"},
            clear=False,
        ):
            self.assertEqual(
                run_live._credentials(non_interactive=True),
                ("test-key", "test-secret"),
            )

    def test_noninteractive_mode_fails_closed_without_both_values(self):
        with patch.dict(
            os.environ,
            {"BINANCE_API_KEY": "", "BINANCE_API_SECRET": ""},
            clear=False,
        ):
            with self.assertRaisesRegex(RuntimeError, "非交互模式"):
                run_live._credentials(non_interactive=True)


if __name__ == "__main__":
    unittest.main()
