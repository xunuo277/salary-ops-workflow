import pandas as pd
import pytest

from salary_ops.config import load_metrics
from salary_ops.metrics import LEVEL_ALERT, LEVEL_WARN, grade

CFG = load_metrics()


def metric_frame(rows: list[dict]) -> pd.DataFrame:
    return pd.DataFrame(rows)


def base_row(**kwargs) -> dict:
    row = {
        "metric_id": "M01",
        "dim_type": "region",
        "dim_value": "华东",
        "month": "2025-02",
        "headcount": 100,
        "value": 110.0,
        "prev_value": 100.0,
        "delta": 10.0,
        "impact_amount": 10.0,
    }
    row.update(kwargs)
    return row


def test_alert_takes_precedence():
    _, anomalies, _ = grade(metric_frame([base_row(delta=12.0)]), CFG)
    assert anomalies.iloc[0]["level"] == LEVEL_ALERT


def test_warn_between_thresholds():
    _, anomalies, _ = grade(metric_frame([base_row(delta=6.0)]), CFG)
    assert anomalies.iloc[0]["level"] == LEVEL_WARN


def test_below_threshold_is_quiet():
    graded, anomalies, _ = grade(metric_frame([base_row(delta=1.0)]), CFG)
    assert len(anomalies) == 0
    assert graded.iloc[0]["level"] == ""


def test_first_month_without_baseline_is_gated():
    graded, anomalies, gates = grade(metric_frame([base_row(delta=None, prev_value=None)]), CFG)
    assert len(anomalies) == 0
    assert gates["no_baseline"] == 1


def test_direction_up_ignores_drop():
    # M06 人均加班：只看上升，-40% 不应报
    drop = base_row(metric_id="M06", delta=-40.0, value=6.0, prev_value=10.0)
    _, anomalies, _ = grade(metric_frame([drop]), CFG)
    assert len(anomalies) == 0


def test_direction_down_ignores_rise():
    # M07 出勤率：只看下降，+10pp 不应报
    rise = base_row(metric_id="M07", delta=10.0, value=95.0, prev_value=85.0)
    _, anomalies, _ = grade(metric_frame([rise]), CFG)
    assert len(anomalies) == 0


def test_min_base_gate_filters_small_denominator():
    # M08 离职人数：上月 2 人 → 本月 5 人 是 +150%，但基数太小，被闸门挡掉
    row = base_row(metric_id="M08", delta=150.0, value=5.0, prev_value=2.0)
    _, anomalies, gates = grade(metric_frame([row]), CFG)
    assert len(anomalies) == 0
    assert gates["small_base"] == 1


def test_min_headcount_gate_filters_small_dimension():
    # 维度值当月只有 5 人，比率没有可比性，不参与分级
    cc = base_row(metric_id="M01", headcount=5, delta=50.0)
    _, anomalies, gates = grade(metric_frame([cc]), CFG)
    assert len(anomalies) == 0
    assert gates["small_headcount"] == 1


def test_unknown_metric_raises():
    with pytest.raises(ValueError, match="没有定义"):
        grade(metric_frame([base_row(metric_id="M99")]), CFG)


def test_anomalies_sorted_by_level_then_abs_delta():
    rows = [
        base_row(delta=6.1, dim_value="A"),
        base_row(delta=-30.0, dim_value="B"),
        base_row(delta=11.0, dim_value="C"),
    ]
    _, anomalies, _ = grade(metric_frame(rows), CFG)
    assert list(anomalies["dim_value"]) == ["B", "C", "A"]
