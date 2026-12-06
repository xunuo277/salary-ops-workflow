"""配置加载：清洗规则、指标阈值、SQL 目录定位。"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

import yaml

# src/salary_ops/config.py -> parents[2] 即仓库根目录
REPO_ROOT = Path(__file__).resolve().parents[2]
CONFIG_DIR = REPO_ROOT / "config"
SQL_DIR = REPO_ROOT / "sql"
DATA_DIR = REPO_ROOT / "data" / "synthetic"
OUT_DIR = REPO_ROOT / "out"


def load_yaml(path: Path) -> Dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError(f"配置文件不存在: {path}")
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    if not isinstance(data, dict):
        raise ValueError(f"配置文件格式错误（应为映射）: {path}")
    return data


def load_clean_rules(path: Path | None = None) -> Dict[str, Any]:
    return load_yaml(path or CONFIG_DIR / "clean_rules.yaml")


def load_metrics(path: Path | None = None) -> Dict[str, Any]:
    return load_yaml(path or CONFIG_DIR / "metrics.yaml")
