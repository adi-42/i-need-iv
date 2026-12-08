"""Observed option IVs, bounded interpolation and explicit market-data diagnostics."""

from bisect import bisect_left
from collections import Counter
from datetime import date
import json
import math
from pathlib import Path
import statistics
import subprocess

from market_history import parse_futures
from ppn_data import DATA_DIR, STUDY_PATH, integer, load_study, number


ROOT = Path(__file__).resolve().parent
ENGINE = ROOT / ".gui-build" / "iv_gui.exe"
REPORT_PATH = DATA_DIR / "iv_surface_2026.json"


def run_batch(rows, price_mode=False):
    if not rows or len(rows) > 10000:
        raise ValueError("IV batches require 1 to 10000 observations.")
    content = "\n".join(" ".join(map(str, row)) for row in rows) + "\n"
    process = subprocess.run(
        [str(ENGINE), *(["--price"] if price_mode else [])],
        input=content, capture_output=True, text=True, timeout=30, check=True,
    )
    results = json.loads(process.stdout)
    if not isinstance(results, list) or len(results) != len(rows):
        raise ValueError("Unexpected IV engine schema. Rebuild with .\\run_gui.ps1 -BuildOnly.")
    for result in results:
        if not isinstance(result, dict) or not {"status", "iv", "model_price", "vega", "residual", "iterations"}.issubset(result):
            raise ValueError("Invalid IV result row.")
        if result["status"] == "ok" and (
            result["iv"] is None or not all(math.isfinite(result[key]) for key in ("iv", "model_price", "vega", "residual"))
            or result["iv"] <= 0 or result["iv"] > 5 or result["vega"] < 0
        ):
            raise ValueError("IV engine returned an invalid successful result.")
    return results


def market_snapshot(path=STUDY_PATH):
    study = load_study(path)
    source = next(s for s in study["sources"] if s["file"].endswith(".zip"))
    content = (Path(path).parent / "raw" / source["file"]).read_bytes()
    return {
        "date": study["entry_date"], "spot": study["entry_spot"], "options": study["options"],
        "futures": parse_futures(content, date.fromisoformat(study["entry_date"]), study["entry_spot"]),
        "sources": study["sources"], "attribution": study["attribution"], "synthetic": False,
    }


def history_snapshot(history, observation_date):
    day = observation_date.isoformat()
    if day not in history["days"]:
        raise ValueError(f"{day} is not a prepared trading session. Select a loaded session or prepare a history covering that date.")
    snapshot = history["days"][day]
    filenames = {f"ind_close_all_{observation_date:%d%m%Y}.csv",
                 f"BhavCopy_NSE_FO_0_0_0_{observation_date:%Y%m%d}_F_0000.csv.zip"}
    return {
        "date": day, "spot": snapshot["indices"]["nifty50"], "options": snapshot["options"],
        "futures": snapshot["futures"], "sources": [s for s in history["sources"] if s["file"] in filenames],
        "attribution": history["attribution"], "synthetic": False,
    }


def liquid(quote, minimum_volume):
    return (quote["premium"] > 0 and quote["volume"] >= minimum_volume
            and quote["trades"] > 0 and quote["open_interest_units"] > 0)


def expiry_forward(snapshot, expiry, maturity, rate, minimum_volume):
    pairs = {}
    for quote in snapshot["options"]:
        if (quote["expiry"] == expiry and liquid(quote, minimum_volume)
                and abs(quote["strike"] / snapshot["spot"] - 1) <= 0.05):
            pairs.setdefault(quote["strike"], {})[quote["type"]] = quote
    paired = sorted(
        [(strike, pair) for strike, pair in pairs.items() if set(pair) == {"call", "put"}],
        key=lambda item: (abs(item[0] - snapshot["spot"]), item[0]),
    )[:5]
    estimates = [strike + math.exp(rate * maturity) * (pair["call"]["premium"] - pair["put"]["premium"])
                 for strike, pair in paired]
    futures = [f for f in snapshot["futures"] if f["expiry"] == expiry and f["price"] > 0
               and f["volume"] >= minimum_volume and f["trades"] > 0 and f["open_interest_units"] > 0]
    if len(futures) > 1:
        raise ValueError("Duplicate matching futures.")
    if futures:
        forward, source = futures[0]["price"], "Observed matching-expiry futures close (forward proxy)"
    elif len(estimates) >= 3:
        forward, source = statistics.median(estimates), "Median put-call parity from 3-5 near-spot liquid pairs"
    else:
        raise ValueError("No matching liquid future or at least three liquid parity pairs.")
    if not math.isfinite(forward) or not 0.8 < forward / snapshot["spot"] < 1.2:
        raise ValueError("Inconsistent inferred forward.")
    return {
        "forward": forward, "forward_source": source, "parity_pairs": len(estimates),
        "parity_forward_range_bps": (max(estimates) - min(estimates)) / forward * 10000 if estimates else None,
        "implied_continuous_dividend_yield": rate - math.log(forward / snapshot["spot"]) / maturity,
        "future_parity_gap_bps": (forward / statistics.median(estimates) - 1) * 10000 if estimates else None,
    }


