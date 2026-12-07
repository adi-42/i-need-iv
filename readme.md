# i-need-iv

Educational C++ option pricing with a local Streamlit/Plotly GUI.

- European Monte Carlo pricing, convergence and sampling uncertainty.
- Black-Scholes prices, Greeks and live sensitivity sliders.
- European/American binomial pricing and convergence.
- NIFTY 50 principal-protected-note (PPN) case study: January-June 2026, approximately 1M/3M/6M.

Vasicek rates are a standalone example. IV and barrier pricing remain experimental.
PPN uses observed NSE option closes but hypothetical bond funding; it is not a rolling backtest or a guaranteed investment.

## Run

Windows prerequisites: Python 3.12, LLVM `clang++` and Microsoft C++ build tools.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-gui.txt
.\.venv\Scripts\python.exe ppn_data.py
.\run_gui.ps1
```

Skip environment creation/install if already configured. Open http://127.0.0.1:8501.
NSE data stays local in git-ignored `.market-data`; do not redistribute without permission.
