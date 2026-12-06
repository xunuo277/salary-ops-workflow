"""报告输出：CSV 明细 + Markdown 巡检摘要。

数字全部来自上游 DataFrame（清洗日志 / SQL 结果），这里只负责排版，
不做任何计算，保证报告和明细永远对得上。
"""

from __future__ import annotations

from pathlib import Path
from typing import Dict

import pandas as pd

DIM_LABEL = {"region": "大区", "office": "办事处", "position": "岗位"}


def _fmt(value: object, digits: int = 2) -> str:
    if value is None or pd.isna(value):
        return "-"
    if isinstance(value, str):
        return value
    if isinstance(value, (int,)) and not isinstance(value, bool):
        return f"{value:,}"
    # numpy 数值类型统一走 float 分支，避免 f-string 打出 1.0e+03 这类科学计数
    try:
        return f"{float(value):,.{digits}f}"
    except (TypeError, ValueError):
        return str(value)


def _table(df: pd.DataFrame, columns: Dict[str, str]) -> str:
    header = "| " + " | ".join(columns.values()) + " |"
    sep = "| " + " | ".join("---" for _ in columns) + " |"
    rows = []
    for _, row in df.iterrows():
        rows.append("| " + " | ".join(_fmt(row[col]) for col in columns) + " |")
    return "\n".join([header, sep, *rows])


def write_summary(
    path: Path,
    clean_log: pd.DataFrame,
    anomalies: pd.DataFrame,
    metrics_cfg: Dict,
    top_n: int,
    table_stats: Dict[str, int],
    month_range: tuple,
    gates: Dict[str, int] | None = None,
    quarantine_stats: Dict[str, int] | None = None,
) -> None:
    metric_name = {m["id"]: m["name"] for m in metrics_cfg["metrics"]}
    metric_unit = {m["id"]: m.get("unit", "") for m in metrics_cfg["metrics"]}

    lines = [
        "# 薪酬成本异常监控 · 月度巡检",
        "",
        f"- 数据区间：{month_range[0]} ~ {month_range[1]}",
        f"- 明细规模：薪酬 {table_stats.get('payroll', 0):,} 行 / 考勤 {table_stats.get('attendance', 0):,} 行 "
        f"/ 花名册 {table_stats.get('hr_employee', 0):,} 行",
        f"- 异常命中：告警 {(anomalies['level'] == '告警').sum()} 条，预警 {(anomalies['level'] == '预警').sum()} 条",
        "",
        "## 1. 清洗概览",
        "",
        "> 只列可能删行/打标的规则；一行没影响的规则不占篇幅。",
        "",
    ]

    touched = clean_log[clean_log["affected_rows"] > 0]
    if len(touched):
        view = touched[["table", "rule_id", "label", "action", "affected_rows", "affected_pct", "rows_after"]]
        lines.append(
            _table(
                view,
                {
                    "table": "表",
                    "rule_id": "规则",
                    "label": "类型",
                    "action": "动作",
                    "affected_rows": "影响行数",
                    "affected_pct": "占比(%)",
                    "rows_after": "剩余行数",
                },
            )
        )
    else:
        lines.append("本次数据未触发任何清洗规则。")
    lines += ["", "## 2. 异常清单 Top {}".format(top_n), ""]

    if len(anomalies):
        top = anomalies.head(top_n).copy()
        top["dim_label"] = top["dim_type"].map(DIM_LABEL)
        top["metric_full"] = top["metric_id"].map(metric_name)
        top["unit"] = top["metric_id"].map(metric_unit)
        lines.append(
            _table(
                top,
                {
                    "level": "级别",
                    "dim_label": "维度",
                    "dim_value": "维度值",
                    "month": "月份",
                    "metric_full": "指标",
                    "value": "当期",
                    "prev_value": "上期",
                    "delta": "变动",
                    "impact_amount": "影响金额(元)",
                },
            )
        )
        lines += [
            "",
            "> 变动单位：规模/产能类为 %，结构类为百分点（pp）。",
            "> 影响金额只对有金额含义的指标计算（规模、结构两层），产能层留空。",
        ]
    else:
        lines.append("本期没有指标越过预警阈值。")

    lines += [
        "",
        "## 3. 口径与边界",
        "",
        "- 阈值来自 `config/metrics.yaml`，是**业务假设**，应按公司实际波动分布回测后调整，不要照搬。",
        "- 基线口径逐项不同：M01/M02 用前 3 个月均值（摊平季度奖脉冲），M04 与上一季度同月对比，其余用上月。",
        "- 三道闸门：首月无基线、维度值当月人数 < `min_headcount`、基线绝对值 < `min_base` 的都不参与分级。",
    ]

    if gates:
        lines.append(
            f"- 本次被闸门拦截：无基线 {gates.get('no_baseline', 0):,} 条 / "
            f"小样本维度 {gates.get('small_headcount', 0):,} 条 / "
            f"小基数 {gates.get('small_base', 0):,} 条。"
        )

    lines += [
        "- 清洗阶段 `drop` 的规则会减少分母，`flag` 的行进入隔离集 `out/flagged/`、**不参与汇总**；",
        "  两种处理都记在清洗日志里，可回溯。",
    ]

    if quarantine_stats:
        detail = " / ".join(f"{k} {v:,} 行" for k, v in quarantine_stats.items() if v)
        lines.append(f"- 本次隔离（打标不参与计算）：{detail or '无'}。")

    lines += [
        "- 本报告只回答\"哪里偏了\"，不解释原因；归因建议由后续节点（LLM + 业务上下文）产出，且一律标注为待验证假设。",
        "",
    ]

    path.write_text("\n".join(lines), encoding="utf-8")


def write_csvs(
    out_dir: Path,
    clean_log: pd.DataFrame,
    dim_month: pd.DataFrame,
    metrics: pd.DataFrame,
    anomalies: pd.DataFrame,
) -> Dict[str, Path]:
    paths = {}
    for name, df in (
        ("clean_log", clean_log),
        ("dim_month", dim_month),
        ("metrics", metrics),
        ("anomalies", anomalies),
    ):
        path = out_dir / f"{name}.csv"
        df.to_csv(path, index=False, encoding="utf-8-sig")
        paths[name] = path
    return paths
