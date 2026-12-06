"""Excel 台账单测：结构、表头、告警配色、数字格式都要落在文件里，而不是只"看起来有"。

数据集故意缩小到 250 人 × 12 月：够触发全部 6 个 sheet 与告警配色，又不会让 CI 变慢。
"""

import pandas as pd
import pytest
from openpyxl import load_workbook

from salary_ops.excel import ALERT_FILL, HEADERS, WARN_FILL
from salary_ops.pipeline import run
from salary_ops.synthetic import SyntheticSpec, write_tables


@pytest.fixture(scope="module")
def result(tmp_path_factory):
    data_dir = tmp_path_factory.mktemp("data")
    write_tables(data_dir, SyntheticSpec(employees=250, months=12, seed=11))
    out_dir = tmp_path_factory.mktemp("out")
    return run(data_dir=data_dir, out_dir=out_dir)


@pytest.fixture(scope="module")
def workbook(result):
    return load_workbook(result.excel_path)


def test_workbook_written(result):
    assert result.excel_path is not None
    assert result.excel_path.name == "巡检台账.xlsx"
    assert result.excel_path.stat().st_size > 8_000


def test_sheet_layout(workbook):
    assert workbook.sheetnames == [
        "摘要",
        "异常清单",
        "归因建议",
        "指标明细",
        "多维汇总",
        "清洗日志",
    ]


def test_summary_sheet_has_title_and_status(workbook):
    ws = workbook["摘要"]
    assert "台账" in str(ws["A1"].value)
    texts = [
        str(cell.value)
        for row in ws.iter_rows(min_row=1, max_row=40, max_col=2)
        for cell in row
        if cell.value
    ]
    joined = "\n".join(texts)
    assert "本期概览" in joined
    assert "口径与边界" in joined
    assert "归因层" in joined  # 降级状态必须出现在摘要页，不能只写在控制台


def _header_row(ws):
    for row in ws.iter_rows(min_row=1, max_row=10):
        values = [c.value for c in row]
        if values and values[0] in set(HEADERS.values()):
            return row[0].row
    return None


def test_anomaly_sheet_uses_chinese_headers_and_covers_all_rows(result, workbook):
    ws = workbook["异常清单"]
    row = _header_row(ws)
    assert row is not None
    headers = [c.value for c in ws[row]]
    assert headers[:6] == ["级别", "维度", "维度值", "月份", "指标ID", "指标"]
    assert "变动" in headers

    data_rows = ws.max_row - row
    assert data_rows == len(result.anomalies)


def test_alert_rows_are_filled_red(workbook):
    ws = workbook["异常清单"]
    row = _header_row(ws)
    fills = {}
    for line in ws.iter_rows(min_row=row + 1, max_row=ws.max_row, max_col=2):
        level = str(line[0].value)
        fill = line[0].fill.fgColor.rgb or ""
        fills.setdefault(level, set()).add(fill[-6:] if fill else "")
    assert fills.get("告警") == {ALERT_FILL}
    assert fills.get("预警") == {WARN_FILL}


def test_delta_has_signed_number_format(workbook):
    ws = workbook["异常清单"]
    row = _header_row(ws)
    headers = [c.value for c in ws[row]]
    col = headers.index("变动") + 1
    first = ws.cell(row=row + 1, column=col)
    assert first.number_format == "+#,##0.00;-#,##0.00;0.00"


def test_attribution_sheet_is_separate_and_marked(result, workbook):
    """归因必须单独一页，并且每行都带“待验证”标记 —— 不能和数字混读。"""
    ws = workbook["归因建议"]
    assert "待验证假设" in str(ws["A1"].value)

    row = _header_row(ws)
    headers = [c.value for c in ws[row]]
    assert "归因假设" in headers
    assert "如何验证" in headers
    assert "标记" in headers

    marker_col = headers.index("标记") + 1
    markers = {
        ws.cell(row=line, column=marker_col).value
        for line in range(row + 1, ws.max_row + 1)
        if ws.cell(row=line, column=marker_col).value
    }
    assert markers == {"待验证"}
    assert ws.max_row - row >= len(result.attribution)


def test_metrics_and_dim_sheets_have_full_rows(result, workbook):
    ws = workbook["指标明细"]
    row = _header_row(ws)
    assert ws.max_row - row == len(result.metrics)

    ws = workbook["多维汇总"]
    row = _header_row(ws)
    assert ws.max_row - row == len(result.dim_month)


def test_clean_log_sheet_keeps_zero_hit_rules(result, workbook):
    ws = workbook["清洗日志"]
    row = _header_row(ws)
    assert ws.max_row - row == len(result.clean_log)


def test_freeze_panes_and_filter_set(workbook):
    ws = workbook["异常清单"]
    row = _header_row(ws)
    assert ws.freeze_panes == f"A{row + 1}"
    assert ws.auto_filter.ref is not None


def test_no_excel_flag_skips_file(tmp_path):
    from salary_ops.synthetic import write_tables as _write

    data_dir = tmp_path / "data"
    _write(data_dir, SyntheticSpec(employees=60, months=3, seed=3))
    result = run(data_dir=data_dir, out_dir=tmp_path / "out", excel=False)
    assert result.excel_path is None
    assert not (tmp_path / "out" / "巡检台账.xlsx").exists()


def test_attribution_csv_written(result):
    path = result.out_dir / "attribution.csv"
    assert path.exists()
    df = pd.read_csv(path)
    assert {"anomaly_id", "candidates", "assumption"} <= set(df.columns)
    assert df["assumption"].all()
