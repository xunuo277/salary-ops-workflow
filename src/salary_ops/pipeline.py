"""编排：读取 → 清洗 → SQL 汇总 → 指标分级 → 归因（可选） → 报告/台账。

节点顺序是有意为之的：hr_employee 必须先清洗，payroll 的外键校验与在职区间校验
才有可信的参照表；这也是整个流程里唯一有"依赖顺序"的地方。

归因层放在分级之后、出报告之前：它只消费已算好的数值，不参与任何计算。
模型调用失败不会让流水线挂掉，但降级状态一定会写进 summary 与 Excel 摘要页 ——
"静默降级"比"报错"更危险，因为看报告的人会以为归因是真的跑过了。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict

import pandas as pd

from .attribution import attribute, load_attribution
from .clean import apply_rules
from .config import DATA_DIR, OUT_DIR, SQL_DIR, load_clean_rules, load_metrics
from .io import load_tables
from .llm import LLMConfig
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
    attribution: pd.DataFrame | None = None
    attrib_status: str = "未启用"
    excel_path: Path | None = None
    out_dir: Path = OUT_DIR

    @property
    def summary_path(self) -> Path:
        return self.out_dir / "summary.md"


def run(
    data_dir: Path | None = None,
    out_dir: Path | None = None,
    sql_dir: Path | None = None,
    top_n: int | None = None,
    attrib: bool = True,
    excel: bool = True,
    llm: LLMConfig | None = None,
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
    quarantine_total = sum(len(df) for df in quarantined.values())

    params = dict(metrics_cfg.get("params", {}))
    con = build_warehouse(cleaned, sql_dir, params)
    dim_month = fetch(con, "v_dim_month", "dim_type, dim_value, month")
    metric_raw = fetch(con, "v_metric", "dim_type, dim_value, month, metric_id")

    metrics_df, anomalies, gates = grade(metric_raw, metrics_cfg)

    # ---- 归因（可选增强）：只消费已算好的数值，不参与计算 ----
    attribution_df: pd.DataFrame | None = None
    attrib_status = "未启用（--no-attrib）"
    if attrib:
        attribution_result = attribute(
            anomalies=anomalies,
            metrics_all=metrics_df,
            clean_log=clean_log,
            quarantine_total=quarantine_total,
            cfg=load_attribution(),
            llm=llm if llm is not None else LLMConfig.from_env(),
        )
        attribution_df = attribution_result.table
        attrib_status = attribution_result.status

    top_n = int(top_n or params.get("top_n", 20))
    out_dir.mkdir(parents=True, exist_ok=True)
    write_csvs(out_dir, clean_log, dim_month, metrics_df, anomalies)
    if attribution_df is not None and len(attribution_df):
        attribution_df.to_csv(
            out_dir / "attribution.csv", index=False, encoding="utf-8-sig"
        )

    # 隔离集落盘：打标但不参与汇总的行，随时可查
    flagged_dir = out_dir / "flagged"
    flagged_dir.mkdir(parents=True, exist_ok=True)
    for table, df in quarantined.items():
        df.to_csv(flagged_dir / f"{table}.csv", index=False, encoding="utf-8-sig")

    months = sorted(dim_month["month"].dropna().unique())
    month_range = (months[0], months[-1]) if months else ("-", "-")
    quarantine_stats = {table: len(df) for table, df in quarantined.items()}
    write_summary(
        out_dir / "summary.md",
        clean_log,
        anomalies,
        metrics_cfg,
        top_n,
        table_stats,
        month_range,
        gates,
        quarantine_stats,
        attribution_df,
        attrib_status,
    )

    excel_path = _write_excel(
        out_dir,
        enabled=excel,
        clean_log=clean_log,
        dim_month=dim_month,
        metrics=metrics_df,
        anomalies=anomalies,
        attribution=attribution_df,
        meta={
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "month_range": month_range,
            "scale_text": (
                f"薪酬 {table_stats.get('payroll', 0):,} 行 / 考勤 {table_stats.get('attendance', 0):,} 行 "
                f"/ 花名册 {table_stats.get('hr_employee', 0):,} 行"
            ),
            "alerts": int((anomalies["level"] == "告警").sum()),
            "warns": int((anomalies["level"] == "预警").sum()),
            "compared": len(metrics_df),
            "gates": gates,
            "quarantine": quarantine_total,
            "attrib_status": attrib_status,
        },
    )

    return RunResult(
        clean_log=clean_log,
        dim_month=dim_month,
        metrics=metrics_df,
        anomalies=anomalies,
        gates=gates,
        table_stats=table_stats,
        attribution=attribution_df,
        attrib_status=attrib_status,
        excel_path=excel_path,
        out_dir=out_dir,
    )


def _write_excel(out_dir: Path, *, enabled: bool, **kwargs) -> Path | None:
    """Excel 是可选交付物：缺 openpyxl 时跳过并提示，不让整条流程失败。"""
    if not enabled:
        return None
    from .excel import write_workbook

    try:
        return write_workbook(out_dir / "巡检台账.xlsx", **kwargs)
    except ImportError as exc:
        print(f"跳过 Excel 导出：{exc}")
        return None
