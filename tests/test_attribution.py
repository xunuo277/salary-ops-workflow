"""归因层单测：规则层、模型层、数字溯源三道防线都要能被独立验证。

模型分支用注入的 ``chat_fn`` 覆盖，不联网 —— CI 里跑的就是这些用例。
"""

import json

import pandas as pd
import pytest

from salary_ops import attribution as at
from salary_ops.llm import LLMConfig, LLMError

LLM = LLMConfig(base_url="http://127.0.0.1:9/v1", api_key="test", model="fake-model")


def make_anomaly(**overrides):
    base = {
        "metric_id": "M06",
        "metric_name": "人均加班工时环比",
        "dim_type": "office",
        "dim_value": "深圳办",
        "month": "2025-07",
        "level": "告警",
        "value": 27.53,
        "prev_value": 11.60,
        "delta": 137.29,
        "unit": "%",
        "threshold": 30.0,
        "headcount": 98,
    }
    base.update(overrides)
    return base


def make_metrics_all(rows=None):
    """构造 metrics_all：至少要有同维度的横向信号与纵向序列。"""
    rows = rows or [
        # 同一维度同一月的其它指标（横向证据）
        ("M01", "office", "深圳办", "2025-07", 98, 1.20, 1.2),
        ("M02", "office", "深圳办", "2025-07", 98, 0.40, 0.4),
        ("M06", "office", "深圳办", "2025-07", 98, 27.53, 137.29),
        # 纵向序列
        ("M06", "office", "深圳办", "2025-05", 100, 11.10, -2.0),
        ("M06", "office", "深圳办", "2025-06", 100, 11.60, 4.5),
    ]
    frame = pd.DataFrame(rows, columns=["metric_id", "dim_type", "dim_value", "month", "headcount", "value", "delta"])
    return frame


# --------------------------------------------------------------------------- #
# 纯函数
# --------------------------------------------------------------------------- #
def test_render_rejects_leftover_placeholder():
    assert at.render("你好 {{ name }}", name="世界") == "你好 世界"
    with pytest.raises(ValueError, match="未替换"):
        at.render("你好 {{ name }}")


def test_check_numbers_tolerates_rounding_but_flags_fabrication():
    allowed = at.numbers_in("变动 137.29%，当期 27.53")
    assert at.check_numbers("变动约 137.3%", allowed) == []
    assert at.check_numbers("变动约 137%", allowed) == []
    assert at.check_numbers("变动 139%", allowed) == [139.0]


def test_check_numbers_allows_structural_small_integers():
    # “前 3 个月”“2 个岗位”不是数据，不该被当成编造
    assert at.check_numbers("对比前 3 个月的 2 个岗位", [137.29]) == []


def test_extract_json_from_fenced_and_prose():
    text = '好的，结果如下：\n```json\n{"items": []}\n```\n以上。'
    assert at._first_json_object(text) == {"items": []}
    assert at._first_json_object("没有 JSON") is None


# --------------------------------------------------------------------------- #
# 规则层
# --------------------------------------------------------------------------- #
def test_rule_candidates_prefers_rule_with_evidence():
    row = make_anomaly()
    generic = at.RULES[-1].cause
    # M07 明显下降 → 命中“缺勤上升由加班补偿”，且排在不带证据的通用规则前面
    hits = at.rule_candidates(row, {"M06": 137.29, "M07": -3.0}, max_candidates=3, generic=generic)
    assert "缺勤上升由加班补偿" in hits[0]


def test_rule_candidates_falls_back_to_generic():
    # M99 是规则表里没有的指标（比如以后新增的），走通用兜底而不是返回空列表
    row = make_anomaly(metric_id="M99", metric_name="新指标", delta=8.0)
    hits = at.rule_candidates(row, {}, max_candidates=3, generic="通用兜底")
    assert hits == ["通用兜底"]


def test_rule_candidates_respects_direction():
    row = make_anomaly(metric_id="M05", metric_name="扣款占比变动", delta=-0.5)
    hits = at.rule_candidates(row, {}, max_candidates=3, generic="通用")
    assert all("扣款增加" not in h for h in hits)


# --------------------------------------------------------------------------- #
# 模型层
# --------------------------------------------------------------------------- #
def _fake_chat(payload_text, calls=None):
    def _chat(system, user, cfg):
        if calls is not None:
            calls.append(user)
        return payload_text

    return _chat


def _payload(items):
    return json.dumps({"items": items}, ensure_ascii=False)


def test_refine_accepts_valid_output_and_forces_assumption():
    item = {
        "anomaly_id": "M06|office|深圳办|2025-07",
        "hypotheses": [
            {
                "cause": "可能是项目冲刺导致加班集中",
                "evidence": ["变动 137.29%", "当月人数 98"],
                "verify": "调取 7 月项目排期与加班审批单核对",
                "confidence": "high",
            }
        ],
        "actions": ["下月复盘排班"],
        "assumption": False,  # 故意写 false，代码必须纠正为 True
    }
    cfg = at.load_attribution()
    contexts = [
        {
            "anomaly_id": "M06|office|深圳办|2025-07",
            "text": "变动：+137.29 %；该维度当月人数：98；级别：告警（阈值 30.00 %）",
            "signals": {},
        }
    ]
    refined, note = at.refine_with_llm(contexts, cfg, LLM, _fake_chat(_payload([item])))
    key = "M06|office|深圳办|2025-07"
    assert key in refined
    assert refined[key]["assumption"] is True
    assert refined[key]["unsupported"] == []


