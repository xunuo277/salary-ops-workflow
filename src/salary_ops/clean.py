"""规则清洗引擎。

设计取舍：
    - 规则写在 YAML 里，不在代码里硬编码。新增一条校验只需要改配置 + 补一个用例，
      这样"什么时候加了一条规则、它拦了多少行"是可审计的；
    - action=drop 与 action=flag 分开：能确认无效的才删（负数、重复、失效记录），
      "可疑但不确定"的只打标（加班 260 小时、实发对不上明细），避免静默丢掉真实数据；
      打标的行会进入隔离集，**不参与指标汇总**——否则一条 260 小时加班足以把整月人均拉到失真；
    - 每一步都记账：规则 id、影响行数、占比。清洗日志就是给业务方看的"我动了哪里"。
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Tuple

import pandas as pd

IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

RULE_TYPE_LABEL = {
    "unique": "重复记录",
    "not_null": "空值",
    "non_negative": "负数",
    "max": "超上限",
    "min": "低于下限",
    "formula": "公式不一致",
    "fk": "外键缺失",
    "employment_window": "失效记录",
}


def _apply_one(
    df: pd.DataFrame, rule: Dict[str, Any], ctx: Dict[str, pd.DataFrame]
) -> Tuple[pd.DataFrame, pd.Series]:
    """返回 (处理后的 df, 违规掩码)。掩码基于传入 df 的索引。"""
    rtype = rule["type"]
    index = df.index

    if rtype == "unique":
        cols = list(rule["columns"])
        keep = rule.get("keep", "last")
        dup = df.duplicated(subset=cols, keep=keep)
        return df, dup

    if rtype == "not_null":
        cols = list(rule["columns"])
        return df, df[cols].isna().any(axis=1)

    if rtype == "non_negative":
        cols = list(rule["columns"])
        return df, (df[cols] < 0).any(axis=1)

    if rtype in ("max", "min"):
        col = rule["column"]
        value = rule["value"]
        mask = df[col] > value if rtype == "max" else df[col] < value
        return df, mask.fillna(False)

    if rtype == "formula":
        expr = rule["expr"]
        evaluated = df.eval(expr)
        if not isinstance(evaluated, pd.Series):
            raise ValueError(f"规则 {rule['id']} 的表达式必须返回布尔列: {expr}")
        used = [c for c in IDENT_RE.findall(expr) if c in df.columns]
        usable = df[used].notna().all(axis=1) if used else pd.Series(True, index=index)
        return df, (~evaluated.astype(bool)) & usable

    if rtype == "fk":
        table, column = rule["ref"].split(".")
        if table not in ctx:
            raise KeyError(f"规则 {rule['id']} 依赖的表 {table} 尚未清洗")
        valid = set(ctx[table][column].dropna())
        return df, ~df[rule["column"]].isin(valid)

    if rtype == "employment_window":
        if "hr_employee" not in ctx:
            raise KeyError(f"规则 {rule['id']} 需要 hr_employee 作为在职区间来源")
        hr = ctx["hr_employee"]
        info = df[["employee_id", rule["month"]]].merge(
            hr[["employee_id", "hire_date", "leave_date"]], on="employee_id", how="left"
        )
        period = pd.to_datetime(info[rule["month"]], format="%Y-%m", errors="coerce").dt.to_period("M")
        hire = pd.to_datetime(info["hire_date"], errors="coerce").dt.to_period("M")
        leave = pd.to_datetime(info["leave_date"], errors="coerce").dt.to_period("M")
        before_hire = (period.notna() & hire.notna() & (period < hire)).fillna(False)
        after_leave = (period.notna() & leave.notna() & (period > leave)).fillna(False)
        mask = pd.Series((before_hire | after_leave).to_numpy(), index=index)
        return df, mask

    raise ValueError(f"未知规则类型: {rtype}（规则 {rule.get('id')}）")


def apply_rules(
    table: str,
    df: pd.DataFrame,
    rules: List[Dict[str, Any]],
    ctx: Dict[str, pd.DataFrame] | None = None,
) -> Tuple[pd.DataFrame, List[Dict[str, Any]]]:
    """按顺序执行规则，返回 (清洗后 df, 清洗日志)。"""
    ctx = ctx if ctx is not None else {}
    log: List[Dict[str, Any]] = []
    current = df

    for rule in rules:
        rule_id = rule.get("id") or f"{table}_{rule['type']}"
        action = rule.get("action", "drop")
        rows_before = len(current)
        current, mask = _apply_one(current, rule, ctx)
        mask = mask.reindex(current.index, fill_value=False).astype(bool)
        affected = int(mask.sum())

        if action == "flag":
            flag_name = rule.get("flag") or f"dq_{rule_id.lower()}"
            current[flag_name] = mask
        elif action == "drop":
            current = current.loc[~mask].copy()
        else:
            raise ValueError(f"规则 {rule_id} 的 action 只能是 drop 或 flag: {action}")

        log.append(
            {
                "table": table,
                "rule_id": rule_id,
                "type": rule["type"],
                "label": RULE_TYPE_LABEL.get(rule["type"], rule["type"]),
                "action": action,
                "flag_column": flag_name if action == "flag" else "",
                "affected_rows": affected,
                "affected_pct": round(affected / rows_before * 100, 2) if rows_before else 0.0,
                "rows_after": len(current),
                "desc": rule.get("desc", ""),
            }
        )

    return current, log
