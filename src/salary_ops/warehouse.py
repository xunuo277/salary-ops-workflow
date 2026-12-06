"""DuckDB 数仓层：把清洗后的三表注册成视图，按顺序执行 sql/ 下的脚本。

为什么用 DuckDB 而不是纯 pandas：
    环比、结构占比、分区排序这类活本来就是 SQL 的强项，`LAG ... OVER (PARTITION BY ...)`
    一行写清楚，还留得下可读的 .sql 文件。DuckDB 免安装、直接读内存里的 DataFrame，
    又能跑真正的 SQL 语法（窗口函数、CTE、窗口命名），本地和 CI 都不需要起数据库。
"""

from __future__ import annotations

from pathlib import Path
from typing import Dict, Mapping

import duckdb
import pandas as pd


def _statements(sql: str) -> list[str]:
    body = "\n".join(line for line in sql.splitlines() if not line.strip().startswith("--"))
    return [stmt.strip() for stmt in body.split(";") if stmt.strip()]


def build_warehouse(
    tables: Mapping[str, pd.DataFrame],
    sql_dir: Path,
    params: Dict[str, object] | None = None,
) -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    for name, df in tables.items():
        con.register(name, df)

    files = sorted(sql_dir.glob("*.sql"))
    if not files:
        raise FileNotFoundError(f"{sql_dir} 下没有 .sql 文件")

    for path in files:
        sql = path.read_text(encoding="utf-8")
        for key, value in (params or {}).items():
            sql = sql.replace("{" + key + "}", str(value))
        for stmt in _statements(sql):
            con.execute(stmt)
    return con


def fetch(con: duckdb.DuckDBPyConnection, view: str, order_by: str = "") -> pd.DataFrame:
    sql = f"select * from {view}"
    if order_by:
        sql += f" order by {order_by}"
    return con.execute(sql).df()
