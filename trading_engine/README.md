# OpenAlgo Quantitative Trading Engine

Modular quantitative trading engine built on OpenAlgo with:
- **Position-Aware EMA 9/21 Crossover Strategy** (`CNC` swing & `MIS` intraday modes via `--intraday`)
- **54-Week Recency-Weighted Adaptive Interval Selector** (`15m`, `30m`, `1h`) with **Angel One** brokerage & statutory charge accounting
- **Continuous Docker Service** with a **24/7 Telegram Bot**, **FastAPI Control API (`/docs`)**, persistent SQLite state (`state/trading_state.db`), and automatic `09:00–16:00` IST NSE market-hours scheduling & position resume

## Quick Start

### 1. Environment Setup
Copy `.env.example` to `.env` and fill in your OpenAlgo and Telegram credentials:
```bash
cp .env.example .env
```

### 2. Run in Docker (Production)
```bash
docker compose up -d --build
docker compose logs -f
```
- **Swagger UI / Control API**: `http://127.0.0.1:8787/docs`
- **Telegram Commands**:
  - `START BHARTIARTL` (starts continuous CNC monitoring on the stock's calibrated interval)
  - `STATUS ALL`
  - `STATUS BHARTIARTL`
  - `STOP BHARTIARTL`
  - `HELP`

### 3. Local Development & Debugging (with `uv`)
```bash
uv sync
uv run python service_runner.py --dry-run --console
```

### 4. Backtesting & Tests
```bash
# 54-week multi-interval adaptive backtest (with Angel One charges)
uv run python backtest_runner.py --weeks 54

# Intraday backtest (5m/15m/30m with 15:15 IST EOD square-off)
uv run python backtest_runner.py --intraday --weeks 12 --lookback 100

# Run unit & integration test suite
uv run pytest -v
```
