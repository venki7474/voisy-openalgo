"""Managed process lifecycle, configuration, and log reader for TradingEngine.

Lets a trader configure, start, stop, restart, and monitor TradingEngine
processes directly inside OpenAlgo — without running a separate terminal or
relying solely on Telegram.

Supported processes (fixed allowlist; no arbitrary command execution):

- ``service_runner``: Continuous TradingEngine service (``service_runner.py``)
  with market-hours scheduler, CNC/Swing/MIS task manager, catalyst scanner,
  FastAPI control API, and optional Telegram/SLM assistants.
- ``orchestrator``: Multi-strategy trading loop (``main.py``) running
  ``ema_crossover``, ``basket_momentum``, ``vwap_breakout`` and
  ``liquidity_sweep``.
- ``backtest_ema``: Adaptive multi-interval EMA backtest (``backtest_runner.py``).
- ``backtest_swing``: Swing Momentum Daily+1h backtest (``swing_backtest_runner.py``).

Runtime invariants followed here:

- **FD hygiene**: Every child process writes stdout+stderr to a dedicated file
  under ``log/trading_engine/`` (never ``PIPE``), and the parent closes its
  handle immediately after ``Popen`` so no file descriptor is pinned.
- **Eventlet & gthread safety**: Uses ``utils.real_threading.RLock`` for brief
  in-memory bookkeeping and polls ``Popen.poll()`` with ``time.sleep(0.1)``
  instead of blocking C-level ``Popen.wait(timeout=...)``.
- **Ordered shutdown**: Registers an early shutdown hook and ``atexit``
  backstop so stopping OpenAlgo stops every managed TradingEngine child.
"""

from __future__ import annotations

import ast
import atexit
import json
import os
import platform
import re
import secrets
import shutil
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from utils import real_threading
from utils.logging import get_logger
from utils.shutdown import register_shutdown_hook

logger = get_logger(__name__)

IS_WINDOWS = platform.system() == "Windows"
REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_FILE = REPO_ROOT / "db" / "trading_engine_config.json"
DEFAULT_LOG_DIR = REPO_ROOT / "log" / "trading_engine"
BUNDLED_ENGINE_DIR = REPO_ROOT / "trading_engine"
DEFAULT_MANAGED_PORT = 8788

_STRATEGY_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{1,48}$")

BUILTIN_STRATEGY_FILES: dict[str, dict[str, Any]] = {
    "ema_crossover.py": {
        "key": "ema_crossover",
        "label": "EMA 9/21 Crossover",
        "products": ["CNC", "MIS"],
        "supports_tasks": True,
        "supports_orchestrator": True,
    },
    "swing_momentum.py": {
        "key": "swing_momentum",
        "label": "Swing Momentum (Daily + 1h)",
        "products": ["CNC"],
        "supports_tasks": True,
        "supports_orchestrator": True,
    },
    "basket_momentum.py": {
        "key": "basket_momentum",
        "label": "Heavyweight Basket Momentum",
        "products": ["MIS", "NRML"],
        "supports_tasks": False,
        "supports_orchestrator": True,
    },
    "vwap_breakout.py": {
        "key": "vwap_breakout",
        "label": "Anchored VWAP Breakout",
        "products": ["MIS", "CNC"],
        "supports_tasks": True,
        "supports_orchestrator": True,
    },
    "liquidity_sweep.py": {
        "key": "liquidity_sweep",
        "label": "Liquidity Sweep & Absorption",
        "products": ["MIS", "CNC"],
        "supports_tasks": True,
        "supports_orchestrator": True,
    },
}

PROCESS_SPECS: dict[str, dict[str, Any]] = {
    "service_runner": {
        "id": "service_runner",
        "name": "Trading Engine Service",
        "script": "service_runner.py",
        "kind": "service",
        "description": (
            "Continuous CNC, Swing Momentum, and MIS task runner with 09:00-16:00 IST "
            "scheduler, catalyst scanner, FastAPI control API, and optional Telegram bot."
        ),
    },
    "orchestrator": {
        "id": "orchestrator",
        "name": "Multi-Strategy Loop",
        "script": "main.py",
        "kind": "service",
        "description": (
            "Unified loop running EMA Crossover, Nifty Heavyweight Basket Momentum, "
            "VWAP Breakout, and Liquidity Sweep strategies."
        ),
    },
    "backtest_ema": {
        "id": "backtest_ema",
        "name": "EMA Backtest Runner",
        "script": "backtest_runner.py",
        "kind": "job",
        "description": "Multi-interval adaptive EMA 9/21 backtest with statutory charge accounting.",
    },
    "backtest_swing": {
        "id": "backtest_swing",
        "name": "Swing Backtest Runner",
        "script": "swing_backtest_runner.py",
        "kind": "job",
        "description": "Daily trend + 1h pullback Swing Momentum backtest across NSE stocks.",
    },
}

VALID_ORCHESTRATOR_STRATEGIES = frozenset(
    {
        "ema_crossover",
        "basket_momentum",
        "vwap_breakout",
        "liquidity_sweep",
    }
)

_LOCK = real_threading.RLock()
_PROCESSES: dict[str, dict[str, Any]] = {}
_SHUTDOWN_REGISTERED = False


class ProcessManagerError(Exception):
    """Actionable error surfaced to the Trading Engine UI."""

    def __init__(
        self, message: str, *, status_code: int = 400, code: str = "process_error"
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


# ---------------------------------------------------------------------------
# Paths & auto-discovery
# ---------------------------------------------------------------------------


def _config_file() -> Path:
    override = os.getenv("TRADING_ENGINE_CONFIG_FILE", "").strip()
    return Path(override) if override else DEFAULT_CONFIG_FILE


def _log_dir() -> Path:
    override = os.getenv("TRADING_ENGINE_LOG_DIR", "").strip()
    return Path(override) if override else DEFAULT_LOG_DIR


def _discover_engine_dir() -> str:
    env_dir = os.getenv("TRADING_ENGINE_DIR", "").strip().strip("'\"")
    if env_dir and Path(env_dir).is_dir():
        return str(Path(env_dir).resolve())

    # Prefer the bundled trading_engine/ inside OpenAlgo first so OpenAlgo is self-contained
    candidates = [
        BUNDLED_ENGINE_DIR,
        REPO_ROOT.parent / "TradingEngine",
    ]
    for cand in candidates:
        if cand.is_dir() and (cand / "service_runner.py").is_file():
            return str(cand.resolve())
    return ""


def _default_openalgo_host() -> str:
    host = os.getenv("HOST_SERVER", "").strip().strip("'\"")
    if host and host.startswith(("http://", "https://")):
        return host.rstrip("/")
    port = os.getenv("FLASK_PORT", "5000").strip().strip("'\"") or "5000"
    return f"http://127.0.0.1:{port}"


def _default_runtime_config() -> dict[str, Any]:
    env_url = os.getenv("TRADING_ENGINE_URL", "").strip().strip("'\"").rstrip("/")
    env_token = os.getenv("TRADING_ENGINE_API_TOKEN", "").strip().strip("'\"")
    discovered_dir = _discover_engine_dir()
    mode = "external" if (env_url and not discovered_dir) else "managed"
    return {
        "connection_mode": mode,  # "managed" | "external"
        "engine_dir": discovered_dir,
        "external_url": env_url,
        "execution_mode": "dry_run",  # "dry_run" | "live"
        "api_host": "127.0.0.1",
        "api_port": DEFAULT_MANAGED_PORT,
        "engine_api_token": env_token or secrets.token_hex(24),
        "openalgo_host": _default_openalgo_host(),
        "use_openalgo_session_key": True,
        "openalgo_api_key": "",
        "log_level": "INFO",
        "telegram_enabled": False,
        "telegram_bot_token": "",
        "telegram_allowed_chat_ids": "",
        "telegram_default_chat_id": "",
        "slm_enabled": False,
        "ollama_host": "http://localhost:11434",
        "slm_model": "qwen2.5:1.5b",
    }


def _load_raw_config() -> dict[str, Any]:
    defaults = _default_runtime_config()
    cfg_path = _config_file()
    if not cfg_path.is_file():
        return defaults
    try:
        stored = json.loads(cfg_path.read_text(encoding="utf-8"))
        if isinstance(stored, dict):
            defaults.update(stored)
    except Exception:
        logger.exception("Could not read Trading Engine config file %s", cfg_path)
    if not defaults.get("engine_dir"):
        defaults["engine_dir"] = _discover_engine_dir()
    if not defaults.get("engine_api_token"):
        defaults["engine_api_token"] = secrets.token_hex(24)
    return defaults


def _save_raw_config(cfg: dict[str, Any]) -> None:
    cfg_path = _config_file()
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = cfg_path.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(cfg, indent=2, sort_keys=True), encoding="utf-8")
    if not IS_WINDOWS:
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
    os.replace(tmp_path, cfg_path)


