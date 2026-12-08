import copy
from datetime import date
import hashlib
import json
import math
from pathlib import Path
import statistics
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import iv_surface
import market_history
import ppn_backtest


ROOT = Path(__file__).resolve().parents[1]


def synthetic_history():
    dates = ["2026-01-02", "2026-01-05", "2026-01-27", "2026-03-30", "2026-06-30"]
    prices = [100, 101, 90, 110, 95]
    days = {}
    for index, (day, spot) in enumerate(zip(dates, prices)):
        options = []
        for expiry in ("2026-01-27", "2026-03-30", "2026-06-30"):
            if expiry <= day:
                continue
            for strike in (100, 101):
                for kind in ("call", "put"):
                    options.append({
                        "expiry": expiry, "strike": strike, "type": kind,
                        "premium": 5.0 if kind == "call" else 4.0, "settlement_price": 99,
                        "volume": 1 if day == dates[0] and strike == 101 else 1000,
                        "trades": 100, "open_interest_units": 6500, "lot_size": 65,
                        "instrument_id": f"{expiry}-{strike}-{kind}",
                    })
        days[day] = {
            "indices": {"nifty50": spot, "midcap150": 2 * spot},
            "tri": {"nifty50": spot * (1 + index * 0.001), "midcap150": 2 * spot * (1 + index * 0.002)},
            "options": options, "futures": [],
        }
    return {"start": dates[0], "end": dates[-1], "days": days, "sources": [], "attribution": "Synthetic tests only."}


