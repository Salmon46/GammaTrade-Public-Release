"""Saved AlphaVerify records, strategy fingerprints, and HTML reports."""

from __future__ import annotations

import ast
import contextlib
import hashlib
import html
import importlib.util
import inspect
import json
import math
import time
from importlib.resources import files
from pathlib import Path
from string import Template
from typing import TYPE_CHECKING, Any

import gammatrade
from gammatrade.core.models import CostConfig, RiskConfig, to_datetime
from gammatrade.data.cache import data_folder
from gammatrade.strategy import find_strategy

if TYPE_CHECKING:
    from gammatrade.verify import Report


def _is_local_module(path: Path, root: Path, cwd: Path, pkg_root: Path) -> bool:
    if path.suffix != ".py" or not path.is_file():
        return False
    resolved = path.resolve()
    if resolved.is_relative_to(pkg_root):
        return False
    if any(part in ("site-packages", "dist-packages") for part in resolved.parts):
        return False
    return resolved.is_relative_to(root) or resolved.is_relative_to(cwd)


def _resolve_import(base: Path, name: str, root: Path) -> Path | None:
    parts = [p for p in name.split(".") if p]
    if not parts:
        return None
    for anchor in (base, root):
        py_file = anchor.joinpath(*parts).with_suffix(".py")
        if py_file.is_file():
            return py_file.resolve()
        pkg_init = anchor.joinpath(*parts, "__init__.py")
        if pkg_init.is_file():
            return pkg_init.resolve()
    with contextlib.suppress(Exception):
        spec = importlib.util.find_spec(name)
        if spec is not None and spec.origin and spec.origin.endswith(".py"):
            return Path(spec.origin).resolve()
    return None


def _local_dependencies(source: Path) -> list[Path]:
    """Return sorted local .py files transitively imported by ``source``."""
    resolved_src = source.resolve()
    pkg_root = Path(gammatrade.__file__).resolve().parent
    if resolved_src.suffix != ".py" or resolved_src.is_relative_to(pkg_root):
        return []
    root = resolved_src.parent
    cwd = Path.cwd().resolve()
    seen: set[Path] = {resolved_src}
    queue: list[Path] = [resolved_src]
    found: list[Path] = []
    while queue:
        current = queue.pop()
        try:
            tree = ast.parse(current.read_text(encoding="utf-8"))
        except (OSError, SyntaxError, UnicodeDecodeError):
            continue
        candidates: list[Path] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    hit = _resolve_import(current.parent, alias.name, root)
                    if hit is not None:
                        candidates.append(hit)
            elif isinstance(node, ast.ImportFrom):
                base = current.parent
                if node.level > 1:
                    for _ in range(node.level - 1):
                        base = base.parent
                mod = node.module or ""
                if mod:
                    hit = _resolve_import(base, mod, root)
                    if hit is not None:
                        candidates.append(hit)
                for alias in node.names:
                    sub = f"{mod}.{alias.name}" if mod else alias.name
                    hit = _resolve_import(base, sub, root)
                    if hit is not None:
                        candidates.append(hit)
        for cand in candidates:
            if cand not in seen and _is_local_module(cand, root, cwd, pkg_root):
                seen.add(cand)
                found.append(cand)
                queue.append(cand)
    found.sort()
    return found


def fingerprint(strategy: Any, params: dict[str, Any], timeframe: str) -> str:
    """SHA-256 hash of the strategy file (plus local imports) or binary, parameters, and timeframe."""
    kind = find_strategy(strategy) if isinstance(strategy, str) else strategy
    source = Path(getattr(kind, "library", None) or inspect.getfile(kind))
    digest = hashlib.sha256(source.read_bytes())
    for dep in _local_dependencies(source):
        digest.update(dep.name.encode())
        digest.update(b"\0")
        digest.update(dep.read_bytes())
    values = kind(**params).values()
    digest.update(json.dumps([kind.__name__, values, timeframe], sort_keys=True, default=str).encode())
    return digest.hexdigest()


def to_dict(report: Report) -> dict[str, Any]:
    """Convert a verification report to a JSON-friendly dict."""
    lab = report.lab
    return {
        "strategy": lab.strategy_name,
        "objective": lab.objective_name,
        "params": lab.values,
        "symbols": lab.symbols,
        "start_ms": int(lab.times[0]) if len(lab.times) else 0,
        "end_ms": int(lab.times[-1]) if len(lab.times) else 0,
        "created_ms": time.time_ns() // 1_000_000,
        "status": str(report.status),
        "verdict": report.verdict,
        "steps": [
            {
                "name": s.name,
                "suite": s.suite,
                "question": s.question,
                "required": s.required,
                "status": str(s.finding.status),
                "summary": s.finding.summary,
                "seconds": round(s.seconds, 3),
                "numbers": {k: _finite(v) for k, v in s.finding.numbers.items()},
                "chart": s.finding.chart,
            }
            for s in report.steps
        ],
    }


def _finite(value: Any) -> float | None:
    return float(value) if math.isfinite(value) else None


def cost_summary(costs: CostConfig) -> dict[str, Any]:
    """Cost settings captured in a verification record for live gate comparison."""
    return {
        "commission_bps": float(costs.commission_bps),
        "slippage_bps": float(costs.slippage_bps),
        "max_volume_share": float(costs.max_volume_share),
        "borrow_rate": float(costs.borrow_rate),
        "latency_ms": int(costs.latency_ms),
        "model": str(costs.model) if costs.model is not None else None,
    }


def risk_summary(risk: RiskConfig) -> dict[str, Any]:
    """Risk settings captured in a verification record for live gate comparison."""
    return {
        "max_leverage": float(risk.max_leverage),
        "allow_short": bool(risk.allow_short),
    }


def remember(report: Report, timeframe: str, *, source: str = "") -> Path:
    """Save a verification record under its strategy fingerprint."""
    path = _path(fingerprint(report.lab.strategy, report.lab.params, timeframe))
    path.parent.mkdir(parents=True, exist_ok=True)
    data = to_dict(report)
    data["source"] = source
    data["costs"] = cost_summary(report.lab.costs)
    data["risk"] = risk_summary(report.lab.risk)
    path.write_text(json.dumps(data, default=float), encoding="utf-8")
    return path


def find_record(strategy: Any, params: dict[str, Any], timeframe: str) -> dict[str, Any] | None:
    """Load the saved verification record for a strategy fingerprint, or None."""
    path = _path(fingerprint(strategy, params, timeframe))
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None


def _path(mark: str) -> Path:
    return data_folder() / "verified" / f"{mark[:32]}.json"


def write_page(report: Report, path: str | Path) -> Path:
    """Write an offline HTML verification report."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = to_dict(report)
    if data["start_ms"] and data["end_ms"]:
        first, last = (to_datetime(data[k]).strftime("%Y-%m-%d") for k in ("start_ms", "end_ms"))
        about = f"{', '.join(data['symbols'])} · {first} to {last} · Objective: {data['objective']}"
    else:
        about = f"{', '.join(data['symbols'])} · Objective: {data['objective']}"
    template = (files("gammatrade.verify") / "assets" / "report.html").read_text(encoding="utf-8")
    page = Template(template).substitute(
        title=html.escape(f"AlphaVerify: {data['strategy']}"),
        about=html.escape(about),
        data=json.dumps(data, separators=(",", ":"), default=float).replace("</", "<\\/"),
    )
    path.write_text(page, encoding="utf-8")
    return path