def interpolate(points, x, maximum_gap=0.05):
    """Linear interpolation only inside supported neighbouring log-strikes."""
    if not points:
        return None
    xs = [p[0] for p in points]
    position = bisect_left(xs, x)
    for index in (position, position - 1):
        if 0 <= index < len(points) and abs(points[index][0] - x) <= 1e-12:
            return points[index][1]
    if position == 0 or position == len(points):
        return None
    left, right = points[position - 1], points[position]
    if right[0] - left[0] > maximum_gap:
        return None
    weight = (x - left[0]) / (right[0] - left[0])
    return left[1] + weight * (right[1] - left[1])


def surface_grid(points, band):
    xs = [-band + 2 * band * i / 60 for i in range(61)]
    maturities = sorted({p["days"] for p in points})
    rows = []
    for days in maturities:
        smile = sorted((p["log_moneyness"], p["iv"] ** 2 * p["maturity"]) for p in points if p["days"] == days)
        if len(smile) >= 3:
            rows.append((days, [interpolate(smile, x) for x in xs]))
    calendar_violations = []
    for (left_day, left), (right_day, right) in zip(rows, rows[1:]):
        count = sum(a is not None and b is not None and b < a - 1e-8 for a, b in zip(left, right))
        if count:
            calendar_violations.append({"earlier_days": left_day, "later_days": right_day, "grid_cells": count})
    dense = []
    for index, (days, values) in enumerate(rows):
        if index:
            previous_day, previous = rows[index - 1]
            for step in range(1, 5):
                weight = step / 5
                day = previous_day + weight * (days - previous_day)
                interpolated = [
                    None if a is None or b is None else a + weight * (b - a)
                    for a, b in zip(previous, values)
                ]
                dense.append((day, interpolated))
        dense.append((days, values))
    return {
        "log_moneyness": xs, "days": [row[0] for row in dense],
        "iv": [[None if w is None else math.sqrt(max(w, 0) / (days / 365)) for w in values]
               for days, values in dense],
    }, calendar_violations


def strike_diagnostics(points, rate, tick):
    violations = []
    for expiry in sorted({p["expiry"] for p in points}):
        smile = sorted((p for p in points if p["expiry"] == expiry), key=lambda p: p["strike"])
        slopes = []
        for left, right in zip(smile, smile[1:]):
            slope = (right["call_equivalent"] - left["call_equivalent"]) / (right["strike"] - left["strike"])
            tolerance = 2 * tick / (right["strike"] - left["strike"])
            discount = math.exp(-rate * left["maturity"])
            if slope > tolerance or slope < -discount - tolerance:
                violations.append({"expiry": expiry, "type": "vertical_spread",
                                   "strikes": [left["strike"], right["strike"]]})
                left["quality_flags"].append("vertical_spread")
                right["quality_flags"].append("vertical_spread")
            slopes.append((slope, tolerance))
        for index in range(1, len(slopes)):
            if slopes[index][0] < slopes[index - 1][0] - slopes[index][1] - slopes[index - 1][1]:
                trio = smile[index - 1:index + 2]
                violations.append({"expiry": expiry, "type": "butterfly_convexity",
                                   "strikes": [p["strike"] for p in trio]})
                for point in trio:
                    point["quality_flags"].append("butterfly_convexity")
    return violations