def validate_engine_dir(path_str: str) -> dict[str, Any]:
    """Check whether `path_str` is a usable TradingEngine repository."""
    raw = (path_str or "").strip()
    if not raw:
        return {
            "valid": False,
            "path": "",
            "has_service_runner": False,
            "has_settings_yaml": False,
            "python_executable": None,
            "reason": "Set the folder path to your TradingEngine repository.",
        }
    p = Path(raw).expanduser()
    if not p.is_dir():
        return {
            "valid": False,
            "path": str(p),
            "has_service_runner": False,
            "has_settings_yaml": False,
            "python_executable": None,
            "reason": f"Folder not found: {p}",
        }
    resolved = p.resolve()
    has_service = (resolved / "service_runner.py").is_file()
    has_yaml = (resolved / "config" / "settings.yaml").is_file()
    py_exe = _resolve_python_executable(resolved)
    valid = has_service and has_yaml
    reason = ""
    if not has_service:
        reason = "service_runner.py was not found in that folder."
    elif not has_yaml:
        reason = "config/settings.yaml was not found in that folder."
    return {
        "valid": valid,
        "path": str(resolved),
        "has_service_runner": has_service,
        "has_settings_yaml": has_yaml,
        "python_executable": py_exe,
        "reason": reason,
    }


def _resolve_python_executable(engine_dir: Path) -> str:
    """Use OpenAlgo's own interpreter for the bundled engine; otherwise prefer engine's .venv."""
    try:
        if BUNDLED_ENGINE_DIR.is_dir() and engine_dir.resolve() == BUNDLED_ENGINE_DIR.resolve():
            return sys.executable
    except OSError:
        pass
    candidates = (
        [
            engine_dir / ".venv" / "Scripts" / "python.exe",
            engine_dir / "venv" / "Scripts" / "python.exe",
        ]
        if IS_WINDOWS
        else [engine_dir / ".venv" / "bin" / "python", engine_dir / "venv" / "bin" / "python"]
    )
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    uv_bin = shutil.which("uv")
    if uv_bin:
        return uv_bin
    return sys.executable


# ---------------------------------------------------------------------------
# Public config API (safe for UI — never leaks secrets)
# ---------------------------------------------------------------------------


def get_runtime_config() -> dict[str, Any]:
    """Return runtime configuration with secrets masked as booleans."""
    with _LOCK:
        cfg = _load_raw_config()
    validation = validate_engine_dir(cfg.get("engine_dir", ""))
    return {
        "connection_mode": cfg["connection_mode"],
        "engine_dir": cfg["engine_dir"],
        "engine_dir_valid": validation["valid"],
        "engine_dir_reason": validation["reason"],
        "python_executable": validation["python_executable"],
        "external_url": cfg["external_url"],
        "execution_mode": cfg["execution_mode"],
        "api_host": cfg["api_host"],
        "api_port": int(cfg["api_port"]),
        "has_engine_api_token": bool(cfg.get("engine_api_token")),
        "openalgo_host": cfg["openalgo_host"],
        "use_openalgo_session_key": bool(cfg.get("use_openalgo_session_key", True)),
        "has_openalgo_api_key": bool(cfg.get("openalgo_api_key")),
        "log_level": cfg.get("log_level", "INFO"),
        "telegram_enabled": bool(cfg.get("telegram_enabled", False)),
        "has_telegram_bot_token": bool(cfg.get("telegram_bot_token")),
        "telegram_allowed_chat_ids": cfg.get("telegram_allowed_chat_ids", ""),
        "telegram_default_chat_id": cfg.get("telegram_default_chat_id", ""),
        "slm_enabled": bool(cfg.get("slm_enabled", False)),
        "ollama_host": cfg.get("ollama_host", "http://localhost:11434"),
        "slm_model": cfg.get("slm_model", "qwen2.5:1.5b"),
        "active_control_url": get_active_connection()[0],
    }


def update_runtime_config(updates: dict[str, Any]) -> dict[str, Any]:
    """Validate and persist runtime configuration updates from the UI."""
    with _LOCK:
        cfg = _load_raw_config()

        if "connection_mode" in updates:
            mode = str(updates["connection_mode"]).strip().lower()
            if mode not in {"managed", "external"}:
                raise ProcessManagerError("Connection mode must be managed or external.")
            cfg["connection_mode"] = mode

        if "engine_dir" in updates:
            raw_dir = str(updates["engine_dir"] or "").strip()
            if raw_dir:
                check = validate_engine_dir(raw_dir)
                if not check["valid"]:
                    raise ProcessManagerError(check["reason"] or "Invalid TradingEngine folder.")
                cfg["engine_dir"] = check["path"]
            else:
                cfg["engine_dir"] = ""

        if "external_url" in updates:
            ext = str(updates["external_url"] or "").strip().rstrip("/")
            if ext and not ext.startswith(("http://", "https://")):
                raise ProcessManagerError("External URL must start with http:// or https://.")
            cfg["external_url"] = ext

        if "execution_mode" in updates:
            ex_mode = str(updates["execution_mode"]).strip().lower()
            if ex_mode not in {"dry_run", "live"}:
                raise ProcessManagerError("Execution mode must be dry_run or live.")
            cfg["execution_mode"] = ex_mode

        if "api_host" in updates:
            host = str(updates["api_host"] or "127.0.0.1").strip()
            if host not in {"127.0.0.1", "0.0.0.0", "localhost"}:
                raise ProcessManagerError(
                    "Control API host must be 127.0.0.1, localhost, or 0.0.0.0."
                )
            cfg["api_host"] = host

        if "api_port" in updates:
            try:
                port = int(updates["api_port"])
            except (TypeError, ValueError) as exc:
                raise ProcessManagerError(
                    "Control API port must be a number between 1024 and 65535."
                ) from exc
            if not (1024 <= port <= 65535):
                raise ProcessManagerError("Control API port must be between 1024 and 65535.")
            cfg["api_port"] = port

        if "openalgo_host" in updates:
            oa_host = str(updates["openalgo_host"] or "").strip().rstrip("/")
            if oa_host and not oa_host.startswith(("http://", "https://")):
                raise ProcessManagerError("OpenAlgo host must start with http:// or https://.")
            cfg["openalgo_host"] = oa_host or _default_openalgo_host()

        if "use_openalgo_session_key" in updates:
            cfg["use_openalgo_session_key"] = bool(updates["use_openalgo_session_key"])

        if "log_level" in updates:
            lvl = str(updates["log_level"] or "INFO").strip().upper()
            if lvl not in {"DEBUG", "INFO", "WARNING", "ERROR"}:
                raise ProcessManagerError("Log level must be DEBUG, INFO, WARNING, or ERROR.")
            cfg["log_level"] = lvl

        if "telegram_enabled" in updates:
            cfg["telegram_enabled"] = bool(updates["telegram_enabled"])
        if "telegram_allowed_chat_ids" in updates:
            cfg["telegram_allowed_chat_ids"] = str(
                updates["telegram_allowed_chat_ids"] or ""
            ).strip()
        if "telegram_default_chat_id" in updates:
            cfg["telegram_default_chat_id"] = str(updates["telegram_default_chat_id"] or "").strip()

        if "slm_enabled" in updates:
            cfg["slm_enabled"] = bool(updates["slm_enabled"])
        if "ollama_host" in updates:
            cfg["ollama_host"] = str(updates["ollama_host"] or "http://localhost:11434").strip()
        if "slm_model" in updates:
            cfg["slm_model"] = str(updates["slm_model"] or "qwen2.5:1.5b").strip()

        # Secret fields: non-empty string updates; explicit clear_* flag clears; omitted/empty keeps existing
        if updates.get("clear_openalgo_api_key"):
            cfg["openalgo_api_key"] = ""
        elif updates.get("openalgo_api_key"):
            cfg["openalgo_api_key"] = str(updates["openalgo_api_key"]).strip()

        if updates.get("clear_telegram_bot_token"):
            cfg["telegram_bot_token"] = ""
        elif updates.get("telegram_bot_token"):
            cfg["telegram_bot_token"] = str(updates["telegram_bot_token"]).strip()

        if updates.get("regenerate_engine_api_token"):
            cfg["engine_api_token"] = secrets.token_hex(24)
        elif updates.get("clear_engine_api_token"):
            cfg["engine_api_token"] = ""
        elif updates.get("engine_api_token"):
            cfg["engine_api_token"] = str(updates["engine_api_token"]).strip()

        _save_raw_config(cfg)

    return get_runtime_config()


