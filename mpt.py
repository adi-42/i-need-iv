"""A two-asset, long-only historical allocation sweep, followed by cash sizing."""

from datetime import date
import math
import statistics

from ppn_backtest import SERIES, performance


PAIRS = {
    "call_put": (("call", "ppn", "Call PPN"), ("put", "ppn", "Put PPN")),
    "put_nifty": (("put", "ppn", "Put PPN"), ("put", "nifty50_tri", "NIFTY 50 TRI")),
    "put_midcap": (("put", "ppn", "Put PPN"), ("put", "midcap150_tri", SERIES["midcap150_tri"])),
}


def allocation_study(report, decision, tenor, pair="call_put", cash_fraction=0.25, objective="sharpe"):
    """Fit 101 daily-return mixtures; replay the selected initial allocation without rebalancing."""
    if report["assumptions"]["sizing"] != "fractional":
        raise ValueError("Use a fractional backtest for this pooled allocation lab. Whole lots require allocation-specific re-sizing.")
    if pair not in PAIRS or objective not in ("sharpe", "minimum_risk", "equal_weight"):
        raise ValueError("Unknown allocation pair or objective.")
    if not math.isfinite(cash_fraction) or not 0 <= cash_fraction <= 1:
        raise ValueError("Cash allocation must be between zero and one.")
    capital = report["assumptions"]["capital"]
    funding = report["assumptions"]["bond_yield"]
    if not math.isfinite(capital) or capital <= 0 or not math.isfinite(funding) or not 0 <= funding <= 0.5:
        raise ValueError("Invalid capital or funding yield.")
    cases = {}
    for case in report["cases"]:
        if case["decision"] == decision and case["tenor"] == tenor:
            if case["option"] in cases:
                raise ValueError("Duplicate direction in the selected cohort.")
            cases[case["option"]] = case
    definitions = PAIRS[pair]
    if any(kind not in cases for kind, _, _ in definitions):
        raise ValueError("The selected cohort does not contain both requested assets.")
    first, second = [cases[kind] for kind, _, _ in definitions]
    dates = [row["date"] for row in first["path"]]
    if (dates != sorted(set(dates)) or len(dates) < 21
            or dates != [row["date"] for row in second["path"]]
            or (first["entry"], first["expiry"]) != (second["entry"], second["expiry"])
            or dates[0] != first["entry"] or dates[-1] != first["expiry"]):
        raise ValueError("Need matching entry/expiry dates and at least 20 aligned daily returns. Short cohorts cannot support a Sharpe fit.")
    for day in dates:
        date.fromisoformat(day)
    cash = [row["fixed_income"] for row in first["path"]]
    values = [[row[key] for row in cases[kind]["path"]] for kind, key, _ in definitions]
    benchmarks = {key: [row[key] for row in first["path"]] for key in ("nifty50_tri", "midcap150_tri")}
    all_series = [*values, cash, *benchmarks.values()]
    if any(v is None or not math.isfinite(v) or v <= 0 for series in all_series for v in series):
        raise ValueError("Allocation needs complete positive NAVs. Missing marks are not filled or dropped.")
    if any(not math.isclose(a, row["fixed_income"], rel_tol=1e-12)
           for a, row in zip(cash, second["path"])):
        raise ValueError("The assets must use the same funding path.")
    rf = [cash[i] / cash[i - 1] - 1 for i in range(1, len(cash))]
    excess = [[series[i] / series[i - 1] - 1 - rf[i - 1]
               for i in range(1, len(series))] for series in values]
    means = [statistics.mean(series) for series in excess]
    variances = [statistics.variance(series) for series in excess]
    covariance = statistics.covariance(*excess)
    labels = [label for _, _, label in definitions]
    candidates = []
    for percent in range(101):
        weight = percent / 100
        mean = weight * means[0] + (1 - weight) * means[1]
        variance = (weight ** 2 * variances[0] + (1 - weight) ** 2 * variances[1]
                    + 2 * weight * (1 - weight) * covariance)
        volatility = math.sqrt(max(variance, 0) * 252)
        candidates.append({
            "first_weight": weight, "mean_excess_return": mean * 252,
            "excess_volatility": volatility,
            "sharpe": mean * 252 / volatility if volatility > 1e-12 else None,
        })
    measurable = [point for point in candidates if point["sharpe"] is not None]
    if not measurable:
        raise ValueError("There is no measurable excess-return volatility; a maximum Sharpe is undefined.")
    best = max(measurable, key=lambda p: (p["sharpe"], -abs(p["first_weight"] - 0.5)))
    minimum = min(candidates, key=lambda p: (p["excess_volatility"], abs(p["first_weight"] - 0.5)))
    chosen = {"sharpe": best, "minimum_risk": minimum, "equal_weight": candidates[50]}[objective]
    weights = [(1 - cash_fraction) * chosen["first_weight"],
               (1 - cash_fraction) * (1 - chosen["first_weight"]), cash_fraction]
    nav = [sum(weight * series[i] for weight, series in zip(weights, [*values, cash]))
           for i in range(len(dates))]
    frontier, highest_mean = [], -math.inf
    for point in sorted(candidates, key=lambda p: (p["excess_volatility"], -p["mean_excess_return"])):
        if point["mean_excess_return"] > highest_mean + 1e-12:
            frontier.append(point)
            highest_mean = point["mean_excess_return"]
    correlation = covariance / math.sqrt(variances[0] * variances[1]) if min(variances) > 0 else None
    floor = sum(weight * capital for weight, (_, key, _) in zip(weights[:2], definitions) if key == "ppn")
    floor += cash_fraction * cash[-1]
    comparisons = {
        label: performance(series, capital, dates, funding) for label, series in zip(labels, values)
    }
    comparisons.update({SERIES[key]: performance(series, capital, dates, funding) for key, series in benchmarks.items()})
    comparisons["Assumed fixed income"] = performance(cash, capital, dates, funding)
    return {
        "decision": decision, "entry": dates[0], "expiry": dates[-1], "tenor": tenor,
        "observations": len(excess[0]), "capital": capital, "pair": pair, "objective": objective,
        "labels": labels, "weights": dict(zip([*labels, "Assumed fixed income"], weights)),
        "cash_fraction": cash_fraction, "correlation": correlation,
        "candidates": candidates, "frontier": frontier, "best_sharpe": best, "minimum_risk": minimum,
        "selected_risky": chosen,
        "daily_proxy": {
            "mean_excess_return": (1 - cash_fraction) * chosen["mean_excess_return"],
            "excess_volatility": (1 - cash_fraction) * chosen["excess_volatility"],
            "sharpe": chosen["sharpe"] if cash_fraction < 1 else None,
        },
        "modeled_maturity_floor": floor,
        "metrics": performance(nav, capital, dates, funding), "comparisons": comparisons,
        "path": [{"date": day, "allocation": value, "fixed_income": fixed}
                 for day, value, fixed in zip(dates, nav, cash)],
        "method": {
            "fit": "In-sample daily excess simple returns, sample covariance, 252-session annualisation; 101 long-only weights in 1% steps.",
            "selection": "Best historical Sharpe on the grid, minimum excess volatility, or equal weight. Not a forecast or a continuous exact optimum.",
            "replay": "Allocate capital once and hold units to the common expiry. No daily rebalancing; entry costs and markup remain in NAV.",
            "cash": "Cash is the existing hypothetical matched-maturity funding path, net of the backtest fee. Cash weight is chosen, not Sharpe-optimized.",
            "floor": "Conservative maturity bound: allocated PPN principal plus funded cash repayment; equity is allowed to fall to zero. Conditional on the original funding assumptions, not an interim or default guarantee.",
            "limits": "Fractional pooled economics only. Daily aging-option returns are nonstationary; overlapping cohorts are never pooled or compounded. Fitted and replayed Sharpes can differ.",
        },
    }