def build_surface(snapshot, rate=0.05, minimum_volume=100, band=0.10, minimum_days=7, tick=0.05):
    rate = float(rate)
    minimum_volume = integer(minimum_volume, "minimum IV volume", 1)
    minimum_days = integer(minimum_days, "minimum expiry days", 1)
    band = number(band, "log-moneyness band", 0.01)
    tick = number(tick, "price tick", 1e-8)
    if not math.isfinite(rate) or abs(rate) > 0.5 or band > 0.3:
        raise ValueError("Unsupported IV rate or moneyness range.")
    number(snapshot["spot"], "snapshot spot", 0.01)
    entry = date.fromisoformat(snapshot["date"])
    seen = set()
    for quote in snapshot["options"]:
        key = (quote["expiry"], quote["strike"], quote["type"])
        if key in seen:
            raise ValueError("Duplicate surface option.")
        seen.add(key)
        if quote["type"] not in ("call", "put"):
            raise ValueError("Invalid option type.")
        for field in ("strike", "premium"):
            number(quote[field], field, 0.01 if field == "strike" else 0)
        for field in ("volume", "trades", "open_interest_units"):
            integer(quote[field], field)
    candidates, rejected, expiries, unavailable = [], [], [], []
    for expiry in sorted({q["expiry"] for q in snapshot["options"]}):
        days = (date.fromisoformat(expiry) - entry).days
        quotes = [q for q in snapshot["options"] if q["expiry"] == expiry]
        if not minimum_days <= days <= 185:
            rejected.extend({**q, "reason": "outside_expiry_window"} for q in quotes)
            unavailable.append({"expiry": expiry, "reason": "Outside selected expiry window."})
            continue
        maturity = days / 365
        try:
            forward_info = expiry_forward(snapshot, expiry, maturity, rate, minimum_volume)
        except ValueError as error:
            rejected.extend({**q, "reason": f"forward_unavailable: {error}"} for q in quotes)
            unavailable.append({"expiry": expiry, "reason": str(error)})
            continue
        forward = forward_info["forward"]
        expiry_info = {"expiry": expiry, "days": days, "maturity": maturity, **forward_info}
        expiries.append(expiry_info)
        by_contract = {(q["strike"], q["type"]): q for q in quotes}
        for quote in quotes:
            log_moneyness = math.log(quote["strike"] / forward)
            reason = None
            if not liquid(quote, minimum_volume):
                reason = "nonpositive_or_illiquid_close"
            elif abs(log_moneyness) > band:
                reason = "outside_log_moneyness_band"
            elif quote["type"] != ("put" if quote["strike"] < forward else "call"):
                reason = "in_the_money_side_not_used"
            if reason:
                rejected.append({**quote, "reason": reason})
                continue
            pair = by_contract.get((quote["strike"], "call" if quote["type"] == "put" else "put"))
            parity_residual = None
            if pair and liquid(pair, minimum_volume):
                call, put = (quote, pair) if quote["type"] == "call" else (pair, quote)
                parity_residual = call["premium"] - put["premium"] - math.exp(-rate * maturity) * (forward - quote["strike"])
            candidates.append({
                **quote, "days": days, "maturity": maturity, "forward": forward,
                "forward_source": forward_info["forward_source"], "log_moneyness": log_moneyness,
                "parity_residual": parity_residual, "quality_flags": [],
            })
    if not candidates:
        raise ValueError("No liquid OTM quotes with an identifiable forward. Relax filters explicitly or use the labelled synthetic control.")
    results = run_batch([[p["forward"], p["strike"], p["maturity"], rate, p["premium"], p["type"]] for p in candidates])
    points = []
    for candidate, result in zip(candidates, results):
        if result["status"] != "ok":
            rejected.append({**candidate, "reason": result["status"]})
            continue
        tick_iv = tick / result["vega"] if result["vega"] > 0 else math.inf
        if tick_iv > 0.01:
            rejected.append({**candidate, "reason": "low_vega_one_tick_exceeds_one_vol_point"})
            continue
        call_equivalent = candidate["premium"] if candidate["type"] == "call" else (
            candidate["premium"] + math.exp(-rate * candidate["maturity"]) * (candidate["forward"] - candidate["strike"])
        )
        points.append({**candidate, **result, "iv_change_per_price_tick": tick_iv, "call_equivalent": call_equivalent})
    if not points:
        raise ValueError("All IV candidates failed bounds, convergence or conditioning checks.")
    grid, calendar_violations = surface_grid(points, band)
    strike_violations = strike_diagnostics(points, rate, tick)
    for info in expiries:
        smile = sorted((p["log_moneyness"], p["iv"] ** 2 * p["maturity"]) for p in points if p["expiry"] == info["expiry"])
        atm_variance = interpolate(smile, 0)
        info["accepted_quotes"] = len(smile)
        info["atm_iv"] = None if atm_variance is None else math.sqrt(atm_variance / info["maturity"])
    return {
        "schema_version": 1, "date": snapshot["date"], "spot": snapshot["spot"], "synthetic": snapshot["synthetic"],
        "assumptions": {"continuous_rate": rate, "minimum_volume": minimum_volume, "log_moneyness_band": band,
                        "minimum_days": minimum_days, "price_tick": tick, "max_strike_interpolation_gap": 0.05},
        "method": {
            "model": "Black-76 forward representation via the existing C++ BSM pricer: equivalent spot = F*exp(-r*T).",
            "forward": "Matching liquid futures close, otherwise median parity forward from 3-5 liquid near-spot call/put pairs.",
            "solver": "Bracketed Newton with bisection fallback, price-bound checks and explicit failure statuses; maximum IV 500%.",
            "quotes": "One OTM side per strike; reported EOD ClsPric, not live bid/ask. Call/put/future closes may be asynchronous.",
            "interpolation": "Piecewise-linear total variance in log(K/F), then total variance in maturity; no wing/tenor extrapolation; strike gaps >0.05 remain empty.",
            "diagnostics": "Raw accepted observations retain vertical-spread/convexity flags. Calendar checks are at fixed forward log-moneyness. This is NOT an arbitrage-free calibrated model.",
            "uncertainty": "Tick/vega is local price-resolution sensitivity, NOT a confidence interval or observed bid/ask spread.",
            "limitations": "Assumed discount rate and futures-as-forward proxy; parity-derived carry can be noisy. IV is model-implied, not a future-volatility forecast.",
        },
        "points": points, "rejected": rejected, "expiries": expiries, "unavailable_expiries": unavailable, "surface": grid,
        "quality": {"accepted": len(points), "rejected": len(rejected),
                    "rejection_reasons": dict(Counter(p["reason"] for p in rejected)),
                    "max_abs_repricing_error": max(abs(p["residual"]) for p in points),
                    "strike_violations": strike_violations, "calendar_violations": calendar_violations,
                    "sparse_expiries": [e["expiry"] for e in expiries if e["accepted_quotes"] < 3]},
        "sources": snapshot["sources"], "attribution": snapshot["attribution"],
    }