def test_refine_rejects_hypothesis_without_verify():
    item = {
        "anomaly_id": "M06|office|深圳办|2025-07",
        "hypotheses": [{"cause": "可能加班", "evidence": [], "verify": "", "confidence": "high"}],
        "actions": [],
    }
    cfg = at.load_attribution()
    contexts = [{"anomaly_id": "M06|office|深圳办|2025-07", "text": "变动 +137.29%", "signals": {}}]
    refined, note = at.refine_with_llm(contexts, cfg, LLM, _fake_chat(_payload([item])))
    assert refined == {}
    assert "未通过校验" in note


def test_refine_retries_once_then_gives_up():
    calls = []
    cfg = at.load_attribution()
    contexts = [{"anomaly_id": "M06|office|深圳办|2025-07", "text": "变动 +137.29%", "signals": {}}]

    refined, note = at.refine_with_llm(contexts, cfg, LLM, _fake_chat("我不会输出 JSON", calls))
    assert refined == {}
    assert len(calls) == 2  # 两次尝试
    assert "输出不是预期 JSON" in note


def test_refine_surfaces_llm_error_without_raising():
    def boom(system, user, cfg):
        raise LLMError("HTTP 401: bad key")

    cfg = at.load_attribution()
    contexts = [{"anomaly_id": "M06|office|深圳办|2025-07", "text": "变动 +137.29%", "signals": {}}]
    refined, note = at.refine_with_llm(contexts, cfg, LLM, boom)
    assert refined == {}
    assert "调用失败" in note


# --------------------------------------------------------------------------- #
# 端到端（规则 / 模型 / 降级）
# --------------------------------------------------------------------------- #
def test_attribute_without_llm_uses_rules_and_marks_assumption():
    anomalies = pd.DataFrame([make_anomaly()])
    result = at.attribute(anomalies, make_metrics_all(), cfg=at.load_attribution())
    assert result.status.startswith("rule-only")
    assert (result.table["source"] == "rule").all()
    assert result.table["assumption"].all()
    assert result.table["candidates"].str.len().gt(0).all()


def test_quarantine_hint_is_separate_column_not_inside_candidates():
    """隔离行是全局口径，混进候选原因会让人误以为"本维度有 N 行有问题"。"""
    anomalies = pd.DataFrame([make_anomaly()])
    result = at.attribute(
        anomalies, make_metrics_all(), quarantine_total=193, cfg=at.load_attribution()
    )
    row = result.table.iloc[0]
    assert "隔离" not in row["candidates"]
    assert "193" in row["data_note"]


def test_attribute_with_llm_marks_source():
    anomalies = pd.DataFrame([make_anomaly()])
    item = {
        "anomaly_id": "M06|office|深圳办|2025-07",
        "hypotheses": [
            {
                "cause": "可能是项目冲刺",
                "evidence": ["变动 137.29%"],
                "verify": "核对 7 月排期",
                "confidence": "medium",
            }
        ],
        "actions": ["复盘排班"],
    }
    result = at.attribute(
        anomalies,
        make_metrics_all(),
        cfg=at.load_attribution(),
        llm=LLM,
        chat_fn=_fake_chat(_payload([item])),
    )
    assert result.status == "llm"
    row = result.table.iloc[0]
    assert row["source"] == "llm"
    assert "可能是项目冲刺" in row["hypothesis"]
    assert row["verify"] == "核对 7 月排期"


def test_fabricated_numbers_downgrade_to_rules():
    """模型编一个证据包里没有的数字 → 整条降级回规则候选，且留下记录。"""
    anomalies = pd.DataFrame([make_anomaly()])
    item = {
        "anomaly_id": "M06|office|深圳办|2025-07",
        "hypotheses": [
            {
                "cause": "可能是 999 人规模的项目冲刺",
                "evidence": ["影响金额 8888 元"],
                "verify": "核对排期",
                "confidence": "high",
            }
        ],
        "actions": [],
    }
    result = at.attribute(
        anomalies,
        make_metrics_all(),
        cfg=at.load_attribution(),
        llm=LLM,
        chat_fn=_fake_chat(_payload([item])),
    )
    row = result.table.iloc[0]
    assert row["source"].startswith("llm→rule")
    assert row["hypothesis"] == ""
    assert row["number_check"]  # 必须写明哪些数字找不到出处
    assert row["candidates"]  # 降级后仍有内容，不能变空白


def test_llm_failure_keeps_pipeline_usable():
    def boom(system, user, cfg):
        raise LLMError("timeout")

    anomalies = pd.DataFrame([make_anomaly()])
    result = at.attribute(
        anomalies, make_metrics_all(), cfg=at.load_attribution(), llm=LLM, chat_fn=boom
    )
    assert result.status.startswith("llm-failed")
    assert len(result.table) == 1
    assert result.table.iloc[0]["candidates"]


def test_empty_anomalies_returns_empty_table():
    result = at.attribute(pd.DataFrame(), make_metrics_all())
    assert result.status == "empty"
    assert len(result.table) == 0


def test_markdown_marks_every_item_as_hypothesis():
    result = at.attribute(pd.DataFrame([make_anomaly()]), make_metrics_all())
    text = at.to_markdown(result)
    assert "待验证假设" in text
