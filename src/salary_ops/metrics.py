"""指标分级：SQL 给数值，这里只做"闸门 + 阈值判定"，不重算业务数值。

三道闸门，缺一不可：
    1. delta 必须存在（首月没有上期值，不产生异常）；
    2. 维度值当月人数 >= min_headcount（3 个人的办事处，比率没有可比性）；
    3. 基线绝对值 >= min_base（上月离职 1 人，本月 3 人就是 +200%，同样是噪声）。
被闸门挡掉的条数会写进报告，避免"为什么只报了这几条"说不清。

阈值判定只做一件事：给定 delta、方向和阈值，返回 告警 / 预警 / 空。
"""

from __future__ import annotations

from typing import Dict, Tuple

import numpy as np
import pandas as pd

LEVEL_ALERT = "告警"
LEVEL_WARN = "预警"
LEVEL_ORDER = {LEVEL_ALERT: 2, LEVEL_WARN: 1, "": 0}

DIRECTION_LABEL = {"both": "双向", "up": "只看上升", "down": "只看下降"}


def _threshold_hit(delta: pd.Series, direction: pd.Series, threshold: pd.Series) -> pd.Series:
    abs_delta = delta.abs()
    return pd.Series(
        np.where(
            direction == "both",
            abs_delta >= threshold,
            np.where(direction == "up", delta >= threshold, delta <= -threshold),
        ),
        index=delta.index,
    )


def grade(
    metrics_df: pd.DataFrame, metrics_cfg: Dict
) -> Tuple[pd.DataFrame, pd.DataFrame, Dict[str, int]]:
    """返回 (全量指标, 命中异常的指标, 闸门拦截统计)。"""
    params = metrics_cfg.get("params", {}) or {}
    min_headcount = float(params.get("min_headcount", 0) or 0)

    specs = pd.DataFrame(
        [
            {
                "metric_id": m["id"],
                "metric_name": m["name"],
                "layer": m.get("layer", ""),
                "unit": m.get("unit", ""),
                "direction": m.get("direction", "both"),
                "baseline": m.get("baseline", ""),
                "warn": float(m["warn"]),
                "alert": float(m["alert"]),
                "min_base": float(m.get("min_base", 0) or 0),
            }
            for m in metrics_cfg["metrics"]
        ]
    )

    df = metrics_df.merge(specs, on="metric_id", how="left", validate="many_to_one")
    if df["metric_name"].isna().any():
        unknown = sorted(df.loc[df["metric_name"].isna(), "metric_id"].unique())
        raise ValueError(f"SQL 产出的指标在 metrics.yaml 里没有定义: {unknown}")

    gated = {
        "no_baseline": int(df["delta"].isna().sum()),
        "small_headcount": 0,
        "small_base": 0,
    }
    df = df[df["delta"].notna()].copy()

    if min_headcount > 0:
        small = df["headcount"].fillna(0) < min_headcount
        gated["small_headcount"] = int(small.sum())
        df = df[~small]

    base = df["prev_value"].abs()
    small_base = base < df["min_base"]
    gated["small_base"] = int(small_base.sum())
    df = df[~small_base].copy()

    alert_hit = _threshold_hit(df["delta"], df["direction"], df["alert"])
    warn_hit = _threshold_hit(df["delta"], df["direction"], df["warn"])

    df["level"] = np.select([alert_hit, warn_hit], [LEVEL_ALERT, LEVEL_WARN], default="")
    df["threshold"] = np.select([alert_hit, warn_hit], [df["alert"], df["warn"]], default=np.nan)
    df["abs_delta"] = df["delta"].abs()
    df["direction_label"] = df["direction"].map(DIRECTION_LABEL)

    anomalies = df[df["level"] != ""].copy()
    anomalies["level_rank"] = anomalies["level"].map(LEVEL_ORDER)
    anomalies = anomalies.sort_values(["level_rank", "abs_delta"], ascending=[False, False])
    anomalies = anomalies.drop(columns=["level_rank", "abs_delta"]).reset_index(drop=True)

    return df.drop(columns=["abs_delta"]), anomalies, gated