def flat_control(volatility=0.20, rate=0.05):
    entry, spot = date(2026, 1, 2), 100.0
    expiries = ["2026-01-27", "2026-02-24", "2026-03-30", "2026-06-30"]
    options, futures, requests = [], [], []
    for expiry in expiries:
        maturity = (date.fromisoformat(expiry) - entry).days / 365
        forward = spot * math.exp((rate - 0.02) * maturity)
        futures.append({"expiry": expiry, "price": forward, "volume": 10000, "trades": 10000, "open_interest_units": 10000})
        for strike in range(85, 117, 2):
            for kind in ("call", "put"):
                requests.append([forward, strike, maturity, rate, volatility, kind])
                options.append({"expiry": expiry, "strike": strike, "type": kind, "volume": 10000,
                                "trades": 10000, "open_interest_units": 10000, "instrument_id": f"synthetic-{expiry}-{strike}-{kind}"})
    for quote, result in zip(options, run_batch(requests, price_mode=True)):
        quote["premium"] = result["model_price"]
    return {
        "date": entry.isoformat(), "spot": spot, "options": options, "futures": futures,
        "sources": [], "attribution": "Explicit synthetic flat-volatility control; not market observations.", "synthetic": True,
    }


if __name__ == "__main__":
    try:
        report = build_surface(market_snapshot())
        REPORT_PATH.write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf-8")
        for expiry in report["expiries"]:
            value = "unsupported" if expiry["atm_iv"] is None else f"{expiry['atm_iv']:.2%}"
            print(f"{expiry['expiry']}: {expiry['accepted_quotes']} OTM observations, ATM IV {value}")
        print(f"Accepted {len(report['points'])}; max repricing error {report['quality']['max_abs_repricing_error']:.3g}")
        print(f"Saved {REPORT_PATH}")
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        raise SystemExit(f"IV surface failed: {error}") from error
