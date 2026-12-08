import json
from pathlib import Path
import subprocess

import plotly.graph_objects as go
import streamlit as st

from market_history import HISTORY_PATH, load_history
from mpt_gui import render_allocation
from ppn_backtest import ENGINE, SERIES, run_backtest


def source_signature(path):
    path = Path(path)
    if not path.exists():
        return ()
    files = [path, *sorted((path.parent / "raw").glob("*"))]
    return tuple((str(p), p.stat().st_size, p.stat().st_mtime_ns) for p in files if p.is_file())


@st.cache_data(show_spinner=False, max_entries=2)
def cached_history(path, signature):
    return load_history(path)


def percentage(value):
    return None if value is None else round(100 * value, 3)


def render_backtest_report(report):
    assumptions = report["assumptions"]
    st.caption(
        f"History {report['start']} to {report['end']} | INR {assumptions['capital']:,.0f} per independent cohort | "
        f"ASSUMED funding {assumptions['bond_yield']:.2%} effective | {assumptions['sizing']} | "
        f"Premium markup {assumptions['markup']:.1%} | Upfront cost {10000 * assumptions['upfront_fee_fraction']:.1f} bps"
    )
    if not report["cases"]:
        st.warning("No cohorts meet the selected funding, data and liquidity rules. See unavailable entries below.")
    else:
        st.subheader("Completed-cohort comparison")
        st.dataframe([{
            "Horizon": row["tenor"], "PPN": row["option"], "Completed": row["completed"],
            "Mean return (%)": percentage(row["mean_return"]), "Median (%)": percentage(row["median_return"]),
            "Worst (%)": percentage(row["worst_return"]), "Best (%)": percentage(row["best_return"]),
            "Mean NIFTY 50 TRI (%)": percentage(row["mean_nifty50_tri_return"]),
            "Mean Midcap 150 TRI (%)": percentage(row["mean_midcap150_tri_return"]),
            "Mean fixed income (%)": percentage(row["mean_fixed_income_return"]),
            "Mean excess vs NIFTY 50 TRI (pp)": percentage(row["mean_excess_nifty50_tri"]),
            "Mean excess vs Midcap 150 TRI (pp)": percentage(row["mean_excess_midcap150_tri"]),
            "Win rate vs NIFTY 50 (%)": percentage(row["win_rate_nifty50_tri"]),
            "Win rate vs Midcap 150 (%)": percentage(row["win_rate_midcap150_tri"]),
            "Zero-option cases": row["zero_option_cohorts"],
        } for row in report["summary"]], hide_index=True, width="stretch")
        st.warning(
            "Small, overlapping cohorts are descriptive—not independent evidence of alpha. "
            "Their mean is not a compounded portfolio return. Call and put are separate alternatives; no winning direction is selected after the event."
        )
        if any(c["result"]["units"] == 0 for c in report["cases"]):
            st.info("Some cases buy ZERO options: bond plus idle cash only. Fractional mode is a pooled-note illustration, not direct listed-lot execution.")
        if any(c["execution_volume_fraction"] > 0.01 for c in report["cases"]):
            st.warning("Some purchases exceed 1% of observed session volume. Closing-price execution at this size is particularly questionable.")
        entries = sorted({c["entry"] for c in report["cases"]})
        entry = st.selectbox("Inspect execution cohort", entries, key="backtest_cohort")
        selected = [c for c in report["cases"] if c["entry"] == entry]
        figure = go.Figure()
        for kind in ("call", "put"):
            cases = [c for c in selected if c["option"] == kind]
            figure.add_bar(x=[c["tenor"] for c in cases],
                           y=[100 * c["metrics"]["ppn"]["return"] for c in cases], name=f"PPN {kind}")
        representatives = {c["tenor"]: c for c in selected}
        for key in ("nifty50_tri", "midcap150_tri", "fixed_income"):
            figure.add_bar(x=list(representatives),
                           y=[100 * c["metrics"][key]["return"] for c in representatives.values()], name=SERIES[key])
        figure.add_hline(y=0, line_dash="dot")
        figure.update_layout(title=f"Same-capital, same-date holding-period returns: {entry}",
                             yaxis_title="Return (%)", barmode="group", height=410)
        st.plotly_chart(figure, width="stretch", key="backtest_returns")
        tenor = st.selectbox("Inspect backtest horizon", list(representatives), key="backtest_tenor")
        cases = [c for c in selected if c["tenor"] == tenor]
        base = cases[0]
        nav, drawdown = go.Figure(), go.Figure()
        risk_rows = []
        series = [(f"PPN {c['option']}", c, "ppn") for c in cases]
        series += [(SERIES[key], base, key) for key in ("nifty50_tri", "midcap150_tri", "fixed_income")]
        for label, case, key in series:
            dates = [p["date"] for p in case["path"]]
            values = [p[key] for p in case["path"]]
            nav.add_scatter(x=dates, y=values, mode="lines", name=label, connectgaps=False)
            peak = assumptions["capital"]
            falls = []
            for value in values:
                if value is None:
                    falls.append(None)
                else:
                    peak = max(peak, value)
                    falls.append(100 * (value / peak - 1))
            drawdown.add_scatter(x=dates, y=falls, mode="lines", name=label, connectgaps=False)
            metric = case["metrics"][key]
            risk_rows.append({
                "Investment": label, "Final wealth (INR)": round(metric["final_wealth"], 2),
                "Return (%)": percentage(metric["return"]), "Max drawdown (%)": percentage(metric["max_drawdown"]),
                "Annualised vol (%)": percentage(metric["annualized_volatility"]),
                "Sharpe (assumed funding)": None if metric["sharpe"] is None else round(metric["sharpe"], 3),
                "Worst day (%)": percentage(metric["worst_day"]),
                "Missing marks": metric["missing_marks"],
                "Zero-volume marks": case["no_trade_mark_days"] if key == "ppn" else 0,
            })
        nav.add_hline(y=assumptions["capital"], line_dash="dot", annotation_text="Initial principal")
        nav.update_layout(title="Daily reported-close NAV + hypothetical bond marks", yaxis_title="Wealth (INR)", height=400)
        drawdown.update_layout(title="Drawdown from running peak, including initial capital", yaxis_title="Drawdown (%)", height=340)
        st.plotly_chart(nav, width="stretch", key="backtest_nav")
        st.plotly_chart(drawdown, width="stretch", key="backtest_drawdown")
        st.dataframe(risk_rows, hide_index=True, width="stretch")
        st.caption(
            f"Decision {base['decision']} -> execution {base['entry']} -> expiry {base['expiry']} "
            f"({base['days']} actual days). TRI includes reinvested dividends. "
            "Volatility uses 252-session annualisation; short-sample Sharpe is unstable and omitted below 20 daily returns. "
            "Entry-cost drag is in wealth/drawdown, not inserted as an extra daily return. "
            "Missing marks suppress path statistics; zero-volume closes can understate risk."
        )
        with st.expander("Execution, allocation and all cohort outcomes"):
            st.dataframe([{
                "Decision": c["decision"], "Execution": c["entry"], "Expiry": c["expiry"],
                "Tenor": c["tenor"], "Option": c["option"], "Strike": c["strike"],
                "Decision close": c["decision_quote"]["premium"], "Execution close": c["execution_quote"]["premium"],
                "Lot size": c["execution_quote"]["lot_size"], "Lots": c["result"]["lots"],
                "Bond cost": c["result"]["bond_cost"], "Option budget": c["result"]["option_budget"],
                "Upfront fee": c["result"]["upfront_fee"], "Idle cash": c["result"]["idle_cash"],
                "PPN return (%)": percentage(c["metrics"]["ppn"]["return"]),
                "NIFTY 50 TRI (%)": percentage(c["metrics"]["nifty50_tri"]["return"]),
                "Midcap 150 TRI (%)": percentage(c["metrics"]["midcap150_tri"]["return"]),
            } for c in report["cases"]], hide_index=True, width="stretch")
    with st.expander(f"Unavailable entries ({len(report['skipped'])}) and methodology"):
        if report["skipped"]:
            st.dataframe(report["skipped"], hide_index=True, width="stretch")
        for title, description in report["method"].items():
            st.write(f"**{title.title()}:** {description}")
        st.caption(report["attribution"])
        st.caption(f"{len(report['sources'])} attributed source responses; URLs, requests and archive hashes are included in the export.")
    st.download_button("Download full backtest (JSON)", json.dumps(report, indent=2, allow_nan=False),
                       file_name="ppn_backtest_2026.json", mime="application/json", key="backtest_download")


