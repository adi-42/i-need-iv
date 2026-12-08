import copy
from datetime import date, timedelta
import json
import math
import statistics
import unittest

from mpt import allocation_study


def example_report():
    dates = [(date(2026, 1, 5) + timedelta(days=i)).isoformat() for i in range(31)]
    cash, call, put, equity = [990.0], [985.0], [985.0], [990.0]
    for i in range(1, len(dates)):
        rf = 1.05 ** (1 / 365) - 1
        cash.append(cash[-1] * (1 + rf))
        call.append(call[-1] * (1 + rf + 0.0007 + 0.006 * math.sin(i * 1.1)))
        put.append(put[-1] * (1 + rf + 0.0012 + 0.006 * math.cos(i * 0.9)))
        equity.append(equity[-1] * (1 + rf + 0.0008 - 0.005 * math.cos(i * 0.9)))
    cases = [{
        "decision": "2026-01-02", "entry": dates[0], "expiry": dates[-1],
        "tenor": "1M", "option": kind,
        "path": [{"date": day, "ppn": nav, "fixed_income": fixed,
                  "nifty50_tri": stock, "midcap150_tri": stock * 1.01}
                 for day, nav, fixed, stock in zip(dates, values, cash, equity)],
    } for kind, values in (("call", call), ("put", put))]
    return {"assumptions": {"capital": 1000.0, "bond_yield": 0.05, "sizing": "fractional"}, "cases": cases}


