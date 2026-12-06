"""Web 层用例：只测"收表对不对、回执齐不齐、下载拦不拦得住"。

不测数字正确性 —— 那是 test_pipeline / test_metrics 的事。
Web 层多写的每一行逻辑，都是 CLI 版和 Web 版数字不一致的隐患。
"""

from __future__ import annotations

import io
from pathlib import Path

import pytest

pytest.importorskip("fastapi", reason="Web 层需要 fastapi")
pytest.importorskip("httpx", reason="TestClient 需要 httpx")

from fastapi.testclient import TestClient  # noqa: E402

from salary_ops.config import DATA_DIR  # noqa: E402
from web.app import app  # noqa: E402

client = TestClient(app)


def _csv(name: str) -> tuple[str, bytes, str]:
    payload = (DATA_DIR / f"{name}.csv").read_bytes()
    return (f"{name}.csv", payload, "text/csv")


def test_graph_has_six_nodes():
    data = client.get("/api/graph").json()
    ids = [n["id"] for n in data["nodes"]]
    assert ids == ["read", "clean", "agg", "grade", "attrib", "report"]


def test_index_renders():
    res = client.get("/")
    assert res.status_code == 200
    assert "薪酬成本异常监控" in res.text


def test_demo_run_returns_receipt():
    res = client.post("/api/run", data={"demo": "true", "attrib": "false", "top": "5"})
    assert res.status_code == 200, res.text
    body = res.json()

    assert body["source"] == {"demo": True}
    assert body["scale"]["payroll"] > 0
    assert body["kpi"]["compared"] > 0
    assert len(body["anomalies"]) <= 5
    # 关掉归因，就不该有归因产出 —— 静默产出比报错更糟
    assert body["attribution"] == []
    assert body["downloads"]["excel"]
    assert body["downloads"]["summary"].startswith("/api/download/")


def test_upload_three_csv_matches_demo_numbers():
    files = [
        ("files", _csv("hr_employee")),
        ("files", _csv("attendance")),
        ("files", _csv("payroll")),
    ]
    res = client.post("/api/run", files=files, data={"attrib": "false", "top": "5"})
    assert res.status_code == 200, res.text
    body = res.json()

    assert body["source"]["tables"]["payroll"]["rows"] == body["scale"]["payroll"]
    assert body["kpi"]["alerts"] >= 0
    demo = client.post("/api/run", data={"demo": "true", "attrib": "false"}).json()
    # 同一份数据无论走"内置"还是"上传"，结论必须一模一样
    assert body["kpi"]["alerts"] == demo["kpi"]["alerts"]
    assert body["kpi"]["warns"] == demo["kpi"]["warns"]


def test_missing_table_is_rejected_with_reason():
    res = client.post("/api/run", files=[("files", _csv("payroll"))], data={"top": "5"})
    assert res.status_code == 400
    assert "缺少可识别的表" in res.json()["detail"]


def test_unsupported_file_type_is_rejected():
    res = client.post(
        "/api/run",
        files=[("files", ("a.json", b"{}", "application/json"))],
        data={"top": "5"},
    )
    assert res.status_code == 400
    assert "不支持的文件类型" in res.json()["detail"]


def test_download_whitelist_and_expiry():
    body = client.post("/api/run", data={"demo": "true", "attrib": "false"}).json()
    run_id = body["run_id"]

    ok = client.get(f"/api/download/{run_id}/summary.md")
    assert ok.status_code == 200
    assert "# 薪酬成本异常监控" in ok.text

    # 白名单之外的文件不给下：哪怕它真的躺在目录里
    assert client.get(f"/api/download/{run_id}/data/payroll.csv").status_code == 404
    assert client.get("/api/download/not-a-run/summary.md").status_code == 404


def test_uploaded_dir_keeps_only_normalized_files():
    """上传目录只应留三张规范名的 csv，不该把原始文件名/临时文件攒在里面。"""
    res = client.post(
        "/api/run",
        files=[("files", _csv(t)) for t in ("hr_employee", "attendance", "payroll")],
        data={"attrib": "false", "top": "3"},
    )
    run_id = res.json()["run_id"]
    data_dir = Path("out") / "web_runs" / run_id / "data"
    assert data_dir.exists()
    assert sorted(p.name for p in data_dir.iterdir()) == [
        "attendance.csv",
        "hr_employee.csv",
        "payroll.csv",
    ]


def test_json_payload_has_no_nan():
    """NaN 不是合法 JSON：pandas 的 NaN 必须在序列化前变成 null。"""
    res = client.post("/api/run", data={"demo": "true", "attrib": "false"})
    assert "NaN" not in res.text
    assert "Infinity" not in res.text
    for row in res.json()["anomalies"]:
        assert row["impact_amount"] is None or isinstance(row["impact_amount"], (int, float))
