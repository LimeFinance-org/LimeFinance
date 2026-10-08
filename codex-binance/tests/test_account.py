import unittest

from binance_bot.account import AccountSnapshot


class AccountSnapshotTests(unittest.TestCase):
    def test_income_is_summarized_by_symbol_and_fee_rebate_is_preserved(self):
        snapshot = AccountSnapshot.from_api(
            {
                "totalWalletBalance": "100",
                "totalMarginBalance": "100",
                "availableBalance": "90",
                "totalMaintMargin": "1",
            },
            income_rows=[
                {"symbol": "BTCUSDT", "incomeType": "REALIZED_PNL", "income": "2"},
                {"symbol": "BTCUSDT", "incomeType": "COMMISSION", "income": "-0.2"},
                {"symbol": "BTCUSDT", "incomeType": "COMMISSION_REBATE", "income": "0.02"},
                {"symbol": "BTCUSDT", "incomeType": "FUNDING_FEE", "income": "-0.01"},
                {"symbol": "ETHUSDT", "incomeType": "REALIZED_PNL", "income": "-1.5"},
            ],
        )

        self.assertEqual(snapshot.daily_realized_pnl, 0.5)
        self.assertEqual(snapshot.daily_commission_rebate, 0.02)
        self.assertEqual(snapshot.daily_realized_pnl_by_symbol, {"BTCUSDT": 2.0, "ETHUSDT": -1.5})
        self.assertAlmostEqual(snapshot.daily_net_pnl_by_symbol["BTCUSDT"], 1.81)
        self.assertAlmostEqual(snapshot.daily_net_pnl_by_symbol["ETHUSDT"], -1.5)
        encoded = snapshot.to_dict()
        self.assertEqual(encoded["dailyNetPnlBySymbol"]["BTCUSDT"], 1.81)


if __name__ == "__main__":
    unittest.main()
