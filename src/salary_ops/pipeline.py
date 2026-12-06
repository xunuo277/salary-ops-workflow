"""编排：读取 → 清洗 → SQL 汇总 → 指标分级 → 出报告。

节点顺序是有意为之的：hr_employee 必须先清洗，payroll 的外键校验与在职区间校验
才有可信的参照表；这也是整个流程里唯一有"依赖顺序"的地方。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict

import pandas as pd

from .clean import apply_rules
from .config import DATA_DIR, OUT_DIR, SQL_DIR, load_clean_rules, load_metrics
from .io import load_tables
from .metrics import grade
from .report import write_csvs, write_summary
from .warehouse import build_warehouse, fetch

CLEAN_ORDER = ("hr_employee", "attendance", "payroll")


@dataclass
class RunResult:
    clean_log: pd.DataFrame
    dim_month: pd.DataFrame
    metrics: pd.DataFrame
    anomalies: pd.DataFrame
    gates: Dict[str, int] = field(default_factory=dict)
    table_stats: Dict[str, int] = field(default_factory=dict)
    out_dir: Path = OUT_DIR

    @property
    def summary_path(self) -> Path:
        return self.out_dir / "summary.md"


def run(
    data_dir: Path | None = None,
    out_dir: Path | None = None,
    sql_dir: Path | None = None,
    top_n: int | None = None,
) -> RunResult:
    data_dir = Path(data_dir or DATA_DIR)
    out_dir = Path(out_dir or OUT_DIR)
    sql_dir = Path(sql_dir or SQL_DIR)

    rules_cfg = load_clean_rules()
    metrics_cfg = load_metrics()

    raw = load_tables(data_dir)
    table_stats = {name: len(df) for name, df in raw.items()}

    cleaned: Dict[str, pd.DataFrame] = {}
    quarantined: Dict[str, pd.DataFrame] = {}
    log_rows = []
    for table in CLEAN_ORDER:
        table_rules = rules_cfg["tables"][table]["rules"]
        df, log = apply_rules(table, raw[table], table_rules, ctx=cleaned)
        log_rows.extend(log)

        # 打标行不删、但要隔离：它们可能是真实数据（不能扔），也可能严重失真（不能进均值），
        # 所以单独留档 out/flagged/*.csv，指标计算只用"干净可用"的部分。
        flag_cols = [row["flag_column"] for row in log if row["flag_column"]]
        if flag_cols:
            mask = df[flag_cols].any(axis=1)
            quarantined[table] = df.loc[mask].copy()
            cleaned[table] = df.loc[~mask].drop(columns=flag_cols).copy()
        else:
            cleaned[table] = df

    clean_log = pd.DataFrame(log_rows)

    params = dict(metrics_cfg.get("params", {}))
    con = build_warehouse(cleaned, sql_dir, params)
    dim_month = fetch(con, "v_dim_month", "dim_type, dim_value, month")
    metric_raw = fetch(con, "v_metric", "dim_type, dim_value, month, metric_id")

    metrics_df, anomalies, gates = grade(metric_raw, metrics_cfg)

    top_n = int(top_n or params.get("top_n", 20))
    out_dir.mkdir(parents=True, exist_ok=True)
    write_csvs(out_dir, clean_log, dim_month, metrics_df, anomalies)

    # 隔离集落盘：打标但不参与汇总的行，随时可查
    flagged_dir = out_dir / "flagged"
    flagged_dir.mkdir(parents=True, exist_ok=True)
    for table, df in quarantined.items():
        df.to_csv(flagged_dir / f"{table}.csv", index=False, encoding="utf-8-sig")

    months = sorted(dim_month["month"].dropna().unique())
    month_range = (months[0], months[-1]) if months else ("-", "-")
    write_summary(
        out_dir / "summary.md",
        clean_log,
        anomalies,
        metrics_cfg,
        top_n,
        table_stats,
        month_range,
        gates,
        {table: len(df) for table, df in quarantined.items()},
    )

    return RunResult(
        clean_log=clean_log,
        dim_month=dim_month,
        metrics=metrics_df,
        anomalies=anomalies,
        gates=gates,
        table_stats=table_stats,
        out_dir=out_dir,
    )