def get_active_connection() -> tuple[str, str]:
    """Resolve the (base_url, api_token) that `trading_engine_service` should call.

    Precedence:
    1. Explicit `TRADING_ENGINE_URL` environment variable when no saved UI config
       exists, or when the saved config is in ``external`` mode without a custom URL.
    2. In ``managed`` mode: ``http://127.0.0.1:<api_port>`` with the saved
       ``engine_api_token``.
    3. In ``external`` mode: saved ``external_url`` (falling back to
       ``TRADING_ENGINE_URL``) with saved ``engine_api_token`` (or env token).
    """
    env_url = os.getenv("TRADING_ENGINE_URL", "").strip().strip("'\"").rstrip("/")
    env_token = os.getenv("TRADING_ENGINE_API_TOKEN", "").strip().strip("'\"")

    cfg_path = _config_file()
    if not cfg_path.is_file():
        if env_url:
            return env_url, env_token
        cfg = _load_raw_config()
        if cfg["connection_mode"] == "managed" and cfg.get("engine_dir"):
            return f"http://127.0.0.1:{int(cfg['api_port'])}", str(cfg.get("engine_api_token", ""))
        return "", ""

    with _LOCK:
        cfg = _load_raw_config()

    if cfg.get("connection_mode") == "external":
        url = (cfg.get("external_url") or env_url or "").strip().rstrip("/")
        token = (cfg.get("engine_api_token") or env_token or "").strip()
        return url, token

    # Managed local service
    port = int(cfg.get("api_port") or 8787)
    token = str(cfg.get("engine_api_token") or "").strip()
    return f"http://127.0.0.1:{port}", token


# ---------------------------------------------------------------------------
# TradingEngine settings.yaml reader / writer
# ---------------------------------------------------------------------------


def _settings_yaml_path() -> Path:
    cfg = _load_raw_config()
    check = validate_engine_dir(cfg.get("engine_dir", ""))
    if not check["valid"]:
        raise ProcessManagerError(
            check["reason"] or "Configure a valid TradingEngine directory first.",
            status_code=400,
            code="invalid_engine_dir",
        )
    return Path(check["path"]) / "config" / "settings.yaml"


def get_engine_settings_yaml() -> dict[str, Any]:
    """Read TradingEngine's `config/settings.yaml` as both raw text and parsed dict."""
    yaml_path = _settings_yaml_path()
    raw = yaml_path.read_text(encoding="utf-8")
    parsed = yaml.safe_load(raw) or {}
    if not isinstance(parsed, dict):
        parsed = {}
    return {
        "path": str(yaml_path),
        "raw_yaml": raw,
        "parsed": parsed,
    }


