import pandas as pd
import pytest

from salary_ops.pipeline import run
from salary_ops.synthetic import SyntheticSpec, write_tables


@pytest.fixture(scope="session")
def synthetic(tmp_path_factory):
    data_dir = tmp_path_factory.mktemp("synthetic")
    payload = write_tables(data_dir, SyntheticSpec(employees=900, months=12, seed=42))
    return data_dir, payload


@pytest.fixture(scope="session")
def result(synthetic, tmp_path_factory):
    data_dir, _ = synthetic
    out_dir = tmp_path_factory.mktemp("out")
    return run(data_dir=data_dir, out_dir=out_dir)


def test_data_scale_matches_resume_claim(synthetic):
    data_dir, payload = synthetic
    payroll = pd.read_csv(data_dir / "payroll.csv")
    hr = pd.read_csv(data_dir / "hr_employee.csv")
    # 简历口径：900+ 员工 × 12 个月，约 1.2 万条（含注入的脏数据）
    assert len(hr) == 900
    assert 9_000 <= len(payroll) <= 12_000


def test_clean_log_hits_injected_dirty_data(result, synthetic):
    _, payload = synthetic
    log = result.clean_log.set_index("rule_id")
    injected = payload["injected"]
    # 注入 120 条重复，规则命中数不应少于注入数（去重后只留一条）
    assert log.loc["C01_payroll_unique", "affected_rows"] >= injected["duplicate_rows"]
    assert log.loc["C08_employment_window", "affected_rows"] >= injected["stale_after_leave"]
    assert log.loc["A01_attendance_unique", "affected_rows"] >= injected["attendance_duplicate_rows"]
    # 打标规则不删行
    assert log.loc["C06_net_pay_consistency", "action"] == "flag"
    assert log.loc["C06_net_pay_consistency", "rows_after"] > 0


def test_planted_events_are_detected(result, synthetic):
    _, payload = synthetic
    anomalies = result.anomalies
    hits = []
    for event in payload["planted_events"]:
        metric_id, dim_type, dim_value, month = event["expect"]
        matched = anomalies[
            (anomalies["metric_id"] == metric_id)
            & (anomalies["dim_type"] == dim_type)
            & (anomalies["dim_value"] == dim_value)
            & (anomalies["month"] == month)
        ]
        if len(matched):
            hits.append(event["event"])

    assert len(hits) == len(payload["planted_events"]), f"漏报: 只命中 {hits}"


def test_every_anomaly_has_level_and_threshold(result):
    anomalies = result.anomalies
    assert len(anomalies) > 0
    assert set(anomalies["level"]) <= {"预警", "告警"}
    assert anomalies["threshold"].notna().all()
    assert (anomalies["delta"].abs() >= anomalies["threshold"]).all()


def test_quarterly_baseline_skips_first_months(result):
    # M01 用滞后 3 个月的基线，前 3 个月没有可比期
    m01 = result.anomalies[result.anomalies["metric_id"] == "M01"]
    assert (m01["month"] >= "2025-04").all()


def test_outputs_written(result):
    out = result.out_dir
    for name in ("clean_log.csv", "dim_month.csv", "metrics.csv", "anomalies.csv", "summary.md"):
        assert (out / name).exists(), f"缺少输出 {name}"
    summary = (out / "summary.md").read_text(encoding="utf-8")
    assert "清洗概览" in summary
    assert "异常清单" in summary
    assert "口径与边界" in summary


def test_dimension_coverage(result):
    dims = set(result.dim_month["dim_type"])
    # 三个维度：大区 / 办事处 / 岗位
    assert dims == {"region", "office", "position"}
    assert result.dim_month["month"].nunique() == 12
