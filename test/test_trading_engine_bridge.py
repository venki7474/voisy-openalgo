"""Tests for the Trading Engine bridge, managed process lifecycle, and config APIs."""

from __future__ import annotations

import sys
import time

import httpx
import pytest
from flask import Flask

import services.trading_engine_process as proc_mgr
import services.trading_engine_service as engine_svc
import utils.session as session_utils
from blueprints.react_app import react_bp
from blueprints.trading_engine import trading_engine_bp


@pytest.fixture(autouse=True)
def _isolate_process_manager(tmp_path, monkeypatch):
    """Keep config files, logs, and subprocesses isolated to tmp_path for every test."""
    from limiter import limiter

    enabled = limiter.enabled
    monkeypatch.setenv("TRADING_ENGINE_CONFIG_FILE", str(tmp_path / "te_config.json"))
    monkeypatch.setenv("TRADING_ENGINE_LOG_DIR", str(tmp_path / "te_logs"))
    monkeypatch.delenv("TRADING_ENGINE_DIR", raising=False)
    monkeypatch.delenv("TRADING_ENGINE_URL", raising=False)
    monkeypatch.delenv("TRADING_ENGINE_API_TOKEN", raising=False)
    monkeypatch.setattr(proc_mgr, "_discover_engine_dir", lambda: "")
    with proc_mgr._LOCK:
        proc_mgr._PROCESSES.clear()
    try:
        yield
    finally:
        proc_mgr.stop_all_processes()
        with proc_mgr._LOCK:
            proc_mgr._PROCESSES.clear()
        limiter.enabled = enabled


@pytest.fixture
def app(monkeypatch):
    from limiter import limiter

    flask_app = Flask(__name__)
    flask_app.secret_key = "test-secret"
    flask_app.config["TESTING"] = True
    flask_app.config["RATELIMIT_ENABLED"] = False
    limiter.enabled = False
    limiter.init_app(flask_app)
    flask_app.register_blueprint(trading_engine_bp)
    flask_app.register_blueprint(react_bp)
    monkeypatch.setattr(session_utils, "is_session_valid", lambda: True)
    return flask_app


@pytest.fixture
def client(app):
    return app.test_client()


