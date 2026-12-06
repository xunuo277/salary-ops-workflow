import pandas as pd
import pytest

from salary_ops.clean import apply_rules
from salary_ops.config import load_clean_rules

RULES = load_clean_rules()["tables"]


def rule(table: str, rule_id: str) -> list:
    matched = [r for r in RULES[table]["rules"] if r["id"] == rule_id]
    assert matched, f"规则 {rule_id} 不在配置里"
    return matched


@pytest.fixture
def hr() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "employee_id": ["E1", "E2"],
            "region": ["华东", "华东"],
            "office": ["上海办", "上海办"],
            "position": ["销售代表", "运营专员"],
            "hire_date": ["2025-01-01", "2025-01-01"],
            "leave_date": ["", "2025-03-15"],
        }
    )


@pytest.fixture
def payroll() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "employee_id": ["E1", "E1", "E2"],
            "month": ["2025-01", "2025-01", "2025-02"],
            "base_salary": [8000.0, 8000.0, 7000.0],
            "commission": [500.0, 520.0, 0.0],
            "perf_bonus": [0.0, 0.0, 0.0],
            "deduction": [-50.0, -50.0, -30.0],
            "net_pay": [8450.0, 8470.0, 6970.0],
        }
    )


def test_duplicate_key_keeps_last(payroll):
    out, log = apply_rules("payroll", payroll, rule("payroll", "C01_payroll_unique"))
    assert len(out) == 2
    # keep=last：保留后出现的那条（commission=520）
    assert out.loc[out["employee_id"] == "E1", "commission"].iloc[0] == 520.0
    assert log[0]["affected_rows"] == 1


def test_negative_amount_dropped(payroll):
    dirty = payroll.copy()
    dirty.loc[0, "net_pay"] = -999.0
    out, log = apply_rules("payroll", dirty, rule("payroll", "C03_amount_non_negative"))
    assert len(out) == len(dirty) - 1
    assert (out["net_pay"] >= 0).all()
    assert log[0]["affected_rows"] == 1


def test_positive_deduction_dropped(payroll):
    dirty = payroll.copy()
    dirty.loc[1, "deduction"] = 300.0
    out, log = apply_rules("payroll", dirty, rule("payroll", "C04_deduction_not_positive"))
    assert log[0]["affected_rows"] == 1
    assert (out["deduction"] <= 0).all()


def test_formula_flag_keeps_rows(payroll):
    dirty = payroll.copy()
    dirty.loc[0, "net_pay"] = 99999.0
    out, log = apply_rules("payroll", dirty, rule("payroll", "C06_net_pay_consistency"))
    assert len(out) == len(dirty)  # 打标不删行
    assert bool(out["dq_net_mismatch"].sum()) is True
    assert log[0]["action"] == "flag"
    assert log[0]["affected_rows"] >= 1


def test_formula_ignores_missing_values(payroll):
    dirty = payroll.copy()
    dirty.loc[0, "commission"] = None
    out, log = apply_rules("payroll", dirty, rule("payroll", "C06_net_pay_consistency"))
    assert not out.loc[0, "dq_net_mismatch"]  # 缺值不算不一致


def test_unknown_employee_dropped(payroll, hr):
    dirty = payroll.copy()
    dirty.loc[2, "employee_id"] = "E9999"
    out, log = apply_rules("payroll", dirty, rule("payroll", "C07_employee_exists"), ctx={"hr_employee": hr})
    assert "E9999" not in set(out["employee_id"])
    assert log[0]["affected_rows"] == 1


def test_stale_record_after_leave_dropped(hr):
    data = pd.DataFrame(
        {
            "employee_id": ["E2", "E2"],
            "month": ["2025-03", "2025-05"],
            "base_salary": [7000.0, 7000.0],
            "commission": [0.0, 0.0],
            "perf_bonus": [0.0, 0.0],
            "deduction": [0.0, 0.0],
            "net_pay": [7000.0, 7000.0],
        }
    )
    out, log = apply_rules("payroll", data, rule("payroll", "C08_employment_window"), ctx={"hr_employee": hr})
    # 2025-03 在职（离职日 03-15 仍属 3 月），2025-05 已离职
    assert list(out["month"]) == ["2025-03"]
    assert log[0]["affected_rows"] == 1


def test_before_hire_dropped(hr):
    data = pd.DataFrame(
        {
            "employee_id": ["E1"],
            "month": ["2024-12"],
            "base_salary": [8000.0],
            "commission": [0.0],
            "perf_bonus": [0.0],
            "deduction": [0.0],
            "net_pay": [8000.0],
        }
    )
    out, _ = apply_rules("payroll", data, rule("payroll", "C08_employment_window"), ctx={"hr_employee": hr})
    assert len(out) == 0


def test_log_records_percentage(payroll):
    out, log = apply_rules("payroll", payroll, rule("payroll", "C01_payroll_unique"))
    assert log[0]["affected_pct"] == pytest.approx(33.33, abs=0.01)
    assert log[0]["rows_after"] == len(out)
