# i-need-iv

C++ option pricing with IV surface computation.
Principal Protected Note construction and analysis with NIFTY50 options & bonds.

- European Monte Carlo pricing, convergence and sampling uncertainty.
- Black-Scholes prices, Greeks and live sensitivity sliders.
- European/American binomial pricing and convergence.
- NIFTY 50 principal-protected-note (PPN) case study: January-June 2026, approximately 1M/3M/6M.
- PPN backtests: next-session fills, daily NAV and risk statistics vs NIFTY 50/Midcap 150 total-return indices.
- Simple MPT allocation lab: historical two-asset weight sweep, separate cash sizing and buy-and-hold replay.
- IV surface: observed-price inversion, 3D surface, smiles, term structure and quality diagnostics.

## Run

Windows prerequisites: Python 3.12, LLVM `clang++` and Microsoft C++ build tools.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-gui.txt
.\.venv\Scripts\python.exe ppn_data.py
.\run_gui.ps1
```

Skip environment creation/install if already configured. Open http://127.0.0.1:8501.
For daily backtest data, run `.\.venv\Scripts\python.exe market_history.py` once.
