import json
import os
import tempfile
import unittest
from pathlib import Path

from binance_bot.config import ConfigError, config_from_mapping, load_config


class ConfigTests(unittest.TestCase):
    def test_aliases_and_safe_summary(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = config_from_mapping(
                {"api_key": "key", "api_secret": "secret", "dryRun": True, "symbols": ["btcusdt"]},
                config_path=root / "config.json",
                project_dir=root,
            )
            self.assertEqual(config.api_key, "key")
            self.assertEqual(config.api_secret, "secret")
            self.assertTrue(config.dry_run)
            self.assertEqual(config.min_entry_notional, 30.0)
            self.assertEqual(config.max_entry_notional, 60.0)
            self.assertEqual(config.max_concurrent_positions, 0)
            self.assertTrue(config.continuous_learning_enabled)
            self.assertTrue(config.learning_atr_tuning_enabled)
            self.assertEqual(config.learning_atr_min_samples, 6)
            self.assertNotIn("secret", json.dumps(config.safe_summary()))

    def test_daily_loss_breaker_configuration_is_removed(self) -> None:
        config = config_from_mapping(
            {
                "dryRun": True,
                "maxDailyLossPct": 0.0001,
                "dailyLossCircuitBreakerEnabled": True,
            },
            config_path=Path("config.json"),
            project_dir=Path("."),
        )
        self.assertFalse(hasattr(config, "max_daily_loss_pct"))
        self.assertFalse(hasattr(config, "daily_loss_circuit_breaker_enabled"))
        summary = config.safe_summary()
        self.assertNotIn("maxDailyLossPct", summary)
        self.assertNotIn("dailyLossCircuitBreakerEnabled", summary)

    def test_trailing_comma_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text('{"dryRun": true,}', encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(path)

    def test_private_base_url_cannot_be_arbitrary_https_host(self) -> None:
        with self.assertRaises(ConfigError):
            config_from_mapping(
                {"baseUrl": "https://example.invalid", "dryRun": True},
                config_path=Path("config.json"),
                project_dir=Path("."),
            )

    def test_testnet_environment_cannot_point_at_mainnet(self) -> None:
        with self.assertRaises(ConfigError):
            config_from_mapping(
                {"environment": "testnet", "baseUrl": "https://fapi.binance.com"},
                config_path=Path("config.json"),
                project_dir=Path("."),
            )

    def test_margin_resume_can_match_cutoff_for_strict_below_recovery(self) -> None:
        config = config_from_mapping(
            {
                "marginRatioOpenCutoffPct": 18.0,
                "marginRatioResumePct": 18.0,
            },
            config_path=Path("config.json"),
            project_dir=Path("."),
        )
        self.assertEqual(config.margin_ratio_resume_pct, 18.0)

    def test_public_only_does_not_need_local_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = load_config(Path(directory) / "missing.json", public_only=True, project_dir=Path(directory))
            self.assertTrue(config.dry_run)
            self.assertFalse(config.credentials_configured)

    def test_environment_credentials_override_file_without_logging(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            old_key = os.environ.get("BINANCE_API_KEY")
            old_secret = os.environ.get("BINANCE_API_SECRET")
            try:
                os.environ["BINANCE_API_KEY"] = "env-key"
                os.environ["BINANCE_API_SECRET"] = "env-secret"
                config = config_from_mapping(
                    {"apiKey": "file-key", "secretKey": "file-secret"},
                    config_path=Path(directory) / "config.json",
                    project_dir=Path(directory),
                )
                self.assertEqual(config.api_key, "env-key")
                self.assertEqual(config.credentials_source, "environment")
                self.assertNotIn("env-secret", json.dumps(config.safe_summary()))
            finally:
                if old_key is None:
                    os.environ.pop("BINANCE_API_KEY", None)
                else:
                    os.environ["BINANCE_API_KEY"] = old_key
                if old_secret is None:
                    os.environ.pop("BINANCE_API_SECRET", None)
                else:
                    os.environ["BINANCE_API_SECRET"] = old_secret

    def test_partial_file_credentials_are_rejected(self) -> None:
        with self.assertRaises(ConfigError):
            config_from_mapping(
                {"apiKey": "only-key"},
                config_path=Path("config.json"),
                project_dir=Path("."),
            )

    def test_live_mode_rejects_file_only_credentials(self) -> None:
        with self.assertRaises(ConfigError):
            config_from_mapping(
                {
                    "apiKey": "file-key",
                    "secretKey": "file-secret",
                    "dryRun": False,
                    "allowLiveTrading": True,
                },
                config_path=Path("config.json"),
                project_dir=Path("."),
            )


if __name__ == "__main__":
    unittest.main()
