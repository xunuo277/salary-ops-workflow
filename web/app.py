"""Web 版：把本地流水线包成"打开链接就能跑"的单页应用。

设计上有两条硬约束：

1. **服务器不做任何计算**。所有数字仍然由 `salary_ops.pipeline.run()` 产出，
   这一层只负责"收表 → 落盘 → 调用 → 把结果序列化给前端"。
   如果哪天 Web 版和 CLI 版的数字对不上，一定是这里多写了逻辑 —— 所以这里没有逻辑。

2. **上传即丢弃**。每次运行用独立的临时目录（`out/web_runs/<run_id>`），
   进程退出或超过保留期即清理。不写数据库、不记录上传内容、不在日志里打数据行。

启动：
    python -m salary_ops web --port 8000
    # 或 uvicorn web.app:app --port 8000
"""

from __future__ import annotations

import io
import json
import shutil
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

# Web 层直接跑仓库源码：部署环境不必先 `pip install -e .`，少一个可能失败的前置步骤
_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import pandas as pd
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from salary_ops.config import DATA_DIR, OUT_DIR
from salary_ops.io import TABLE_FILES
from salary_ops.pipeline import run as run_pipeline

WEB_DIR = Path(__file__).resolve().parent
STATIC_DIR = WEB_DIR / "static"
RUN_ROOT = OUT_DIR / "web_runs"

MAX_UPLOAD_BYTES = 32 * 1024 * 1024  # 单文件 32MB，超过基本是传错了
KEEP_RUNS = 20
RUN_TTL_SECONDS = 2 * 60 * 60

app = FastAPI(title="薪酬成本异常监控 · Web 版", docs_url="/api/docs")

# 上传识别靠列名而不是文件名：业务方导出的表叫什么都有可能
TABLE_SIGNATURE: Dict[str, set] = {
    "hr_employee": {"employee_id", "region", "office", "position"},
    "attendance": {"employee_id", "month", "work_days", "overtime_hours"},
    "payroll": {"employee_id", "month", "base_salary", "net_pay"},
}

TABLE_LABEL = {
    "hr_employee": "花名册",
    "attendance": "考勤",
    "payroll": "薪酬明细",
}

DOWNLOAD_WHITELIST = {"巡检台账.xlsx", "summary.md", "anomalies.csv", "attribution.csv", "clean_log.csv"}


@dataclass
class RunRecord:
    run_id: str
    out_dir: Path
    created_at: float = field(default_factory=time.time)


_runs: Dict[str, RunRecord] = {}
_lock = threading.Lock()


# ---------------------------------------------------------------- 工具函数


def _count_quarantined(out_dir: Path) -> int:
    """隔离集行数：只数行，不解析内容（这层不需要知道具体是谁被隔离）。"""
    total = 0
    flagged = out_dir / "flagged"
    if not flagged.exists():
        return 0
    for path in flagged.glob("*.csv"):
        with path.open("r", encoding="utf-8-sig") as fh:
            total += max(sum(1 for _ in fh) - 1, 0)
    return total


def _jsonable(df: pd.DataFrame) -> List[dict]:
    """DataFrame -> JSON 友好的 list[dict]，NaN 变 null，numpy 类型交给 pandas 处理。"""
    if df is None or not len(df):
        return []
    return json.loads(df.to_json(orient="records", force_ascii=False))


def _read_any(name: str, payload: bytes) -> List[Tuple[str, pd.DataFrame]]:
    """把上传文件读成 (sheet 名, DataFrame) 列表。csv 兼容 utf-8-sig / gbk。"""
    lower = name.lower()
    if lower.endswith(".xlsx") or lower.endswith(".xlsm"):
        try:
            sheets = pd.read_excel(io.BytesIO(payload), sheet_name=None, dtype=str)
        except Exception as exc:  # noqa: BLE001 —— 用户文件格式千奇百怪，统一转成 400
            raise HTTPException(400, f"{name} 读取失败：{exc}") from exc
        return [(f"{name}::{sheet}", df) for sheet, df in sheets.items()]
    if lower.endswith(".csv") or lower.endswith(".txt"):
        for encoding in ("utf-8-sig", "gbk", "utf-8"):
            try:
                df = pd.read_csv(io.BytesIO(payload), dtype=str, encoding=encoding)
                return [(name, df)]
            except UnicodeDecodeError:
                continue
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(400, f"{name} 读取失败：{exc}") from exc
        raise HTTPException(400, f"{name} 编码无法识别（试过 utf-8 / gbk）")
    raise HTTPException(400, f"不支持的文件类型：{name}（只收 .csv / .xlsx）")


