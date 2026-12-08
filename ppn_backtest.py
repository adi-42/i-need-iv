"""Entry-frozen PPN cohorts with next-session fills and daily observed close marks."""

import argparse
from datetime import date
import json
import math
from pathlib import Path
import statistics
import subprocess

from market_history import load_history
from ppn_data import DATA_DIR, integer, number, select_contracts


ROOT = Path(__file__).resolve().parent
ENGINE = ROOT / ".gui-build" / "ppn_gui.exe"
REPORT_PATH = DATA_DIR / "ppn_backtest_2026.json"
SERIES = {
    "ppn": "PPN", "nifty50_tri": "NIFTY 50 TRI", "midcap150_tri": "NIFTY Midcap 150 TRI",
    "nifty50_price": "NIFTY 50 price", "midcap150_price": "NIFTY Midcap 150 price",
    "fixed_income": "Assumed fixed income",
}


def performance(values, capital, dates, funding_yield):
    if not values or len(values) != len(dates):
        raise ValueError("Performance needs aligned observations.")
    if values[-1] is None:
        raise ValueError("Terminal wealth is required.")
    result = {
        "final_wealth": values[-1], "return": values[-1] / capital - 1,
        "observations": len(values), "missing_marks": sum(v is None for v in values),
        "max_drawdown": None, "annualized_volatility": None, "sharpe": None,
        "positive_day_fraction": None, "worst_day": None, "entry_mark_return": values[0] / capital - 1 if values[0] is not None else None,
    }
    if result["missing_marks"]:
        return result
    if any(not math.isfinite(v) or v <= 0 for v in values):
        raise ValueError("NAV observations must be finite and positive.")
    previous, peak = values[0], capital
    returns, excess, drawdowns = [], [], []
    for index, (day, value) in enumerate(zip(dates, values)):
        if index:
            daily_return = value / previous - 1
            gap = (date.fromisoformat(day) - date.fromisoformat(dates[index - 1])).days
            returns.append(daily_return)
            excess.append(daily_return - ((1 + funding_yield) ** (gap / 365) - 1))
        peak = max(peak, value)
        drawdowns.append(value / peak - 1)
        previous = value
    result["max_drawdown"] = min(drawdowns)
    if returns:
        result["worst_day"] = min(returns)
        result["positive_day_fraction"] = sum(r > 0 for r in returns) / len(returns)
    if len(returns) >= 2:
        result["annualized_volatility"] = statistics.stdev(returns) * math.sqrt(252)
    if len(returns) >= 20 and statistics.stdev(excess) > 1e-12:
        result["sharpe"] = statistics.mean(excess) / statistics.stdev(excess) * math.sqrt(252)
    return result


def find_quote(snapshot, selected, kind):
    return next((q for q in snapshot["options"] if q["expiry"] == selected["expiry"]
                 and q["strike"] == selected["strike"] and q["type"] == kind), None)


def price_cohort(capital, bond_yield, days, selected, quote, entry_index, expiry_index, kind, sizing, markup, fee):
    arguments = [
        capital, bond_yield, days, selected["strike"], quote["premium"], entry_index, expiry_index,
        quote["lot_size"], kind, sizing, markup, fee,
    ]
    process = subprocess.run(
        [str(ENGINE), *map(str, arguments)], capture_output=True, text=True, timeout=20, check=True,
    )
    result = json.loads(process.stdout)
    if not isinstance(result, dict) or not {"units", "final_value", "bond_cost", "upfront_fee"}.issubset(result):
        raise ValueError("Unexpected backtest engine schema. Rebuild with .\\run_gui.ps1 -BuildOnly.")
    return result


