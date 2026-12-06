"""Excel 台账：直接交给业务方接着用的版本。

样式克制，只为"哪一行需要先看"服务——表头、冻结窗格、数字格式、告警配色，
不做图表也不做合并花活。台账是拿来逐行核对的，任何多余装饰都在增加误读风险。

六个 sheet 的划分对应一次真实复核动线：
    摘要      先看结论（规模、异常数、闸门、归因层是否生效）
    异常清单  看"哪里偏了"——纯数字，不含推测
    归因建议  看"可能为什么"——全是假设，单独放一页，避免和数字混读
    指标明细  看全量 9 指标 × 维度 × 月份，任何时候都能自己复算
    多维汇总  底表，做下钻用
    清洗日志  我动了哪里、动了多少行
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

import pandas as pd

DIM_LABEL = {"region": "大区", "office": "办事处", "position": "岗位"}

HEADER_FILL = "1F3864"  # 深蓝
TITLE_FILL = "2E5496"
ALERT_FILL = "FFC7CE"  # 告警：浅红
WARN_FILL = "FFEB9C"  # 预警：浅黄
ALERT_FONT = "9C0006"
WARN_FONT = "8A6100"
NOTE_FONT = "595959"

TEXT_COLUMNS = {"candidates", "hypothesis", "evidence", "verify", "actions", "number_check", "desc"}
CENTER_COLUMNS = {"level", "month", "dim_label", "unit", "confidence", "action", "source", "assumption_label"}

# 中文表头：台账是给业务方看的，不要把 dim_label 这种字段名直接甩出去
HEADERS = {
    "level": "级别",
    "dim_label": "维度",
    "dim_value": "维度值",
    "month": "月份",
    "metric_id": "指标ID",
    "metric_name": "指标",
    "value": "当期",
    "prev_value": "基线",
    "delta": "变动",
    "unit": "单位",
    "threshold": "阈值",
    "impact_amount": "影响金额(元)",
    "headcount": "人数",
    "metric_layer": "层级",
    "layer": "层级",
    "baseline": "基线口径",
    "hypothesis": "归因假设",
    "evidence": "证据",
    "verify": "如何验证",
    "actions": "建议动作",
    "confidence": "置信度",
    "candidates": "候选原因(规则层)",
    "source": "来源",
    "number_check": "数字校验",
    "data_note": "数据提示",
    "assumption_label": "标记",
    "table": "表",
    "rule_id": "规则",
    "label": "类型",
    "action": "动作",
    "affected_rows": "影响行数",
    "affected_pct": "占比(%)",
    "rows_after": "剩余行数",
    "desc": "说明",
    "net_pay_total": "实发合计",
    "commission_total": "提成合计",
    "perf_bonus_total": "绩效合计",
    "deduction_abs": "扣款合计",
    "overtime_total": "加班工时",
    "work_days_total": "出勤天数",
    "left_cnt": "离职人数",
}


def _require_openpyxl():
    try:
        from openpyxl import Workbook  # noqa: F401
    except ImportError as exc:  # pragma: no cover - 取决于环境
        raise ImportError(
            "导出 Excel 需要 openpyxl，请执行：pip install \"salary-ops[excel]\""
        ) from exc


def _display_width(text: str) -> int:
    """中文按 2 个字符宽度算，否则列宽会明显偏窄。"""
    return sum(2 if ord(ch) > 127 else 1 for ch in str(text))


def _cell_value(value: Any) -> Any:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    if pd.isna(value):
        return None
    if isinstance(value, (pd.Timestamp, datetime)):
        return value.to_pydatetime() if hasattr(value, "to_pydatetime") else value
    if hasattr(value, "item"):  # numpy 标量
        return value.item()
    return value


def _number_format(column: str, dtype: Any) -> Optional[str]:
    if column == "delta":
        return "+#,##0.00;-#,##0.00;0.00"
    if column == "affected_pct":
        return "0.00"
    if pd.api.types.is_integer_dtype(dtype):
        return "#,##0"
    if pd.api.types.is_float_dtype(dtype):
        return "#,##0.00"
    return None


def _write_table(
    ws,
    df: pd.DataFrame,
    columns: Sequence[str],
    *,
    title: str = "",
    level_column: str = "level",
    start_row: int = 1,
    freeze: bool = True,
) -> int:
    """把 DataFrame 写进 worksheet，返回下一可用行号。"""
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    header_fill = PatternFill("solid", fgColor=HEADER_FILL)
    header_font = Font(color="FFFFFF", bold=True, size=10)
    thin = Side(style="thin", color="D9D9D9")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    row = start_row
    if title:
        ws.cell(row=row, column=1, value=title)
        cell = ws.cell(row=row, column=1)
        cell.font = Font(bold=True, size=12, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor=TITLE_FILL)
        ws.merge_cells(
            start_row=row, start_column=1, end_row=row, end_column=max(len(columns), 1)
        )
        row += 1

    header_row = row
    for idx, column in enumerate(columns, start=1):
        cell = ws.cell(row=header_row, column=idx, value=HEADERS.get(column, column))
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = border
    row += 1

    for _, record in df.iterrows():
        level = str(record.get(level_column, "") or "")
        row_fill = ALERT_FILL if level == "告警" else WARN_FILL if level == "预警" else None
        for idx, column in enumerate(columns, start=1):
            value = _cell_value(record.get(column))
            cell = ws.cell(row=row, column=idx, value=value)
            cell.border = border
            cell.font = Font(size=10)

            fmt = _number_format(column, df[column].dtype) if column in df else None
            if fmt and isinstance(value, (int, float)):
                cell.number_format = fmt
            if column in CENTER_COLUMNS:
                cell.alignment = Alignment(horizontal="center", vertical="center")
            elif column in TEXT_COLUMNS:
                cell.alignment = Alignment(vertical="top", wrap_text=True)
            else:
                cell.alignment = Alignment(vertical="center")

            if row_fill:
                cell.fill = PatternFill("solid", fgColor=row_fill)
                if column == level_column:
                    cell.font = Font(
                        size=10,
                        bold=True,
                        color=ALERT_FONT if level == "告警" else WARN_FONT,
                    )
        row += 1

    # 列宽：按内容实测，中文双宽；长文本列封顶，避免一列撑满屏幕
    for idx, column in enumerate(columns, start=1):
        label = HEADERS.get(column, column)
        width = _display_width(label) + 2
        if column in df:
            sample = df[column].astype(str).head(200)
            width = max(width, max((_display_width(v) for v in sample), default=0) + 2)
        cap = 60 if column in TEXT_COLUMNS else 28
        ws.column_dimensions[get_column_letter(idx)].width = min(max(width, 9), cap)

    ws.freeze_panes = ws.cell(row=header_row + 1, column=1) if freeze else None
    if len(df):
        ws.auto_filter.ref = (
            f"A{header_row}:{get_column_letter(len(columns))}{header_row + len(df)}"
        )
    return row + 1


def _write_kv_block(ws, row: int, title: str, items: Sequence[tuple]) -> int:
    from openpyxl.styles import Alignment, Font, PatternFill

    ws.cell(row=row, column=1, value=title)
    cell = ws.cell(row=row, column=1)
    cell.font = Font(bold=True, size=11, color="FFFFFF")
    cell.fill = PatternFill("solid", fgColor=TITLE_FILL)
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=4)
    row += 1

    for label, value in items:
        key_cell = ws.cell(row=row, column=1, value=label)
        key_cell.font = Font(size=10, bold=True, color=NOTE_FONT)
        key_cell.alignment = Alignment(vertical="center")
        value_cell = ws.cell(row=row, column=2, value=value)
        value_cell.font = Font(size=10)
        value_cell.alignment = Alignment(vertical="center", wrap_text=True)
        ws.merge_cells(start_row=row, start_column=2, end_row=row, end_column=4)
        row += 1
    return row + 1


def _fmt(value: Any, digits: int = 2, signed: bool = False) -> str:
    if value is None or pd.isna(value):
        return "-"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    return f"{number:+,.{digits}f}" if signed else f"{number:,.{digits}f}"


ANOMALY_COLUMNS = [
    "level",
    "dim_label",
    "dim_value",
    "month",
    "metric_id",
    "metric_name",
    "value",
    "prev_value",
    "delta",
    "unit",
    "threshold",
    "impact_amount",
    "headcount",
]

ATTRIB_COLUMNS = [
    "level",
    "dim_label",
    "dim_value",
    "month",
    "metric_id",
    "metric_name",
    "delta",
    "unit",
    # 先放规则候选、再放模型精修：没配模型时左半边就有内容，不会留一片空白
    "candidates",
    "hypothesis",
    "evidence",
    "verify",
    "actions",
    "confidence",
    "source",
    "number_check",
    "data_note",
    "assumption_label",
]

METRIC_COLUMNS = [
    "metric_id",
    "metric_name",
    "layer",
    "dim_label",
    "dim_value",
    "month",
    "headcount",
    "value",
    "prev_value",
    "delta",
    "unit",
    "baseline",
    "threshold",
    "level",
]

DIM_COLUMNS = [
    "dim_label",
    "dim_value",
    "month",
    "headcount",
    "net_pay_total",
    "commission_total",
    "perf_bonus_total",
    "deduction_abs",
    "overtime_total",
    "work_days_total",
    "left_cnt",
]

CLEAN_COLUMNS = [
    "table",
    "rule_id",
    "label",
    "action",
    "affected_rows",
    "affected_pct",
    "rows_after",
    "desc",
]


def _prepare(df: pd.DataFrame, columns: Iterable[str]) -> pd.DataFrame:
    out = df.copy()
    if "dim_type" in out and "dim_label" not in out:
        out["dim_label"] = out["dim_type"].map(DIM_LABEL).fillna(out["dim_type"])
    present = [c for c in columns if c in out.columns]
    return out[present]


def write_workbook(
    path: Path,
    *,
    meta: Dict[str, Any],
    clean_log: pd.DataFrame,
    dim_month: pd.DataFrame,
    metrics: pd.DataFrame,
    anomalies: pd.DataFrame,
    attribution: pd.DataFrame | None = None,
) -> Path:
    _require_openpyxl()
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    wb = Workbook()

    # ---------------- 摘要 ----------------
    ws = wb.active
    ws.title = "摘要"
    ws["A1"] = "薪酬成本异常监控 · 月度巡检台账"
    ws["A1"].font = Font(bold=True, size=16, color="FFFFFF")
    ws["A1"].fill = PatternFill("solid", fgColor=HEADER_FILL)
    ws.merge_cells("A1:D1")
    ws.row_dimensions[1].height = 28
    ws["A2"] = f"生成时间 {meta.get('generated_at', '-')} ｜ 数据来源：合成数据（结构与真实台账一致）"
    ws["A2"].font = Font(size=9, color=NOTE_FONT)
    ws.merge_cells("A2:D2")

    overview = [
        ("数据区间", f"{meta.get('month_range', ('-', '-'))[0]} ~ {meta.get('month_range', ('-', '-'))[1]}"),
        ("明细规模", meta.get("scale_text", "-")),
        (
            "异常命中",
            f"告警 {meta.get('alerts', 0):,} 条 / 预警 {meta.get('warns', 0):,} 条"
            f"（有效比较 {meta.get('compared', 0):,} 个）",
        ),
        (
            "闸门拦截",
            f"无基线 {meta.get('gates', {}).get('no_baseline', 0):,} / "
            f"小样本维度 {meta.get('gates', {}).get('small_headcount', 0):,} / "
            f"小基数 {meta.get('gates', {}).get('small_base', 0):,}",
        ),
        ("隔离行", f"{meta.get('quarantine', 0):,} 行（打标不参与汇总）"),
        ("归因层", meta.get("attrib_status", "-")),
    ]
    row = _write_kv_block(ws, 4, "一、本期概览", overview)

    top = anomalies.head(5).copy()
    if len(top):
        top["dim_label"] = top["dim_type"].map(DIM_LABEL).fillna(top["dim_type"])
        row = _write_table(
            ws,
            _prepare(top, ANOMALY_COLUMNS),
            ANOMALY_COLUMNS,
            title="二、最需要先看的 5 条（按级别与变动幅度排序）",
            start_row=row,
            freeze=False,  # 摘要页是滚动的版面，冻结会把上半截内容挡住
        )
    else:
        ws.cell(row=row, column=1, value="二、本期没有指标越过预警阈值")
        row += 2

    caveats = [
        ("口径", "数值由 SQL 计算，阈值由 metrics.yaml 判定；本表不做二次计算。"),
        ("基线", "M01/M02 用前 3 个月均值摊平季度奖脉冲，M04 与上一季度同月对比，其余用上月。"),
        ("归因", "“归因建议”页全部为待验证假设，不作为结论使用；数字由代码校验是否可溯源。"),
        ("清洗", "drop 的规则减少分母，flag 的行进隔离集不参与汇总；均记录在“清洗日志”页。"),
    ]
    _write_kv_block(ws, row, "三、口径与边界", caveats)

    # ---------------- 异常清单 ----------------
    ws = wb.create_sheet("异常清单")
    _write_table(
        ws,
        _prepare(anomalies, ANOMALY_COLUMNS),
        ANOMALY_COLUMNS,
        title=f"异常清单（{len(anomalies)} 条）",
    )

    # ---------------- 归因建议 ----------------
    ws = wb.create_sheet("归因建议")
    if attribution is not None and len(attribution):
        _write_table(
            ws,
            _prepare(attribution, ATTRIB_COLUMNS),
            ATTRIB_COLUMNS,
            title="归因建议（全部为待验证假设，请按 verify 列逐条核对后再使用）",
        )
        note_row = len(attribution) + 4
        ws.cell(
            row=note_row,
            column=1,
            value=f"归因层状态：{meta.get('attrib_status', '-')}。"
                  "source=rule 表示仅规则候选，source=llm 表示经模型精修，"
                  "llm→rule 表示模型输出因数字无法溯源被降级。",
        ).font = Font(size=9, color=NOTE_FONT)
    else:
        ws.cell(row=1, column=1, value="本期无异常，无归因建议").font = Font(size=10)

    # ---------------- 指标明细 ----------------
    ws = wb.create_sheet("指标明细")
    _write_table(
        ws,
        _prepare(metrics, METRIC_COLUMNS),
        METRIC_COLUMNS,
        title=f"指标明细（{len(metrics)} 行 = 9 指标 × 18 维度值 × 12 月，已剔除闸门拦截项）",
    )

    # ---------------- 多维汇总 ----------------
    ws = wb.create_sheet("多维汇总")
    _write_table(
        ws,
        _prepare(dim_month, DIM_COLUMNS),
        DIM_COLUMNS,
        title="多维汇总底表（大区 / 办事处 / 岗位 × 月份）",
        level_column="",
    )

    # ---------------- 清洗日志 ----------------
    ws = wb.create_sheet("清洗日志")
    touched = clean_log.copy()
    _write_table(
        ws,
        _prepare(touched, CLEAN_COLUMNS),
        CLEAN_COLUMNS,
        title=f"清洗日志（{len(touched)} 条规则，全部记账，含影响 0 行的）",
        level_column="",
    )

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path


__all__: List[str] = ["write_workbook"]
