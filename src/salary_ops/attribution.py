"""归因层：规则候选（确定性）→ 模型精修（可选）→ 数字溯源校验。

三层顺序不能颠倒，因为每层都在给下一层"兜底"：

    1. 规则候选：纯代码，按"指标 × 方向 × 关联信号"给出候选原因。没有模型也能跑，
       这也是 CI 里唯一被断言的路径 —— 结果确定、可复现。
    2. 模型精修：把候选 + 证据包交给模型，组织成"假设 / 证据 / 怎么验证 / 建议动作"。
       只在配好凭证时启用，且只跑最严重的 N 条（成本控制）。
    3. 数字溯源：模型输出里出现的每个数字，都必须在证据包里出现过；编造的数字会被
       记下来，占比超阈值就整条降级回规则候选。

一条硬约定：所有结论强制 ``assumption = True``。归因是假设，不是事实，这个标记会
一路带到 CSV、Excel 和 Markdown 摘要里，避免有人把"推测"当"结论"直接发出去。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

import pandas as pd

from .config import CONFIG_DIR, load_yaml
from .llm import LLMConfig, LLMError, chat

DIM_LABEL = {"region": "大区", "office": "办事处", "position": "岗位"}
CONFIDENCE_SET = {"high", "medium", "low"}
CONFIDENCE_LABEL = {"high": "高", "medium": "中", "low": "低"}

# 模型输出里的数字：容忍四舍五入与口语化（137 与 137.29 视为同一数），
# 但不容忍跨量级偏差（139 会判定为无法溯源）。
NUMBER_RE = re.compile(r"-?\d+(?:\.\d+)?")
FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.S)


@dataclass(frozen=True)
class Rule:
    """一条候选原因规则。

    ``requires`` 是关联信号的门槛条件：(信号名, 方向, 阈值)。信号名可以是
    其它指标 id（M01..M09），也可以是伪信号 ``headcount``（人数环比）。
    """

    metric_id: str
    direction: str  # "up" / "down"
    cause: str
    requires: Tuple[Tuple[str, str, float], ...] = ()


# 规则表：只写"证据包里能验证"的因果，不写没有信号支撑的猜测。
# 顺序即优先级，命中的前 N 条进候选（带 requires 的比不带的具体，所以排前面）。
RULES: Tuple[Rule, ...] = (
    Rule("M01", "up", ("编制扩张带动总量上行：先拆成"
                       "（新增人数 × 人均成本）与（存量人员成本变化）两块"),
         (("headcount", "up", 2.0),)),
    Rule("M01", "up", "人均成本上行（调薪 / 奖金 / 加班费），与人数变化无关",
         (("M02", "up", 5.0),)),
    Rule("M01", "up", "离职集中期的补偿或末月结薪抬高了当月成本",
         (("M08", "up", 20.0),)),
    Rule("M01", "up", "月度总量上行：先看是否撞上奖金/加班费的发放节奏，再看人数"),
    Rule("M01", "down", "总量回落：核对是否为人员净流出或奖金发放月份差异"),
    Rule("M02", "up", "人均加班上行带动实发（加班费并入）",
         (("M06", "up", 15.0),)),
    Rule("M02", "up", "固定薪或一次性发放上行：核对调薪名单、补发与年终奖"),
    Rule("M02", "down", "人均成本回落：核对是否有批量离职（低薪段人员流出会拉低均值）"),
    Rule("M03", "up", "提成方案或业绩口径变化，提成占实发比上升"),
    Rule("M03", "down", "提成方案收紧或业绩未达标，提成占比下降"),
    Rule("M04", "up", "绩效奖金计提上调（考核松紧或方案变更）"),
    Rule("M04", "down", "绩效奖金计提下调或考核收紧"),
    Rule("M05", "up", "扣款增加：核对考勤扣款与差错扣款明细，区分制度性扣款与个案"),
    Rule("M05", "down", "扣款减少：可能是扣款规则放宽，也可能是上月一次性扣款未延续"),
    Rule("M06", "up", "缺勤上升由加班补偿：先看排班与请假结构，而非直接加人",
         (("M07", "down", 2.0),)),
    Rule("M06", "up", "工作量上行（项目节点 / 旺季）：核对项目排期与交付节点"),
    Rule("M06", "down", "工作量回落：注意是否与产出同步下降（人效是否恶化）"),
    Rule("M07", "down", "出勤率下降：区分请假、旷工与新入职未满勤三种成因"),
    Rule("M07", "up", "出勤率回升：核对是否与上月集中请假或节假日安排有关"),
    Rule("M08", "up", "离职集中：核对离职原因分布，判断是否集中在某岗位或某管理者"),
    Rule("M08", "down", "离职回落：注意上月是否已有集中流失，本月可能是滞后效应"),
    Rule("M09", "up", "该维度实发占全公司比重上升，资源向其倾斜"),
    Rule("M09", "down", "该维度比重下降：可能是资源转移，也可能是人员净流出"),
)


@dataclass
class AttributionResult:
    table: pd.DataFrame
    status: str = "rule-only"
    provider: str = ""
    note: str = ""


def load_attribution(path=None) -> Dict[str, Any]:
    return load_yaml(path or CONFIG_DIR / "attribution.yaml")


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def _num(value: Any) -> Optional[float]:
    if value is None or pd.isna(value):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _fmt(value: Any, digits: int = 2, signed: bool = False) -> str:
    number = _num(value)
    if number is None:
        return "-"
    if signed:
        return f"{number:+.{digits}f}"
    return f"{number:,.{digits}f}"


def anomaly_id(row: Any) -> str:
    return f"{row['metric_id']}|{row['dim_type']}|{row['dim_value']}|{row['month']}"


def render(template: str, **values: str) -> str:
    """极简占位符渲染（``{{ key }}``）。模板里留了未替换的占位符就报错，不静默出半成品。"""
    out = template
    for key, value in values.items():
        out = out.replace("{{ " + key + " }}", value).replace("{{" + key + "}}", value)
    if "{{" in out:
        leftover = out[out.index("{{") : out.index("{{") + 40]
        raise ValueError(f"提示词模板存在未替换的占位符: {leftover}")
    return out


def numbers_in(text: str) -> List[float]:
    return [float(m.group()) for m in NUMBER_RE.finditer(text or "")]


def check_numbers(
    text: str,
    allowed: Iterable[float],
    rel: float = 0.005,
    abs_tol: float = 0.05,
    allow_small: float = 12,
) -> List[float]:
    """返回 text 中**无法在 allowed 里找到出处**的数字。

    容忍度两层：相对 0.5%（四舍五入）+ 绝对 0.05；另放行 |n| <= 12 的小整数，
    因为它们通常是"前 3 个月""2 个岗位"这类结构性表述，不是数据。
    """
    pool = [float(x) for x in allowed]
    unsupported: List[float] = []
    for number in numbers_in(text):
        if abs(number) <= allow_small:
            continue
        if any(abs(number - ref) <= max(abs_tol, rel * abs(ref)) for ref in pool):
            continue
        unsupported.append(number)
    return unsupported


def _first_json_object(text: str) -> Optional[Dict[str, Any]]:
    """从模型输出里捞出第一个 JSON 对象（兼容 ```json 代码块与夹带解释）。"""
    if not text:
        return None
    fenced = FENCE_RE.search(text)
    candidates = [fenced.group(1)] if fenced else []
    candidates.append(text)

    decoder = json.JSONDecoder()
    for chunk in candidates:
        for idx, char in enumerate(chunk):
            if char != "{":
                continue
            try:
                obj, _ = decoder.raw_decode(chunk[idx:])
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                return obj
    return None


# --------------------------------------------------------------------------- #
# 证据包
# --------------------------------------------------------------------------- #
def build_signals(
    metrics_all: pd.DataFrame, dim_type: str, dim_value: str, month: str
) -> Dict[str, float]:
    """同月同维度的横向信号：其它指标的 delta + 人数环比。"""
    same = metrics_all[
        (metrics_all["dim_type"] == dim_type)
        & (metrics_all["dim_value"] == dim_value)
        & (metrics_all["month"] == month)
    ]
    signals: Dict[str, float] = {}
    for _, row in same.iterrows():
        value = _num(row["delta"])
        if value is not None:
            signals[str(row["metric_id"])] = value

    series = (
        metrics_all[
            (metrics_all["dim_type"] == dim_type) & (metrics_all["dim_value"] == dim_value)
        ][["month", "headcount"]]
        .drop_duplicates("month")
        .sort_values("month")
    )
    if len(series) >= 2:
        current = _num(series.iloc[-1]["headcount"])
        previous = _num(series.iloc[-2]["headcount"])
        if current is not None and previous:
            signals["headcount"] = (current - previous) / abs(previous) * 100
    return signals


def build_context(
    row: Any,
    metrics_all: pd.DataFrame,
    clean_log: pd.DataFrame | None = None,
    quarantine_total: int = 0,
    history_months: int = 6,
) -> Dict[str, Any]:
    """为一条异常组装证据包（同时供提示词与数字溯源使用）。"""
    dim_type, dim_value, month = row["dim_type"], row["dim_value"], row["month"]
    signals = build_signals(metrics_all, dim_type, dim_value, month)

    history = (
        metrics_all[
            (metrics_all["dim_type"] == dim_type)
            & (metrics_all["dim_value"] == dim_value)
            & (metrics_all["metric_id"] == row["metric_id"])
            & (metrics_all["month"] <= month)
        ][["month", "value", "delta"]]
        .sort_values("month")
        .tail(history_months)
    )

    peer_ids = sorted(k for k in signals if k != "headcount")
    peer_text = "；".join(
        f"{kid} {_fmt(signals[kid], 2, signed=True)}%" for kid in peer_ids
    )
    if "headcount" in signals:
        peer_text = f"{peer_text}；当月人数环比 {_fmt(signals['headcount'], 2, signed=True)}%"

    history_text = "；".join(
        f"{r['month']} {_fmt(r['value'])} / {_fmt(r['delta'], 2, signed=True)}%"
        for _, r in history.iterrows()
    )

    quality_bits: List[str] = []
    if quarantine_total:
        quality_bits.append(f"本期 {quarantine_total} 行被打标隔离、不参与均值计算")
    if clean_log is not None and len(clean_log):
        touched = clean_log[clean_log["affected_rows"] > 0].sort_values(
            "affected_rows", ascending=False
        ).head(3)
        if len(touched):
            quality_bits.append(
                "清洗规则影响 "
                + "，".join(f"{r['rule_id']} {int(r['affected_rows'])} 行" for _, r in touched.iterrows())
            )
    quality_text = "；".join(quality_bits) or "无异常，数据可直接使用"

    lines = [
        f"异常：{row['metric_id']} {row['metric_name']}",
        f"维度：{DIM_LABEL.get(dim_type, dim_type)} = {dim_value}",
        f"月份：{month}",
        f"级别：{row['level']}（阈值 {_fmt(row.get('threshold'))} {row.get('unit', '')}）",
        f"当期：{_fmt(row['value'])} {row.get('unit', '')} ／ "
        f"基线：{_fmt(row['prev_value'])} {row.get('unit', '')} ／ "
        f"变动：{_fmt(row['delta'], 2, signed=True)} {row.get('unit', '')}",
        f"该维度当月人数：{_fmt(row.get('headcount'), 0)}",
        f"横向（同月同维度其它指标）：{peer_text or '无'}",
        f"纵向（该指标近 {len(history)} 个月，值 / 变动）：{history_text or '无'}",
        f"数据质量：{quality_text}",
    ]

    return {
        "anomaly_id": anomaly_id(row),
        "signals": signals,
        "text": "\n".join(lines),
    }


# --------------------------------------------------------------------------- #
# 规则层
# --------------------------------------------------------------------------- #
def _match(rule: Rule, row: Any, signals: Dict[str, float]) -> bool:
    delta = _num(row["delta"])
    if delta is None:
        return False
    if rule.direction == "up" and not delta > 0:
        return False
    if rule.direction == "down" and not delta < 0:
        return False
    for key, direction, threshold in rule.requires:
        value = signals.get(key)
        if value is None:
            return False
        if direction == "up" and not value >= threshold:
            return False
        if direction == "down" and not value <= -threshold:
            return False
    return True


def rule_candidates(
    row: Any,
    signals: Dict[str, float],
    max_candidates: int = 3,
    generic: str = "无规则候选：该指标缺少可对照的关联信号，建议直接下钻明细流水逐笔核对",
) -> List[str]:
    hits = [
        rule.cause
        for rule in RULES
        if rule.metric_id == row["metric_id"] and _match(rule, row, signals)
    ]
    return hits[:max_candidates] or [generic]


# --------------------------------------------------------------------------- #
# 模型层
# --------------------------------------------------------------------------- #
def _validate_item(item: Any, context_text: str) -> Tuple[Optional[Dict[str, Any]], str]:
    """校验单条模型输出。返回 (可用结果, 拒绝原因)。"""
    if not isinstance(item, dict):
        return None, "结构不是对象"

    hypotheses_raw = item.get("hypotheses")
    if not isinstance(hypotheses_raw, list) or not hypotheses_raw:
        return None, "缺少 hypotheses"

    hypotheses: List[Dict[str, str]] = []
    for raw in hypotheses_raw:
        if not isinstance(raw, dict):
            continue
        cause = str(raw.get("cause") or "").strip()
        verify = str(raw.get("verify") or "").strip()
        if not cause or not verify:
            continue
        evidence = raw.get("evidence")
        if isinstance(evidence, list):
            evidence_text = "；".join(str(e).strip() for e in evidence if str(e).strip())
        else:
            evidence_text = str(evidence or "").strip()
        confidence = str(raw.get("confidence") or "low").strip().lower()
        hypotheses.append(
            {
                "cause": cause,
                "evidence": evidence_text,
                "verify": verify,
                "confidence": confidence if confidence in CONFIDENCE_SET else "low",
            }
        )
    if not hypotheses:
        return None, "所有假设都缺少 cause 或 verify"

    actions_raw = item.get("actions")
    actions = (
        [str(a).strip() for a in actions_raw if str(a).strip()]
        if isinstance(actions_raw, list)
        else []
    )

    payload = {
        "hypotheses": hypotheses,
        "actions": actions,
        # 模型即使写成 false 也强制归为假设：归因不可能是结论
        "assumption": True,
    }

    joined = " ".join(
        [h["cause"] for h in hypotheses] + [h["evidence"] for h in hypotheses] + actions
    )
    unsupported = check_numbers(joined, numbers_in(context_text))
    payload["unsupported"] = unsupported
    return payload, ""


def refine_with_llm(
    contexts: Sequence[Dict[str, Any]],
    cfg: Dict[str, Any],
    llm: LLMConfig,
    chat_fn: Callable[[str, str, LLMConfig], str] | None = None,
) -> Tuple[Dict[str, Dict[str, Any]], str]:
    """调用模型精修。返回 (anomaly_id -> 结果, 状态字符串)。

    ``chat_fn`` 可注入，让模型分支能在不联网的情况下被单测覆盖（CI 里跑的就是它）。

    失败不抛：归因是可选增强，抛异常会让整条流水线挂掉。但状态一定会被记录下来
    并写进摘要 —— 降级必须是"看得见的降级"，不能假装成功。
    """
    call = chat_fn or chat
    llm_cfg = cfg.get("llm", {}) or {}
    blocks = "\n\n---\n\n".join(ctx["text"] for ctx in contexts)
    user_prompt = render(str(cfg["user"]), contexts=blocks)
    system_prompt = str(cfg["system"])

    attempts = 2  # 第一次不带提示，失败后追加约束再来一次
    last_error = ""
    for attempt in range(1, attempts + 1):
        prompt = user_prompt
        if attempt > 1:
            prompt = (
                user_prompt
                + "\n\n上一次输出无法解析。请只输出一个合法 JSON 对象，"
                  "不要代码块标记、不要任何解释文字。"
            )
        try:
            raw = call(system_prompt, prompt, llm)
        except LLMError as exc:
            last_error = f"调用失败: {exc}"
            break

        payload = _first_json_object(raw)
        items = payload.get("items") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            last_error = f"输出不是预期 JSON（前 200 字符：{raw[:200]!r}）"
            continue

        by_id = {ctx["anomaly_id"]: ctx["text"] for ctx in contexts}
        results: Dict[str, Dict[str, Any]] = {}
        rejected: List[str] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            key = str(item.get("anomaly_id") or "").strip()
            context_text = by_id.get(key)
            if context_text is None:
                continue
            validated, reason = _validate_item(item, context_text)
            if validated is None:
                rejected.append(f"{key}({reason})")
                continue
            results[key] = validated

        if not results:
            last_error = f"所有条目都未通过校验: {'; '.join(rejected[:3])}"
            continue

        max_h = int(llm_cfg.get("max_hypotheses", 2))
        for item in results.values():
            item["hypotheses"] = item["hypotheses"][:max_h]

        note = f"拒绝 {len(rejected)} 条" if rejected else ""
        return results, note or "ok"

    return {}, last_error or "未知原因"


# --------------------------------------------------------------------------- #
# 对外入口
# --------------------------------------------------------------------------- #
def attribute(
    anomalies: pd.DataFrame,
    metrics_all: pd.DataFrame,
    clean_log: pd.DataFrame | None = None,
    quarantine_total: int = 0,
    cfg: Dict[str, Any] | None = None,
    llm: LLMConfig | None = None,
    client_enabled: bool = True,
    chat_fn: Callable[[str, str, LLMConfig], str] | None = None,
) -> AttributionResult:
    cfg = cfg or load_attribution()
    rule_cfg = cfg.get("rules", {}) or {}
    llm_cfg = cfg.get("llm", {}) or {}

    max_candidates = int(rule_cfg.get("max_candidates", 3))
    history_months = int(rule_cfg.get("history_months", 6))
    generic = str(rule_cfg.get("generic_when_clean") or "无规则候选")
    max_anomalies = int(llm_cfg.get("max_anomalies", 10))
    unsupported_ratio = float(llm_cfg.get("unsupported_ratio", 0.2))

    if not len(anomalies):
        return AttributionResult(table=pd.DataFrame(), status="empty")

    contexts = {
        anomaly_id(row): build_context(
            row, metrics_all, clean_log, quarantine_total, history_months
        )
        for _, row in anomalies.iterrows()
    }

    refined: Dict[str, Dict[str, Any]] = {}
    status = "rule-only"
    provider = ""

    if llm is not None and client_enabled:
        head = list(anomalies.head(max_anomalies).iterrows())
        head_ids = [anomaly_id(row) for _, row in head]
        payload_contexts = [contexts[key] for key in head_ids]
        refined, note = refine_with_llm(payload_contexts, cfg, llm, chat_fn)
        provider = llm.describe()
        status = "llm" if refined else f"llm-failed: {note}"
    elif client_enabled:
        status = "rule-only（未配置模型凭证）"

    rows: List[Dict[str, Any]] = []
    for _, row in anomalies.iterrows():
        key = anomaly_id(row)
        context = contexts[key]
        candidates = rule_candidates(
            row, context["signals"], max_candidates, generic
        )

        record: Dict[str, Any] = {
            "anomaly_id": key,
            "level": row["level"],
            "dim_label": DIM_LABEL.get(row["dim_type"], row["dim_type"]),
            "dim_value": row["dim_value"],
            "month": row["month"],
            "metric_id": row["metric_id"],
            "metric_name": row["metric_name"],
            "delta": row["delta"],
            "unit": row.get("unit", ""),
            "candidates": "；".join(candidates),
            # 隔离行是全局口径，放进候选原因里会让人误以为"本维度有 193 行有问题"，
            # 所以单列一栏，只提示"均值可能受影响"。
            "data_note": (
                f"全库本期 {quarantine_total} 行被打标隔离、未参与均值计算，"
                "若集中在本次维度则需下调结论强度"
                if quarantine_total
                else ""
            ),
            "hypothesis": "",
            "evidence": "",
            "verify": "",
            "actions": "",
            "confidence": "",
            "source": "rule",
            "number_check": "",
            "assumption": True,
            "assumption_label": "待验证",
        }

        item = refined.get(key)
        if item:
            hypotheses = item["hypotheses"]
            joined_cause = "；".join(
                f"{h['cause']}（{CONFIDENCE_LABEL.get(h['confidence'], h['confidence'])}）"
                for h in hypotheses
            )
            record.update(
                {
                    "hypothesis": joined_cause,
                    "evidence": "；".join(h["evidence"] for h in hypotheses if h["evidence"]),
                    "verify": "；".join(h["verify"] for h in hypotheses),
                    "actions": "；".join(item["actions"]),
                    "confidence": CONFIDENCE_LABEL.get(
                        hypotheses[0]["confidence"], hypotheses[0]["confidence"]
                    ),
                    "source": "llm",
                }
            )
            unsupported = item.get("unsupported") or []
            counted = len(numbers_in(record["hypothesis"] + record["evidence"]))
            if unsupported:
                ratio = len(unsupported) / max(counted, 1)
                detail = "、".join(_fmt(x) for x in unsupported[:3])
                if ratio > unsupported_ratio:
                    record.update(
                        {
                            "hypothesis": "",
                            "evidence": "",
                            "verify": "",
                            "actions": "",
                            "confidence": "",
                            "source": "llm→rule（数字无法溯源）",
                            "number_check": f"{len(unsupported)} 个数字在证据包里找不到出处：{detail}",
                        }
                    )
                else:
                    record["number_check"] = f"存疑数字 {len(unsupported)} 个：{detail}"

        rows.append(record)

    return AttributionResult(
        table=pd.DataFrame(rows),
        status=status,
        provider=provider,
    )


def to_markdown(result: AttributionResult, top: int = 5) -> str:
    """把归因结果渲染成摘要里的一节（只写假设，不写数字，数字在明细表里）。"""
    df = result.table
    if not len(df):
        return "本期无异常，无需归因。"

    lines: List[str] = []
    for _, row in df.head(top).iterrows():
        headline = (
            f"- **[{row['level']}] {row['dim_label']} {row['dim_value']} {row['month']} "
            f"{row['metric_name']}（{_fmt(row['delta'], 2, signed=True)}{row['unit']}）**"
        )
        lines.append(headline)
        if row["hypothesis"]:
            lines.append(f"  - 假设：{row['hypothesis']}")
            if row["evidence"]:
                lines.append(f"  - 证据：{row['evidence']}")
            if row["verify"]:
                lines.append(f"  - 验证：{row['verify']}")
            if row["actions"]:
                lines.append(f"  - 动作：{row['actions']}")
        else:
            lines.append(f"  - 候选原因（规则层）：{row['candidates']}")
        if row.get("data_note"):
            lines.append(f"  - 数据提示：{row['data_note']}")
        if row["number_check"]:
            lines.append(f"  - ⚠ 数字校验：{row['number_check']}")
        lines.append("  - 标记：待验证假设，不作为结论使用")
    return "\n".join(lines)
