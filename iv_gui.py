import json
from datetime import date, timedelta
import subprocess
import zipfile

import plotly.graph_objects as go
import streamlit as st

from backtest_gui import cached_history, source_signature
from iv_surface import ENGINE, build_surface, flat_control, history_snapshot, market_snapshot
from market_history import HISTORY_PATH
from ppn_data import STUDY_PATH


def render_iv_report(report):
    points, quality, grid = report["points"], report["quality"], report["surface"]
    columns = st.columns(4)
    columns[0].metric("Accepted OTM observations", len(points))
    columns[1].metric("Expiries with valid IVs", len({p["expiry"] for p in points}))
    columns[2].metric("Strike-shape warnings", len(quality["strike_violations"]))
    columns[3].metric("Max repricing error", f"{quality['max_abs_repricing_error']:.2g}")
    st.caption(
        f"{'SYNTHETIC CONTROL' if report['synthetic'] else 'NSE EOD SNAPSHOT'}: {report['date']} | "
        f"Spot {report['spot']:,.2f} | Assumed continuous discount rate {report['assumptions']['continuous_rate']:.2%} | "
        f"Minimum volume {report['assumptions']['minimum_volume']:,}"
    )
    if report["synthetic"]:
        st.info("These prices were generated at a known constant volatility with the same C++ pricer. A flat recovered surface is a solver control, not a market discovery.")
    else:
        st.warning(
            "Reported closing trades are not simultaneous bid/ask quotes. The displayed mesh is interpolation, "
            "not additional observations or an arbitrage-free calibration. Hover the markers to inspect actual accepted prices."
        )
    if any(e["implied_continuous_dividend_yield"] < -0.001 for e in report["expiries"]):
        st.warning(
            "Some forwards imply negative dividend carry under the assumed discount rate. "
            "This flags rate/carry or asynchronous-close inconsistency—not an observed negative dividend yield. Inspect the forward diagnostics or stress the rate."
        )
    if quality["calendar_violations"] or quality["strike_violations"]:
        st.warning("Raw quotes fail some cross-strike or calendar diagnostics. Flags are retained rather than repaired invisibly; this mesh is not ready for trading or risk calibration.")
    if quality["sparse_expiries"]:
        st.info("Some expiries have fewer than three accepted strikes. Their observed points are shown, but they do not form interpolated surface slices.")
    figure = go.Figure()
    if grid["days"]:
        figure.add_trace(go.Surface(
            x=grid["log_moneyness"], y=grid["days"],
            z=[[None if v is None else v * 100 for v in row] for row in grid["iv"]],
            colorscale="Viridis", colorbar_title="IV (%)", opacity=0.78, name="Interpolated total variance",
            connectgaps=False, hovertemplate="log(K/F)=%{x:.4f}<br>Days=%{y:.1f}<br>Interpolated IV=%{z:.2f}%<extra></extra>",
        ))
    figure.add_trace(go.Scatter3d(
        x=[p["log_moneyness"] for p in points], y=[p["days"] for p in points],
        z=[100 * p["iv"] for p in points], mode="markers", name="Observed-price IV",
        marker={"size": 3, "color": ["crimson" if p["quality_flags"] else "black" for p in points]},
        text=[f"{p['expiry']} {p['type']} K={p['strike']:g}<br>Close={p['premium']:g}<br>"
              f"F={p['forward']:.2f}<br>Flags={','.join(sorted(set(p['quality_flags']))) or 'none'}" for p in points],
        hovertemplate="%{text}<br>IV=%{z:.2f}%<extra></extra>",
    ))
    figure.update_layout(
        title="Implied volatility: observations and supported interpolation",
        scene={"xaxis_title": "Forward log-moneyness log(K/F)", "yaxis_title": "Calendar days to expiry", "zaxis_title": "Annualised IV (%)"},
        height=610, margin={"l": 0, "r": 0, "b": 0, "t": 50},
    )
    st.plotly_chart(figure, width="stretch", key="iv_surface_3d")
    st.caption(
        "Black markers are accepted quote inversions; red markers have strike-shape flags. "
        "The mesh linearly interpolates TOTAL VARIANCE (IV² × years), not prices. "
        "Outside observed support, or across wide strike gaps, cells stay empty. No wing or maturity extrapolation."
    )
    if grid["days"]:
        heatmap = go.Figure(go.Heatmap(
            x=grid["log_moneyness"], y=grid["days"],
            z=[[None if v is None else 100 * v for v in row] for row in grid["iv"]],
            colorscale="Viridis", colorbar_title="IV (%)", hoverongaps=False,
        ))
        heatmap.update_layout(title="Coverage-aware IV heatmap", xaxis_title="log(K/F)", yaxis_title="Days to expiry", height=350)
        st.plotly_chart(heatmap, width="stretch", key="iv_surface_heatmap")
    expiries = sorted({p["expiry"] for p in points})
    expiry = st.selectbox("Inspect observed smile", expiries, key="iv_smile_expiry")
    smile = sorted((p for p in points if p["expiry"] == expiry), key=lambda p: p["strike"])
    chart = go.Figure()
    for kind in ("put", "call"):
        subset = [p for p in smile if p["type"] == kind]
        chart.add_scatter(x=[p["strike"] for p in subset], y=[100 * p["iv"] for p in subset],
                          mode="markers", name=f"OTM {kind}", text=[f"Close {p['premium']:g}" for p in subset])
    chart.add_vline(x=smile[0]["forward"], line_dash="dot", annotation_text="Forward")
    chart.update_layout(title=f"{expiry}: observed OTM smile/skew", xaxis_title="Strike", yaxis_title="IV (%)", height=350)
    st.plotly_chart(chart, width="stretch", key="iv_smile")
    term = go.Figure(go.Scatter(
        x=[e["days"] for e in report["expiries"]],
        y=[None if e["atm_iv"] is None else 100 * e["atm_iv"] for e in report["expiries"]],
        mode="lines+markers", connectgaps=False,
    ))
    term.update_layout(title="ATM-forward term structure: interpolation at log(K/F)=0",
                        xaxis_title="Days to expiry", yaxis_title="ATM IV (%)", height=320)
    st.plotly_chart(term, width="stretch", key="iv_term")
    strike = st.selectbox("Inspect one inverted quote", [p["strike"] for p in smile], key="iv_quote_strike")
    point = next(p for p in smile if p["strike"] == strike)
    st.dataframe([{
        "Option": point["type"], "Strike": point["strike"], "Forward": point["forward"],
        "Observed close": point["premium"], "Repriced close": point["model_price"],
        "IV (%)": 100 * point["iv"], "Iterations": point["iterations"],
        "Vega / 1 vol point": point["vega"] / 100,
        "One price tick -> IV change (vol points)": 100 * point["iv_change_per_price_tick"],
        "Put-call residual (points)": point["parity_residual"],
        "Flags": ", ".join(sorted(set(point["quality_flags"]))) or "none",
    }], hide_index=True, width="stretch")
    with st.expander("Forward estimates, rejected quotes and shape diagnostics"):
        st.dataframe(report["expiries"], hide_index=True, width="stretch")
        if report["unavailable_expiries"]:
            st.write("**Omitted expiry slices:** no guessed forwards or fabricated wing values.")
            st.dataframe(report["unavailable_expiries"], hide_index=True, width="stretch")
        st.dataframe([{"Reason": k, "Quotes": v} for k, v in quality["rejection_reasons"].items()],
                     hide_index=True, width="stretch")
        if quality["strike_violations"]:
            st.dataframe(quality["strike_violations"], hide_index=True, width="stretch")
        if quality["calendar_violations"]:
            st.dataframe(quality["calendar_violations"], hide_index=True, width="stretch")
        st.caption("No reported violations is not a proof of arbitrage freedom. Interpolation can introduce defects between checked points.")
    with st.expander("From option price to surface: learning guide"):
        st.write(
            "A pricer maps volatility to an option price. Implied volatility reverses that map: "
            "hold strike, expiry, forward and discounting fixed, then find the volatility that reproduces the observed premium. "
            "A surface collects these inversions across strikes and expiries; one flat input volatility cannot generate a genuine market smile."
        )
        st.code(
            "T = calendar days / 365\n"
            "F = matching future, or K + exp(r*T)*(call - put)\n"
            "price = BSM(spot=F*exp(-r*T), strike=K, rate=r, volatility=IV, maturity=T)\n"
            "solve price(IV) = observed premium\n"
            "k = log(K/F); total variance w = IV^2*T",
            language="text",
        )
        st.write(
            "We use the existing deterministic C++ BSM formula in its forward representation. "
            "Newton steps use its analytical vega; a bracket and bisection stop the solver wandering into negative volatility. "
            "Monte Carlo noise and tree discretisation make those engines less suitable for this inversion."
        )
        st.write(
            "Out-of-the-money options reduce intrinsic-value cancellation. Low-liquidity, invalid-bound and poorly conditioned quotes are rejected explicitly. "
            "Tick/vega describes local sensitivity to one price increment, not a statistical confidence interval. "
            "Skew compares strikes at one expiry; term structure compares maturities at fixed forward moneyness. Neither forecasts realised volatility."
        )
        for title, description in report["method"].items():
            st.write(f"**{title.title()}:** {description}")
        st.caption(report["attribution"])
    st.download_button("Download IV surface and diagnostics (JSON)", json.dumps(report, indent=2, allow_nan=False),
                       file_name="iv_surface_2026.json", mime="application/json", key="iv_surface_download")