def _match_table(df: pd.DataFrame) -> Optional[str]:
    cols = {str(c).strip() for c in df.columns}
    best, best_hit = None, 0
    for table, signature in TABLE_SIGNATURE.items():
        hit = len(signature & cols)
        if hit == len(signature) and hit > best_hit:
            best, best_hit = table, hit
    return best


def _materialize(files: List[Tuple[str, bytes]], dest: Path) -> Dict[str, dict]:
    """识别三张表并写成流水线要的文件名。返回每张表的来源与规模，供前端回显。"""
    found: Dict[str, dict] = {}
    for name, payload in files:
        if len(payload) > MAX_UPLOAD_BYTES:
            raise HTTPException(413, f"{name} 超过 {MAX_UPLOAD_BYTES // 1024 // 1024}MB 上限")
        for sheet, df in _read_any(name, payload):
            table = _match_table(df)
            if table is None:
                continue
            if table in found:
                # 同名表重复上传：保留先来的，后面的忽略但要在回执里说明
                found[table].setdefault("ignored", []).append(sheet)
                continue
            df.to_csv(dest / TABLE_FILES[table], index=False, encoding="utf-8-sig")
            found[table] = {
                "table": table,
                "label": TABLE_LABEL[table],
                "source": sheet,
                "rows": int(len(df)),
                "columns": len(df.columns),
            }

    missing = [TABLE_LABEL[t] for t in TABLE_FILES if t not in found]
    if missing:
        raise HTTPException(
            400,
            "缺少可识别的表：" + "、".join(missing) + "。三张表按列名识别，需要包含 "
            "employee_id / region / office / position（花名册），"
            "employee_id / month / work_days / overtime_hours（考勤），"
            "employee_id / month / base_salary / net_pay（薪酬明细）。",
        )
    return found


def _purge() -> None:
    """清理过期运行目录，避免磁盘被历史结果堆满。"""
    now = time.time()
    with _lock:
        stale = [
            run_id
            for run_id, rec in _runs.items()
            if now - rec.created_at > RUN_TTL_SECONDS
        ]
        for run_id in stale:
            rec = _runs.pop(run_id)
            shutil.rmtree(rec.out_dir, ignore_errors=True)
        if len(_runs) > KEEP_RUNS:
            ordered = sorted(_runs.values(), key=lambda r: r.created_at)
            for rec in ordered[: len(_runs) - KEEP_RUNS]:
                _runs.pop(rec.run_id, None)
                shutil.rmtree(rec.out_dir, ignore_errors=True)


def _result_payload(run_id: str, result, top: int = 20) -> dict:
    anomalies = result.anomalies
    attribution = result.attribution
    metrics = result.metrics
    months = sorted(result.dim_month["month"].dropna().unique())

    return {
        "run_id": run_id,
        "ok": True,
        "scale": result.table_stats,
        "month_range": [months[0], months[-1]] if months else ["-", "-"],
        "kpi": {
            "alerts": int((anomalies["level"] == "告警").sum()),
            "warns": int((anomalies["level"] == "预警").sum()),
            "compared": int(len(metrics)),
            "quarantined": _count_quarantined(result.out_dir),
            "rules_hit": int((result.clean_log["affected_rows"] > 0).sum()),
            "rules_total": int(len(result.clean_log)),
        },
        "gates": {str(k): int(v) for k, v in (result.gates or {}).items()},
        "attrib_status": result.attrib_status,
        "attrib_count": int(len(attribution)) if attribution is not None else 0,
        "attrib_llm": int((attribution["source"] == "llm").sum()) if attribution is not None and len(attribution) else 0,
        "clean_log": _jsonable(
            result.clean_log[result.clean_log["affected_rows"] > 0][
                ["table", "rule_id", "label", "action", "affected_rows", "affected_pct", "rows_after"]
            ]
        ),
        "anomalies": _jsonable(
            anomalies.head(top)[
                ["level", "dim_type", "dim_value", "month", "metric_name", "value",
                 "prev_value", "delta", "unit", "impact_amount"]
            ]
        ),
        "attribution": _jsonable(
            attribution.head(top)[
                ["dim_value", "month", "metric_name", "candidates", "hypothesis", "source", "verify"]
            ]
        ) if attribution is not None and len(attribution) else [],
        "downloads": {
            "excel": "/api/download/" + run_id + "/巡检台账.xlsx" if result.excel_path else None,
            "summary": "/api/download/" + run_id + "/summary.md",
            "anomalies": "/api/download/" + run_id + "/anomalies.csv",
            "attribution": "/api/download/" + run_id + "/attribution.csv"
            if (result.out_dir / "attribution.csv").exists() else None,
        },
    }