class BacktestTests(unittest.TestCase):
    def test_freezes_decision_contract_and_uses_next_session_fill(self):
        history = synthetic_history()
        for quote in history["days"]["2026-01-05"]["options"]:
            quote["premium"] = 6 if quote["strike"] == 100 else 0.1
        report = ppn_backtest.run_backtest(history)
        self.assertEqual(len(report["cases"]), 6)
        for case in report["cases"]:
            self.assertEqual(case["decision"], "2026-01-02")
            self.assertEqual(case["entry"], "2026-01-05")
            self.assertEqual(case["strike"], 100)
            self.assertEqual(case["execution_quote"]["premium"], 6)
            self.assertEqual(case["days"], (date.fromisoformat(case["expiry"]) - date(2026, 1, 5)).days)
            self.assertAlmostEqual(case["path"][-1]["ppn"], case["result"]["final_value"])
            self.assertAlmostEqual(case["path"][0]["ppn"], 100000)

    def test_outcomes_do_not_change_selection_or_sizing(self):
        before = ppn_backtest.run_backtest(synthetic_history())
        history = synthetic_history()
        for day in ("2026-01-27", "2026-03-30", "2026-06-30"):
            history["days"][day]["indices"]["nifty50"] *= 2
        after = ppn_backtest.run_backtest(history)
        for first, second in zip(before["cases"], after["cases"]):
            self.assertEqual(first["instrument_id"], second["instrument_id"])
            self.assertEqual(first["result"]["units"], second["result"]["units"])

    def test_tri_is_distinct_from_price_index_and_dates_are_matched(self):
        report = ppn_backtest.run_backtest(synthetic_history())
        case = report["cases"][-1]
        self.assertNotEqual(case["metrics"]["nifty50_tri"]["return"], case["metrics"]["nifty50_price"]["return"])
        self.assertEqual(case["path"][0]["date"], case["entry"])
        self.assertEqual(case["path"][-1]["date"], case["expiry"])
        self.assertEqual(case["path"][0]["nifty50_tri"], 100000)
        self.assertAlmostEqual(case["path"][-1]["midcap150_tri"], 100000 * (190 * 1.008) / (202 * 1.002))

    def test_missing_marks_are_gaps_and_suppress_risk_not_terminal_outcome(self):
        history = synthetic_history()
        history["days"]["2026-01-27"]["options"] = []
        report = ppn_backtest.run_backtest(history)
        case = next(c for c in report["cases"] if c["tenor"] == "6M" and c["option"] == "put")
        self.assertIsNone(next(p["ppn"] for p in case["path"] if p["date"] == "2026-01-27"))
        self.assertEqual(case["metrics"]["ppn"]["missing_marks"], 1)
        self.assertIsNone(case["metrics"]["ppn"]["max_drawdown"])
        self.assertIsNotNone(case["metrics"]["ppn"]["return"])
        self.assertIsNotNone(case["metrics"]["nifty50_tri"]["max_drawdown"])

    def test_zero_volume_is_counted_without_becoming_a_fabricated_quote(self):
        history = synthetic_history()
        for quote in history["days"]["2026-01-27"]["options"]:
            quote["volume"] = 0
        case = ppn_backtest.run_backtest(history)["cases"][-1]
        self.assertEqual(case["no_trade_mark_days"], 1)
        self.assertEqual(case["metrics"]["ppn"]["missing_marks"], 0)

    def test_cost_accounting_whole_lots_and_unfundable_protection(self):
        report = ppn_backtest.run_backtest(synthetic_history(), capital=100, markup=0.1, fee=0.0001, sizing="whole_lots")
        for case in report["cases"]:
            result = case["result"]
            self.assertEqual(result["units"], 0)
            self.assertAlmostEqual(result["bond_cost"] + result["option_spend"] + result["idle_cash"] + result["upfront_fee"], 100)
            self.assertAlmostEqual(case["path"][0]["ppn"], 99.99)
            self.assertAlmostEqual(case["path"][0]["nifty50_tri"], 99.99)
        failed = ppn_backtest.run_backtest(synthetic_history(), bond_yield=0, fee=0.0001)
        self.assertFalse(failed["cases"])
        self.assertTrue(all("Costs exceed" in s["reason"] for s in failed["skipped"]))

    def test_no_fill_no_instrument_replacement_and_no_immature_outcome(self):
        history = synthetic_history()
        for quote in history["days"]["2026-01-05"]["options"]:
            if quote["type"] == "call":
                quote["instrument_id"] = "different"
        report = ppn_backtest.run_backtest(history)
        self.assertTrue(all(c["option"] == "put" for c in report["cases"]))
        self.assertEqual(len(report["skipped"]), 3)
        history = synthetic_history()
        history["days"].pop("2026-06-30")
        history["end"] = "2026-03-30"
        report = ppn_backtest.run_backtest(history)
        self.assertTrue(any("Not matured" in s["reason"] for s in report["skipped"]))

    def test_statistics_use_real_close_intervals_and_include_initial_floor_for_drawdown(self):
        metrics = ppn_backtest.performance([99, 108.9, 98.01], 100,
                                           ["2026-01-05", "2026-01-06", "2026-01-07"], 0)
        self.assertAlmostEqual(metrics["return"], -0.0199)
        self.assertAlmostEqual(metrics["entry_mark_return"], -0.01)
        self.assertAlmostEqual(metrics["max_drawdown"], -0.1)
        self.assertAlmostEqual(metrics["annualized_volatility"], statistics.stdev([0.1, -0.1]) * math.sqrt(252))
        self.assertIsNone(metrics["sharpe"])
        self.assertAlmostEqual(metrics["positive_day_fraction"], 0.5)

    def test_monthly_cohorts_are_reported_separately_and_input_checks_are_explicit(self):
        report = ppn_backtest.run_backtest(synthetic_history(), monthly=True)
        self.assertTrue(report["skipped"])
        self.assertIn("NOT a compounded", report["method"]["cohorts"])
        for changes in ({"capital": 0}, {"minimum_volume": 1.5}, {"markup": float("nan")}, {"sizing": "other"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                ppn_backtest.run_backtest(synthetic_history(), **changes)


class HistoryTests(unittest.TestCase):
    def test_tri_response_formats_names_dates_and_duplicates(self):
        rows = [{"Index Name": "Nifty 50", "Date": "02 Jan 2026", "TotalReturnsIndex": "123.4"}]
        for response in (rows, json.dumps(rows), {"d": json.dumps(rows)}):
            parsed = market_history.decode_tri(json.dumps(response).encode(), "NIFTY 50", date(2026, 1, 2), date(2026, 1, 5))
            self.assertEqual(parsed, {"2026-01-02": 123.4})
        for response in (rows + rows, [{**rows[0], "Index Name": "Other"}], [{**rows[0], "TotalReturnsIndex": "nan"}]):
            with self.assertRaises(ValueError):
                market_history.decode_tri(json.dumps(response).encode(), "NIFTY 50", date(2026, 1, 2), date(2026, 1, 5))

    def test_official_calendar_is_used_including_special_weekend_sessions(self):
        content = b"Index Name,Index Date,Closing Index Value\nNifty 50,01-02-2026,100\nNifty Midcap 150,01-02-2026,200\n"
        self.assertEqual(market_history.parse_indices(content, date(2026, 2, 1))["midcap150"], 200)
        with self.assertRaisesRegex(ValueError, "date mismatch"):
            market_history.parse_indices(content, date(2026, 2, 2))
        with self.assertRaisesRegex(ValueError, "one NIFTY MIDCAP"):
            market_history.parse_indices(content.split(b"Nifty Midcap")[0], date(2026, 2, 1))

    def test_cached_raw_checksum_failure_blocks_history(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.json"
            raw = Path(directory) / "raw"
            raw.mkdir()
            (raw / "source").write_bytes(b"modified")
            history = synthetic_history()
            history["schema_version"] = 1
            history["sources"] = [{"file": "source", "bytes": 8, "sha256": hashlib.sha256(b"original").hexdigest()}]
            path.write_text(json.dumps(history))
            with self.assertRaisesRegex(ValueError, "checksum mismatch"):
                market_history.load_history(path)


class ImpliedVolatilityTests(unittest.TestCase):
    def test_selected_snapshot_uses_only_that_session_and_rejects_unprepared_dates(self):
        history = synthetic_history()
        snapshot = iv_surface.history_snapshot(history, date(2026, 1, 5))
        history["days"]["2026-03-30"]["indices"]["nifty50"] *= 2
        self.assertEqual(snapshot["spot"], 101)
        self.assertEqual(snapshot["date"], "2026-01-05")
        with self.assertRaisesRegex(ValueError, "not a prepared trading session"):
            iv_surface.history_snapshot(history, date(2026, 1, 3))

    def test_shared_pricer_roundtrip_calls_puts_rates_and_high_volatility(self):
        rows = [
            [100, 100, 1, 0.05, 0.2, "call"], [100, 100, 1, -0.02, 0.35, "put"],
            [110, 120, 0.05, 0.04, 0.6, "call"], [90, 80, 2, 0.1, 1.5, "put"],
            [100, 100, 0.5, 0.03, 4.0, "call"],
        ]
        prices = iv_surface.run_batch(rows, price_mode=True)
        recovered = iv_surface.run_batch([[*row[:4], value["model_price"], row[5]] for row, value in zip(rows, prices)])
        for row, value in zip(rows, recovered):
            self.assertEqual(value["status"], "ok")
            self.assertAlmostEqual(value["iv"], row[4], delta=1e-8)
            self.assertLessEqual(abs(value["residual"]), 1e-7)

    def test_price_bounds_and_degenerate_quotes_do_not_return_fake_ivs(self):
        results = iv_surface.run_batch([
            [100, 100, 1, 0, 101, "call"], [120, 100, 1, 0, 1, "call"],
            [100, 100, 1, 0, 0, "put"], [100, 100, 1, 0, 100, "call"],
            [100, 100, 1, 0, 99.9, "call"],
        ])
        self.assertEqual([r["status"] for r in results],
                         ["outside_price_bounds", "outside_price_bounds", "no_time_value", "at_upper_bound", "above_500_percent_bracket"])
        self.assertTrue(all(r["iv"] is None for r in results))
        failure = subprocess.run([str(iv_surface.ENGINE)], input="100 100 0 0 5 call\n", capture_output=True, text=True)
        self.assertNotEqual(failure.returncode, 0)
        self.assertEqual(failure.stdout, "")
        self.assertIn("IV calculation failed", failure.stderr)

    def test_forward_price_matches_independent_black_formula_and_parity(self):
        call, put = iv_surface.run_batch([[100, 100, 1, 0.05, 0.2, kind] for kind in ("call", "put")], price_mode=True)
        cdf = lambda x: 0.5 * math.erfc(-x / math.sqrt(2))
        expected = math.exp(-0.05) * 100 * (cdf(0.1) - cdf(-0.1))
        self.assertAlmostEqual(call["model_price"], expected, places=11)
        self.assertAlmostEqual(call["model_price"] - put["model_price"], 0, places=11)
        vega = math.exp(-0.05) * 100 * math.exp(-0.5 * 0.1 ** 2) / math.sqrt(2 * math.pi)
        self.assertAlmostEqual(call["vega"], vega, places=11)

    def test_malformed_batch_never_emits_partial_success(self):
        failure = subprocess.run([str(iv_surface.ENGINE)], input="100 100 1 0 5 call\nbad row\n", capture_output=True, text=True)
        self.assertNotEqual(failure.returncode, 0)
        self.assertEqual(failure.stdout, "")

    def test_flat_control_recovers_flat_surface_without_shape_warnings(self):
        report = iv_surface.build_surface(iv_surface.flat_control())
        self.assertTrue(report["synthetic"])
        self.assertGreater(len(report["points"]), 20)
        self.assertFalse(report["quality"]["strike_violations"])
        self.assertFalse(report["quality"]["calendar_violations"])
        for point in report["points"]:
            self.assertAlmostEqual(point["iv"], 0.2, delta=1e-7)
        for row in report["surface"]["iv"]:
            for value in row:
                if value is not None:
                    self.assertAlmostEqual(value, 0.2, delta=1e-7)

    def test_no_extrapolation_no_wide_gap_bridge_and_total_variance_interpolation(self):
        self.assertIsNone(iv_surface.interpolate([(-0.02, 1), (0.02, 3)], -0.03))
        self.assertIsNone(iv_surface.interpolate([(-0.04, 1), (0.04, 3)], 0))
        self.assertEqual(iv_surface.interpolate([(-0.02, 1), (0.02, 3)], 0), 2)
        points = [{"days": days, "maturity": days / 365, "log_moneyness": k, "iv": vol}
                  for days, vol in [(30, 0.2), (60, 0.3)] for k in (-0.02, 0, 0.02)]
        grid, _ = iv_surface.surface_grid(points, 0.06)
        self.assertTrue(all(row[0] is None and row[-1] is None for row in grid["iv"]))
        day = grid["days"][1]
        expected_w = 0.2 ** 2 * 30 / 365 + 0.2 * (0.3 ** 2 * 60 / 365 - 0.2 ** 2 * 30 / 365)
        self.assertAlmostEqual(grid["iv"][1][30], math.sqrt(expected_w / (day / 365)))

    def test_parity_forward_requires_multiple_liquid_pairs_and_preserves_known_carry(self):
        snapshot = iv_surface.flat_control()
        snapshot["futures"] = []
        expiry = "2026-03-30"
        maturity = (date.fromisoformat(expiry) - date(2026, 1, 2)).days / 365
        forward = iv_surface.expiry_forward(snapshot, expiry, maturity, 0.05, 100)
        self.assertGreaterEqual(forward["parity_pairs"], 3)
        self.assertAlmostEqual(forward["forward"], 100 * math.exp(0.03 * maturity), places=9)
        snapshot["options"] = [q for q in snapshot["options"] if q["strike"] in (99, 101)]
        with self.assertRaisesRegex(ValueError, "three liquid"):
            iv_surface.expiry_forward(snapshot, expiry, maturity, 0.05, 100)

    def test_bad_quotes_rejected_and_missing_forwards_not_silently_substituted(self):
        snapshot = iv_surface.flat_control()
        quote = next(q for q in snapshot["options"] if q["type"] == "put" and q["strike"] == 99)
        quote["premium"] = 1e6
        report = iv_surface.build_surface(snapshot)
        self.assertIn("outside_price_bounds", report["quality"]["rejection_reasons"])
        with self.assertRaisesRegex(ValueError, "No liquid OTM"):
            iv_surface.build_surface(snapshot, minimum_volume=10001)
        snapshot["options"].append(copy.deepcopy(snapshot["options"][0]))
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            iv_surface.build_surface(snapshot)

    def test_strike_convexity_and_calendar_variance_diagnostics(self):
        points = [
            {"expiry": "2026-01-27", "strike": k, "maturity": 0.1, "call_equivalent": c, "quality_flags": []}
            for k, c in [(90, 20), (100, 15), (110, 1)]
        ]
        self.assertTrue(any(v["type"] == "butterfly_convexity" for v in iv_surface.strike_diagnostics(points, 0.05, 0.05)))
        points = [{"days": d, "maturity": d / 365, "log_moneyness": k, "iv": v}
                  for d, v in [(30, 0.5), (60, 0.1)] for k in (-0.02, 0, 0.02)]
        _, violations = iv_surface.surface_grid(points, 0.06)
        self.assertTrue(violations)


class ResearchGuiTests(unittest.TestCase):
    def app(self):
        from streamlit.testing.v1 import AppTest
        return AppTest.from_file(str(ROOT / "gui.py"), default_timeout=40).run()

    def test_backtest_controls_report_plotting_cache_and_failure_isolation(self):
        app = self.app()
        before = copy.deepcopy(app.session_state["results"])
        with patch("backtest_gui.cached_history", return_value=synthetic_history()):
            app.button(key="backtest_run").click().run()
        self.assertFalse(app.exception)
        self.assertFalse(app.error)
        self.assertEqual(len(app.session_state["backtest_report"]["cases"]), 6)
        self.assertEqual(app.session_state["results"], before)
        with patch("ppn_backtest.subprocess.run") as run:
            app.selectbox(key="backtest_tenor").select("6M").run()
        run.assert_not_called()
        self.assertFalse(app.exception)
        with patch("backtest_gui.cached_history", side_effect=ValueError("Invalid archive")):
            app.button(key="backtest_run").click().run()
        self.assertNotIn("backtest_report", app.session_state)
        self.assertTrue(any("Invalid archive" in e.value for e in app.error))
        self.assertEqual(app.session_state["results"], before)

    def test_iv_surface_control_smile_changes_and_failure_clear_stale_charts(self):
        app = self.app()
        before = copy.deepcopy(app.session_state["results"])
        app.selectbox(key="iv_source").select("Flat-volatility synthetic control")
        app.button(key="iv_surface_run").click().run()
        self.assertFalse(app.exception)
        self.assertFalse(app.error)
        self.assertTrue(app.session_state["iv_surface_report"]["synthetic"])
        with patch("iv_surface.subprocess.run") as run:
            app.selectbox(key="iv_smile_expiry").select("2026-06-30").run()
        run.assert_not_called()
        self.assertFalse(app.exception)
        self.assertEqual(app.session_state["results"], before)
        with patch("iv_gui.flat_control", side_effect=ValueError("Invalid IV batch")):
            app.button(key="iv_surface_run").click().run()
        self.assertNotIn("iv_surface_report", app.session_state)
        self.assertTrue(any("Invalid IV batch" in e.value for e in app.error))


@unittest.skipUnless(market_history.HISTORY_PATH.exists(), "Local official archives are not committed.")
class LocalHistoryTests(unittest.TestCase):
    def test_modified_processed_quote_cannot_pass_with_unchanged_raw_archives(self):
        history = json.loads(market_history.HISTORY_PATH.read_text(encoding="utf-8"))
        history["days"][history["start"]]["options"][0]["premium"] += 0.05
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", encoding="utf-8",
                                         dir=market_history.HISTORY_PATH.parent, delete=False) as file:
            path = Path(file.name)
            self.addCleanup(path.unlink)
            json.dump(history, file)
        with self.assertRaisesRegex(ValueError, "processed snapshot checksum mismatch"):
            market_history.load_history(path)

    def test_official_benchmark_dates_prices_and_source_integrity(self):
        history = market_history.load_history()
        self.assertGreater(len(history["days"]), 2)
        for day in (history["start"], history["end"]):
            parsed = date.fromisoformat(day)
            raw = market_history.HISTORY_PATH.parent / "raw" / f"ind_close_all_{parsed:%d%m%Y}.csv"
            self.assertEqual(history["days"][day]["indices"], market_history.parse_indices(raw.read_bytes(), parsed))
        for key, name in market_history.BENCHMARKS.items():
            start, end = date.fromisoformat(history["start"]), date.fromisoformat(history["end"])
            path = market_history.HISTORY_PATH.parent / "raw" / f"tri_{key}_{start:%Y%m%d}_{end:%Y%m%d}.json"
            tri = market_history.decode_tri(path.read_bytes(), name, start, end)
            self.assertEqual(list(tri), list(history["days"]))
            self.assertTrue(all(history["days"][d]["tri"][key] == value for d, value in tri.items()))

    def test_real_surface_reprices_and_has_only_otm_supported_points(self):
        report = iv_surface.build_surface(iv_surface.market_snapshot())
        self.assertFalse(report["synthetic"])
        self.assertGreater(len(report["points"]), 100)
        self.assertLess(report["quality"]["max_abs_repricing_error"], 1e-5)
        for point in report["points"]:
            self.assertEqual(point["type"], "put" if point["strike"] < point["forward"] else "call")
        self.assertTrue(report["quality"]["strike_violations"])


if __name__ == "__main__":
    unittest.main()