class AllocationTests(unittest.TestCase):
    def test_covariance_sweep_matches_daily_constant_weight_returns(self):
        report = example_report()
        result = allocation_study(report, "2026-01-02", "1M", cash_fraction=0)
        first, second = [case["path"] for case in report["cases"]]
        for candidate in result["candidates"]:
            w = candidate["first_weight"]
            excess = [
                w * (first[i]["ppn"] / first[i - 1]["ppn"] - 1)
                + (1 - w) * (second[i]["ppn"] / second[i - 1]["ppn"] - 1)
                - (first[i]["fixed_income"] / first[i - 1]["fixed_income"] - 1)
                for i in range(1, len(first))
            ]
            expected = statistics.mean(excess) / statistics.stdev(excess) * math.sqrt(252)
            self.assertAlmostEqual(candidate["sharpe"], expected, places=10)
        self.assertGreaterEqual(result["best_sharpe"]["sharpe"], max(
            result["candidates"][0]["sharpe"], result["candidates"][-1]["sharpe"]))
        self.assertTrue(all(not any(
            q["excess_volatility"] < p["excess_volatility"] and q["mean_excess_return"] >= p["mean_excess_return"]
            for q in result["candidates"]) for p in result["frontier"]))

    def test_initial_holdings_preserve_entry_drag_and_do_not_rebalance(self):
        report = example_report()
        result = allocation_study(report, "2026-01-02", "1M", cash_fraction=0.2, objective="equal_weight")
        for i, point in enumerate(result["path"]):
            expected = (0.4 * report["cases"][0]["path"][i]["ppn"]
                        + 0.4 * report["cases"][1]["path"][i]["ppn"]
                        + 0.2 * report["cases"][0]["path"][i]["fixed_income"])
            self.assertAlmostEqual(point["allocation"], expected)
        self.assertAlmostEqual(result["metrics"]["entry_mark_return"], -0.014)
        self.assertAlmostEqual(sum(result["weights"].values()), 1)
        self.assertEqual(result["selected_risky"]["first_weight"], 0.5)
        self.assertNotAlmostEqual(result["metrics"]["sharpe"], result["daily_proxy"]["sharpe"], places=5)

    def test_cash_scales_proxy_risk_not_sharpe_and_all_cash_is_undefined(self):
        report = example_report()
        risky = allocation_study(report, "2026-01-02", "1M", cash_fraction=0)
        blended = allocation_study(report, "2026-01-02", "1M", cash_fraction=0.75)
        self.assertAlmostEqual(blended["daily_proxy"]["excess_volatility"], risky["daily_proxy"]["excess_volatility"] / 4)
        self.assertEqual(blended["daily_proxy"]["sharpe"], risky["daily_proxy"]["sharpe"])
        cash = allocation_study(report, "2026-01-02", "1M", cash_fraction=1)
        self.assertIsNone(cash["daily_proxy"]["sharpe"])
        self.assertIsNone(cash["metrics"]["sharpe"])
        self.assertEqual([p["allocation"] for p in cash["path"]],
                         [p["fixed_income"] for p in report["cases"][0]["path"]])

    def test_unprotected_equity_floor_and_minimum_risk_selection(self):
        report = example_report()
        protected = allocation_study(report, "2026-01-02", "1M", cash_fraction=0)
        self.assertAlmostEqual(protected["modeled_maturity_floor"], 1000)
        equity = allocation_study(report, "2026-01-02", "1M", pair="put_midcap",
                                  cash_fraction=0, objective="equal_weight")
        self.assertAlmostEqual(equity["modeled_maturity_floor"], 500)
        self.assertEqual(len(equity["comparisons"]), 4)
        minimum = allocation_study(report, "2026-01-02", "1M", objective="minimum_risk")
        self.assertEqual(minimum["selected_risky"], minimum["minimum_risk"])
        json.dumps(minimum, allow_nan=False)

    def test_rejects_missing_misaligned_short_or_non_scalable_inputs(self):
        broken = []
        report = example_report()
        report["cases"][0]["path"][5]["ppn"] = None
        broken.append(report)
        report = example_report()
        report["cases"][1]["path"].pop()
        broken.append(report)
        report = example_report()
        report["cases"][0]["expiry"] = "2026-03-30"
        broken.append(report)
        report = example_report()
        for case in report["cases"]:
            case["path"] = case["path"][:10]
        broken.append(report)
        report = example_report()
        report["assumptions"]["sizing"] = "whole_lots"
        broken.append(report)
        report = example_report()
        report["cases"].append(copy.deepcopy(report["cases"][0]))
        broken.append(report)
        for report in broken:
            with self.subTest(report=report), self.assertRaises(ValueError):
                allocation_study(report, "2026-01-02", "1M")
        for cash in (-0.1, 1.1, math.nan):
            with self.subTest(cash=cash), self.assertRaises(ValueError):
                allocation_study(example_report(), "2026-01-02", "1M", cash_fraction=cash)

    def test_constant_excess_returns_do_not_manufacture_infinite_sharpe(self):
        report = example_report()
        for case in report["cases"]:
            for point in case["path"]:
                point["ppn"] = point["fixed_income"]
        with self.assertRaisesRegex(ValueError, "undefined"):
            allocation_study(report, "2026-01-02", "1M")


class AllocationGuiTests(unittest.TestCase):
    def test_controls_render_replay_and_clear_on_unavailable_inputs(self):
        from streamlit.testing.v1 import AppTest
        source = ("import json\nfrom mpt_gui import render_allocation\n"
                  f"render_allocation(json.loads({json.dumps(example_report())!r}))")
        app = AppTest.from_string(source, default_timeout=20).run()
        self.assertFalse(app.exception)
        self.assertFalse(app.get("plotly_chart"))
        app.checkbox(key="mpt_enable").check().run()
        self.assertFalse(app.exception)
        self.assertEqual(len(app.get("plotly_chart")), 2)
        app.selectbox(key="mpt_pair").select("put_midcap").run()
        app.slider(key="mpt_cash").set_value(100).run()
        self.assertFalse(app.exception)
        self.assertEqual(app.metric[2].value, "Undefined")
        self.assertTrue(any("unprotected" in warning.value for warning in app.warning))
        app.checkbox(key="mpt_enable").uncheck().run()
        self.assertFalse(app.get("plotly_chart"))


if __name__ == "__main__":
    unittest.main()
