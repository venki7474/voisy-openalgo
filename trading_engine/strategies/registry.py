from __future__ import annotations

from dataclasses import dataclass
import importlib
import importlib.util
import inspect
import logging
from pathlib import Path
import sys
from typing import Any, Optional

from core.strategy_base import StrategyBase


logger = logging.getLogger("Strategies.Registry")

STRATEGIES_DIR = Path(__file__).resolve().parent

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


@dataclass
class DiscoveredStrategy:
    key: str
    label: str
    filename: str
    class_name: str
    cls: type[StrategyBase]
    builtin: bool
    description: str
    products: list[str]
    supports_tasks: bool
    supports_orchestrator: bool


def _load_module_from_file(py_file: Path) -> Any:
    module_name = f"strategies.{py_file.stem}"
    if module_name in sys.modules:
        mod = sys.modules[module_name]
        # Reload custom strategy modules so edits made from OpenAlgo take effect on next cycle/restart
        if py_file.name not in BUILTIN_STRATEGY_FILES:
            try:
                return importlib.reload(mod)
            except Exception:
                pass
        return mod

    spec = importlib.util.spec_from_file_location(module_name, str(py_file))
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not create module spec for {py_file}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _first_doc_line(cls: type[Any]) -> str:
    doc = inspect.getdoc(cls) or ""
    for line in doc.splitlines():
        cleaned = line.strip()
        if cleaned:
            return cleaned[:160]
    return ""


def _humanize_key(key: str) -> str:
    return " ".join(part.capitalize() for part in key.replace("-", "_").split("_") if part)


def discover_strategies(strategies_dir: Optional[Path] = None) -> dict[str, DiscoveredStrategy]:
    """
    Discovers all concrete `StrategyBase` subclasses in `strategies/*.py`,
    covering both built-in strategies and any custom user-authored files.
    """
    root = strategies_dir or STRATEGIES_DIR
    found: dict[str, DiscoveredStrategy] = {}
    if not root.is_dir():
        return found

    for py_file in sorted(root.glob("*.py")):
        if py_file.name in {"__init__.py", "registry.py"} or py_file.name.startswith("_"):
            continue
        try:
            module = _load_module_from_file(py_file)
        except Exception as exc:
            logger.warning("Skipping strategy file %s (import error: %s)", py_file.name, exc)
            continue

        builtin_meta = BUILTIN_STRATEGY_FILES.get(py_file.name)
        is_builtin = builtin_meta is not None

        for _attr_name, obj in inspect.getmembers(module, inspect.isclass):
            if not issubclass(obj, StrategyBase) or obj is StrategyBase:
                continue
            if inspect.isabstract(obj):
                continue
            if obj.__module__ != module.__name__:
                continue

            default_key = builtin_meta["key"] if builtin_meta else py_file.stem.lower()
            declared_key = getattr(obj, "STRATEGY_NAME", None)
            key = str(declared_key or default_key).strip().lower()
            label = str(
                getattr(obj, "STRATEGY_LABEL", None)
                or (builtin_meta["label"] if builtin_meta else _humanize_key(key))
            )
            products = list(
                getattr(obj, "SUPPORTED_PRODUCTS", None)
                or (builtin_meta["products"] if builtin_meta else ["CNC", "MIS"])
            )
            desc = _first_doc_line(obj) or f"Custom strategy ({py_file.name})"
            found[key] = DiscoveredStrategy(
                key=key,
                label=label,
                filename=py_file.name,
                class_name=obj.__name__,
                cls=obj,
                builtin=is_builtin,
                description=desc,
                products=products,
                supports_tasks=bool(builtin_meta["supports_tasks"]) if builtin_meta else True,
                supports_orchestrator=bool(builtin_meta["supports_orchestrator"]) if builtin_meta else True,
            )
            break

    return found


def instantiate_strategy(
    strategy_name: str,
    config: Optional[dict[str, Any]] = None,
    expiry_calculator: Any = None,
) -> StrategyBase:
    """Instantiates any discovered built-in or custom strategy by key."""
    discovered = discover_strategies()
    key = (strategy_name or "").strip().lower()
    entry = discovered.get(key)
    if entry is None:
        raise ValueError(f"Unknown strategy '{strategy_name}'. Available: {sorted(discovered.keys())}")

    sig = inspect.signature(entry.cls.__init__)
    params = sig.parameters
    kwargs: dict[str, Any] = {}
    if "config" in params:
        kwargs["config"] = dict(config or {})
    if "expiry_calculator" in params and expiry_calculator is not None:
        kwargs["expiry_calculator"] = expiry_calculator
    return entry.cls(**kwargs)


def call_generate_signal(
    strategy: StrategyBase,
    market_data: dict[str, Any],
    open_positions: Optional[list[Any]] = None,
) -> Any:
    """Calls `strategy.generate_signal(...)`, passing `open_positions` only if supported."""
    sig = inspect.signature(strategy.generate_signal)
    if "open_positions" in sig.parameters:
        return strategy.generate_signal(market_data, open_positions=open_positions)  # type: ignore[call-arg]
    if open_positions:
        return None
    return strategy.generate_signal(market_data)


def get_strategy_catalog(config: Optional[dict[str, Any]] = None) -> list[dict[str, Any]]:
    """Returns JSON-serializable metadata for every built-in and custom strategy."""
    strategies_cfg = (config or {}).get("strategies", {}) or {}
    catalog: list[dict[str, Any]] = []
    for key, item in discover_strategies().items():
        cfg_block = strategies_cfg.get(key, {}) if isinstance(strategies_cfg, dict) else {}
        enabled = bool(cfg_block.get("enabled", not item.builtin)) if isinstance(cfg_block, dict) else False
        catalog.append(
            {
                "name": item.key,
                "label": item.label,
                "filename": item.filename,
                "class_name": item.class_name,
                "builtin": item.builtin,
                "description": item.description,
                "products": item.products,
                "supports_tasks": item.supports_tasks,
                "supports_orchestrator": item.supports_orchestrator,
                "enabled": enabled,
            }
        )
    return catalog
