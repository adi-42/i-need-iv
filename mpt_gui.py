import json

import plotly.graph_objects as go
import streamlit as st

from mpt import allocation_study


def render_allocation(report):
    with st.expander("Simple MPT allocation lab"):
        st.write(
            "Split capital between two assets, then choose a separate cash allocation. "
            "The lab checks every 1% risky-weight split; there is no black-box optimizer. "
            "It uses one completed cohort at a time, never a mixture of overlapping horizons."
        )
        if not st.checkbox("Explore historical allocations", key="mpt_enable"):
            return
        if report["assumptions"]["sizing"] != "fractional":
            st.warning("Run a fractional backtest first. Scaling whole-lot notes would require re-sizing each allocation.")
            return
        decisions = sorted({case["decision"] for case in report["cases"]})
        if not decisions:
            st.warning("No completed cohort is available for allocation analysis.")
            return
        left, right = st.columns(2)
        with left:
            decision = st.selectbox("Allocation decision cohort", decisions, key="mpt_decision")
            tenors = [tenor for tenor in ("1M", "3M", "6M")
                      if any(c["decision"] == decision and c["tenor"] == tenor for c in report["cases"])]
            tenor = st.selectbox("Allocation horizon", tenors, index=len(tenors) - 1, key="mpt_tenor")
            pair = st.selectbox("Risky assets", ["call_put", "put_nifty", "put_midcap"],
                                format_func=lambda value: {
                                    "call_put": "Call PPN + put PPN (protected sleeves)",
                                    "put_nifty": "Put PPN + NIFTY 50 TRI (equity allowed)",
                                    "put_midcap": "Put PPN + Midcap 150 TRI (equity allowed)",
                                }[value], key="mpt_pair")
        with right:
            objective = st.selectbox("Risky-mix rule", ["sharpe", "minimum_risk", "equal_weight"],
                                     format_func=lambda value: {
                                         "sharpe": "Best historical Sharpe on the grid",
                                         "minimum_risk": "Lowest historical excess volatility",
                                         "equal_weight": "Equal weight",
                                     }[value], key="mpt_objective")
            cash = st.slider("Capital in assumed risk-free funding (%)", 0, 100, 25, step=5, key="mpt_cash")
        try:
            result = allocation_study(report, decision, tenor, pair, cash / 100, objective)
        except (ValueError, KeyError, TypeError) as error:
            st.warning(f"Allocation unavailable: {error}")
            return
        st.warning(
            "Historical learning experiment, not an allocation recommendation. The same observations fit and evaluate "
            "the weights. One completed 6M note is not a sample of independent 6M outcomes. "
            "The fit assumes constant daily weights; the wealth replay below buys once and holds."
        )
        if result["best_sharpe"]["sharpe"] <= 0:
            st.warning("Even the best grid Sharpe is nonpositive. Adding cash does not turn a negative risk premium into a positive one.")
        if pair != "call_put":
            st.warning("An equity sleeve is unprotected. Full portfolio principal protection is not automatic; inspect the modeled maturity floor.")
        st.caption(
            f"{result['entry']} to {result['expiry']} | {result['observations']} daily return intervals | "
            "Fractional pooled economics, not directly executable option lots | Funding and costs inherited from this backtest"
        )
        st.dataframe([{"Asset": label, "Initial capital (%)": 100 * weight}
                      for label, weight in result["weights"].items()], hide_index=True, width="stretch")
        metrics = result["metrics"]
        columns = st.columns(4)
        columns[0].metric("Buy-and-hold return", f"{metrics['return']:.2%}")
        columns[1].metric("Buy-and-hold max drawdown", f"{metrics['max_drawdown']:.2%}")
        columns[2].metric("Buy-and-hold Sharpe", "Undefined" if metrics["sharpe"] is None else f"{metrics['sharpe']:.2f}")
        columns[3].metric("Modeled maturity floor / capital", f"{result['modeled_maturity_floor'] / result['capital']:.2%}")
        chart = go.Figure()
        points = result["candidates"]
        chart.add_trace(go.Scatter(
            x=[100 * p["excess_volatility"] for p in points],
            y=[100 * p["mean_excess_return"] for p in points], mode="markers",
            marker={"color": [p["first_weight"] for p in points], "colorscale": "Viridis",
                    "colorbar": {"title": f"{result['labels'][0]} weight"}},
            text=[f"{result['labels'][0]}: {p['first_weight']:.0%}" for p in points],
            hovertemplate="%{text}<br>Excess volatility=%{x:.2f}%<br>Mean excess return=%{y:.2f}%<extra></extra>",
            name="101 risky mixes",
        ))
        frontier = result["frontier"]
        chart.add_trace(go.Scatter(
            x=[100 * p["excess_volatility"] for p in frontier],
            y=[100 * p["mean_excess_return"] for p in frontier],
            mode="lines", name="Nondominated grid mixes",
        ))
        for name, point in (("Best grid Sharpe", result["best_sharpe"]), ("Minimum excess volatility", result["minimum_risk"])):
            chart.add_trace(go.Scatter(
                x=[100 * point["excess_volatility"]], y=[100 * point["mean_excess_return"]],
                mode="markers", marker={"size": 12, "symbol": "diamond"}, name=name,
            ))
        chosen = result["selected_risky"]
        chart.add_trace(go.Scatter(
            x=[0, 100 * chosen["excess_volatility"]], y=[0, 100 * chosen["mean_excess_return"]],
            mode="lines", line={"dash": "dot"}, name="Cash mixing line",
        ))
        proxy = result["daily_proxy"]
        chart.add_trace(go.Scatter(
            x=[100 * proxy["excess_volatility"]], y=[100 * proxy["mean_excess_return"]],
            mode="markers", marker={"size": 13, "symbol": "star"}, name="Chosen mix + cash (daily proxy)",
        ))
        chart.update_layout(title="In-sample daily-return MPT proxy, not expected future performance",
                            xaxis_title="Annualized excess-return volatility (%)",
                            yaxis_title="Annualized arithmetic mean excess return (%)", height=470)
        st.plotly_chart(chart, width="stretch", key="mpt_frontier")
        fitted = "undefined" if proxy["sharpe"] is None else f"{proxy['sharpe']:.2f}"
        correlation = "undefined" if result["correlation"] is None else f"{result['correlation']:.2f}"
        st.caption(f"Chosen daily-proxy Sharpe: {fitted} | Asset excess-return correlation: {correlation}. "
                   "The plot is a 1% grid approximation, not an exact continuous frontier. Arithmetic annualization is not CAGR.")
        wealth = go.Figure()
        for key, label in (("allocation", "Initial allocation, buy and hold"), ("fixed_income", "Assumed fixed income")):
            wealth.add_trace(go.Scatter(x=[p["date"] for p in result["path"]],
                                       y=[p[key] for p in result["path"]], name=label))
        wealth.update_layout(title="Actual fixed-holdings historical NAV", yaxis_title="Wealth (INR)", height=340)
        st.plotly_chart(wealth, width="stretch", key="mpt_wealth")
        rows = {"Chosen allocation": metrics, **result["comparisons"]}
        st.dataframe([{
            "Portfolio": name, "Return (%)": 100 * item["return"],
            "Max drawdown (%)": 100 * item["max_drawdown"],
            "Annualized volatility (%)": 100 * item["annualized_volatility"], "Daily Sharpe": item["sharpe"],
        } for name, item in rows.items()], hide_index=True, width="stretch")
        st.write(
            "**Why cash is a separate choice:** for a risky weight a, excess return and excess volatility both "
            "scale by a, so the theoretical Sharpe stays unchanged. All-cash Sharpe is undefined. "
            "Fixed initial holdings drift over time, so their realized daily Sharpe can differ from this proxy."
        )
        st.code("e[t] = NAV[t] / NAV[t-1] - 1 - funding_return[t]\n"
                "mean = w*mean(eA) + (1-w)*mean(eB)\n"
                "variance = w*w*var(eA) + (1-w)**2*var(eB) + 2*w*(1-w)*cov(eA,eB)\n"
                "Sharpe = mean / sqrt(variance) * sqrt(252)\n"
                "NAV_hold[t] = weightA*NAV_A[t] + weightB*NAV_B[t] + cash_weight*NAV_cash[t]",
                language="text")
        st.caption("The maturity floor is conditional on hypothetical funding, not issuer-default protection or an early-sale floor. "
                   "Original fees/markup affect replayed wealth; entry drag is not an extra daily-return sample.")
        st.download_button("Download allocation analysis (JSON)", json.dumps(result, indent=2, allow_nan=False),
                           file_name="ppn_allocation.json", mime="application/json", key="mpt_download")