def run_backtest(history, capital=100000.0, bond_yield=0.05, minimum_volume=100,
                 sizing="fractional", markup=0.0, fee=0.0, monthly=False):
    capital = number(capital, "capital", 1)
    bond_yield = number(bond_yield, "bond yield")
    markup = number(markup, "premium markup")
    fee = number(fee, "upfront fee fraction")
    minimum_volume = integer(minimum_volume, "minimum decision volume", 1)
    if bond_yield > 0.5 or markup > 1 or fee > 0.1 or sizing not in ("fractional", "whole_lots"):
        raise ValueError("Unsupported yield, costs or sizing.")
    calendar = list(history["days"])
    if calendar != sorted(set(calendar)) or len(calendar) < 2:
        raise ValueError("Backtesting requires an ordered trading calendar with at least two sessions.")
    decisions = []
    for index, day in enumerate(calendar[:-1]):
        if index == 0 or (monthly and day[:7] != calendar[index - 1][:7]):
            decisions.append((day, calendar[index + 1]))
    cases, skipped = [], []
    for decision, entry in decisions:
        snapshot, fill = history["days"][decision], history["days"][entry]
        decision_study = {"entry_date": decision, "entry_spot": snapshot["indices"]["nifty50"],
                          "options": snapshot["options"]}
        for months in (1, 3, 6):
            context = {"decision": decision, "entry": entry, "tenor": f"{months}M"}
            try:
                selected = select_contracts(decision_study, minimum_volume, (months,), include_outcomes=False)[0]
            except ValueError as error:
                skipped.append({**context, "reason": str(error)})
                continue
            expiry = selected["expiry"]
            if expiry > calendar[-1]:
                skipped.append({**context, "expiry": expiry, "reason": "Not matured inside the loaded history."})
                continue
            if expiry not in history["days"] or expiry <= entry:
                raise ValueError(f"{expiry}: missing expiry session or no positive execution holding period.")
            dates = [d for d in calendar if entry <= d <= expiry]
            expiry_index = history["days"][expiry]["indices"]["nifty50"]
            for kind in ("call", "put"):
                quote = find_quote(fill, selected, kind)
                if quote is None or quote["premium"] <= 0 or quote["volume"] <= 0 or quote["trades"] <= 0:
                    skipped.append({**context, "option": kind, "reason": "Frozen contract has no positive traded execution close."})
                    continue
                if quote["lot_size"] != selected[kind]["lot_size"]:
                    skipped.append({**context, "option": kind, "reason": "Lot size changed between decision and execution."})
                    continue
                if quote["instrument_id"] != selected[kind]["instrument_id"]:
                    skipped.append({**context, "option": kind, "reason": "Instrument ID changed between decision and execution."})
                    continue
                days = (date.fromisoformat(expiry) - date.fromisoformat(entry)).days
                if capital - capital / (1 + bond_yield) ** (days / 365) - capital * fee < 0:
                    skipped.append({**context, "option": kind, "reason": "Costs exceed the interest budget; principal cannot be funded."})
                    continue
                result = price_cohort(
                    capital, bond_yield, days, selected, quote, fill["indices"]["nifty50"],
                    expiry_index, kind, sizing, markup, fee,
                )
                path, no_trade_days = [], 0
                for day in dates:
                    observation = history["days"][day]
                    remaining = (date.fromisoformat(expiry) - date.fromisoformat(day)).days
                    if day == expiry:
                        option_value = max(expiry_index - selected["strike"] if kind == "call"
                                           else selected["strike"] - expiry_index, 0)
                    elif result["units"] == 0:
                        option_value = 0.0
                    else:
                        mark = find_quote(observation, selected, kind)
                        option_value = None if mark is None else mark["premium"]
                        no_trade_days += mark is not None and mark["volume"] == 0
                    bond_value = capital / (1 + bond_yield) ** (remaining / 365)
                    nav = None if option_value is None else bond_value + result["idle_cash"] + result["units"] * option_value
                    elapsed = (date.fromisoformat(day) - date.fromisoformat(entry)).days
                    row = {"date": day, "ppn": nav,
                           "fixed_income": capital * (1 - fee) * (1 + bond_yield) ** (elapsed / 365)}
                    for key in ("nifty50", "midcap150"):
                        row[f"{key}_tri"] = capital * (1 - fee) * observation["tri"][key] / fill["tri"][key]
                        row[f"{key}_price"] = capital * (1 - fee) * observation["indices"][key] / fill["indices"][key]
                    path.append(row)
                if not math.isclose(path[-1]["ppn"], result["final_value"], rel_tol=1e-12, abs_tol=1e-7):
                    raise ValueError("Daily mark and C++ terminal cashflow disagree.")
                metrics = {key: performance([r[key] for r in path], capital, dates, bond_yield) for key in SERIES}
                cases.append({
                    **context, "expiry": expiry, "days": days, "option": kind,
                    "strike": selected["strike"], "instrument_id": quote["instrument_id"],
                    "decision_quote": selected[kind], "execution_quote": quote, "result": result,
                    "no_trade_mark_days": no_trade_days, "path": path, "metrics": metrics,
                    "excess_vs_nifty50_tri": metrics["ppn"]["return"] - metrics["nifty50_tri"]["return"],
                    "excess_vs_midcap150_tri": metrics["ppn"]["return"] - metrics["midcap150_tri"]["return"],
                    "execution_volume_fraction": result["lots"] / quote["volume"],
                })
    summaries = []
    for tenor in ("1M", "3M", "6M"):
        for kind in ("call", "put"):
            group = [c for c in cases if c["tenor"] == tenor and c["option"] == kind]
            if not group:
                continue
            returns = [c["metrics"]["ppn"]["return"] for c in group]
            summaries.append({
                "tenor": tenor, "option": kind, "completed": len(group),
                "mean_return": statistics.mean(returns), "median_return": statistics.median(returns),
                "worst_return": min(returns), "best_return": max(returns),
                "mean_nifty50_tri_return": statistics.mean(c["metrics"]["nifty50_tri"]["return"] for c in group),
                "mean_midcap150_tri_return": statistics.mean(c["metrics"]["midcap150_tri"]["return"] for c in group),
                "mean_fixed_income_return": statistics.mean(c["metrics"]["fixed_income"]["return"] for c in group),
                "mean_excess_nifty50_tri": statistics.mean(c["excess_vs_nifty50_tri"] for c in group),
                "mean_excess_midcap150_tri": statistics.mean(c["excess_vs_midcap150_tri"] for c in group),
                "win_rate_nifty50_tri": sum(c["excess_vs_nifty50_tri"] > 0 for c in group) / len(group),
                "win_rate_midcap150_tri": sum(c["excess_vs_midcap150_tri"] > 0 for c in group) / len(group),
                "zero_option_cohorts": sum(c["result"]["units"] == 0 for c in group),
            })
    return {
        "schema_version": 1, "start": history["start"], "end": history["end"],
        "assumptions": {"capital": capital, "bond_yield": bond_yield, "minimum_volume": minimum_volume,
                        "sizing": sizing, "markup": markup, "upfront_fee_fraction": fee, "monthly": monthly},
        "method": {
            "decision": "First observed session of each month; January only unless monthly cohorts selected.",
            "execution": "Freeze expiry/strike/direction at decision close; buy the same contract at the next session close plus markup.",
            "funding": "Hypothetical default-free zero-coupon bond; constant annual effective yield and ACT/365. Not observed bond P&L.",
            "benchmarks": "Same execution/expiry dates and capital; official gross TRI includes reinvested dividends. Price indices also reported.",
            "costs": "Upfront fee fraction charged to all alternatives; option premium markup additionally charged to PPN. No exit costs, taxes or settlement lag.",
            "marks": "Observed daily ClsPric, intrinsic settlement at expiry, hypothetical bond accrual, zero-interest idle cash. No forward filling.",
            "statistics": "Observed close-to-close returns, sample stdev, 252-session annualisation; Sharpe vs assumed funding only with >=20 returns. Entry cost affects terminal return/drawdown but is not a zero-duration daily return sample.",
            "cohorts": "Independent equal-capital alternatives. Overlapping cohorts are NOT a compounded or fully funded rollover portfolio.",
            "limits": "EOD closes are not executable quotes; zero-volume closes may be stale. Small, overlapping samples cannot establish predictive alpha.",
        },
        "cases": cases, "summary": summaries, "skipped": skipped,
        "sources": history["sources"], "attribution": history["attribution"],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--monthly", action="store_true")
    args = parser.parse_args()
    try:
        report = run_backtest(load_history(), monthly=args.monthly)
        REPORT_PATH.write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf-8")
        for row in report["summary"]:
            print(f"{row['tenor']} {row['option']}: N={row['completed']}, mean={row['mean_return']:.2%}, "
                  f"excess NIFTY50 TRI={row['mean_excess_nifty50_tri']:.2%}, "
                  f"excess Midcap150 TRI={row['mean_excess_midcap150_tri']:.2%}")
        print(f"Skipped {len(report['skipped'])} entries; saved {REPORT_PATH}")
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        raise SystemExit(f"PPN backtest failed: {error}") from error
