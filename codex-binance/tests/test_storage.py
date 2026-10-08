import json
import gzip
import tempfile
import time
import unittest
from pathlib import Path

from binance_bot.storage import AuditLogger, MarketDataStore, StateStore


class StorageTests(unittest.TestCase):
    def test_audit_redacts_sensitive_fields_and_values(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            logger = AuditLogger(root / "logs", sensitive_values=("super-secret",))
            path = logger.append(
                {"apiKey": "super-secret", "nested": {"signature": "abc", "message": "super-secret"}},
                prefix="cycles",
            )
            record = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
            self.assertEqual(record["apiKey"], "[REDACTED]")
            self.assertEqual(record["nested"]["signature"], "[REDACTED]")
            self.assertEqual(record["nested"]["message"], "[REDACTED]")

    def test_state_write_is_readable(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state = StateStore(Path(directory) / "state" / "positions.json")
            state.write({"positions": {}, "safeMode": True})
            self.assertTrue(state.path.exists())
            self.assertTrue(state.read()["safeMode"])

    def test_malformed_state_shape_is_marked_unreadable(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            path.write_text('{"positions": []}', encoding="utf-8")
            state = StateStore(path).read()
            self.assertTrue(state["stateReadError"])

    def test_market_store_compresses_completed_day_without_losing_jsonl(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "data"
            root.mkdir()
            old = root / "market-2000-01-01.jsonl"
            payload = '{"symbol":"BTCUSDT","value":1}\n'
            old.write_text(payload, encoding="utf-8")
            store = MarketDataStore(root)
            store.save_snapshot({"symbol": "BTCUSDT", "value": 2})
            compressed = old.with_name(old.name + ".gz")
            deadline = time.time() + 2.0
            while time.time() < deadline and not compressed.exists():
                time.sleep(0.01)
            self.assertTrue(compressed.exists())
            self.assertFalse(old.exists())
            with gzip.open(compressed, "rt", encoding="utf-8") as handle:
                self.assertEqual(handle.read(), payload)

    def test_market_store_deduplicates_same_five_minute_candle(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "data"
            store = MarketDataStore(root)
            snapshot = {
                "symbol": "BTCUSDT",
                "candles": {"5m": [{"openTimeMs": 123000}]},
                "value": 1,
            }
            store.save_snapshot(snapshot)
            store.save_snapshot({**snapshot, "value": 2})
            store.save_snapshot(
                {
                    **snapshot,
                    "candles": {"5m": [{"openTimeMs": 123300}]},
                    "value": 3,
                }
            )
            path = next(root.glob("market-*.jsonl"))
            rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(rows), 2)
            self.assertEqual([row["value"] for row in rows], [1, 3])

    def test_audit_logger_compresses_completed_cycles(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "logs"
            root.mkdir()
            old = root / "cycles-2000-01-01.jsonl"
            payload = '{"cycleId":"old"}\n'
            old.write_text(payload, encoding="utf-8")
            logger = AuditLogger(root)
            logger.log_cycle({"cycleId": "new"})
            compressed = old.with_name(old.name + ".gz")
            deadline = time.time() + 2.0
            while time.time() < deadline and not compressed.exists():
                time.sleep(0.01)
            self.assertTrue(compressed.exists())
            self.assertFalse(old.exists())
            with gzip.open(compressed, "rt", encoding="utf-8") as handle:
                self.assertEqual(handle.read(), payload)


if __name__ == "__main__":
    unittest.main()
