# Trading Engine Control Center

OpenAlgo bundles the **TradingEngine** inside `trading_engine/` and exposes a full **Trading Engine Control Center** at `/trading-engine` (Profile menu -> **Trading Engine**). You can configure, start, stop, restart, monitor logs, and create new Python trading strategies directly inside OpenAlgo — running everything from one app.

## Bundled Self-Contained Architecture

- **Engine source inside OpenAlgo**: `trading_engine/` (`service_runner.py`, `main.py`, `backtest_runner.py`, `swing_backtest_runner.py`, `core/`, `data/`, `execution/`, `service/`, `strategies/`, `config/settings.yaml`).
- **Single Python environment**: `fastapi` and `pypdf` are included in OpenAlgo's `pyproject.toml`, so both bare-metal (`uv run app.py`) and Docker (`docker compose up -d --build`) run the bundled TradingEngine using OpenAlgo's own `.venv`.
- **Default control port `8788`**: Chosen so you can test the bundled engine side-by-side on a VM that already runs a standalone `trading-engine` container on `8787` without port, SQLite, or Telegram collisions.
- **Persistent state**: SQLite tasks and positions live in `trading_engine/state/` (mounted to `./data/trading_engine_state` in `docker-compose.yaml`); process logs write to `log/trading_engine/*.log`; runtime settings live in `db/trading_engine_config.json` (mode `0600`, secrets masked on read).

## Managed Processes

From the **Processes & Logs** tab (or the top header bar), you can start, stop, restart, and inspect live logs for:

1. **Trading Engine Service (`service_runner.py`)**: Continuous 09:00-16:00 IST task scheduler, CNC/Swing/MIS/Custom task manager, catalyst scanner, and FastAPI control API.
2. **Multi-Strategy Loop (`main.py`)**: Unified strategy loop running selected built-in and custom strategies together.
3. **EMA Backtest Runner (`backtest_runner.py`)**: Adaptive multi-interval EMA backtest.
4. **Swing Backtest Runner (`swing_backtest_runner.py`)**: Daily + 1h Swing Momentum backtest.

## Adding Custom Trading Strategies

Open the **Strategies** tab in `/trading-engine`:

1. Click **New** and choose a starter template (`RSI Mean Reversion`, `Donchian Channel Breakout`, or `Blank Equity Strategy`) — or click **Clone as Custom** on any built-in strategy.
2. Edit the Python code in the syntax-highlighted editor (any concrete subclass of `StrategyBase` implementing `generate_signal` and `should_exit`).
3. Click **Validate Code** to check syntax and interface requirements via AST inspection without executing code.
4. Click **Create Strategy** — OpenAlgo saves `trading_engine/strategies/<name>.py` and optionally registers its default config block in `trading_engine/config/settings.yaml`.
5. Restart the running TradingEngine process: `trading_engine/strategies/registry.py` dynamically discovers your new strategy, and it automatically appears in the **Start Task**, **Takeover**, **Watchlist**, and **Multi-Strategy Loop** controls.

## All Tabs in `/trading-engine`

- **Processes & Logs**: Start/Stop/Restart all 4 processes, launch options, and live auto-refreshing log viewer.
- **Strategies**: Browse built-in strategies, create/validate/edit/delete custom Python strategies, and clone built-ins.
- **Tasks**: Start CNC, Swing, MIS, or custom-strategy symbol tasks, take over broker positions, stop gracefully, market-exit, and clear stopped tasks.
- **Positions**: Open positions with live stop/trailing levels and unrealized PnL, plus recent closed trades.
- **Gate Diagnostics**: Structured indicator and gate readiness cards per monitored symbol.
- **Scanner & Watchlist**: Live NSE/BSE or demo catalyst scans, LONG/SHORT approval workflow, and Core/News watchlists.
- **Console**: Interactive command console (`STATUS ALL`, `ANALYZE ALL`, `START <SYM>`, etc.) + active config snapshot.
- **Configuration**: Switch between **Managed by OpenAlgo** (bundled `trading_engine/`) and **External Engine URL**, set `Dry Run` vs `Live Execution`, port, automatic OpenAlgo API key injection, optional Telegram/SLM, and edit `config/settings.yaml` via quick form or raw YAML editor.