def render_backtest():
    st.subheader("PPN backtest: protected exposure vs passive index baskets")
    st.caption("Monthly decision cohorts from January 2026 | Next-session closes | Dividend-inclusive benchmarks | Separate from the original same-close illustration")
    with st.expander("How to read this experiment"):
        st.write(
            "Most capital funds a hypothetical zero-coupon repayment equal to initial principal. "
            "The interest budget buys a call OR put. A call participates in a rise; a put benefits from a fall. "
            "The passive alternatives invest the same capital in the NIFTY 50 or Midcap 150 total-return index."
        )
        st.caption(
            "Official index histories reflect historical weights and reconstitutions, avoiding reconstruction with today's constituents. "
            "These are index baskets, not actual ETF returns; ETF expenses and tracking differences are excluded."
        )
        st.write(
            "The contract is frozen from the decision-day snapshot before the next-session closing purchase. "
            "This avoids choosing the contract from its fill-day outcome, but EOD closes plus an assumed markup are still not actual ask-side execution."
        )
        st.write(
            "Principal protection is nominal and maturity-only, conditional on the funding assumption. "
            "Daily bond values assume an unchanged yield; fees must fit inside the interest budget. "
            "Taxes, exit costs, real bond spread/credit risk and settlement delays are not modelled."
        )
    with st.form("backtest_inputs"):
        left, right = st.columns(2)
        with left:
            monthly = st.selectbox("Entry schedule", ["January cohort", "Monthly independent cohorts"], key="backtest_schedule")
            capital = st.number_input("Backtest capital (INR)", 100.0, 1e10, 100000.0, step=10000.0, key="backtest_capital")
            bond_yield = st.number_input("Assumed effective funding yield (%)", 0.0, 20.0, 5.0, step=0.25, key="backtest_yield")
            sizing = st.selectbox("Backtest sizing", ["fractional", "whole_lots"], key="backtest_sizing")
        with right:
            volume = st.number_input("Minimum decision-day volume per leg", 1, 10000000, 100, key="backtest_volume")
            markup = st.number_input("Option purchase markup (%)", 0.0, 100.0, 0.0, step=0.5, key="backtest_markup")
            fee = st.number_input("Upfront cost, every alternative (basis points of capital)", 0.0, 1000.0, 0.0, step=1.0, key="backtest_fee")
        submitted = st.form_submit_button("Run historical backtest", key="backtest_run", type="primary")
    signature = source_signature(HISTORY_PATH)
    engine_signature = ENGINE.stat().st_mtime_ns if ENGINE.exists() else None
    identity = (signature, engine_signature)
    if submitted:
        st.session_state.pop("backtest_report", None)
        st.session_state.pop("backtest_error", None)
        try:
            with st.spinner("Loading verified archives and replaying frozen contracts..."):
                history = cached_history(str(HISTORY_PATH), signature)
                report = run_backtest(history, capital, bond_yield / 100, volume, sizing, markup / 100,
                                      fee / 10000, monthly == "Monthly independent cohorts")
                st.session_state.backtest_report = report
                st.session_state.backtest_identity = identity
        except subprocess.CalledProcessError as error:
            st.session_state.backtest_error = error.stderr.strip() or str(error)
        except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as error:
            st.session_state.backtest_error = str(error)
    if "backtest_report" in st.session_state and st.session_state.get("backtest_identity") != identity:
        st.session_state.pop("backtest_report")
        st.info("History or engine changed. Run the backtest again.")
    if "backtest_error" in st.session_state:
        st.error(f"Backtest unavailable: {st.session_state.backtest_error}")
    if not signature:
        st.info("Prepare the official daily archives once; this may download roughly 120 MB. The GUI never downloads implicitly.")
        st.code(".\\.venv\\Scripts\\python.exe market_history.py", language="powershell")
    if "backtest_report" in st.session_state:
        render_backtest_report(st.session_state.backtest_report)
        render_allocation(st.session_state.backtest_report)
    else:
        st.info("Run the backtest to compare 1M, 3M and 6M returns, daily NAV and risk statistics. No prior results are silently reused.")