class _FakeHttpClient:
    def __init__(self, handler):
        self._handler = handler
        self.calls: list[dict] = []

    def request(self, method: str, url: str, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        return self._handler(method, url, kwargs)


def _json_response(payload: dict, status_code: int = 200) -> httpx.Response:
    return httpx.Response(status_code=status_code, json=payload)


def _create_fake_engine_dir(tmp_path):
    engine_dir = tmp_path / "FakeTradingEngine"
    (engine_dir / "config").mkdir(parents=True)
    (engine_dir / "config" / "settings.yaml").write_text(
        "engine:\n  dry_run: true\nservice:\n  active_start: '09:00'\n  active_end: '16:00'\n"
        "  intraday_square_off_time: '15:10'\n  poll_interval_seconds: 30\n"
        "risk:\n  max_daily_loss: 15000.0\n  max_trades_per_day: 12\n"
        "  max_concurrent_positions: 3\n  max_loss_per_trade: 4000.0\n  cooldown_seconds: 180\n"
        "premarket_scanner:\n  enabled: true\n  min_order_value_cr: 25.0\n  max_gap_up_pct: 6.5\n",
        encoding="utf-8",
    )
    script_body = (
        "import os, signal, sys, time\n"
        "print('FAKE_ENGINE_BOOT', sys.argv[1:], 'DRY_RUN=' + os.getenv('DRY_RUN', ''), flush=True)\n"
        "running = True\n"
        "def _stop(*_a):\n"
        "    global running\n"
        "    print('FAKE_ENGINE_SHUTDOWN', flush=True)\n"
        "    running = False\n"
        "signal.signal(signal.SIGTERM, _stop)\n"
        "signal.signal(signal.SIGINT, _stop)\n"
        "while running:\n"
        "    time.sleep(0.05)\n"
    )
    for name in ("service_runner.py", "main.py", "backtest_runner.py", "swing_backtest_runner.py"):
        (engine_dir / name).write_text(script_body, encoding="utf-8")
    return engine_dir


def test_settings_unconfigured_and_503_on_live_call(client):
    r_set = client.get("/trading-engine/api/settings")
    assert r_set.status_code == 200
    data = r_set.get_json()["data"]
    assert data["configured"] is False
    assert data["url"] == ""
    assert data["token_configured"] is False

    r_ov = client.get("/trading-engine/api/overview")
    assert r_ov.status_code == 503
    body = r_ov.get_json()
    assert body["status"] == "error"
    assert body["code"] == "not_configured"


def test_unauthenticated_session_returns_401(client, monkeypatch):
    monkeypatch.setattr(session_utils, "is_session_valid", lambda: False)
    r = client.get("/trading-engine/api/settings", headers={"Accept": "application/json"})
    assert r.status_code == 401


def test_overview_sends_token_and_strips_emoji_and_paper_wording(client, monkeypatch):
    monkeypatch.setenv("TRADING_ENGINE_URL", "http://127.0.0.1:8787/")
    monkeypatch.setenv("TRADING_ENGINE_API_TOKEN", "shared-secret")

    def handler(method, url, _kwargs):
        if url.endswith("/health"):
            return _json_response({"status": "ok", "mode": "DRY_RUN", "market_active": False})
        if url.endswith("/metrics"):
            return _json_response({"total_tasks": 1, "open_positions": 0})
        if url.endswith("/tasks/BHARTIARTL/start"):
            return _json_response(
                {
                    "message": "\u2705 Task STARTED: BHARTIARTL\nExecution Mode: DRY_RUN (Paper)",
                    "task": {"symbol": "BHARTIARTL", "status": "ACTIVE"},
                }
            )
        raise AssertionError(f"Unexpected URL: {method} {url}")

    fake = _FakeHttpClient(handler)
    monkeypatch.setattr(engine_svc, "get_httpx_client", lambda: fake)

    r_ov = client.get("/trading-engine/api/overview")
    assert r_ov.status_code == 200
    assert r_ov.get_json()["data"]["health"]["mode"] == "DRY_RUN"
    assert fake.calls[0]["headers"][engine_svc.TOKEN_HEADER] == "shared-secret"

    r_start = client.post(
        "/trading-engine/api/tasks/bhartiartl/start",
        json={"strategy": "ema_crossover", "product": "CNC"},
    )
    assert r_start.status_code == 200
    msg = r_start.get_json()["data"]["message"]
    assert "\u2705" not in msg
    assert "Paper" not in msg
    assert "Task STARTED: BHARTIARTL" in msg
    assert "DRY_RUN (no orders sent)" in msg


def test_error_mapping_for_unreachable_token_mismatch_and_unanswered_write(client, monkeypatch):
    monkeypatch.setenv("TRADING_ENGINE_URL", "http://127.0.0.1:8787")

    def raise_connect(_m, _u, _k):
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(engine_svc, "get_httpx_client", lambda: _FakeHttpClient(raise_connect))
    r_unreach = client.get("/trading-engine/api/status")
    assert r_unreach.status_code == 503
    assert r_unreach.get_json()["code"] == "unreachable"

    monkeypatch.setattr(
        engine_svc,
        "get_httpx_client",
        lambda: _FakeHttpClient(lambda _m, _u, _k: _json_response({"detail": "bad"}, 401)),
    )
    r_tok = client.get("/trading-engine/api/status")
    assert r_tok.status_code == 502
    assert r_tok.get_json()["code"] == "token_mismatch"

    def raise_read_timeout(_m, _u, _k):
        raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr(engine_svc, "get_httpx_client", lambda: _FakeHttpClient(raise_read_timeout))
    r_exit = client.post("/trading-engine/api/tasks/RELIANCE/exit")
    assert r_exit.status_code == 504
    body = r_exit.get_json()
    assert body["code"] == "unanswered"
    assert "order book" in body["message"].lower()


def test_input_validation_blocks_invalid_symbols_and_partial_takeover(client, monkeypatch):
    monkeypatch.setenv("TRADING_ENGINE_URL", "http://127.0.0.1:8787")
    fake = _FakeHttpClient(lambda _m, _u, _k: _json_response({}))
    monkeypatch.setattr(engine_svc, "get_httpx_client", lambda: fake)

    r_bad_sym = client.post("/trading-engine/api/tasks/BAD$SYM/start", json={})
    assert r_bad_sym.status_code == 400
    assert r_bad_sym.get_json()["code"] == "invalid_input"

    r_partial = client.post("/trading-engine/api/tasks/RELIANCE/takeover", json={"quantity": 10})
    assert r_partial.status_code == 400
    assert r_partial.get_json()["code"] == "invalid_input"

    r_cmd = client.post("/trading-engine/api/command", json={"text": "   "})
    assert r_cmd.status_code == 400
    assert fake.calls == []


def test_all_bridge_endpoints_dispatch_expected_engine_paths(client, monkeypatch):
    monkeypatch.setenv("TRADING_ENGINE_URL", "http://127.0.0.1:8787")
    fake = _FakeHttpClient(lambda _m, _u, _k: _json_response({"ok": True}))
    monkeypatch.setattr(engine_svc, "get_httpx_client", lambda: fake)

    calls = [
        ("GET", "/trading-engine/api/status", None, "GET", "/status"),
        ("GET", "/trading-engine/api/positions?limit=25", None, "GET", "/positions"),
        ("GET", "/trading-engine/api/analyze", None, "GET", "/analyze"),
        ("GET", "/trading-engine/api/watchlist", None, "GET", "/watchlist"),
        ("GET", "/trading-engine/api/scanner/pending", None, "GET", "/scanner/pending"),
        ("GET", "/trading-engine/api/config", None, "GET", "/config"),
        ("POST", "/trading-engine/api/tasks/INFY/stop", {}, "POST", "/tasks/INFY/stop"),
        ("POST", "/trading-engine/api/tasks/INFY/exit", {}, "POST", "/tasks/INFY/exit"),
        ("POST", "/trading-engine/api/tasks/cleanup", {}, "POST", "/tasks/cleanup"),
        ("POST", "/trading-engine/api/cycle", {}, "POST", "/cycle"),
        ("POST", "/trading-engine/api/reconcile", {}, "POST", "/reconcile"),
        ("POST", "/trading-engine/api/check-session", {}, "POST", "/health/check-token"),
        ("POST", "/trading-engine/api/command", {"text": "STATUS ALL"}, "POST", "/command"),
        ("POST", "/trading-engine/api/scanner/run", {"demo": True}, "POST", "/scanner/run"),
        (
            "POST",
            "/trading-engine/api/scanner/approve",
            {"symbols": ["BEL"]},
            "POST",
            "/scanner/approve",
        ),
        ("POST", "/trading-engine/api/scanner/reject", {}, "POST", "/scanner/reject"),
        (
            "POST",
            "/trading-engine/api/scanner/catalysts/BEL/approve",
            {"bias": "LONG"},
            "POST",
            "/scanner/catalysts/BEL/approve",
        ),
        (
            "POST",
            "/trading-engine/api/scanner/catalysts/LUPIN/ignore",
            {},
            "POST",
            "/scanner/catalysts/LUPIN/ignore",
        ),
        ("POST", "/trading-engine/api/watchlist", {"symbol": "TCS"}, "POST", "/watchlist"),
        ("DELETE", "/trading-engine/api/watchlist/TCS", None, "DELETE", "/watchlist/TCS"),
    ]

    for method, oa_path, body, expected_method, expected_suffix in calls:
        fake.calls.clear()
        if method == "GET":
            res = client.get(oa_path)
        elif method == "POST":
            res = client.post(oa_path, json=body)
        else:
            res = client.delete(oa_path)
        assert res.status_code == 200, (oa_path, res.get_json())
        assert len(fake.calls) == 1
        assert fake.calls[0]["method"] == expected_method
        assert fake.calls[0]["url"].endswith(expected_suffix)


def test_runtime_config_yaml_editor_and_secret_masking(client, tmp_path):
    engine_dir = _create_fake_engine_dir(tmp_path)

    # Save managed runtime config with secret fields
    r_save = client.post(
        "/trading-engine/api/config/runtime",
        json={
            "connection_mode": "managed",
            "engine_dir": str(engine_dir),
            "execution_mode": "dry_run",
            "api_port": 8899,
            "openalgo_api_key": "super-secret-oa-key",
            "telegram_enabled": True,
            "telegram_bot_token": "tg-secret-token",
        },
    )
    assert r_save.status_code == 200
    saved = r_save.get_json()["data"]
    assert saved["engine_dir_valid"] is True
    assert saved["api_port"] == 8899
    assert saved["active_control_url"] == "http://127.0.0.1:8899"
    # Secrets are masked as booleans, never returned raw
    assert saved["has_openalgo_api_key"] is True
    assert saved["has_telegram_bot_token"] is True
    assert "super-secret-oa-key" not in str(saved)
    assert "tg-secret-token" not in str(saved)

    # Invalid port rejected
    r_bad_port = client.post("/trading-engine/api/config/runtime", json={"api_port": 80})
    assert r_bad_port.status_code == 400

    # Read settings.yaml, patch risk cap, verify persisted
    r_yaml = client.get("/trading-engine/api/config/yaml")
    assert r_yaml.status_code == 200
    assert r_yaml.get_json()["data"]["parsed"]["risk"]["max_daily_loss"] == 15000.0

    r_patch = client.post(
        "/trading-engine/api/config/yaml",
        json={"patch": {"risk": {"max_daily_loss": 22000}}},
    )
    assert r_patch.status_code == 200
    assert r_patch.get_json()["data"]["parsed"]["risk"]["max_daily_loss"] == 22000

    # Invalid raw YAML rejected
    r_bad_yaml = client.post(
        "/trading-engine/api/config/yaml",
        json={"raw_yaml": "risk: [unclosed"},
    )
    assert r_bad_yaml.status_code == 400
    assert r_bad_yaml.get_json()["code"] == "invalid_yaml"


def test_managed_process_start_logs_duplicate_refusal_and_stop(client, tmp_path, monkeypatch):
    engine_dir = _create_fake_engine_dir(tmp_path)
    monkeypatch.setattr(proc_mgr, "_resolve_python_executable", lambda _p: sys.executable)

    assert (
        client.post(
            "/trading-engine/api/config/runtime",
            json={"connection_mode": "managed", "engine_dir": str(engine_dir), "api_port": 8911},
        ).status_code
        == 200
    )

    # Start service_runner
    r_start = client.post(
        "/trading-engine/api/processes/service_runner/start",
        json={"execution_mode": "dry_run"},
    )
    assert r_start.status_code == 200
    proc_info = r_start.get_json()["data"]["process"]
    assert proc_info["status"] == "running"
    assert isinstance(proc_info["pid"], int)

    # Duplicate start returns 409
    r_dup = client.post("/trading-engine/api/processes/service_runner/start", json={})
    assert r_dup.status_code == 409
    assert r_dup.get_json()["code"] == "already_running"

    # Wait briefly for fake engine stdout to land in log file
    deadline = time.monotonic() + 3.0
    log_content = ""
    while time.monotonic() < deadline:
        r_logs = client.get("/trading-engine/api/processes/service_runner/logs?lines=50")
        assert r_logs.status_code == 200
        log_content = r_logs.get_json()["data"]["content"]
        if "FAKE_ENGINE_BOOT" in log_content:
            break
        time.sleep(0.05)
    assert "FAKE_ENGINE_BOOT" in log_content
    assert "DRY_RUN=true" in log_content

    # List processes shows running
    r_list = client.get("/trading-engine/api/processes")
    assert r_list.status_code == 200
    procs = {p["id"]: p for p in r_list.get_json()["data"]["processes"]}
    assert procs["service_runner"]["status"] == "running"
    assert procs["orchestrator"]["status"] == "stopped"

    # Stop process cleanly
    r_stop = client.post("/trading-engine/api/processes/service_runner/stop")
    assert r_stop.status_code == 200
    assert r_stop.get_json()["data"]["process"]["status"] == "stopped"

    # Clear log works
    r_clr = client.post("/trading-engine/api/processes/service_runner/logs/clear")
    assert r_clr.status_code == 200
    assert (
        client.get("/trading-engine/api/processes/service_runner/logs").get_json()["data"][
            "content"
        ]
        == ""
    )

    # Unknown process id returns 404
    assert (
        client.post("/trading-engine/api/processes/unknown_proc/start", json={}).status_code == 404
    )


def test_react_route_registered_for_trading_engine(app):
    rules = {rule.rule for rule in app.url_map.iter_rules()}
    assert "/trading-engine" in rules


def test_bundled_engine_present_and_defaults_to_port_8788():
    assert proc_mgr.BUNDLED_ENGINE_DIR.is_dir()
    assert (proc_mgr.BUNDLED_ENGINE_DIR / "service_runner.py").is_file()
    assert (proc_mgr.BUNDLED_ENGINE_DIR / "strategies" / "registry.py").is_file()
    assert proc_mgr.DEFAULT_MANAGED_PORT == 8788
    assert proc_mgr._resolve_python_executable(proc_mgr.BUNDLED_ENGINE_DIR) == sys.executable


def test_strategy_library_templates_validation_and_crud(client, tmp_path):
    engine_dir = _create_fake_engine_dir(tmp_path)
    strat_dir = engine_dir / "strategies"
    strat_dir.mkdir(parents=True)
    # Seed a built-in strategy file to verify read-only protection
    (strat_dir / "ema_crossover.py").write_text(
        "from core.strategy_base import StrategyBase\n"
        "class EMACrossoverStrategy(StrategyBase):\n"
        "    '''EMA 9/21 strategy.'''\n"
        "    def generate_signal(self, market_data): return None\n"
        "    def should_exit(self, market_data, position): return False\n",
        encoding="utf-8",
    )

    assert (
        client.post(
            "/trading-engine/api/config/runtime",
            json={"connection_mode": "managed", "engine_dir": str(engine_dir)},
        ).status_code
        == 200
    )

    # Templates endpoint returns valid StrategyBase starter code
    r_tpl = client.get("/trading-engine/api/strategies/templates")
    assert r_tpl.status_code == 200
    templates = r_tpl.get_json()["data"]["templates"]
    assert len(templates) >= 3
    for tpl in templates:
        r_val = client.post(
            "/trading-engine/api/strategies/validate",
            json={"code": tpl["code"], "name": tpl["default_key"]},
        )
        assert r_val.status_code == 200
        assert r_val.get_json()["data"]["valid"] is True, tpl["id"]

    # Invalid syntax & missing StrategyBase rejected
    r_syn = client.post("/trading-engine/api/strategies/validate", json={"code": "def broken(:"})
    assert r_syn.status_code == 200
    assert r_syn.get_json()["data"]["valid"] is False

    r_nobase = client.post(
        "/trading-engine/api/strategies/validate",
        json={"code": "class Foo:\n    pass\n"},
    )
    assert r_nobase.get_json()["data"]["valid"] is False

    # Create a custom strategy from template and verify YAML registration
    tpl_code = templates[0]["code"]
    r_create = client.post(
        "/trading-engine/api/strategies",
        json={
            "name": "my_rsi_edge",
            "code": tpl_code.replace("rsi_mean_reversion", "my_rsi_edge"),
            "symbols": "RELIANCE, TCS",
            "product": "CNC",
            "quantity": 5,
            "register_in_yaml": True,
        },
    )
    assert r_create.status_code == 200
    assert (strat_dir / "my_rsi_edge.py").is_file()

    r_list = client.get("/trading-engine/api/strategies")
    assert r_list.status_code == 200
    by_file = {s["filename"]: s for s in r_list.get_json()["data"]["strategies"]}
    assert "ema_crossover.py" in by_file and by_file["ema_crossover.py"]["builtin"] is True
    assert "my_rsi_edge.py" in by_file and by_file["my_rsi_edge.py"]["builtin"] is False
    assert by_file["my_rsi_edge.py"]["symbols"] == ["RELIANCE", "TCS"]

    # Update custom strategy enabled flag & code
    r_upd = client.put(
        "/trading-engine/api/strategies/my_rsi_edge.py",
        json={"enabled": False},
    )
    assert r_upd.status_code == 200
    assert r_upd.get_json()["data"]["strategy"]["config"]["enabled"] is False

    # Built-in strategy cannot be overwritten or deleted
    assert (
        client.put(
            "/trading-engine/api/strategies/ema_crossover.py", json={"enabled": False}
        ).status_code
        == 403
    )
    assert client.delete("/trading-engine/api/strategies/ema_crossover.py").status_code == 403

    # Delete custom strategy removes file and YAML section
    r_del = client.delete("/trading-engine/api/strategies/my_rsi_edge.py")
    assert r_del.status_code == 200
    assert not (strat_dir / "my_rsi_edge.py").exists()
