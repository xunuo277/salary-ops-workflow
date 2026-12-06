"""合成三表数据生成器。

为什么用合成数据：
    真实薪酬台账属于敏感数据，不能进公开仓库。这里按"与真实台账同结构"的方式生成
    员工 / 考勤 / 薪酬三张表，并**按固定 seed 注入已知类型的脏数据**，因此：

    - 结果可复现：同一 seed 每次生成字节一致的 CSV；
    - 清洗效果可验证：注入的脏数据条数即规则命中下界，可直接写进单测；
    - 可公开：不含任何真实个人信息。

口径说明：
    net_pay = base_salary + commission + perf_bonus + deduction
    其中 deduction 恒为负数（扣款为减项），这是后续 C04 规则的依据。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List

import numpy as np
import pandas as pd

REGIONS: Dict[str, List[str]] = {
    "华东": ["上海办", "杭州办", "南京办"],
    "华南": ["广州办", "深圳办"],
    "华北": ["北京办", "天津办"],
    "西南": ["成都办", "重庆办"],
}

POSITIONS: Dict[str, tuple] = {
    "销售代表": (6000, 9000),
    "销售主管": (12000, 18000),
    "运营专员": (7000, 10000),
    "客服专员": (5500, 7500),
    "技术支持": (9000, 13000),
}

LEVELS = ["P5", "P6", "P7", "P8"]

# 季度月（发绩效）
QUARTER_MONTHS = (3, 6, 9, 12)


@dataclass
class SyntheticSpec:
    employees: int = 900
    months: int = 12
    start_year: int = 2025
    seed: int = 42


def _months(spec: SyntheticSpec) -> List[str]:
    return [f"{spec.start_year}-{m:02d}" for m in range(1, spec.months + 1)]


def generate(
    spec: SyntheticSpec | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, Dict[str, int], List[dict]]:
    """返回 (hr_employee, attendance, payroll, 脏数据注入统计, 植入事件清单)。"""
    spec = spec or SyntheticSpec()
    rng = np.random.default_rng(spec.seed)
    months = _months(spec)
    n = spec.employees

    regions = rng.choice(list(REGIONS), size=n)
    offices = np.array([rng.choice(REGIONS[r]) for r in regions])
    positions = rng.choice(list(POSITIONS), size=n)

    hire_days = rng.integers(0, 1100, size=n)
    hire_date = (pd.Timestamp("2022-01-01") + pd.to_timedelta(hire_days, unit="D")).strftime("%Y-%m-%d")

    # 约 6% 员工在年内离职
    left_mask = rng.random(n) < 0.06
    # 离职发生在第 3 个月到倒数第 2 个月之间（留出"离职后仍有薪资"的脏数据空间）；
    # 月份太少时这个区间是空的，退化到首月，避免 np.random 抛 low >= high。
    leave_low, leave_high = 2, max(spec.months - 1, 3)
    leave_month_idx = rng.integers(leave_low, leave_high, size=n) if leave_high > leave_low else np.zeros(n, dtype=int)
    leave_date = [
        f"{months[idx]}-{rng.integers(1, 29):02d}" if flag else ""
        for idx, flag in zip(leave_month_idx, left_mask)
    ]

    base_salary = np.array([rng.integers(lo, hi) for lo, hi in (POSITIONS[p] for p in positions)]).astype(float)

    hr = pd.DataFrame(
        {
            "employee_id": [f"E{i:04d}" for i in range(1, n + 1)],
            "employee_name": [f"员工{i:04d}" for i in range(1, n + 1)],
            "region": regions,
            "office": offices,
            "position": positions,
            "level": rng.choice(LEVELS, size=n),
            "hire_date": hire_date,
            "leave_date": leave_date,
        }
    )

    # ---- 薪酬 + 考勤：员工 × 月份明细 ----
    # 加班按"人员基线 × 部门月度系数"生成，而不是每人每月独立随机：
    # 真实加班由项目节奏驱动，同部门同月高度相关，独立随机会造出大量假波动，
    # 让 M06 的告警全部变成噪声（这一点在初版数据上被验证过）。
    ot_base = rng.uniform(5, 20, size=n)
    # 注意 sorted：set 的迭代顺序受字符串哈希随机化影响，会让同一个 seed 生成不同数据
    ot_factor = {
        (office, month): 1.0 + 0.12 * np.sin((m_idx + 1) / 12 * 2 * np.pi) + rng.uniform(-0.05, 0.05)
        for office in sorted(set(offices))
        for m_idx, month in enumerate(months)
    }

    rows, att_rows = [], []
    for i in range(n):
        emp = hr.iloc[i]
        hire_period = emp["hire_date"][:7]
        leave_period = emp["leave_date"][:7] if emp["leave_date"] else None
        for m_idx, month in enumerate(months):
            if month < hire_period:
                continue
            if leave_period and month > leave_period:
                continue  # 正常情况不再发放，失效记录由 _inject_dirty 单独注入

            seasonal = 1.0 + 0.25 * np.sin((m_idx + 1) / 12 * 2 * np.pi)
            if emp["position"] in ("销售代表", "销售主管"):
                commission = round(base_salary[i] * rng.uniform(0.05, 0.35) * seasonal, 2)
            elif emp["position"] == "运营专员":
                commission = round(base_salary[i] * rng.uniform(0.0, 0.08), 2)
            else:
                commission = 0.0
            perf_bonus = round(base_salary[i] * rng.uniform(0.1, 0.4), 2) if (m_idx + 1) in QUARTER_MONTHS else 0.0
            deduction = -round(rng.uniform(0, 300), 2)
            net_pay = round(base_salary[i] + commission + perf_bonus + deduction, 2)

            rows.append(
                {
                    "employee_id": emp["employee_id"],
                    "month": month,
                    "base_salary": round(base_salary[i], 2),
                    "commission": commission,
                    "perf_bonus": perf_bonus,
                    "deduction": deduction,
                    "net_pay": net_pay,
                }
            )
            work_days = float(min(22, max(0, int(rng.normal(21, 1.2)))))
            overtime = ot_base[i] * ot_factor[(emp["office"], month)] * rng.uniform(0.9, 1.1)
            att_rows.append(
                {
                    "employee_id": emp["employee_id"],
                    "month": month,
                    "work_days": work_days,
                    "overtime_hours": round(float(max(0.0, overtime)), 1),
                    "absent_days": round(float(max(0, 22 - work_days)), 1),
                }
            )

    payroll = pd.DataFrame(rows)
    attendance = pd.DataFrame(att_rows)

    events = _plant_events(payroll, attendance, hr)
    payroll, attendance, injected = _inject_dirty(payroll, attendance, hr, rng, months)
    injected["planted_events"] = len(events)
    return hr, attendance, payroll, injected, events


# 人为植入的"真实业务事件"，用于验证指标能不能抓到该抓的东西
# （如果没有这些事件，问题就变成"指标全是噪声"，反而看不出灵敏度）
PLANTED_EVENTS = [
    {
        "event": "华东大区提成方案上调",
        "target": {"region": "华东", "month_from": "2025-09"},
        "effect": "commission ×2.6",
        "expect": ("M03", "region", "华东", "2025-09"),
    },
    {
        "event": "深圳办项目冲刺加班激增",
        "target": {"office": "深圳办", "month": "2025-07"},
        "effect": "overtime ×2.5",
        "expect": ("M06", "office", "深圳办", "2025-07"),
    },
    {
        "event": "北京办集中调薪",
        "target": {"office": "北京办", "month": "2025-11"},
        "effect": "base_salary ×1.35",
        "expect": ("M01", "office", "北京办", "2025-11"),
    },
]


def _plant_events(payroll: pd.DataFrame, attendance: pd.DataFrame, hr: pd.DataFrame) -> List[dict]:
    """在合成数据里植入 3 个已知事件，返回事件清单（即"应被检出"的期望集合）。"""
    org = hr[["employee_id", "region", "office"]]
    pay = payroll.merge(org, on="employee_id", how="left")

    # 事件 1：华东大区从 2025-09 起提成方案上调
    mask = (pay["region"] == "华东") & (pay["month"] >= "2025-09")
    pay.loc[mask, "commission"] = (pay.loc[mask, "commission"] * 2.6).round(2)

    # 事件 3：北京办 2025-11 集中调薪
    mask = (pay["office"] == "北京办") & (pay["month"] == "2025-11")
    pay.loc[mask, "base_salary"] = (pay.loc[mask, "base_salary"] * 1.35).round(2)

    pay["net_pay"] = (
        pay["base_salary"] + pay["commission"] + pay["perf_bonus"] + pay["deduction"]
    ).round(2)
    payroll[["commission", "base_salary", "net_pay"]] = pay[["commission", "base_salary", "net_pay"]]

    # 事件 2：深圳办 2025-07 项目冲刺加班
    att = attendance.merge(org, on="employee_id", how="left")
    mask = (att["office"] == "深圳办") & (att["month"] == "2025-07")
    att.loc[mask, "overtime_hours"] = (att.loc[mask, "overtime_hours"] * 2.5).round(1)
    attendance["overtime_hours"] = att["overtime_hours"]

    return PLANTED_EVENTS


def _inject_dirty(
    payroll: pd.DataFrame,
    attendance: pd.DataFrame,
    hr: pd.DataFrame,
    rng: np.random.Generator,
    months: List[str],
) -> tuple[pd.DataFrame, pd.DataFrame, Dict[str, int]]:
    """注入 12 类典型脏数据，返回 (payroll, attendance, 每类注入条数)。

    注入条数是清洗规则命中的**下界**：一条重复行会被去重规则删掉一次，
    一条负数会被非负规则删掉一次，因此可以直接在测试里断言。
    """
    injected: Dict[str, int] = {}

    def pick(df: pd.DataFrame, k: int) -> np.ndarray:
        return rng.choice(len(df), size=min(k, len(df)), replace=False)

    # 1) 重复发放记录（同员工同月两条，金额不同）
    dup_idx = pick(payroll, 120)
    dup = payroll.iloc[dup_idx].copy()
    dup["net_pay"] = (dup["net_pay"] + 88.88).round(2)
    payroll = pd.concat([payroll, dup], ignore_index=True)
    injected["duplicate_rows"] = len(dup)

    # 2) 实发为负
    idx = pick(payroll, 25)
    payroll.loc[payroll.index[idx], "net_pay"] = -999.0
    injected["negative_net_pay"] = len(idx)

    # 3) 基本工资为负
    idx = pick(payroll, 15)
    payroll.loc[payroll.index[idx], "base_salary"] = -8000.0
    injected["negative_base_salary"] = len(idx)

    # 4) 扣款符号用反（正数）
    idx = pick(payroll, 20)
    payroll.loc[payroll.index[idx], "deduction"] = 500.0
    injected["positive_deduction"] = len(idx)

    # 5) 基本工资超出合理上限
    idx = pick(payroll, 10)
    payroll.loc[payroll.index[idx], "base_salary"] = 380000.0
    injected["salary_over_cap"] = len(idx)

    # 6) 实发与明细不一致
    idx = pick(payroll, 90)
    payroll.loc[payroll.index[idx], "net_pay"] = payroll.loc[payroll.index[idx], "net_pay"] + 1234.56
    injected["net_mismatch"] = len(idx)

    # 7) 月份为空
    idx = pick(payroll, 12)
    payroll.loc[payroll.index[idx], "month"] = None
    injected["null_month"] = len(idx)

    # 8) 花名册里不存在的员工
    ghost = payroll.iloc[pick(payroll, 30)].copy()
    ghost["employee_id"] = "E9999"
    payroll = pd.concat([payroll, ghost], ignore_index=True)
    injected["unknown_employee"] = len(ghost)

    # 9) 失效记录：已离职员工离职后仍在发放
    left = hr[hr["leave_date"].astype(bool)]
    stale_rows = []
    for _, emp in left.head(40).iterrows():
        leave_month = emp["leave_date"][:7]
        later = [m for m in months if m > leave_month]
        if not later:
            continue
        stale_rows.append(
            {
                "employee_id": emp["employee_id"],
                "month": later[0],
                "base_salary": 8000.0,
                "commission": 0.0,
                "perf_bonus": 0.0,
                "deduction": 0.0,
                "net_pay": 8000.0,
            }
        )
    if stale_rows:
        payroll = pd.concat([payroll, pd.DataFrame(stale_rows)], ignore_index=True)
    injected["stale_after_leave"] = len(stale_rows)

    # 考勤脏数据
    idx = pick(attendance, 60)
    att_dups = attendance.iloc[idx].copy()
    attendance = pd.concat([attendance, att_dups], ignore_index=True)
    injected["attendance_duplicate_rows"] = len(att_dups)

    idx = pick(attendance, 40)
    attendance.loc[attendance.index[idx], "overtime_hours"] = 260.0
    injected["overtime_outlier"] = len(idx)

    idx = pick(attendance, 15)
    attendance.loc[attendance.index[idx], "work_days"] = -3.0
    injected["negative_work_days"] = len(idx)

    payroll = payroll.sample(frac=1.0, random_state=7).reset_index(drop=True)
    attendance = attendance.sample(frac=1.0, random_state=11).reset_index(drop=True)
    return payroll, attendance, injected


def write_tables(
    out_dir: Path,
    spec: SyntheticSpec | None = None,
) -> Dict[str, object]:
    """生成三表并落盘，返回注入统计与植入事件。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    hr, attendance, payroll, injected, events = generate(spec)
    hr.to_csv(out_dir / "hr_employee.csv", index=False)
    attendance.to_csv(out_dir / "attendance.csv", index=False)
    payroll.to_csv(out_dir / "payroll.csv", index=False)
    payload = {
        "injected": injected,
        "planted_events": events,
        "rows": len(payroll),
    }
    (out_dir / "injected_issues.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return payload
