import json
import tempfile
import unittest
from pathlib import Path

from binance_bot.review import summarize_cycles


class ReviewTests(unittest.TestCase):
    def test_summary_is_bounded_and_counts_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cycles-2026-08-15.jsonl"
            path.write_text(
                json.dumps({"finishedAt": "now", "errors": [], "safeMode": False, "account": {"equity": 100.0}, "signals": [{"symbol": "BTCUSDT"}], "actions": [{"submitted": False}]})
                + "\n"
                + json.dumps({"finishedAt": "later", "errors": ["x"], "safeMode": True, "account": {"equity": 110.0}, "signals": [], "actions": [{"submitted": True}]})
                + "\n",
                encoding="utf-8",
            )
            summary = summarize_cycles(Path(directory))
            self.assertEqual(summary["records"], 2)
            self.assertEqual(summary["errorCycles"], 1)
            self.assertEqual(summary["safeModeCycles"], 1)
            self.assertEqual(summary["submittedActions"], 1)
            self.assertEqual(summary["latestEquity"], 110.0)
            self.assertAlmostEqual(summary["equityReturnPct"], 10.0)

    def test_summary_reads_only_the_newest_bounded_records(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cycles-2026-08-15.jsonl"
            path.write_text(
                "".join(
                    json.dumps(
                        {
                            "finishedAt": str(index),
                            "errors": [],
                            "safeMode": False,
                            "account": {"equity": float(index)},
                            "signals": [],
                            "actions": [],
                        }
                    )
                    + "\n"
                    for index in range(2000)
                ),
                encoding="utf-8",
            )
            summary = summarize_cycles(Path(directory), max_records=7)
            self.assertEqual(summary["records"], 7)
            self.assertEqual(summary["latestCycleAt"], "1999")
            self.assertEqual(summary["startingEquity"], 1993.0)
            self.assertEqual(summary["latestEquity"], 1999.0)


if __name__ == "__main__":
    unittest.main()