def render_iv_surface():
    st.subheader("IV surface laboratory")
    st.caption("Historical NSE snapshots | Shared C++ BSM pricer | OTM quote inversions, explicit quality flags and bounded interpolation")
    st.caption("January 2 works from the original study; other dates require a prepared trading session in market_history.py (January-June by default).")
    with st.form("iv_surface_inputs"):
        left, right = st.columns(2)
        with left:
            source = st.selectbox("Surface data", ["Observed NSE closes", "Flat-volatility synthetic control"], key="iv_source")
            observation_date = st.date_input("Observed snapshot date (ignored for synthetic control)", date(2026, 1, 2),
                                              min_value=date(2026, 1, 2), max_value=date.today() - timedelta(days=1), key="iv_snapshot_date")
            rate = st.number_input("Assumed continuous discount rate (%)", -10.0, 30.0, 5.0, step=0.25, key="iv_rate")
            volume = st.number_input("Minimum quote volume (contracts)", 1, 1000000, 100, key="iv_volume")
        with right:
            band = st.slider("Forward log-moneyness half-width", 0.03, 0.20, 0.10, step=0.01, key="iv_band")
            days = st.number_input("Minimum calendar days to expiry", 1, 60, 7, key="iv_min_days")
            control_vol = st.number_input("Synthetic control volatility (%)", 5.0, 80.0, 20.0, step=1.0, key="iv_control_vol")
        submitted = st.form_submit_button("Generate IV surface", key="iv_surface_run", type="primary")
    engine_signature = ENGINE.stat().st_mtime_ns if ENGINE.exists() else None
    current_identity = (source_signature(STUDY_PATH), source_signature(HISTORY_PATH), engine_signature)
    if submitted:
        st.session_state.pop("iv_surface_report", None)
        st.session_state.pop("iv_surface_error", None)
        try:
            with st.spinner("Filtering observed quotes and solving C++ implied volatilities..."):
                if source.startswith("Flat"):
                    snapshot = flat_control(control_vol / 100, rate / 100)
                elif observation_date == date(2026, 1, 2):
                    snapshot = market_snapshot()
                else:
                    history = cached_history(str(HISTORY_PATH), source_signature(HISTORY_PATH))
                    snapshot = history_snapshot(history, observation_date)
                report = build_surface(snapshot, rate / 100, volume, band, days)
                st.session_state.iv_surface_report = report
                st.session_state.iv_surface_identity = current_identity
        except subprocess.CalledProcessError as error:
            st.session_state.iv_surface_error = error.stderr.strip() or str(error)
        except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired, zipfile.BadZipFile) as error:
            st.session_state.iv_surface_error = str(error)
    if "iv_surface_report" in st.session_state and st.session_state.get("iv_surface_identity") != current_identity:
        st.session_state.pop("iv_surface_report")
        st.info("Snapshot or engine changed. Generate the surface again.")
    if "iv_surface_error" in st.session_state:
        st.error(f"IV surface unavailable: {st.session_state.iv_surface_error}")
        st.code(".\\run_gui.ps1 -BuildOnly\n.\\.venv\\Scripts\\python.exe ppn_data.py\n.\\.venv\\Scripts\\python.exe market_history.py", language="powershell")
    if "iv_surface_report" in st.session_state:
        render_iv_report(st.session_state.iv_surface_report)
    else:
        st.info("Generate observed-price IVs, or choose the explicitly synthetic flat-volatility control. Data is never silently replaced.")