def save_engine_settings_yaml(
    *,
    raw_yaml: str | None = None,
    patch: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate and atomically update TradingEngine's `config/settings.yaml`.

    Accepts either a full ``raw_yaml`` string or a structured ``patch`` dict
    (with optional top-level ``service``, ``risk``, ``premarket_scanner``,
    ``engine`` dictionaries merged into the existing YAML).
    """
    yaml_path = _settings_yaml_path()

    if raw_yaml is not None:
        try:
            parsed = yaml.safe_load(raw_yaml)
        except yaml.YAMLError as exc:
            raise ProcessManagerError(
                f"YAML syntax error in settings.yaml: {exc}",
                status_code=400,
                code="invalid_yaml",
            ) from exc
        if not isinstance(parsed, dict):
            raise ProcessManagerError(
                "settings.yaml must contain a top-level YAML mapping.",
                status_code=400,
                code="invalid_yaml",
            )
        text_to_write = raw_yaml if raw_yaml.endswith("\n") else f"{raw_yaml}\n"
    elif patch is not None:
        current_raw = yaml_path.read_text(encoding="utf-8")
        parsed = yaml.safe_load(current_raw) or {}
        if not isinstance(parsed, dict):
            parsed = {}
        allowed_sections = ("engine", "service", "risk", "premarket_scanner", "market_hours")
        for section in allowed_sections:
            if section in patch and isinstance(patch[section], dict):
                existing = parsed.get(section)
                if not isinstance(existing, dict):
                    existing = {}
                existing.update(patch[section])
                parsed[section] = existing
        text_to_write = yaml.safe_dump(parsed, sort_keys=False, allow_unicode=True)
    else:
        raise ProcessManagerError("Provide either raw_yaml or structured settings to save.")

    tmp_path = yaml_path.with_suffix(".yaml.tmp")
    tmp_path.write_text(text_to_write, encoding="utf-8")
    os.replace(tmp_path, yaml_path)
    return {
        "path": str(yaml_path),
        "raw_yaml": text_to_write,
        "parsed": parsed,
        "message": "Saved settings.yaml. Restart the Trading Engine service for changes to take effect.",
    }


# ---------------------------------------------------------------------------
# Subprocess management (FD-safe & eventlet/gthread-safe)
# ---------------------------------------------------------------------------


def _ensure_shutdown_hook() -> None:
    global _SHUTDOWN_REGISTERED
    if _SHUTDOWN_REGISTERED:
        return
    _SHUTDOWN_REGISTERED = True
    atexit.register(stop_all_processes)
    try:
        register_shutdown_hook(
            stop_all_processes,
            name="trading-engine-processes",
            budget_s=10.0,
            early=True,
        )
    except Exception:
        logger.debug("Could not register Trading Engine shutdown hook")


def _wait_for_exit_cooperative(proc: subprocess.Popen[Any], timeout: float) -> bool:
    if proc.poll() is not None:
        return True
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(0.1)
        if proc.poll() is not None:
            return True
    return proc.poll() is not None


def _terminate_process_safely(proc: subprocess.Popen[Any], pid: int, timeout: float = 5.0) -> bool:
    try:
        if IS_WINDOWS:
            proc.terminate()
            if _wait_for_exit_cooperative(proc, timeout):
                return True
            killer = subprocess.Popen(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                _wait_for_exit_cooperative(killer, 2.0)
            finally:
                if killer.poll() is None:
                    killer.kill()
                    killer.poll()
            return _wait_for_exit_cooperative(proc, 2.0)

        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
        except OSError:
            proc.terminate()

        if _wait_for_exit_cooperative(proc, timeout):
            return True

        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except OSError:
            proc.kill()

        return _wait_for_exit_cooperative(proc, 2.0)
    except Exception:
        logger.exception("Error terminating Trading Engine process pid=%s", pid)
        return proc.poll() is not None


def _log_file_for(process_id: str) -> Path:
    log_dir = _log_dir()
    log_dir.mkdir(parents=True, exist_ok=True)
    return log_dir / f"{process_id}.log"


def _build_command(
    process_id: str,
    engine_dir: Path,
    cfg: dict[str, Any],
    options: dict[str, Any],
) -> tuple[list[str], str]:
    spec = PROCESS_SPECS[process_id]
    script = spec["script"]
    py_exe = _resolve_python_executable(engine_dir)

    if Path(py_exe).name.lower().startswith("uv"):
        base_cmd = [py_exe, "run", "--no-sync", "python", "-u", script]
    else:
        base_cmd = [py_exe, "-u", script]

    exec_mode = str(options.get("execution_mode") or cfg.get("execution_mode") or "dry_run").lower()
    if exec_mode not in {"dry_run", "live"}:
        raise ProcessManagerError("Execution mode must be dry_run or live.")

    args: list[str] = []
    if process_id == "service_runner":
        args.append("--live" if exec_mode == "live" else "--dry-run")
        args.extend(["--host", str(cfg.get("api_host") or "127.0.0.1")])
        args.extend(["--port", str(int(cfg.get("api_port") or 8787))])
    elif process_id == "orchestrator":
        args.append("--live" if exec_mode == "live" else "--dry-run")
        if options.get("intraday"):
            args.append("--intraday")
        if options.get("once"):
            args.append("--once")
        if options.get("ignore_market_hours"):
            args.append("--ignore-market-hours")
        strategies = options.get("strategies")
        if isinstance(strategies, list) and strategies:
            cleaned_strats = [str(s).strip().lower() for s in strategies if str(s).strip()]
            invalid = [s for s in cleaned_strats if not _STRATEGY_KEY_RE.match(s)]
            if invalid:
                raise ProcessManagerError(f"Invalid strategy name(s): {', '.join(invalid)}.")
            args.append("--strategy")
            args.extend(cleaned_strats)
        symbols = options.get("symbols")
        if isinstance(symbols, list) and symbols:
            cleaned_syms = [str(s).strip().upper() for s in symbols if str(s).strip()]
            args.append("--symbols")
            args.extend(cleaned_syms)
    elif process_id == "backtest_ema":
        weeks = int(options.get("weeks") or 12)
        if not (1 <= weeks <= 104):
            raise ProcessManagerError("Weeks must be between 1 and 104.")
        args.extend(["--weeks", str(weeks)])
        if options.get("lookback"):
            lookback = int(options["lookback"])
            if not (10 <= lookback <= 1000):
                raise ProcessManagerError("Lookback days must be between 10 and 1000.")
            args.extend(["--lookback", str(lookback)])
        if options.get("intraday"):
            args.append("--intraday")
        symbols = options.get("symbols")
        if isinstance(symbols, list) and symbols:
            args.append("--symbols")
            args.extend([str(s).strip().upper() for s in symbols if str(s).strip()])
    elif process_id == "backtest_swing":
        weeks = int(options.get("weeks") or 54)
        if not (1 <= weeks <= 104):
            raise ProcessManagerError("Weeks must be between 1 and 104.")
        args.extend(["--weeks", str(weeks)])
        symbols = options.get("symbols")
        if isinstance(symbols, list) and symbols:
            args.append("--symbols")
            args.extend([str(s).strip().upper() for s in symbols if str(s).strip()])

    cmd = base_cmd + args
    summary = " ".join([script, *args])
    return cmd, summary


def _build_env(
    cfg: dict[str, Any], options: dict[str, Any], session_api_key: str | None
) -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    env["TZ"] = "Asia/Kolkata"
    env["LOG_LEVEL"] = str(cfg.get("log_level") or "INFO")

    exec_mode = str(options.get("execution_mode") or cfg.get("execution_mode") or "dry_run").lower()
    env["DRY_RUN"] = "false" if exec_mode == "live" else "true"
    env["OPENALGO_HOST"] = str(cfg.get("openalgo_host") or _default_openalgo_host())

    api_key = ""
    if cfg.get("use_openalgo_session_key", True) and session_api_key:
        api_key = session_api_key
    elif cfg.get("openalgo_api_key"):
        api_key = str(cfg["openalgo_api_key"])
    if api_key:
        env["OPENALGO_APIKEY"] = api_key

    env["API_HOST"] = str(cfg.get("api_host") or "127.0.0.1")
    env["API_PORT"] = str(int(cfg.get("api_port") or 8787))
    if cfg.get("engine_api_token"):
        env["ENGINE_API_TOKEN"] = str(cfg["engine_api_token"])
    else:
        env.pop("ENGINE_API_TOKEN", None)

    if cfg.get("telegram_enabled") and cfg.get("telegram_bot_token"):
        env["TELEGRAM_BOT_TOKEN"] = str(cfg["telegram_bot_token"])
        env["TELEGRAM_ALLOWED_CHAT_IDS"] = str(cfg.get("telegram_allowed_chat_ids") or "")
        env["TELEGRAM_DEFAULT_CHAT_ID"] = str(cfg.get("telegram_default_chat_id") or "")
    else:
        # Explicitly blank out so TradingEngine's own .env doesn't accidentally spawn a bot when disabled here
        env["TELEGRAM_BOT_TOKEN"] = ""

    env["SLM_ENABLED"] = "true" if cfg.get("slm_enabled") else "false"
    if cfg.get("ollama_host"):
        env["OLLAMA_HOST"] = str(cfg["ollama_host"])
    if cfg.get("slm_model"):
        env["SLM_MODEL"] = str(cfg["slm_model"])

    return env


def _snapshot_process(process_id: str) -> dict[str, Any]:
    spec = PROCESS_SPECS[process_id]
    log_path = _log_file_for(process_id)
    log_bytes = log_path.stat().st_size if log_path.is_file() else 0

    entry = _PROCESSES.get(process_id)
    if not entry:
        return {
            "id": spec["id"],
            "name": spec["name"],
            "script": spec["script"],
            "kind": spec["kind"],
            "description": spec["description"],
            "status": "stopped",
            "pid": None,
            "started_at": None,
            "stopped_at": None,
            "uptime_seconds": 0,
            "exit_code": None,
            "execution_mode": None,
            "command_summary": None,
            "log_size_bytes": log_bytes,
        }

    proc: subprocess.Popen[Any] = entry["process"]
    rc = proc.poll()
    if rc is None:
        status = "running"
        uptime = max(0, int((datetime.now(UTC) - entry["started_at_dt"]).total_seconds()))
        stopped_at = None
    else:
        if entry.get("stopped_at") is None:
            entry["stopped_at"] = datetime.now(UTC).isoformat()
            entry["exit_code"] = rc
        status = (
            "stopped" if entry.get("stopped_by_user") else ("completed" if rc == 0 else "exited")
        )
        uptime = 0
        stopped_at = entry["stopped_at"]

    return {
        "id": spec["id"],
        "name": spec["name"],
        "script": spec["script"],
        "kind": spec["kind"],
        "description": spec["description"],
        "status": status,
        "pid": entry["pid"] if rc is None else None,
        "started_at": entry["started_at"],
        "stopped_at": stopped_at,
        "uptime_seconds": uptime,
        "exit_code": rc if rc is not None else entry.get("exit_code"),
        "execution_mode": entry.get("execution_mode"),
        "command_summary": entry.get("command_summary"),
        "log_size_bytes": log_bytes,
    }


def list_processes() -> list[dict[str, Any]]:
    """Return live status snapshots for all four TradingEngine processes."""
    with _LOCK:
        return [_snapshot_process(pid) for pid in PROCESS_SPECS]


def start_process(
    process_id: str,
    options: dict[str, Any] | None = None,
    *,
    session_api_key: str | None = None,
) -> dict[str, Any]:
    """Start one of the allowlisted TradingEngine processes."""
    if process_id not in PROCESS_SPECS:
        raise ProcessManagerError(f"Unknown process: {process_id}.", status_code=404)

    _ensure_shutdown_hook()
    opts = options or {}

    with _LOCK:
        existing = _PROCESSES.get(process_id)
        if existing and existing["process"].poll() is None:
            raise ProcessManagerError(
                f"{PROCESS_SPECS[process_id]['name']} is already running (PID {existing['pid']}).",
                status_code=409,
                code="already_running",
            )
        cfg = _load_raw_config()
        check = validate_engine_dir(cfg.get("engine_dir", ""))
        if not check["valid"]:
            raise ProcessManagerError(
                check["reason"]
                or "Configure a valid TradingEngine folder in the Configuration tab first.",
                status_code=400,
                code="invalid_engine_dir",
            )
        engine_dir = Path(check["path"])
        cmd, summary = _build_command(process_id, engine_dir, cfg, opts)
        env = _build_env(cfg, opts, session_api_key)
        exec_mode = str(
            opts.get("execution_mode") or cfg.get("execution_mode") or "dry_run"
        ).lower()

        # Persist config on first managed launch so the auto-generated API token is stable across bridge calls
        if not _config_file().is_file():
            _save_raw_config(cfg)

        log_path = _log_file_for(process_id)
        try:
            log_handle = open(log_path, "a", encoding="utf-8", buffering=1)
        except OSError as exc:
            raise ProcessManagerError(
                f"Could not open log file {log_path}: {exc}", status_code=500
            ) from exc

        now_utc = datetime.now(UTC)
        log_handle.write(
            f"\n=== {PROCESS_SPECS[process_id]['name']} started at {now_utc.isoformat()} ({summary}) ===\n"
        )
        log_handle.flush()

        popen_kwargs: dict[str, Any] = {
            "cwd": str(engine_dir),
            "env": env,
            "stdout": log_handle,
            "stderr": subprocess.STDOUT,
            "stdin": subprocess.DEVNULL,
        }
        if IS_WINDOWS:
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            popen_kwargs["start_new_session"] = True

        try:
            proc = subprocess.Popen(cmd, **popen_kwargs)
        except OSError as exc:
            log_handle.close()
            logger.exception("Failed to launch Trading Engine process %s", process_id)
            raise ProcessManagerError(
                f"Could not launch {PROCESS_SPECS[process_id]['name']}: {exc}",
                status_code=500,
            ) from exc

        # Close parent-side fd immediately; child owns its inherited fd.
        try:
            log_handle.close()
        except OSError:
            pass

        _PROCESSES[process_id] = {
            "process": proc,
            "pid": proc.pid,
            "started_at": now_utc.isoformat(),
            "started_at_dt": now_utc,
            "stopped_at": None,
            "exit_code": None,
            "stopped_by_user": False,
            "execution_mode": exec_mode,
            "command_summary": summary,
        }
        snapshot = _snapshot_process(process_id)

    logger.info(
        "Started Trading Engine process %s (pid=%s, cmd=%s)", process_id, snapshot["pid"], summary
    )
    return {
        "message": f"Started {PROCESS_SPECS[process_id]['name']} (PID {snapshot['pid']}).",
        "process": snapshot,
    }


def stop_process(process_id: str, timeout: float = 5.0) -> dict[str, Any]:
    """Stop a running TradingEngine process cooperatively."""
    if process_id not in PROCESS_SPECS:
        raise ProcessManagerError(f"Unknown process: {process_id}.", status_code=404)

    with _LOCK:
        entry = _PROCESSES.get(process_id)
        if not entry or entry["process"].poll() is not None:
            snapshot = _snapshot_process(process_id)
            return {
                "message": f"{PROCESS_SPECS[process_id]['name']} is not running.",
                "process": snapshot,
            }
        proc = entry["process"]
        pid = entry["pid"]
        entry["stopped_by_user"] = True

    exited = _terminate_process_safely(proc, pid, timeout=timeout)
    with _LOCK:
        entry["stopped_at"] = datetime.now(UTC).isoformat()
        entry["exit_code"] = proc.poll()
        snapshot = _snapshot_process(process_id)

    logger.info("Stopped Trading Engine process %s (pid=%s, exited=%s)", process_id, pid, exited)
    return {
        "message": (
            f"Stopped {PROCESS_SPECS[process_id]['name']}."
            if exited
            else f"Sent stop signal to {PROCESS_SPECS[process_id]['name']}, still shutting down."
        ),
        "process": snapshot,
    }


def restart_process(
    process_id: str,
    options: dict[str, Any] | None = None,
    *,
    session_api_key: str | None = None,
) -> dict[str, Any]:
    """Stop (if running) and start a TradingEngine process."""
    if process_id not in PROCESS_SPECS:
        raise ProcessManagerError(f"Unknown process: {process_id}.", status_code=404)
    stop_process(process_id)
    res = start_process(process_id, options=options, session_api_key=session_api_key)
    res["message"] = f"Restarted {PROCESS_SPECS[process_id]['name']} (PID {res['process']['pid']})."
    return res


def stop_all_processes() -> None:
    """Stop every managed TradingEngine child on OpenAlgo shutdown."""
    with _LOCK:
        running = [
            (pid_key, entry["process"], entry["pid"])
            for pid_key, entry in _PROCESSES.items()
            if entry["process"].poll() is None
        ]
    for pid_key, proc, pid in running:
        try:
            _terminate_process_safely(proc, pid, timeout=4.0)
            logger.info("Shutdown stopped Trading Engine process %s (pid=%s)", pid_key, pid)
        except Exception:
            logger.debug("Shutdown cleanup warning for %s", pid_key)


# ---------------------------------------------------------------------------
# Process logs
# ---------------------------------------------------------------------------


def get_process_logs(process_id: str, lines: int = 300) -> dict[str, Any]:
    """Return the last `lines` lines from a process's log file."""
    if process_id not in PROCESS_SPECS:
        raise ProcessManagerError(f"Unknown process: {process_id}.", status_code=404)

    clamped = max(10, min(2000, int(lines)))
    log_path = _log_file_for(process_id)
    if not log_path.is_file():
        return {
            "process_id": process_id,
            "log_file": str(log_path),
            "size_bytes": 0,
            "lines": [],
            "content": "",
        }

    size = log_path.stat().st_size
    # Read at most the tail 512 KB so huge logs never blow up memory
    max_bytes = 512 * 1024
    with open(log_path, "rb") as fh:
        if size > max_bytes:
            fh.seek(size - max_bytes)
        raw = fh.read().decode("utf-8", errors="replace")

    all_lines = raw.splitlines()
    tail = all_lines[-clamped:]
    return {
        "process_id": process_id,
        "log_file": str(log_path),
        "size_bytes": size,
        "lines": tail,
        "content": "\n".join(tail),
    }


def clear_process_logs(process_id: str) -> dict[str, Any]:
    """Truncate a process's log file."""
    if process_id not in PROCESS_SPECS:
        raise ProcessManagerError(f"Unknown process: {process_id}.", status_code=404)
    log_path = _log_file_for(process_id)
    log_path.write_text("", encoding="utf-8")
    return {
        "process_id": process_id,
        "message": f"Cleared log for {PROCESS_SPECS[process_id]['name']}.",
    }


# ---------------------------------------------------------------------------
# Strategy library management (list, validate, create, edit, delete, templates)
# ---------------------------------------------------------------------------


def _strategies_dir() -> Path:
    cfg = _load_raw_config()
    check = validate_engine_dir(cfg.get("engine_dir", ""))
    if not check["valid"]:
        raise ProcessManagerError(
            check["reason"] or "Configure a valid TradingEngine folder first.",
            status_code=400,
            code="invalid_engine_dir",
        )
    strat_dir = Path(check["path"]) / "strategies"
    strat_dir.mkdir(parents=True, exist_ok=True)
    return strat_dir


def _normalize_strategy_key(raw: str) -> str:
    cleaned = str(raw or "").strip().lower()
    if cleaned.endswith(".py"):
        cleaned = cleaned[:-3]
    cleaned = re.sub(r"[^a-z0-9_]+", "_", cleaned).strip("_")
    if not _STRATEGY_KEY_RE.match(cleaned):
        raise ProcessManagerError(
            "Strategy name must start with a letter and use lowercase letters, digits, or underscores (2-49 chars).",
            status_code=400,
            code="invalid_strategy_name",
        )
    if cleaned in {"init", "__init__", "registry", "base", "strategy_base"}:
        raise ProcessManagerError(
            f"'{cleaned}' is a reserved module name. Choose a different strategy name.",
            status_code=400,
            code="invalid_strategy_name",
        )
    return cleaned


def _resolve_strategy_file(filename_or_key: str) -> tuple[Path, str]:
    key = _normalize_strategy_key(filename_or_key)
    filename = f"{key}.py"
    strat_dir = _strategies_dir()
    target = (strat_dir / filename).resolve()
    if target.parent != strat_dir.resolve():
        raise ProcessManagerError("Invalid strategy file path.", status_code=400)
    return target, filename


def _extract_str_constant(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value.strip()
    return None


def _extract_str_list(node: ast.AST) -> list[str] | None:
    if isinstance(node, (ast.List, ast.Tuple)):
        items = [_extract_str_constant(elt) for elt in node.elts]
        if all(items):
            return [i for i in items if i]
    return None


def _base_name(base: ast.expr) -> str:
    if isinstance(base, ast.Name):
        return base.id
    if isinstance(base, ast.Attribute):
        return base.attr
    return ""


def validate_strategy_source(code: str, default_key: str = "") -> dict[str, Any]:
    """Safely validate strategy Python source via AST without executing it."""
    errors: list[str] = []
    warnings: list[str] = []
    source = str(code or "")
    if not source.strip():
        return {
            "valid": False,
            "errors": ["Strategy source code cannot be empty."],
            "warnings": [],
            "class_name": None,
            "strategy_key": default_key or None,
            "label": None,
            "products": ["CNC", "MIS"],
            "description": "",
        }

    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return {
            "valid": False,
            "errors": [f"Python syntax error on line {exc.lineno}: {exc.msg}"],
            "warnings": [],
            "class_name": None,
            "strategy_key": default_key or None,
            "label": None,
            "products": ["CNC", "MIS"],
            "description": "",
        }

    matched_class: ast.ClassDef | None = None
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            bases = {_base_name(b) for b in node.bases}
            if "StrategyBase" in bases:
                matched_class = node
                break

    if matched_class is None:
        errors.append(
            "Define a class that inherits from StrategyBase (for example: class MyStrategy(StrategyBase):)."
        )
        return {
            "valid": False,
            "errors": errors,
            "warnings": warnings,
            "class_name": None,
            "strategy_key": default_key or None,
            "label": None,
            "products": ["CNC", "MIS"],
            "description": "",
        }

    method_names = {
        n.name for n in matched_class.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    if "generate_signal" not in method_names:
        errors.append(f"{matched_class.name} must implement generate_signal(self, market_data).")
    if "should_exit" not in method_names:
        errors.append(
            f"{matched_class.name} must implement should_exit(self, market_data, position)."
        )

    declared_key: str | None = None
    declared_label: str | None = None
    declared_products: list[str] | None = None
    for stmt in matched_class.body:
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    if target.id == "STRATEGY_NAME":
                        declared_key = _extract_str_constant(stmt.value)
                    elif target.id == "STRATEGY_LABEL":
                        declared_label = _extract_str_constant(stmt.value)
                    elif target.id == "SUPPORTED_PRODUCTS":
                        declared_products = _extract_str_list(stmt.value)
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value:
            if stmt.target.id == "STRATEGY_NAME":
                declared_key = _extract_str_constant(stmt.value)
            elif stmt.target.id == "STRATEGY_LABEL":
                declared_label = _extract_str_constant(stmt.value)
            elif stmt.target.id == "SUPPORTED_PRODUCTS":
                declared_products = _extract_str_list(stmt.value)

    docstring = ast.get_docstring(matched_class) or ""
    first_doc = next((line.strip() for line in docstring.splitlines() if line.strip()), "")
    if not first_doc:
        warnings.append(
            "Add a short class docstring so its description appears in the strategy catalog."
        )

    key = (declared_key or default_key or matched_class.name).strip().lower()
    human_label = declared_label or " ".join(p.capitalize() for p in key.split("_") if p)
    return {
        "valid": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "class_name": matched_class.name,
        "strategy_key": key,
        "label": human_label,
        "products": declared_products or ["CNC", "MIS"],
        "description": first_doc[:160],
    }


def list_strategies() -> list[dict[str, Any]]:
    """List every built-in and custom strategy in `trading_engine/strategies/`."""
    strat_dir = _strategies_dir()
    yaml_cfg: dict[str, Any] = {}
    try:
        yaml_cfg = get_engine_settings_yaml().get("parsed", {}).get("strategies", {}) or {}
    except Exception:
        yaml_cfg = {}

    items: list[dict[str, Any]] = []
    for py_file in sorted(strat_dir.glob("*.py")):
        if py_file.name in {"__init__.py", "registry.py"} or py_file.name.startswith("_"):
            continue
        source = py_file.read_text(encoding="utf-8", errors="replace")
        info = validate_strategy_source(source, default_key=py_file.stem.lower())
        builtin_meta = BUILTIN_STRATEGY_FILES.get(py_file.name)
        is_builtin = builtin_meta is not None
        key = (
            builtin_meta["key"] if builtin_meta else (info["strategy_key"] or py_file.stem.lower())
        )
        cfg_block = yaml_cfg.get(key, {}) if isinstance(yaml_cfg, dict) else {}
        if not isinstance(cfg_block, dict):
            cfg_block = {}

        items.append(
            {
                "key": key,
                "label": builtin_meta["label"] if builtin_meta else (info["label"] or key),
                "filename": py_file.name,
                "class_name": info["class_name"],
                "builtin": is_builtin,
                "valid": info["valid"],
                "errors": info["errors"],
                "description": info["description"] or f"Trading strategy ({py_file.name})",
                "products": builtin_meta["products"] if builtin_meta else info["products"],
                "supports_tasks": builtin_meta["supports_tasks"] if builtin_meta else True,
                "supports_orchestrator": builtin_meta["supports_orchestrator"]
                if builtin_meta
                else True,
                "enabled": bool(cfg_block.get("enabled", not is_builtin)),
                "symbols": list(cfg_block.get("symbols") or []),
                "product": str(
                    cfg_block.get("product")
                    or (builtin_meta["products"][0] if builtin_meta else "MIS")
                ),
                "size_bytes": py_file.stat().st_size,
            }
        )
    return items


def get_strategy_source(filename_or_key: str) -> dict[str, Any]:
    """Read a strategy's Python source code and YAML configuration block."""
    target, filename = _resolve_strategy_file(filename_or_key)
    if not target.is_file():
        raise ProcessManagerError(f"Strategy file not found: {filename}.", status_code=404)

    source = target.read_text(encoding="utf-8")
    info = validate_strategy_source(source, default_key=target.stem.lower())
    builtin_meta = BUILTIN_STRATEGY_FILES.get(filename)
    key = builtin_meta["key"] if builtin_meta else (info["strategy_key"] or target.stem.lower())

    cfg_block: dict[str, Any] = {}
    try:
        all_strats = get_engine_settings_yaml().get("parsed", {}).get("strategies", {}) or {}
        if isinstance(all_strats, dict) and isinstance(all_strats.get(key), dict):
            cfg_block = all_strats[key]
    except Exception:
        pass

    return {
        "key": key,
        "filename": filename,
        "builtin": builtin_meta is not None,
        "label": builtin_meta["label"] if builtin_meta else (info["label"] or key),
        "class_name": info["class_name"],
        "valid": info["valid"],
        "errors": info["errors"],
        "warnings": info["warnings"],
        "description": info["description"],
        "code": source,
        "config": cfg_block,
    }


def _upsert_strategy_in_yaml(key: str, block: dict[str, Any] | None) -> None:
    """Insert/update or remove a strategy entry inside `config/settings.yaml`."""
    yaml_path = _settings_yaml_path()
    parsed = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}
    if not isinstance(parsed, dict):
        parsed = {}
    strategies_sec = parsed.get("strategies")
    if not isinstance(strategies_sec, dict):
        strategies_sec = {}
        parsed["strategies"] = strategies_sec

    if block is None:
        strategies_sec.pop(key, None)
    else:
        existing = strategies_sec.get(key)
        if isinstance(existing, dict):
            existing.update(block)
        else:
            strategies_sec[key] = block

    text_to_write = yaml.safe_dump(parsed, sort_keys=False, allow_unicode=True)
    tmp_path = yaml_path.with_suffix(".yaml.tmp")
    tmp_path.write_text(text_to_write, encoding="utf-8")
    os.replace(tmp_path, yaml_path)


def create_strategy(payload: dict[str, Any]) -> dict[str, Any]:
    """Create a new custom strategy `.py` file and optionally register it in `settings.yaml`."""
    key = _normalize_strategy_key(str(payload.get("name") or payload.get("key") or ""))
    target, filename = _resolve_strategy_file(key)
    if filename in BUILTIN_STRATEGY_FILES or target.exists():
        raise ProcessManagerError(
            f"A strategy named '{key}' already exists. Choose a different name or edit the existing file.",
            status_code=409,
            code="already_exists",
        )

    code = str(payload.get("code") or "")
    check = validate_strategy_source(code, default_key=key)
    if not check["valid"]:
        raise ProcessManagerError(
            " ".join(check["errors"]),
            status_code=400,
            code="invalid_strategy_code",
        )

    tmp_path = target.with_suffix(".py.tmp")
    tmp_path.write_text(code if code.endswith("\n") else f"{code}\n", encoding="utf-8")
    os.replace(tmp_path, target)

    if payload.get("register_in_yaml", True):
        raw_symbols = payload.get("symbols")
        if isinstance(raw_symbols, str):
            symbols = [s.strip().upper() for s in re.split(r"[,\s]+", raw_symbols) if s.strip()]
        elif isinstance(raw_symbols, list):
            symbols = [str(s).strip().upper() for s in raw_symbols if str(s).strip()]
        else:
            symbols = ["RELIANCE", "HDFCBANK"]
        product = str(payload.get("product") or "MIS").strip().upper()
        if product not in {"CNC", "MIS", "NRML"}:
            product = "MIS"
        cfg_key = check["strategy_key"] or key
        _upsert_strategy_in_yaml(
            cfg_key,
            {
                "enabled": bool(payload.get("enabled", True)),
                "symbols": symbols or ["RELIANCE"],
                "exchange": str(payload.get("exchange") or "NSE").strip().upper(),
                "product": product,
                "quantity": max(1, int(payload.get("quantity") or 10)),
            },
        )

    return {
        "message": f"Created strategy '{filename}'. Restart the Trading Engine to load it in running processes.",
        "strategy": get_strategy_source(filename),
    }


def update_strategy(filename_or_key: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Update a custom strategy's source code and/or enabled flag."""
    target, filename = _resolve_strategy_file(filename_or_key)
    if filename in BUILTIN_STRATEGY_FILES:
        raise ProcessManagerError(
            "Built-in strategies are read-only. Create a new custom strategy to customize one.",
            status_code=403,
            code="builtin_readonly",
        )
    if not target.is_file():
        raise ProcessManagerError(f"Strategy file not found: {filename}.", status_code=404)

    code = payload.get("code")
    if code is not None:
        check = validate_strategy_source(str(code), default_key=target.stem.lower())
        if not check["valid"]:
            raise ProcessManagerError(
                " ".join(check["errors"]),
                status_code=400,
                code="invalid_strategy_code",
            )
        tmp_path = target.with_suffix(".py.tmp")
        code_str = str(code)
        tmp_path.write_text(
            code_str if code_str.endswith("\n") else f"{code_str}\n", encoding="utf-8"
        )
        os.replace(tmp_path, target)

    if "enabled" in payload:
        source_info = get_strategy_source(filename)
        _upsert_strategy_in_yaml(source_info["key"], {"enabled": bool(payload["enabled"])})

    return {
        "message": f"Saved '{filename}'. Restart the Trading Engine to apply changes.",
        "strategy": get_strategy_source(filename),
    }


def delete_strategy(filename_or_key: str) -> dict[str, Any]:
    """Delete a custom strategy file and remove its entry from `settings.yaml`."""
    target, filename = _resolve_strategy_file(filename_or_key)
    if filename in BUILTIN_STRATEGY_FILES:
        raise ProcessManagerError(
            "Built-in strategies cannot be deleted.",
            status_code=403,
            code="builtin_readonly",
        )
    if not target.is_file():
        raise ProcessManagerError(f"Strategy file not found: {filename}.", status_code=404)

    info = get_strategy_source(filename)
    target.unlink()
    try:
        _upsert_strategy_in_yaml(info["key"], None)
    except Exception:
        logger.debug("Could not remove %s from settings.yaml after delete", info["key"])

    return {
        "message": f"Deleted custom strategy '{filename}'.",
        "filename": filename,
    }


def get_strategy_templates() -> list[dict[str, str]]:
    """Starter Python templates for creating new TradingEngine strategies."""
    return [
        {
            "id": "rsi_mean_reversion",
            "name": "RSI Mean Reversion (Equity)",
            "description": "Buys oversold pullbacks when RSI(14) crosses back above 32 in an uptrend and exits on target/stop or RSI > 65.",
            "default_key": "rsi_mean_reversion",
            "default_product": "CNC",
            "code": '''from __future__ import annotations

from typing import Any, Optional
import pandas as pd

from core.models import Action, InstrumentType, PositionState, PriceType, ProductType, Signal
from core.strategy_base import StrategyBase


class RSIMeanReversionStrategy(StrategyBase):
    """Buys oversold RSI(14) reversals above the 50 EMA with fixed stop-loss and take-profit."""

    STRATEGY_NAME = "rsi_mean_reversion"
    STRATEGY_LABEL = "RSI Mean Reversion"
    SUPPORTED_PRODUCTS = ["CNC", "MIS"]

    def __init__(self, config: Optional[dict[str, Any]] = None) -> None:
        super().__init__(name=self.STRATEGY_NAME, config=config)
        self.symbols = [str(s).upper() for s in self.config.get("symbols", ["RELIANCE"])]
        self.exchange = str(self.config.get("exchange", "NSE")).upper()
        self.product = ProductType(str(self.config.get("product", "CNC")).upper())
        self.quantity = int(self.config.get("quantity", 10))
        self.rsi_period = int(self.config.get("rsi_period", 14))
        self.oversold = float(self.config.get("oversold", 32.0))
        self.exit_rsi = float(self.config.get("exit_rsi", 65.0))
        self.stop_loss_pct = float(self.config.get("stop_loss_pct", 0.02))
        self.take_profit_pct = float(self.config.get("take_profit_pct", 0.04))
        self.min_bars = 55

    @staticmethod
    def _compute_rsi(close: pd.Series, period: int = 14) -> pd.Series:
        delta = close.diff()
        gain = delta.clip(lower=0.0).ewm(alpha=1.0 / period, adjust=False).mean()
        loss = (-delta.clip(upper=0.0)).ewm(alpha=1.0 / period, adjust=False).mean()
        rs = gain / loss.replace(0.0, float("nan"))
        return 100.0 - (100.0 / (1.0 + rs))

    def generate_signal(self, market_data: dict[str, pd.DataFrame]) -> Optional[Signal]:
        for sym in self.symbols:
            df = market_data.get(sym)
            if not self.validate_dataframe(df, min_rows=self.min_bars):
                continue
            close = df["close"]
            ema50 = close.ewm(span=50, adjust=False).mean()
            rsi = self._compute_rsi(close, self.rsi_period)

            # Evaluate confirmed closed bar (iloc[-2]) to prevent intrabar repainting
            prev_rsi = float(rsi.iloc[-3])
            curr_rsi = float(rsi.iloc[-2])
            curr_close = float(close.iloc[-2])
            curr_ema50 = float(ema50.iloc[-2])

            if curr_close > curr_ema50 and prev_rsi <= self.oversold < curr_rsi:
                ref_price = float(close.iloc[-1])
                return Signal(
                    strategy_name=self.name,
                    symbol=sym,
                    exchange=self.exchange,
                    action=Action.BUY,
                    instrument_type=InstrumentType.EQUITY,
                    quantity=self.quantity,
                    price_type=PriceType.MARKET,
                    product=self.product,
                    reference_price=ref_price,
                    stop_loss=round(ref_price * (1.0 - self.stop_loss_pct), 2),
                    take_profit=round(ref_price * (1.0 + self.take_profit_pct), 2),
                    reason=f"RSI(14) crossed above {self.oversold:.0f} ({curr_rsi:.1f}) above EMA50",
                )
        return None

    def should_exit(self, market_data: dict[str, pd.DataFrame], position: PositionState) -> bool:
        df = market_data.get(position.symbol)
        if not self.validate_dataframe(df, min_rows=self.rsi_period + 3):
            return False
        current_price = float(df["close"].iloc[-1])
        hit, _reason = self.check_standard_stops(current_price, position)
        if hit:
            return True
        rsi = self._compute_rsi(df["close"], self.rsi_period)
        return float(rsi.iloc[-2]) >= self.exit_rsi
''',
        },
        {
            "id": "donchian_breakout",
            "name": "Donchian Channel Breakout (Equity)",
            "description": "Enters long on a 20-bar channel high breakout with volume confirmation and trails exits on the 10-bar low.",
            "default_key": "donchian_breakout",
            "default_product": "MIS",
            "code": '''from __future__ import annotations

from typing import Any, Optional
import pandas as pd

from core.models import Action, InstrumentType, PositionState, PriceType, ProductType, Signal
from core.strategy_base import StrategyBase


class DonchianBreakoutStrategy(StrategyBase):
    """20-bar Donchian high breakout with relative volume filter and 10-bar low trailing exit."""

    STRATEGY_NAME = "donchian_breakout"
    STRATEGY_LABEL = "Donchian Channel Breakout"
    SUPPORTED_PRODUCTS = ["MIS", "CNC"]

    def __init__(self, config: Optional[dict[str, Any]] = None) -> None:
        super().__init__(name=self.STRATEGY_NAME, config=config)
        self.symbols = [str(s).upper() for s in self.config.get("symbols", ["RELIANCE"])]
        self.exchange = str(self.config.get("exchange", "NSE")).upper()
        self.product = ProductType(str(self.config.get("product", "MIS")).upper())
        self.quantity = int(self.config.get("quantity", 10))
        self.entry_window = int(self.config.get("entry_window", 20))
        self.exit_window = int(self.config.get("exit_window", 10))
        self.min_rvol = float(self.config.get("min_rvol", 1.3))
        self.min_bars = max(self.entry_window, self.exit_window) + 5

    def generate_signal(self, market_data: dict[str, pd.DataFrame]) -> Optional[Signal]:
        for sym in self.symbols:
            df = market_data.get(sym)
            if not self.validate_dataframe(df, min_rows=self.min_bars):
                continue
            window = df.iloc[-(self.entry_window + 2) : -2]
            channel_high = float(window["high"].max())
            channel_low = float(window["low"].min())
            avg_vol = float(window["volume"].mean()) or 1.0

            bar = df.iloc[-2]
            rvol = float(bar["volume"]) / avg_vol
            if float(bar["close"]) > channel_high and rvol >= self.min_rvol:
                ref_price = float(df.iloc[-1]["close"])
                stop_loss = max(round(channel_low, 2), round(ref_price * 0.985, 2))
                return Signal(
                    strategy_name=self.name,
                    symbol=sym,
                    exchange=self.exchange,
                    action=Action.BUY,
                    instrument_type=InstrumentType.EQUITY,
                    quantity=self.quantity,
                    price_type=PriceType.MARKET,
                    product=self.product,
                    reference_price=ref_price,
                    stop_loss=stop_loss,
                    reason=f"Donchian {self.entry_window}-bar breakout (RVOL {rvol:.2f}x)",
                )
        return None

    def should_exit(self, market_data: dict[str, pd.DataFrame], position: PositionState) -> bool:
        df = market_data.get(position.symbol)
        if not self.validate_dataframe(df, min_rows=self.exit_window + 3):
            return False
        current_price = float(df["close"].iloc[-1])
        hit, _reason = self.check_standard_stops(current_price, position)
        if hit:
            return True
        exit_low = float(df["low"].iloc[-(self.exit_window + 2) : -2].min())
        return float(df["close"].iloc[-2]) < exit_low
''',
        },
        {
            "id": "blank_equity",
            "name": "Blank Equity Strategy",
            "description": "Minimal StrategyBase skeleton ready for your own custom entry and exit logic.",
            "default_key": "custom_equity",
            "default_product": "MIS",
            "code": '''from __future__ import annotations

from typing import Any, Optional
import pandas as pd

from core.models import Action, InstrumentType, PositionState, PriceType, ProductType, Signal
from core.strategy_base import StrategyBase


class CustomEquityStrategy(StrategyBase):
    """Custom equity strategy template."""

    STRATEGY_NAME = "custom_equity"
    STRATEGY_LABEL = "Custom Equity Strategy"
    SUPPORTED_PRODUCTS = ["MIS", "CNC"]

    def __init__(self, config: Optional[dict[str, Any]] = None) -> None:
        super().__init__(name=self.STRATEGY_NAME, config=config)
        self.symbols = [str(s).upper() for s in self.config.get("symbols", ["RELIANCE"])]
        self.exchange = str(self.config.get("exchange", "NSE")).upper()
        self.product = ProductType(str(self.config.get("product", "MIS")).upper())
        self.quantity = int(self.config.get("quantity", 10))
        self.min_bars = 20

    def generate_signal(self, market_data: dict[str, pd.DataFrame]) -> Optional[Signal]:
        for sym in self.symbols:
            df = market_data.get(sym)
            if not self.validate_dataframe(df, min_rows=self.min_bars):
                continue
            # Add your confirmed-bar (df.iloc[-2]) entry condition here.
            # Return a Signal(...) when conditions are met, or None to stay flat.
            _ = (Action, InstrumentType, PriceType, Signal)
        return None

    def should_exit(self, market_data: dict[str, pd.DataFrame], position: PositionState) -> bool:
        df = market_data.get(position.symbol)
        if not self.validate_dataframe(df, min_rows=3):
            return False
        current_price = float(df["close"].iloc[-1])
        hit, _reason = self.check_standard_stops(current_price, position)
        return hit
''',
        },
    ]
