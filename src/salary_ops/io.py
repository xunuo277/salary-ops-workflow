"""数据读取：三表统一用显式 dtype，避免 employee_id / month 被推断成数字。"""

from __future__ import annotations

from pathlib import Path
from typing import Dict

import pandas as pd

TABLE_FILES = {
    "hr_employee": "hr_employee.csv",
    "attendance": "attendance.csv",
    "payroll": "payroll.csv",
}

DTYPES = {
    "employee_id": "string",
    "month": "string",
    "employee_name": "string",
    "region": "string",
    "office": "string",
    "position": "string",
    "level": "string",
    "hire_date": "string",
    "leave_date": "string",
}

NUMERIC = [
    "base_salary",
    "commission",
    "perf_bonus",
    "deduction",
    "net_pay",
    "work_days",
    "overtime_hours",
    "absent_days",
]


def load_tables(data_dir: Path) -> Dict[str, pd.DataFrame]:
    tables: Dict[str, pd.DataFrame] = {}
    for name, filename in TABLE_FILES.items():
        path = data_dir / filename
        if not path.exists():
            raise FileNotFoundError(
                f"缺少数据文件 {path}。先运行 `salary-ops gen` 生成合成数据。"
            )
        df = pd.read_csv(path, dtype={k: v for k, v in DTYPES.items() if k in _columns(path)})
        for col in NUMERIC:
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce")
        tables[name] = df
    return tables


def _columns(path: Path) -> set:
    return set(pd.read_csv(path, nrows=0).columns)