# ---------------------------------------------------------------- 路由


@app.get("/api/graph")
def graph_spec() -> JSONResponse:
    """节点清单：前端据此画流程，和 CLI 的编排顺序是同一份事实。"""
    nodes = [
        {"id": "read", "name": "读取三表", "desc": "花名册 / 考勤 / 薪酬明细，按列名识别", "io": "3 张表 → 内存"},
        {"id": "clean", "name": "规则清洗", "desc": "12 条规则，删行或打标隔离，逐条记日志", "io": "脏数据 → 可用集 + 留档"},
        {"id": "agg", "name": "SQL 汇总", "desc": "DuckDB 窗口函数，同季度对齐算基线", "io": "明细 → 维度×月份"},
        {"id": "grade", "name": "指标分级", "desc": "9 指标三道闸门，分预警/告警", "io": "数值 → 异常清单"},
        {"id": "attrib", "name": "归因建议", "desc": "规则候选，可选 LLM 精修 + 数字溯源", "io": "异常 → 待验证假设"},
        {"id": "report", "name": "出表", "desc": "巡检摘要 + Excel 台账 6 页", "io": "结果 → 交付物"},
    ]
    return JSONResponse({"nodes": nodes})


@app.get("/api/health")
def health() -> JSONResponse:
    return JSONResponse({"ok": True, "runs": len(_runs)})


@app.post("/api/run")
async def run(
    files: List[UploadFile] = File(default=[]),
    demo: bool = Form(default=False),
    attrib: bool = Form(default=True),
    top: int = Form(default=20),
) -> JSONResponse:
    _purge()
    run_id = uuid.uuid4().hex[:12]
    out_dir = RUN_ROOT / run_id
    data_dir = out_dir / "data"
    data_dir.mkdir(parents=True, exist_ok=True)

    try:
        if demo or not files:
            data_dir = DATA_DIR  # 内置合成数据：900 人 × 12 月，固定 seed
            source = {"demo": True}
        else:
            payloads = [(f.filename or "upload", await f.read()) for f in files]
            source = {"demo": False, "tables": _materialize(payloads, data_dir)}

        # 同一时刻只允许一个运行：流水线本身没状态，但并发会让 CPU 打满、响应超时
        with _lock:
            result = run_pipeline(
                data_dir=data_dir,
                out_dir=out_dir,
                top_n=int(top),
                attrib=bool(attrib),
                excel=True,
            )
            _runs[run_id] = RunRecord(run_id=run_id, out_dir=out_dir)
    except HTTPException:
        shutil.rmtree(out_dir, ignore_errors=True)
        raise
    except FileNotFoundError as exc:
        shutil.rmtree(out_dir, ignore_errors=True)
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 —— 前端要能看到原因，而不是只看到 500
        shutil.rmtree(out_dir, ignore_errors=True)
        raise HTTPException(500, f"流水线执行失败：{type(exc).__name__}: {exc}") from exc
    finally:
        for f in files:
            await f.close()

    body = _result_payload(run_id, result, top=int(top))
    body["source"] = source
    return JSONResponse(body)


@app.get("/api/download/{run_id}/{filename}")
def download(run_id: str, filename: str) -> FileResponse:
    if filename not in DOWNLOAD_WHITELIST:
        raise HTTPException(404, "文件不存在")
    record = _runs.get(run_id)
    if record is None:
        raise HTTPException(404, "结果已过期（保留 2 小时），请重新运行")
    path = record.out_dir / filename
    if not path.exists():
        raise HTTPException(404, "该次运行没有产出这个文件")
    return FileResponse(path, filename=filename)


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    return HTMLResponse(html)


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
